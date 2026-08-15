"""_beatedit_lib — headless "edit on the beat" engine (librosa + ffmpeg).

Teaches Ymir to cut video ON the beat of a song. Two things it produces:

  1. A CUT SHEET / EDL — beat-aligned timestamps to cut on. This is the core,
     dependency-light deliverable: give it a song, get back exactly where every
     cut should land (mm:ss.mmm + beat/bar), ready to follow in CapCut / Premiere
     / any editor. No video needed.

  2. An auto-assembled MONTAGE — hand it a song + a folder of clips and it cuts
     each clip to a beat-length segment, crops to 9:16 (1080x1920), and stitches
     them so every cut lands on a beat, with the song as the audio bed.

Analysis is librosa (tempo + beat tracking + onset + RMS energy). Assembly is
ffmpeg. Everything runs offline. Mirrors the studio plugin's conventions
(WORK/beatedit output dir, ffmpeg via PATH).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

from ..config import WORK

BEATEDIT_DIR = WORK / "beatedit"

# 9:16 vertical reel by default.
REEL_W, REEL_H = 1080, 1920
REEL_FPS = 30

# Cut styles → how densely we cut relative to the beat grid.
CUT_STYLES = ("beat", "half", "bar", "double", "onset", "dynamic")


class BeatEditError(Exception):
    pass


# --------------------------------------------------------------------------- #
# tools
# --------------------------------------------------------------------------- #

def _ffmpeg() -> str:
    exe = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    if not os.path.exists(exe):
        raise BeatEditError("ffmpeg not found on PATH — needed for assembly.")
    return exe


def _ffprobe() -> str:
    return shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"


def _out_dir() -> Path:
    BEATEDIT_DIR.mkdir(parents=True, exist_ok=True)
    return BEATEDIT_DIR


def probe_duration(path: str) -> float:
    """Media duration in seconds (0.0 if unknown)."""
    try:
        out = subprocess.run(
            [_ffprobe(), "-v", "quiet", "-print_format", "json", "-show_format", path],
            capture_output=True, text=True, timeout=30,
        )
        return float(json.loads(out.stdout)["format"]["duration"])
    except Exception:  # noqa: BLE001
        return 0.0


# --------------------------------------------------------------------------- #
# analysis — the beat grid
# --------------------------------------------------------------------------- #

def analyze(audio_path: str, beats_per_bar: int = 4) -> dict:
    """Detect tempo, beat times, downbeats, onsets, and energy peaks.

    Returns a JSON-able analysis dict. ``beats_per_bar`` defaults to 4/4 (correct
    for virtually all car/phonk/trap/hip-hop music); pass 3 for a 3/4 waltz or 6
    for 6/8 — robust automatic meter detection needs a dedicated model (BeatNet/
    madmom), a heavy dependency we intentionally avoid. Downbeats are phase-
    aligned by picking the bar phase whose beats carry the most onset energy (a
    musically-better guess than assuming beat 0 is the downbeat).
    """
    import librosa
    import numpy as np

    if not os.path.exists(audio_path):
        raise BeatEditError(f"audio not found: {audio_path}")

    y, sr = librosa.load(audio_path, sr=None, mono=True)
    if y.size == 0:
        raise BeatEditError("empty audio")
    dur = float(len(y) / sr)

    hop = 512
    onset_env = librosa.onset.onset_strength(y=y, sr=sr, hop_length=hop)
    tempo, beat_frames = librosa.beat.beat_track(
        onset_envelope=onset_env, sr=sr, hop_length=hop, trim=False
    )
    bpm = float(np.atleast_1d(tempo)[0]) if np.size(tempo) else 0.0
    beat_times = librosa.frames_to_time(beat_frames, sr=sr, hop_length=hop).tolist()

    # onsets (musical hits)
    onset_frames = librosa.onset.onset_detect(
        onset_envelope=onset_env, sr=sr, hop_length=hop, backtrack=False
    )
    onset_times = librosa.frames_to_time(onset_frames, sr=sr, hop_length=hop).tolist()

    # downbeat phase: choose offset 0..bpb-1 maximising summed onset strength on
    # those beats.
    bpb = max(1, int(beats_per_bar))
    downbeat_times: list[float] = []
    if beat_frames.size and bpb > 1:
        strengths = onset_env[np.clip(beat_frames, 0, len(onset_env) - 1)]
        best_phase, best_score = 0, -1.0
        for phase in range(bpb):
            score = float(strengths[phase::bpb].sum())
            if score > best_score:
                best_score, best_phase = score, phase
        downbeat_times = [beat_times[i] for i in range(best_phase, len(beat_times), bpb)]
    elif beat_times:
        downbeat_times = list(beat_times)

    # energy peaks / "drops": big jumps in short-time RMS.
    rms = librosa.feature.rms(y=y, hop_length=hop)[0]
    energy_peaks: list[float] = []
    if rms.size > 3:
        d = np.diff(rms)
        thr = float(np.percentile(d, 92))
        peak_frames = np.where(d > max(thr, 1e-4))[0]
        peak_times = librosa.frames_to_time(peak_frames, sr=sr, hop_length=hop)
        # thin out near-duplicates (< 0.4s apart)
        for t in peak_times.tolist():
            if not energy_peaks or (t - energy_peaks[-1]) > 0.4:
                energy_peaks.append(float(t))

    return {
        "path": audio_path,
        "duration": round(dur, 3),
        "sr": int(sr),
        "bpm": round(bpm, 2),
        "beats_per_bar": bpb,
        "beat_times": [round(t, 3) for t in beat_times],
        "downbeat_times": [round(t, 3) for t in downbeat_times],
        "onset_times": [round(t, 3) for t in onset_times],
        "energy_peaks": [round(t, 3) for t in energy_peaks],
    }


# --------------------------------------------------------------------------- #
# cut sheet — where the cuts land
# --------------------------------------------------------------------------- #

def _grid_for_style(analysis: dict, style: str) -> list[float]:
    beats = analysis["beat_times"]
    bpb = analysis.get("beats_per_bar", 4)
    if style == "beat":
        return list(beats)
    if style == "half":
        # every 2 beats
        return beats[::2]
    if style == "double":
        # twice per beat — interpolate midpoints for fast edits
        out: list[float] = []
        for i, t in enumerate(beats):
            out.append(t)
            if i + 1 < len(beats):
                out.append(round((t + beats[i + 1]) / 2, 3))
        return out
    if style == "bar":
        return list(analysis["downbeat_times"]) or beats[::bpb]
    if style == "onset":
        return list(analysis["onset_times"]) or list(beats)
    if style == "dynamic":
        # downbeats always, plus onsets during high-energy sections (drops).
        pts = set(analysis["downbeat_times"] or beats[::bpb])
        for t in analysis["energy_peaks"]:
            pts.add(t)
        return sorted(pts)
    return list(beats)


def cut_sheet(
    analysis: dict,
    style: str = "beat",
    start: float = 0.0,
    end: Optional[float] = None,
    min_shot: float = 0.18,
    max_cuts: Optional[int] = None,
) -> list[dict]:
    """Build a beat-aligned cut sheet: a list of segments, each snapped to the
    grid for ``style``. ``min_shot`` merges cuts that would be too fast to see.

    Each segment: {index, start, end, dur, on} where ``on`` labels the boundary
    (beat / bar / onset / drop).
    """
    style = style if style in CUT_STYLES else "beat"
    grid = [t for t in _grid_for_style(analysis, style) if t >= start]
    if end is not None:
        grid = [t for t in grid if t <= end]
    span_end = end if end is not None else analysis["duration"]
    if not grid:
        return []
    # ensure the sheet starts at `start` and ends at span_end
    pts = sorted({round(start, 3), *[round(t, 3) for t in grid], round(span_end, 3)})

    # merge points closer than min_shot
    merged = [pts[0]]
    for t in pts[1:]:
        if t - merged[-1] >= min_shot:
            merged.append(t)
    # close out to span_end — but if the tail would be a sliver shorter than
    # min_shot, extend the last shot to the end instead of adding a tiny one.
    if merged[-1] < span_end - 1e-3:
        if (span_end - merged[-1]) >= min_shot:
            merged.append(round(span_end, 3))
        else:
            merged[-1] = round(span_end, 3)

    downbeats = set(analysis["downbeat_times"])
    onsets = set(analysis["onset_times"])
    drops = set(analysis["energy_peaks"])

    def _label(t: float) -> str:
        if t in drops:
            return "drop"
        if any(abs(t - d) < 0.03 for d in downbeats):
            return "bar"
        if any(abs(t - o) < 0.03 for o in onsets):
            return "onset"
        return "beat"

    sheet: list[dict] = []
    for i in range(len(merged) - 1):
        s, e = merged[i], merged[i + 1]
        sheet.append({
            "index": i,
            "start": round(s, 3),
            "end": round(e, 3),
            "dur": round(e - s, 3),
            "on": _label(s),
        })
        if max_cuts and len(sheet) >= max_cuts:
            break
    return sheet


def _fmt_ts(t: float) -> str:
    m = int(t // 60)
    s = t - m * 60
    return f"{m}:{s:06.3f}"


def edl_text(analysis: dict, sheet: list[dict], title: str = "") -> str:
    """Human-readable edit decision list — cut on each of these timestamps."""
    head = title or "🎬 Cut on the beat"
    lines = [
        f"{head}",
        f"tempo ~{analysis['bpm']:.0f} BPM · {analysis['beats_per_bar']}/4 · "
        f"{len(sheet)} cuts over {analysis['duration']:.1f}s",
        "",
        "Cut your clip at each timestamp (each line = one shot):",
    ]
    for c in sheet:
        marker = {"bar": "▮", "drop": "⚡", "onset": "•", "beat": "·"}.get(c["on"], "·")
        lines.append(
            f"  {marker} shot {c['index'] + 1:>2}: {_fmt_ts(c['start'])} → "
            f"{_fmt_ts(c['end'])}  ({c['dur']:.2f}s, on {c['on']})"
        )
    lines.append("")
    lines.append("▮ = downbeat (strongest, land big reveals here) · ⚡ = energy drop · • = hit")
    return "\n".join(lines)


def _sec_to_tc(sec: float, fps: int = REEL_FPS) -> str:
    """Seconds → SMPTE timecode HH:MM:SS:FF."""
    total_f = int(round(sec * fps))
    ff = total_f % fps
    s = (total_f // fps) % 60
    m = (total_f // (fps * 60)) % 60
    h = total_f // (fps * 3600)
    return f"{h:02d}:{m:02d}:{s:02d}:{ff:02d}"


def markers_csv(sheet: list[dict], out_path: str) -> str:
    """Write a CSV of cut markers — importable/usable in any editor or sheet.
    Columns: shot,start_sec,end_sec,dur_sec,on."""
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    rows = ["shot,start_sec,end_sec,dur_sec,on"]
    for c in sheet:
        rows.append(f"{c['index'] + 1},{c['start']:.3f},{c['end']:.3f},{c['dur']:.3f},{c['on']}")
    Path(out_path).write_text("\n".join(rows) + "\n")
    return out_path


def edl_cmx3600(sheet: list[dict], out_path: str, fps: int = REEL_FPS, title: str = "Ymir Beat Cut") -> str:
    """Write a CMX3600 .edl — importable into DaVinci Resolve / Premiere as edit
    points, so every cut lands on a beat. Each shot is one event on the timeline
    (placeholder source AX); the record in/out are the beat-aligned cut points."""
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    out = [f"TITLE: {title}", "FCM: NON-DROP FRAME"]
    rec = 0.0
    for i, c in enumerate(sheet, 1):
        dur = c["dur"]
        rin, rout = _sec_to_tc(rec, fps), _sec_to_tc(rec + dur, fps)
        # source timecode mirrors record for a placeholder clip
        out.append(f"{i:03d}  AX       V     C        {rin} {rout} {rin} {rout}")
        out.append(f"* CUT ON {c['on'].upper()} — SHOT {i} ({dur:.2f}s)")
        rec += dur
    Path(out_path).write_text("\n".join(out) + "\n")
    return out_path


# --------------------------------------------------------------------------- #
# assembly — cut real clips to the beat
# --------------------------------------------------------------------------- #

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"}


def _list_clips(clips_dir: str) -> list[str]:
    p = Path(clips_dir)
    if p.is_file():
        return [str(p)]
    if not p.is_dir():
        return []
    return sorted(str(f) for f in p.iterdir() if f.suffix.lower() in VIDEO_EXTS)


def video_files(attachments) -> list[str]:
    """Video clips among a list of attachment paths, in order."""
    out = []
    for a in attachments or []:
        if a and Path(a).suffix.lower() in VIDEO_EXTS and os.path.isfile(a):
            out.append(a)
    return out


def extract_audio(video_path: str, out_path: Optional[str] = None) -> str:
    """Pull a video's audio track to a wav so its own beat can be analyzed."""
    out_path = out_path or str(_out_dir() / (Path(video_path).stem + "_audio.wav"))
    r = subprocess.run(
        [_ffmpeg(), "-y", "-i", video_path, "-vn", "-ac", "1", "-ar", "44100", out_path],
        capture_output=True, text=True, timeout=120,
    )
    if r.returncode != 0 or not os.path.exists(out_path):
        raise BeatEditError(f"could not extract audio from video: {r.stderr[-200:]}")
    return out_path


def assemble_dir(clips: list[str], audio_path, sheet, out_path, **kw) -> str:
    """assemble() variant taking an explicit ordered clip list (not a dir)."""
    tmp = Path(tempfile.mkdtemp(prefix="beatedit_clips_"))
    try:
        # symlink into a temp dir preserving order via zero-padded names
        for i, c in enumerate(clips):
            link = tmp / f"{i:04d}{Path(c).suffix.lower()}"
            try:
                os.symlink(os.path.abspath(c), link)
            except OSError:
                shutil.copy(c, link)
        return assemble(str(tmp), audio_path, sheet, out_path, **kw)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def assemble(
    clips_dir: str,
    audio_path: str,
    sheet: list[dict],
    out_path: str,
    size: tuple[int, int] = (REEL_W, REEL_H),
    fps: int = REEL_FPS,
    audio_offset: float = 0.0,
) -> str:
    """Cut clips to the beat sheet and stitch a 9:16 montage with the song bed.

    Each segment gets the next clip (cycled), looped/trimmed to the segment's
    duration, scaled+cropped to ``size``, then all segments are concatenated and
    the song is muxed on top so every cut lands on a beat.
    """
    clips = _list_clips(clips_dir)
    if not clips:
        raise BeatEditError(f"no video clips found in {clips_dir}")
    if not sheet:
        raise BeatEditError("empty cut sheet")

    ffmpeg = _ffmpeg()
    w, h = size
    tmp = Path(tempfile.mkdtemp(prefix="beatedit_"))
    seg_files: list[Path] = []
    try:
        for c in sheet:
            clip = clips[c["index"] % len(clips)]
            seg = tmp / f"seg_{c['index']:04d}.mp4"
            dur = max(c["dur"], 1.0 / fps)
            vf = (
                f"scale={w}:{h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{h},fps={fps},setpts=PTS-STARTPTS,format=yuv420p"
            )
            cmd = [
                ffmpeg, "-y", "-stream_loop", "-1", "-i", clip,
                "-t", f"{dur:.3f}", "-an",
                "-vf", vf, "-c:v", "libx264", "-preset", "veryfast",
                "-r", str(fps), "-fps_mode", "cfr",
                # pin a common timebase so long montages don't accumulate
                # timestamp drift and slide progressively off the beat.
                "-video_track_timescale", "90000", str(seg),
            ]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if r.returncode != 0 or not seg.exists():
                raise BeatEditError(f"segment {c['index']} encode failed: {r.stderr[-300:]}")
            seg_files.append(seg)

        # concat demuxer (all segments share codec/params)
        listing = tmp / "list.txt"
        listing.write_text("".join(f"file '{s}'\n" for s in seg_files))
        total = sum(c["dur"] for c in sheet)

        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        mux = [
            ffmpeg, "-y",
            "-f", "concat", "-safe", "0", "-i", str(listing),
            "-ss", f"{audio_offset:.3f}", "-t", f"{total:.3f}", "-i", audio_path,
            "-map", "0:v", "-map", "1:a",
            # segments are already normalized (same codec/params/timebase) →
            # stream-copy the video (lossless, ~2x faster), only encode audio.
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k", "-shortest", out_path,
        ]
        r = subprocess.run(mux, capture_output=True, text=True, timeout=300)
        if r.returncode != 0 or not os.path.exists(out_path):
            raise BeatEditError(f"final mux failed: {r.stderr[-300:]}")
        return out_path
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
