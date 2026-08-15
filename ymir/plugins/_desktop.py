"""_desktop.py — the macOS "hands and eyes" for Ymir remote control.

Ported from Jarvis's desktop_control.py. A thin, dependency-light layer that
lets the remote-control agent SEE the screen (screencapture + sips) and DRIVE
it (cliclick for the mouse, osascript/System Events for the keyboard).
Standard library + a few macOS binaries only. Everything here is BLOCKING —
callers must go through ctx.tasks.run_sync.

Coordinate model
----------------
The model is shown a screenshot resized to at most ``max_image_width`` points
wide. It returns click coordinates in *that image's* pixel space. We convert
those back to on-screen **points** with a single scale factor, and cliclick
clicks in points. So: screen_point = image_coord * scale_factor.

Security note
-------------
Every string that originates from the model (typed text, key chars) is passed
to osascript via ``on run argv`` / ``item N of argv`` — never string-formatted
into the script body — so a crafted "type" payload cannot break out into
AppleScript. cliclick args are passed as argv to subprocess (no shell), so
they are likewise injection-safe.

Required external tools (checked by ``preflight``):
  - screencapture, sips, osascript   (ship with macOS)
  - cliclick                          (brew install cliclick)

Required macOS privacy permissions for the process running Ymir:
  - Screen Recording   (so screencapture can see other apps' windows)
  - Accessibility      (so cliclick / System Events can post input events)
"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass

# --------------------------------------------------------------------------- #
# capability detection
# --------------------------------------------------------------------------- #


def _have(tool: str) -> bool:
    return shutil.which(tool) is not None


def preflight() -> list[str]:
    """Return a list of human-readable problems that would stop remote control
    from working. Empty list == good to go."""
    problems: list[str] = []
    for tool in ("screencapture", "sips", "osascript"):
        if not _have(tool):
            problems.append(f"missing `{tool}` (should ship with macOS)")
    if not _have("cliclick"):
        problems.append("missing `cliclick` — install with: brew install cliclick")
    return problems


# --------------------------------------------------------------------------- #
# osascript helpers (no model input is ever inlined into a script body)
# --------------------------------------------------------------------------- #


def _osa(script: str, *args: str, timeout: float = 10.0) -> tuple[bool, str]:
    """Run an AppleScript. Model-supplied values must be passed as *args and
    referenced inside `script` via `item N of argv` — never f-string'd in."""
    cmd = ["osascript", "-e", script]
    if args:
        cmd += list(args)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as e:
        return False, str(e)
    if p.returncode != 0:
        return False, p.stderr.strip()
    return True, p.stdout.strip()


def _cliclick(*parts: str, timeout: float = 10.0) -> tuple[bool, str]:
    try:
        p = subprocess.run(
            ["cliclick", *parts], capture_output=True, text=True, timeout=timeout
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        return False, str(e)
    if p.returncode != 0:
        return False, p.stderr.strip() or p.stdout.strip()
    return True, p.stdout.strip()


# --------------------------------------------------------------------------- #
# screen geometry
# --------------------------------------------------------------------------- #

_DESKTOP_BOUNDS = 'tell application "Finder" to get bounds of window of desktop'
_FRONT_APP = (
    'tell application "System Events" to get name of first application '
    "process whose frontmost is true"
)


def frontmost_app() -> str:
    """Name of the frontmost application, or '' if it can't be determined."""
    ok, out = _osa(_FRONT_APP)
    return out if ok else ""


def screen_points() -> tuple[int, int]:
    """Logical screen size in points (width, height). Falls back to a common
    laptop size if Finder can't be queried."""
    ok, out = _osa(_DESKTOP_BOUNDS)
    if ok:
        try:
            nums = [int(n.strip()) for n in out.split(",")]
            if len(nums) == 4:
                return nums[2], nums[3]
        except ValueError:
            pass
    return 1512, 982


def _png_size(path: str) -> tuple[int, int] | None:
    """Read a PNG's pixel dimensions from its IHDR header (no image library)."""
    try:
        with open(path, "rb") as f:
            head = f.read(26)
    except OSError:
        return None
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")


# --------------------------------------------------------------------------- #
# app policy
# --------------------------------------------------------------------------- #
#
# Which app may be operated is decided here, next to `frontmost_app()`, because
# this is the one module every path that can move the mouse already depends on.
# It used to live inside the remote-control plugin, and the web transport
# imported it across that boundary to avoid keeping a second copy. The plugin
# is gone; the policy is not, because `/api/remote/action` still consults it on
# every web-driven click.

#: Apps desktop control never operates in, even when the owner configured no
#: allowlist at all. A second copy of this list that drifted would be a silent
#: hole in the only thing standing between a remote click and whichever
#: password manager happens to be frontmost, so there is exactly one.
DEFAULT_DENIED_APPS = [
    "System Settings", "System Preferences", "Keychain Access",
    "1Password", "1Password 7", "Passwords", "Bitwarden",
]


def app_allowed(front: str, allowed: list[str], denied: list[str]) -> bool:
    """Frontmost app must not be denied; if an allowlist is configured it must
    EXACTLY match an allowed name (case/space-insensitive). Empty front -> not
    allowed. Exact match, not substring, so 'Notes' can't be satisfied by a
    'Notes Helper' process."""
    f = (front or "").strip().lower()
    if not f:
        return False
    if f in {d.strip().lower() for d in denied if d.strip()}:
        return False
    allowed_set = {a.strip().lower() for a in allowed if a.strip()}
    if allowed_set:
        return f in allowed_set
    return True  # no allowlist configured — deny-list only


# --------------------------------------------------------------------------- #
# named-key vocabulary for the keyboard
# --------------------------------------------------------------------------- #

_KEYCODES = {
    "return": 36, "enter": 36, "tab": 48, "space": 49, "delete": 51,
    "backspace": 51, "escape": 53, "esc": 53, "left": 123, "right": 124,
    "down": 125, "up": 126, "pageup": 116, "pagedown": 121, "home": 115,
    "end": 119, "forward_delete": 117, "help": 114,
}
_MODIFIERS = {
    "cmd": "command down", "command": "command down",
    "ctrl": "control down", "control": "control down",
    "alt": "option down", "option": "option down", "opt": "option down",
    "shift": "shift down", "fn": "function down",
}


# --------------------------------------------------------------------------- #
# the controller
# --------------------------------------------------------------------------- #


@dataclass
class Shot:
    path: str  # resized PNG handed to the model
    img_w: int  # width in image pixels (== what the model sees)
    img_h: int
    scale: float  # screen points per image pixel
    b64: str  # base64 of the resized PNG


class DesktopController:
    """Stateless wrapper over the macOS screenshot + input tools."""

    def __init__(self, max_image_width: int = 1366, tmpdir: str | None = None):
        self.max_image_width = max(640, int(max_image_width))
        self.tmpdir = tmpdir or tempfile.gettempdir()

    # -- vision ----------------------------------------------------------- #

    def screenshot(self) -> Shot:
        """Capture the main display, resize to <= max_image_width, return a Shot."""
        pw, ph = screen_points()
        target_w = min(pw, self.max_image_width)
        scale = pw / target_w if target_w else 1.0
        target_h = max(1, round(ph / scale))

        raw = os.path.join(self.tmpdir, f"ymir_shot_raw_{int(time.time() * 1000)}.png")
        out = os.path.join(self.tmpdir, f"ymir_shot_{int(time.time() * 1000)}.png")
        # -x: no capture sound. Main display, whole screen.
        cap = subprocess.run(
            ["screencapture", "-x", "-t", "png", raw], capture_output=True, text=True
        )
        if cap.returncode != 0 or not os.path.exists(raw):
            raise RuntimeError(
                f"screencapture failed: {cap.stderr.strip()} "
                "(is Screen Recording permission granted?)"
            )
        # Resize to the model's target resolution (sips wants height then width).
        subprocess.run(
            ["sips", "-z", str(target_h), str(target_w), raw, "--out", out],
            capture_output=True, text=True,
        )
        src = out if os.path.exists(out) else raw
        size = _png_size(src) or (target_w, target_h)
        try:
            with open(src, "rb") as f:
                b64 = base64.b64encode(f.read()).decode("ascii")
        except OSError as e:
            raise RuntimeError(f"could not read screenshot: {e}") from None
        # best-effort cleanup of the raw full-res capture
        try:
            if src != raw and os.path.exists(raw):
                os.remove(raw)
        except OSError:
            pass
        return Shot(path=src, img_w=size[0], img_h=size[1], scale=scale, b64=b64)

    def to_screen_point(self, ix: float, iy: float, scale: float) -> tuple[int, int]:
        return round(ix * scale), round(iy * scale)

    # -- mouse (cliclick, in points) -------------------------------------- #

    def move(self, px: int, py: int) -> tuple[bool, str]:
        return _cliclick(f"m:{px},{py}")

    def click(self, px: int, py: int) -> tuple[bool, str]:
        return _cliclick(f"c:{px},{py}")

    def double_click(self, px: int, py: int) -> tuple[bool, str]:
        return _cliclick(f"dc:{px},{py}")

    def right_click(self, px: int, py: int) -> tuple[bool, str]:
        return _cliclick(f"rc:{px},{py}")

    # -- keyboard --------------------------------------------------------- #

    def type_text(self, text: str) -> tuple[bool, str]:
        """Type a literal string. cliclick types the argv-passed string verbatim;
        no shell, so it is injection-safe."""
        if text == "":
            return True, ""
        return _cliclick("t:" + text)

    def key(self, combo: str) -> tuple[bool, str]:
        """Press a key chord like 'return', 'cmd+s', 'ctrl+shift+tab'.
        Modifier+character goes through `keystroke`, named keys through `key code`.
        The character is passed via argv (never inlined) to stay injection-safe."""
        parts = [p.strip().lower() for p in str(combo).split("+") if p.strip()]
        if not parts:
            return False, "empty key combo"
        mods = [_MODIFIERS[p] for p in parts if p in _MODIFIERS]
        keys = [p for p in parts if p not in _MODIFIERS]
        if len(keys) != 1:
            return False, f"unsupported key combo: {combo!r}"
        target = keys[0]
        using = (" using {" + ", ".join(mods) + "}") if mods else ""
        if target in _KEYCODES:
            script = f'tell application "System Events" to key code {_KEYCODES[target]}{using}'
            return _osa(script)
        if len(target) == 1:
            # keystroke the single character; pass it as argv item 1
            script = (
                "on run argv\n"
                '  tell application "System Events" to keystroke (item 1 of argv)'
                f"{using}\n"
                "end run"
            )
            return _osa(script, target)
        return False, f"unknown key: {target!r}"

    def scroll(self, direction: str, clicks: int = 3) -> tuple[bool, str]:
        """Best-effort keyboard scroll (no stdlib wheel events): page the view."""
        key = "pagedown" if str(direction).lower() in ("down", "d") else "pageup"
        ok, err = True, ""
        for _ in range(max(1, min(int(clicks), 20))):
            ok, err = self.key(key)
            if not ok:
                break
        return ok, err

    # -- app control ------------------------------------------------------ #

    def open_app(self, name: str) -> tuple[bool, str]:
        """Bring an app to the front (launch if needed). Passed via argv."""
        try:
            p = subprocess.run(
                ["open", "-a", name], capture_output=True, text=True, timeout=15
            )
        except (subprocess.TimeoutExpired, OSError) as e:
            return False, str(e)
        if p.returncode != 0:
            return False, p.stderr.strip()
        time.sleep(1.0)  # let it come forward before the next screenshot
        return True, ""

    def frontmost_app(self) -> str:
        return frontmost_app()
