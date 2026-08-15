#!/usr/bin/env python3
"""Trace the Ymir sigil from the owner's tattoo stencil photo.

Ground truth: work/logo-reference.jpeg — thin blue-ink linework (long
thorn-barbed lance crossing a spiked crescent) on white transfer paper,
photographed at an angle. This script extracts the REAL linework and
vectorizes it, so the mark on screen is the same drawing as the stencil:

  1. extract  — color-threshold the blue ink against the paper with local
     background normalization + hysteresis (keeps faint thin lines), drop
     the pen / debris via spatial clustering, despeckle, deskew with PCA so
     the lance runs vertical, bridge lance-axis gaps, upsample 3x.
  2. vectorize — potrace (brew install potrace) the binary linework into
     filled SVG paths. Two variants:
       work/sigil.svg       detail — every barb, for large renders
       work/sigil-bold.svg  mid    — same paths, vector-stroke bolded
                            (paint-order:stroke keeps tips needle-pointed)
     Plus work/sigil-lines.png — cleaned high-res raster, bone on
     transparent (reference / compositing asset).
  3. inject   — rewrite the inline <g id="sigil">/<g id="sigil-b"> defs in
     webui/index.html and landing/index.html, and fix the viewBox on every
     <svg> that <use>s them.

Run: .venv/bin/python scripts/sigil_trace.py        (writes work/ + injects)
     .venv/bin/python scripts/sigil_trace.py --no-inject
After changing the bold variant, re-run scripts/sigil_icons.py.
"""
import math
import pathlib
import re
import shutil
import subprocess
import sys

import numpy as np
from PIL import Image
from scipy import ndimage

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORK = ROOT / "work"
PHOTO = WORK / "logo-reference.jpeg"
BONE = (232, 228, 218)          # #e8e4da
TARGET_H = 282.0                # canonical viewBox height
UPSAMPLE = 3
BOLD_STROKE = 140               # bold-variant stroke, potrace units (10/px)

POTRACE = shutil.which("potrace") or "/opt/homebrew/bin/potrace"


# --------------------------------------------------------------- extraction
def _bridge_lance(binm, kern=45, band_frac=0.05):
    """Bridge extraction gaps along the (now vertical) lance axis.

    The lance's converging double-line is drawn in the faintest ink; even a
    low threshold leaves it as disconnected dashes. Above and below the
    crescent the only ink in a narrow column band around the lance centerline
    IS the lance, so an anisotropic vertical closing there reconnects the
    stroke and cannot smear the crescent."""
    h, w = binm.shape
    spans = np.array([np.ptp(np.nonzero(r)[0]) if r.any() else 0
                      for r in binm])
    wide = np.nonzero(spans > 0.30 * w)[0]        # crescent rows span wide
    if len(wide) == 0:
        return binm
    out = binm.copy()
    lap = kern // 2                                # overlap into the crescent
    for lo, hi in ((0, wide[0] + lap), (max(wide[-1] - lap, 0), h)):
        seg = binm[lo:hi]
        ys, xs = np.nonzero(seg)
        if len(xs) < 50:
            continue
        cx = int(np.median(xs))
        b = int(band_frac * w)
        x0, x1 = max(cx - b, 0), min(cx + b, w)
        col = ndimage.binary_closing(binm[lo:hi, x0:x1],
                                     structure=np.ones((kern, 1)))
        out[lo:hi, x0:x1] |= col
    return out


def extract():
    """Return (binary upright mask, soft upright ink map) at 3x photo res."""
    im = Image.open(PHOTO).convert("RGB")
    a = np.asarray(im).astype(float)
    grey = a.mean(2)
    blue = a[:, :, 2] - np.maximum(a[:, :, 0], a[:, :, 1])

    # local paper background (ink lines are thin; 80th pct of a wide window)
    bg = ndimage.percentile_filter(grey[::4, ::4], 80, size=15)
    bg = np.asarray(Image.fromarray(bg).resize(im.size, Image.BILINEAR))
    dark = bg - grey
    score = dark + 2.0 * np.clip(blue, 0, None)

    # hysteresis: faint segments survive if they touch solid ink
    # (weak gate low enough that the needle-hairline tips stay attached)
    strong = (score > 55) & (blue > 4)
    weak = (score > 12) & (blue > -2)
    ink = ndimage.binary_propagation(strong, mask=weak)

    # spatial clustering: the drawing is one fat blob; the pen is another
    fat = ndimage.binary_dilation(ink, iterations=14)
    lab, n = ndimage.label(fat)
    best, keep = 0, 0
    for k in range(1, n + 1):
        s = (ink & (lab == k)).sum()
        cy, _ = ndimage.center_of_mass(lab == k)
        if cy > 250 and s > best:       # pen sits at the photo's top edge
            best, keep = s, k
    ink &= lab == keep
    ink = ndimage.binary_closing(ink, structure=np.ones((3, 3)))
    lab2, n2 = ndimage.label(ink)
    sz = ndimage.sum(ink, lab2, range(1, n2 + 1))
    ink = np.isin(lab2, np.nonzero(sz >= 10)[0] + 1)

    # soft ink map gated to the drawing (keeps anti-aliased edges)
    soft = np.clip(score, 0, None)
    soft[~ndimage.binary_dilation(ink, iterations=2)] = 0
    soft = np.clip(soft / 70.0, 0, 1)

    ys, xs = np.nonzero(ink)
    pad = 40
    x0, x1 = xs.min() - pad, xs.max() + pad
    y0, y1 = ys.min() - pad, ys.max() + pad
    crop = soft[max(y0, 0):y1, max(x0, 0):x1]

    # deskew: PCA principal axis of the ink = the lance; make it vertical
    pts = np.stack([xs - xs.mean(), ys - ys.mean()], 1).astype(float)
    w, v = np.linalg.eigh(pts.T @ pts / len(pts))
    ax = v[:, np.argmax(w)]
    ang = math.degrees(math.atan2(ax[1], ax[0]))
    rot = -(90 - ang)                    # clockwise, lance tip up

    img = Image.fromarray((crop * 255).astype(np.uint8))
    img = img.resize((img.width * UPSAMPLE, img.height * UPSAMPLE),
                     Image.BICUBIC)
    img = img.rotate(rot, resample=Image.BICUBIC, expand=True, fillcolor=0)
    soft_up = np.asarray(img).astype(float) / 255.0

    binm = soft_up > 0.18            # low: the faint hairline ends must survive
    binm = ndimage.binary_closing(binm, structure=np.ones((5, 5)))
    binm = _bridge_lance(binm)
    lab3, n3 = ndimage.label(binm)
    sz3 = ndimage.sum(binm, lab3, range(1, n3 + 1))
    binm = np.isin(lab3, np.nonzero(sz3 >= 30)[0] + 1)

    ys2, xs2 = np.nonzero(binm)
    p = 50
    y0, y1 = max(ys2.min() - p, 0), ys2.max() + p
    x0, x1 = max(xs2.min() - p, 0), xs2.max() + p
    return binm[y0:y1, x0:x1], soft_up[y0:y1, x0:x1]


# -------------------------------------------------------------- vectorizing
def trace(binm, turd, alphamax, opt, stroke=0):
    """potrace a binary mask -> (viewBox string, <g> markup).

    stroke > 0 bolds in VECTOR space: the filled paths are also stroked
    (paint-order:stroke, miter joins, butt caps) so thickness is added
    around the true linework while needle tips stay pointed and hairlines
    stay relatively thin — everything uniform raster dilation destroys.
    Units are potrace units (10 per mask pixel)."""
    h, w = binm.shape
    pbm = WORK / "_trace.pbm"
    with open(pbm, "wb") as f:                       # P4: 1 = black = ink
        f.write(b"P4\n%d %d\n" % (w, h))
        f.write(np.packbits(binm, axis=1).tobytes())
    out = subprocess.run(
        [POTRACE, "-s", "-t", str(turd), "-a", str(alphamax),
         "-O", str(opt), "-u", "10", "-o", "-", str(pbm)],
        check=True, capture_output=True).stdout.decode()
    pbm.unlink()
    paths = re.findall(r'<path d="([^"]+)"/?>', out)
    # potrace coords: x right, y up, scaled 10x; normalize to TARGET_H tall
    s = TARGET_H / (h * 10.0)
    vb_w = w * 10.0 * s
    bold = (f' stroke="currentColor" stroke-width="{stroke:g}"'
            ' paint-order="stroke" stroke-linejoin="miter"'
            ' stroke-linecap="butt"' if stroke else "")
    g = (f'<g transform="translate(0,{TARGET_H:g}) scale({s:.6f},-{s:.6f})"'
         + bold + ">"
         + "".join(f'<path d="{d}"/>' for d in paths) + "</g>")
    return f"0 0 {vb_w:.1f} {TARGET_H:g}", g


def svg_file(vb, g):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{vb}" '
            f'fill="currentColor">\n{g}\n</svg>\n')


# ---------------------------------------------------------------- injection
def inject(page, vb, g_detail, g_bold):
    """Rewrite the inline sigil defs + every sigil viewBox in an HTML file."""
    html = page.read_text()
    defs = ('<defs><g id="sigil">' + g_detail + "</g>\n"
            '<g id="sigil-b">' + g_bold + "</g></defs>")
    new, n = re.subn(r"<defs>.*?</defs>", defs, html, count=1, flags=re.S)
    if n != 1:
        raise SystemExit(f"no <defs> block in {page}")
    # every <svg ...><use href="#sigil*"> sits on one line; fix its viewBox
    new = re.sub(
        r'viewBox="[^"]+"([^>]*>\s*<use href="#sigil)',
        f'viewBox="{vb}"\\1', new)
    page.write_text(new)
    print(f"injected -> {page.relative_to(ROOT)}")


def main():
    binm, soft = extract()
    h, w = binm.shape
    print(f"extracted upright linework: {w}x{h}px, {int(binm.sum())} ink px")

    # identity diagnostics: ink aspect + bottom/top spike ratio (stencil:
    # aspect ~2.17, bottom spike ~1.05x the top — the tail is LONGER)
    ys, xs = np.nonzero(binm)
    spans = np.array([np.ptp(np.nonzero(r)[0]) if r.any() else 0
                      for r in binm])
    wide = np.nonzero(spans > 0.30 * w)[0]
    asp = (ys.max() - ys.min()) / max(xs.max() - xs.min(), 1)
    top, bot = wide[0] - ys.min(), ys.max() - wide[-1]
    print(f"ink aspect {asp:.2f}  spikes top {top} bot {bot} "
          f"ratio {bot / max(top, 1):.2f}")

    # cleaned high-res raster, bone on transparent
    rgba = np.zeros((h, w, 4), np.uint8)
    rgba[:, :, 0], rgba[:, :, 1], rgba[:, :, 2] = BONE
    rgba[:, :, 3] = (np.clip(soft * 1.25, 0, 1) * 255).astype(np.uint8)
    Image.fromarray(rgba).save(WORK / "sigil-lines.png")

    # detail: every barb. bold: SAME linework, thickened in vector space by
    # stroking the filled paths (raster dilation blunted every needle tip
    # into a round nub and shattered the inner curl — never again).
    vb, g_detail = trace(binm, turd=20, alphamax=1.0, opt=0.4)
    vb_b, g_bold = trace(binm, turd=80, alphamax=1.3, opt=1.0,
                         stroke=BOLD_STROKE)

    (WORK / "sigil.svg").write_text(svg_file(vb, g_detail))
    (WORK / "sigil-bold.svg").write_text(svg_file(vb_b, g_bold))
    print("wrote work/sigil.svg work/sigil-bold.svg work/sigil-lines.png")

    (WORK / "sigil_preview.html").write_text(f"""<!DOCTYPE html>
<meta charset="utf-8"><body style="margin:0;background:#08080a;display:flex;
align-items:center;justify-content:center;gap:56px;min-height:100vh;
color:#e8e4da">
<img src="sigil-lines.png" style="height:80vh;opacity:.35">
<div style="height:80vh">{svg_file(vb, g_detail).replace('<svg ', '<svg style="height:100%" ')}</div>
<div style="height:40vh">{svg_file(vb_b, g_bold).replace('<svg ', '<svg style="height:100%" ')}</div>
<div style="height:64px">{svg_file(vb_b, g_bold).replace('<svg ', '<svg style="height:100%" ')}</div>
<div style="height:32px">{svg_file(vb_b, g_bold).replace('<svg ', '<svg style="height:100%" ')}</div>
</body>""")

    if "--no-inject" not in sys.argv:
        inject(ROOT / "webui" / "index.html", vb, g_detail, g_bold)
        inject(ROOT / "landing" / "index.html", vb, g_detail, g_bold)


if __name__ == "__main__":
    main()
