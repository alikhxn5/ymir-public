#!/usr/bin/env python3
"""Render the sigil into the PWA icon set: icon-192, icon-512,
icon-512-maskable, apple-touch-icon. Chrome renders a 1024px master per
variant; Pillow downscales (lanczos).

Input: work/sigil-bold.svg — the mid-detail variant traced from the owner's
tattoo stencil by scripts/sigil_trace.py. Run that first if it changed."""
import subprocess
import pathlib

from PIL import Image

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORK = ROOT / "work"
WEBUI = ROOT / "webui"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
OBSIDIAN = "#0a0a0b"
BONE = "#e8e4da"

svg = (WORK / "sigil-bold.svg").read_text()


def page(mark_h):
    return f"""<!DOCTYPE html><meta charset="utf-8">
<body style="margin:0;width:1024px;height:1024px;background:{OBSIDIAN};
display:grid;place-items:center;color:{BONE}">
<div style="height:{mark_h}px">{svg.replace('<svg ', '<svg style="height:100%;width:auto" ')}</div>
</body>"""


def shoot(name, mark_h):
    f = WORK / f"_icon_{name}.html"
    f.write_text(page(mark_h))
    out = WORK / f"_icon_{name}.png"
    subprocess.run([CHROME, "--headless=new", "--disable-gpu",
                    "--window-size=1024,1024", "--hide-scrollbars",
                    f"--screenshot={out}", f"file://{f}"],
                   check=True, capture_output=True)
    return Image.open(out).convert("RGB")


# standard icon: mark fills most of the tile
master = shoot("std", 840)
master.resize((512, 512), Image.LANCZOS).save(WEBUI / "icon-512.png")
master.resize((192, 192), Image.LANCZOS).save(WEBUI / "icon-192.png")

# maskable: mark inside the 80% safe circle
maskable = shoot("mask", 560)
maskable.resize((512, 512), Image.LANCZOS).save(WEBUI / "icon-512-maskable.png")

# apple touch: 180px, a touch more padding than std
touch = shoot("touch", 760)
touch.resize((180, 180), Image.LANCZOS).save(WEBUI / "apple-touch-icon.png")

print("icons written:",
      *[p.name for p in sorted(WEBUI.glob("*.png"))])
