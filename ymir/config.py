"""Ymir configuration — one validated source of truth.

Everything configurable lives in config.json at the repo root, overridable
by environment variables where noted. No other module hardcodes paths,
model ids, ports, or timeouts.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _state_root() -> Path:
    """Where ``data/`` and ``work/`` live.

    Repo-relative by default. ``YMIR_DATA_DIR`` redirects BOTH so a test run
    can never touch live state — the same per-artifact override pattern as
    ``YMIR_AUDIT_DB`` (audit.py) and ``YMIR_KERNEL_CHECKPOINTS`` (kernel/
    process.py), widened to the whole state tree. ``ROOT`` deliberately does
    NOT move: it locates config.json and anchors source confinement.
    """
    env = os.environ.get("YMIR_DATA_DIR", "").strip()
    return Path(env).expanduser().resolve() if env else ROOT


STATE_ROOT = _state_root()
DATA = STATE_ROOT / "data"
WORK = STATE_ROOT / "work"


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Models:
    routing: str = "claude-haiku-4-5"
    reasoning: str = "claude-opus-4-8"
    # Extended-thinking budget (MAX_THINKING_TOKENS) for reasoning calls on
    # the claude-code backend. Routing never thinks. 0 disables.
    thinking_tokens: int = 10000
    # Ymir runs ONLY on the user's Claude Max subscription via headless
    # `claude -p`. The API backend is intentionally disabled — no credits,
    # no API key dependency. load() forces this to "claude-code" regardless
    # of config.json so the daemon can never silently fall back to the API.
    backend: str = "claude-code"
    # The architect stage (kernel synthesis) — the heaviest call Ymir makes.
    # Empty inherits `reasoning`; its own thinking budget is the compute lever.
    # Appended last on purpose: both are defaulted, so no existing caller (or
    # config.json) has to change. NOT a new call — the architect REPLACES the
    # orchestrator's synthesis call, so the common path costs the same.
    architect: str = ""
    architect_thinking: int = 31999


@dataclass(frozen=True)
class IMessageCfg:
    enabled: bool = True
    mode: str = "self"  # "self" (you texting yourself) or "handle" (allowlist)
    chat_identifier: str = ""  # chat to listen on in self mode
    allow_from: tuple = ()  # handles allowed in handle mode
    poll_seconds: float = 2.0


@dataclass(frozen=True)
class WebCfg:
    """Local-only by policy: middleware rejects any source IP outside
    localhost / the Tailscale CGNAT range, validates the Host header
    (DNS-rebinding defense), and every /api + /ws request needs the bearer
    token. Ymir is not to be exposed publicly or ported off this machine
    without an explicit decision.

    host: the BIND address — the first boundary, enforced by the kernel at
    accept time rather than in Python. The shipped default is loopback only,
    so a fresh install listens on no external interface at all. To reach the
    UI from the phone over Tailscale, set host to this machine's Tailscale
    address (e.g. "100.64.0.42"): the socket then never accepts from LAN /
    café Wi-Fi interfaces. "0.0.0.0" also works but accepts on EVERY
    interface and leaves the CIDR check as the only network boundary.

    allowed_hosts: extra Host-header names to serve (e.g. a Tailscale
    MagicDNS name like "my-mac.tailnet.ts.net"). "localhost" and IP-literal
    hosts inside allow_cidrs are always accepted; anything else is a 400.

    access_hostname: the ONE public hostname that sits behind a Cloudflare
    Access identity wall (owner-only policy at the edge). Requests whose
    Host matches it AND whose Cf-Access-Jwt-Assertion VERIFIES (RS256
    against the team's published keys, audience = access_aud, issuer =
    the team, email = access_email) bypass the CIDR allowlist. All four
    access_* fields must be set or the bypass is disabled entirely; a
    header that fails verification is rejected, so a deleted or loosened
    Access application fails closed instead of exposing the gate. If the
    Access application is ever removed, empty these AND pull the tunnel
    ingress."""

    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 8787
    token: str = ""  # bearer token required by the web UI; generated at install
    allow_cidrs: tuple = ("127.0.0.1/32", "::1/128", "100.64.0.0/10")
    allowed_hosts: tuple = ()
    access_hostname: str = ""
    access_team_domain: str = ""  # e.g. "myteam.cloudflareaccess.com"
    access_aud: str = ""          # the Access application's AUD tag
    access_email: str = ""        # the ONE identity allowed through


@dataclass(frozen=True)
class VoiceCfg:
    """Voice input (transcription) and output (TTS) for supporting transports.

    Transcription needs a whisper tool installed; if none is present the code
    degrades gracefully (voice notes are just ignored, text flow untouched).
    Synthesis uses stock macOS ``say`` + ``afconvert`` — no extra deps.
    """

    enabled: bool = False
    engine: str = "mlx-whisper"  # mlx-whisper | whisper | whisper.cpp
    model: str = "mlx-community/whisper-large-v3-turbo"
    whisper_cpp_bin: str = ""  # path to a whisper.cpp binary, if used
    transcribe_in: bool = True  # transcribe inbound voice notes to text
    reply_in_kind: bool = True  # if the user sent voice, reply with voice too
    say_voice: str = "Samantha"
    say_rate: int = 180
    out_format: str = "m4a"  # "m4a" (AAC) or "aiff"
    max_chars: int = 600


@dataclass(frozen=True)
class LocalCfg:
    """A local Ollama model as a cheap PRE-TIER in front of the Claude router.

    Off by default: with `enabled` false Ymir routes exactly as it always has
    and never opens a socket. This does not touch `models.backend` — Claude
    remains Max-plan-only; this only decides who gets asked *first* for what is
    structurally a classification label.
    """

    enabled: bool = False
    base_url: str = "http://127.0.0.1:11434"
    model: str = "qwen2.5:7b-instruct"
    # "off" | "shadow" (local runs, Claude still decides) | "primary"
    mode: str = "shadow"
    timeout_s: float = 20.0          # must stay well under the Claude call it races
    warn_every_s: float = 300.0      # connection-failure log debounce


@dataclass(frozen=True)
class LimitsCfg:
    daily_token_cap: int = 2_000_000
    handler_timeout_s: float = 300.0
    agent_max_steps: int = 8
    #: DEPRECATED, and kept only so an existing config.json still loads. It
    #: configured the `remote` plugin, which is deleted: it refused on the
    #: claude-code backend that load() hard-locks, so it could never run in
    #: the shipped configuration. Nothing reads this value now.
    #:
    #: It cannot simply be dropped. `_sub` treats this field set as a strict
    #: allowlist and raises ConfigError on an unknown key, main.py turns that
    #: into a startup abort, and launchd KeepAlive turns THAT into a restart
    #: loop. Removing the field while a deployed config.json still carries the
    #: key is a boot failure, not a cleanup. Delete the key from config.json
    #: first, let that ship, and only then delete this line.
    remote_max_steps: int = 20


@dataclass(frozen=True)
class Config:
    models: Models = field(default_factory=Models)
    imessage: IMessageCfg = field(default_factory=IMessageCfg)
    web: WebCfg = field(default_factory=WebCfg)
    voice: VoiceCfg = field(default_factory=VoiceCfg)
    limits: LimitsCfg = field(default_factory=LimitsCfg)
    local: LocalCfg = field(default_factory=LocalCfg)
    anthropic_api_key: str = ""
    region: str = "US"
    extras: dict = field(default_factory=dict)  # plugin-specific config blocks

    def require_api_key(self) -> str:
        if not self.anthropic_api_key:
            raise ConfigError(
                "No Anthropic API key. Set YMIR_ANTHROPIC_KEY or put "
                "anthropic_api_key in config.json (create one at "
                "console.anthropic.com)."
            )
        return self.anthropic_api_key


def _keychain_secret(service: str, account: str) -> str:
    """Read a secret from the macOS login Keychain, or '' if absent.

    Uses the stock `security` CLI — no secret ever touches config.json or the
    process environment on disk.
    """
    import subprocess
    try:
        r = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-a", account, "-w"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def _sub(cls, raw: dict, name: str):
    block = raw.get(name, {})
    if not isinstance(block, dict):
        raise ConfigError(f"config.{name} must be an object")
    allowed = {f for f in cls.__dataclass_fields__}
    unknown = set(block) - allowed
    if unknown:
        raise ConfigError(f"config.{name}: unknown keys {sorted(unknown)}")
    return cls(**block)


def load(path: Path | None = None) -> Config:
    path = path or ROOT / "config.json"
    raw: dict = {}
    if path.exists():
        try:
            raw = json.loads(path.read_text())
        except json.JSONDecodeError as e:
            raise ConfigError(f"{path} is not valid JSON: {e}") from e

    known = {"models", "imessage", "web", "voice", "limits", "local",
             "anthropic_api_key", "region"}
    extras = {k: v for k, v in raw.items() if k not in known}

    # Secret resolution order: env override → macOS Keychain → config.json.
    # The key lives in Keychain (item "ymir-anthropic-key", account "ymir"),
    # NOT in config.json — so no secret sits in a plaintext file. Ymir is
    # Max-plan-only anyway, so this key is a rarely-used fallback.
    key = (
        os.environ.get("YMIR_ANTHROPIC_KEY")  # explicit per-Ymir override
        or _keychain_secret("ymir-anthropic-key", "ymir")  # the real home
        or os.environ.get("ANTHROPIC_API_KEY", "")  # generic env (footgun) last
        or raw.get("anthropic_api_key", "")
    )

    models = _sub(Models, raw, "models")
    # Hard policy: Ymir runs only on the Claude Max subscription. Whatever
    # config.json says, the backend is claude-code — never the paid API.
    import dataclasses
    models = dataclasses.replace(models, backend="claude-code")

    cfg = Config(
        models=models,
        imessage=_sub(IMessageCfg, raw, "imessage"),
        web=_sub(WebCfg, raw, "web"),
        voice=_sub(VoiceCfg, raw, "voice"),
        limits=_sub(LimitsCfg, raw, "limits"),
        local=_sub(LocalCfg, raw, "local"),
        anthropic_api_key=key,
        region=raw.get("region", "US"),
        extras=extras,
    )
    DATA.mkdir(parents=True, exist_ok=True)
    WORK.mkdir(parents=True, exist_ok=True)
    return cfg
