"""_studio_lib — music-production helpers for studio.py.

Not a plugin (no Plugin subclass): discovery imports it, finds nothing to
register, and moves on. Everything here is BLOCKING and must be driven off the
event loop via ctx.tasks.run_sync.

LEGAL / ORIGINALITY POSTURE (baked in on purpose):
  We produce ORIGINAL compositions inspired by a *style* or *vibe*. Tempo,
  key, genre, groove and instrumentation are not copyrightable — a specific
  recording IS. So this module never ingests a reference recording to
  reproduce it; from an attached reference we only ever pull neutral
  descriptors (tempo / key / duration / energy) to steer an original design.

ENVIRONMENT (probed on this machine 2026-07):
  - ffmpeg / ffprobe: present (Homebrew). Mastering path relies ONLY on these
    and always works.
  - pretty_midi / mido: NOT installed (heavy dep — we lazy-import and, if
    absent, return a friendly `pip install` message; we never auto-install).
  - librosa: NOT installed (same treatment; reference analysis degrades to
    "send me the bpm/key and I'll match it").
  - fluidsynth + a General MIDI .sf2 soundfont: NOT installed. Without them we
    still deliver the .mid file and tell the user how to render it.

Output files are written under ymir.config.WORK / "studio".
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from ..config import WORK

# ---------------------------------------------------------------------------
# Paths / tool discovery
# ---------------------------------------------------------------------------

STUDIO_DIR = WORK / "studio"

_EXTRA_PATH_DIRS = (
    "/opt/homebrew/bin",
    "/usr/local/bin",
    str(Path.home() / ".local" / "bin"),
)

# Common spots a General MIDI soundfont tends to land, in preference order.
_SOUNDFONT_CANDIDATES = (
    "/opt/homebrew/share/soundfonts/default.sf2",
    "/opt/homebrew/share/soundfonts/FluidR3_GM.sf2",
    "/opt/homebrew/share/fluidsynth/FluidR3_GM.sf2",
    "/opt/homebrew/share/generaluser-gs/GeneralUser-GS.sf2",
    "/usr/local/share/soundfonts/default.sf2",
    "/usr/local/share/fluidsynth/FluidR3_GM.sf2",
    "/usr/share/sounds/sf2/FluidR3_GM.sf2",
    "/usr/share/sounds/sf2/default-GM.sf2",
    "/usr/share/soundfonts/FluidR3_GM.sf2",
    str(Path.home() / "soundfonts" / "FluidR3_GM.sf2"),
    str(Path.home() / "Library" / "Audio" / "Sounds" / "Banks" / "FluidR3_GM.sf2"),
)


def _augmented_path() -> str:
    path = os.environ.get("PATH", "")
    parts = path.split(os.pathsep)
    for extra in _EXTRA_PATH_DIRS:
        if extra not in parts:
            parts.insert(0, extra)
    return os.pathsep.join(parts)


def which(name: str) -> str | None:
    return shutil.which(name, path=_augmented_path())


def _env() -> dict:
    env = dict(os.environ)
    env["PATH"] = _augmented_path()
    return env


def _slugify(text: str, default: str = "beat") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    slug = slug[:48].strip("-")
    return slug or default


def _studio_dir() -> Path:
    STUDIO_DIR.mkdir(parents=True, exist_ok=True)
    return STUDIO_DIR


def find_soundfont(configured: str | None = None) -> str | None:
    """Resolve a General MIDI soundfont: explicit config first, then common
    install spots. Returns a path or None (caller degrades to .mid-only)."""
    if configured:
        p = os.path.expanduser(configured)
        if os.path.isfile(p):
            return p
    for cand in _SOUNDFONT_CANDIDATES:
        if os.path.isfile(cand):
            return cand
    # last resort: glob the homebrew share tree for any .sf2
    for base in ("/opt/homebrew/share", "/usr/local/share", "/usr/share"):
        try:
            for root, _dirs, files in os.walk(base):
                for f in files:
                    if f.lower().endswith(".sf2"):
                        return os.path.join(root, f)
        except OSError:
            continue
    return None


# ---------------------------------------------------------------------------
# Note names -> MIDI numbers (for turning the design JSON into MIDI)
# ---------------------------------------------------------------------------

_NOTE_BASE = {
    "c": 0, "d": 2, "e": 4, "f": 5, "g": 7, "a": 9, "b": 11,
}


def note_to_midi(note, default: int = 60) -> int:
    """Convert 'C4', 'F#3', 'Bb2', or a bare int, to a MIDI note number.

    Robust to junk: anything unparseable falls back to *default* (middle C)
    so a sloppy model response can never crash MIDI generation.
    """
    if isinstance(note, (int, float)):
        n = int(note)
        return max(0, min(127, n))
    if not isinstance(note, str):
        return default
    m = re.match(r"^\s*([A-Ga-g])([#b]?)(-?\d+)\s*$", note)
    if not m:
        return default
    letter, accidental, octave = m.group(1).lower(), m.group(2), int(m.group(3))
    semitone = _NOTE_BASE[letter]
    if accidental == "#":
        semitone += 1
    elif accidental == "b":
        semitone -= 1
    # MIDI convention: C4 = 60, so octave offset is (octave + 1) * 12.
    midi = (octave + 1) * 12 + semitone
    return max(0, min(127, midi))


# ---------------------------------------------------------------------------
# Design normalization (defensive — the design comes from an LLM)
# ---------------------------------------------------------------------------

# The hardcoded fallback is a REAL trap groove, not a straight-16th metronome:
#   - kick: syncopated, locked to where the 808 slides (1, the "e" of 2, off-3)
#   - snare: HALF-TIME on beat 3 (step 8) — the trap backbone — plus a ghost
#   - hats: mixed resolution — steady 16ths with velocity accents, an open hat,
#           and a 32nd-note ROLL near the end of the bar (expressed as sub-steps
#           on the 48-tick grid via the "hat_roll" lane).
#   - 808: its own lane, follows the kick, with glide targets between notes.
# Grids are given as (step, velocity) where velocity is 1-127; a bare int step
# also works. Steps index a 16-slot bar unless a lane sets "res".
_DEFAULT_DESIGN = {
    "bpm": 140,
    "key": "F",
    "scale": "minor",
    "mood": "dark trap",
    "structure": "intro-verse-hook-verse-outro",
    "chord_progression": ["Fm", "Db", "Ab", "Eb"],
    # Rich drum pattern: each lane is a list of steps. A step is either an int
    # (0-15, velocity defaults to lane default) or [step, velocity] or
    # [step, velocity, "flags"]. "res" overrides the 16-step resolution.
    "drum_pattern": {
        "kick":  [[0, 120], [3, 90], [6, 110], [10, 100], [11, 80]],
        "snare": [[8, 118]],                       # half-time backbone on beat 3
        "ghost_snare": [[6, 40], [14, 45]],        # soft ghosts for feel
        "hat":   [[0, 90], [1, 55], [2, 80], [3, 55], [4, 95], [5, 55],
                  [6, 80], [7, 60], [8, 95], [9, 55], [10, 80], [11, 60],
                  [12, 95], [13, 55], [14, 80], [15, 65]],
        "open_hat": [[7, 85]],                      # off-beat open hat
        "hat_roll": {"res": 48, "steps": [[44, 60], [45, 75], [46, 90],
                                          [47, 110]]},  # 32nd roll into next bar
    },
    "bassline": ["F1", "F1", "Db1", "Ab1"],
    "melody": [
        {"note": "F4", "start": 0.0, "dur": 0.75},
        {"note": "Ab4", "start": 0.75, "dur": 0.5},
        {"note": "C5", "start": 1.5, "dur": 1.0},
        {"note": "Db5", "start": 2.75, "dur": 0.75},
    ],
}

# lanes that carry drum hits (everything except melodic/meta keys)
_DRUM_LANES = ("kick", "snare", "ghost_snare", "hat", "open_hat", "hat_roll")
_DEFAULT_LANE_VEL = {"kick": 115, "snare": 115, "ghost_snare": 42, "hat": 80,
                     "open_hat": 85, "hat_roll": 90}


def _coerce_step(item, default_vel: int):
    """Coerce one grid entry into (step:int, vel:int, flags:str) or None.

    Accepts:  5  |  [5, 100]  |  [5, 100, "accent"]  |  {"step":5,"vel":100}
    A legacy binary row (list of 0/1) is handled by the caller, not here.
    """
    flags = ""
    if isinstance(item, dict):
        step = item.get("step", item.get("i"))
        vel = item.get("vel", item.get("velocity", default_vel))
        flags = str(item.get("flags", ""))
    elif isinstance(item, (list, tuple)):
        if not item:
            return None
        step = item[0]
        vel = item[1] if len(item) > 1 else default_vel
        flags = str(item[2]) if len(item) > 2 else ""
    else:
        step, vel = item, default_vel
    try:
        step = int(step)
        vel = int(vel)
    except (TypeError, ValueError):
        return None
    vel = max(1, min(127, vel))
    if step < 0:
        return None
    return step, vel, flags


def _normalize_lane(grid, default_vel: int) -> dict:
    """Return {"res": int, "steps": [(step, vel, flags), ...]} for one lane.

    Backward-compatible: a legacy binary row like [1,0,1,0,...] is detected
    (all entries in {0,1} and length >= 8) and expanded to velocity steps so
    old LLM designs and the old schema still work. Otherwise entries are
    sparse (step, vel) pairs. A dict lane may carry an explicit "res"."""
    res = 16
    if isinstance(grid, dict):
        try:
            res = max(4, min(192, int(grid.get("res", 16))))
        except (TypeError, ValueError):
            res = 16
        grid = grid.get("steps", [])
    if not isinstance(grid, (list, tuple)):
        return {"res": res, "steps": []}

    # Legacy binary row?  [1,0,0,1,...]  -> treat index as step.
    flat = list(grid)
    is_binary = (len(flat) >= 8 and all(
        isinstance(x, (int, float, bool)) and int(x) in (0, 1) for x in flat))
    steps: list[tuple[int, int, str]] = []
    if is_binary:
        res = max(res, len(flat))
        for i, on in enumerate(flat):
            if int(on):
                steps.append((i, default_vel, ""))
        return {"res": res, "steps": steps}

    for item in flat:
        c = _coerce_step(item, default_vel)
        if c is not None:
            steps.append(c)
    return {"res": res, "steps": steps}


def normalize_design(design) -> dict:
    """Coerce a possibly-partial/garbage LLM design dict into a safe shape.

    Unlike the old binary/16-step coercion, this PRESERVES per-step velocity,
    variable-resolution lanes (triplets, 32nd rolls), an optional 808 lane, and
    open-hats — everything the groove needs. Legacy binary rows still work."""
    if not isinstance(design, dict):
        return _normalized_default()
    out = dict(_DEFAULT_DESIGN)
    out.update({k: v for k, v in design.items() if v is not None})

    # bpm sane bounds
    try:
        out["bpm"] = max(40, min(220, int(round(float(out.get("bpm", 140))))))
    except (TypeError, ValueError):
        out["bpm"] = 140

    dp = out.get("drum_pattern")
    if not isinstance(dp, dict):
        dp = _DEFAULT_DESIGN["drum_pattern"]
    fixed: dict[str, dict] = {}
    for lane in _DRUM_LANES:
        if lane not in dp:
            # only auto-fill the core three from the default; extras are optional
            if lane in ("kick", "snare", "hat"):
                fixed[lane] = _normalize_lane(
                    _DEFAULT_DESIGN["drum_pattern"][lane], _DEFAULT_LANE_VEL[lane])
            continue
        fixed[lane] = _normalize_lane(dp[lane], _DEFAULT_LANE_VEL[lane])
    # accept an explicit "808" lane from the LLM (steps follow the kick grid)
    if "808" in dp:
        fixed["808"] = _normalize_lane(dp["808"], 110)
    out["drum_pattern"] = fixed

    if not isinstance(out.get("chord_progression"), list) or not out["chord_progression"]:
        out["chord_progression"] = list(_DEFAULT_DESIGN["chord_progression"])
    if not isinstance(out.get("bassline"), list) or not out["bassline"]:
        out["bassline"] = list(_DEFAULT_DESIGN["bassline"])
    if not isinstance(out.get("melody"), list):
        out["melody"] = list(_DEFAULT_DESIGN["melody"])
    return out


def _normalized_default() -> dict:
    """A fully-normalized copy of the default trap design."""
    return normalize_design(dict(_DEFAULT_DESIGN))


# ---------------------------------------------------------------------------
# Chord parsing (name -> list of MIDI notes) — enough for common triads
# ---------------------------------------------------------------------------

_QUALITY_INTERVALS = {
    "": (0, 4, 7),        # major
    "maj": (0, 4, 7),
    "M": (0, 4, 7),
    "m": (0, 3, 7),       # minor
    "min": (0, 3, 7),
    "dim": (0, 3, 6),
    "aug": (0, 4, 8),
    "sus2": (0, 2, 7),
    "sus4": (0, 5, 7),
    "7": (0, 4, 7, 10),
    "maj7": (0, 4, 7, 11),
    "m7": (0, 3, 7, 10),
    "min7": (0, 3, 7, 10),
}


def chord_to_midi(name, octave: int = 4) -> list[int]:
    """Parse a chord symbol like 'Cm', 'Ab', 'G7', 'Fmaj7' to MIDI notes.

    Unparseable -> a single root-ish note so nothing crashes.
    """
    if isinstance(name, (int, float)):
        return [max(0, min(127, int(name)))]
    if not isinstance(name, str) or not name.strip():
        return [note_to_midi(f"C{octave}")]
    m = re.match(r"^\s*([A-Ga-g])([#b]?)(.*)$", name.strip())
    if not m:
        return [note_to_midi(f"C{octave}")]
    letter, accidental, quality = m.group(1).lower(), m.group(2), m.group(3).strip()
    root = _NOTE_BASE[letter]
    if accidental == "#":
        root += 1
    elif accidental == "b":
        root -= 1
    base = (octave + 1) * 12 + root
    intervals = _QUALITY_INTERVALS.get(quality)
    if intervals is None:
        # try just the leading token (e.g. 'm9' -> 'm')
        intervals = _QUALITY_INTERVALS.get(quality[:1], (0, 4, 7))
    return [max(0, min(127, base + i)) for i in intervals]


# ---------------------------------------------------------------------------
# MIDI generation (lazy pretty_midi, else lazy mido, else friendly message)
# ---------------------------------------------------------------------------

class MissingDep(Exception):
    """Raised when an optional heavy library / tool is unavailable. The
    message is user-facing and names the exact install command."""


PIP = "~/ymir/.venv/bin/pip install"


def build_midi(design: dict, out_path: str) -> str:
    """Turn a normalized design dict into a General-MIDI file at *out_path*.

    Tries pretty_midi first (nicer note API), falls back to mido. If neither
    is installed, raises MissingDep with the exact pip command. NEVER
    reproduces a copyrighted recording — this is a fresh arrangement built
    purely from the abstract design (tempo/chords/pattern).
    """
    design = normalize_design(design)
    bpm = design["bpm"]
    sec_per_beat = 60.0 / bpm
    # 16-step grid = one bar of 4/4; each step is a 16th note.
    step = sec_per_beat / 4.0

    # ---- pretty_midi path -------------------------------------------------
    try:
        import pretty_midi  # type: ignore
    except ImportError:
        pretty_midi = None  # noqa: N816

    if pretty_midi is not None:
        pm = pretty_midi.PrettyMIDI(initial_tempo=float(bpm))

        # Chords (piano) — one bar each, looped for a short arrangement.
        piano = pretty_midi.Instrument(program=0, name="chords")
        bar = sec_per_beat * 4
        chords = design["chord_progression"]
        bars = max(4, len(chords))
        for b in range(bars):
            name = chords[b % len(chords)]
            t0 = b * bar
            for n in chord_to_midi(name, octave=4):
                piano.notes.append(pretty_midi.Note(
                    velocity=70, pitch=n, start=t0, end=t0 + bar * 0.95))
        pm.instruments.append(piano)

        # Bassline (one note per bar, low).
        bass = pretty_midi.Instrument(program=33, name="bass")
        for b in range(bars):
            name = design["bassline"][b % len(design["bassline"])]
            t0 = b * bar
            bass.notes.append(pretty_midi.Note(
                velocity=90, pitch=note_to_midi(name, default=36),
                start=t0, end=t0 + bar * 0.9))
        pm.instruments.append(bass)

        # Melody (explicit start/dur, in beats -> seconds).
        lead = pretty_midi.Instrument(program=81, name="lead")
        for ev in design["melody"]:
            if not isinstance(ev, dict):
                continue
            try:
                start = float(ev.get("start", 0.0)) * sec_per_beat
                dur = max(0.05, float(ev.get("dur", 0.5)) * sec_per_beat)
            except (TypeError, ValueError):
                continue
            lead.notes.append(pretty_midi.Note(
                velocity=80, pitch=note_to_midi(ev.get("note"), default=72),
                start=start, end=start + dur))
        if lead.notes:
            pm.instruments.append(lead)

        # Drums (channel 10 / is_drum). GM: kick=36, snare=38, closed hat=42,
        # open hat=46, clap=39. We now read the RICH lane structure (per-step
        # velocity, mixed resolution) rather than a flat binary 16-step grid.
        drums = pretty_midi.Instrument(program=0, is_drum=True, name="drums")
        lane_pitch = {"kick": 36, "snare": 38, "ghost_snare": 38, "hat": 42,
                      "open_hat": 46, "hat_roll": 42}
        dp = design["drum_pattern"]
        for b in range(bars):
            bstart = b * bar
            for lane, pitch in lane_pitch.items():
                lane_data = dp.get(lane)
                if not lane_data:
                    continue
                res = lane_data["res"]  # ticks-per-bar for this lane (16/48/96)
                lstep = bar / res
                for (i, vel, _flags) in lane_data["steps"]:
                    if i >= res:
                        continue
                    t0 = bstart + i * lstep
                    drums.notes.append(pretty_midi.Note(
                        velocity=max(1, min(127, vel)), pitch=pitch,
                        start=t0, end=t0 + lstep * 0.9))
            # clap on the backbeat (beat 3)
            drums.notes.append(pretty_midi.Note(
                velocity=95, pitch=39, start=bstart + sec_per_beat * 2,
                end=bstart + sec_per_beat * 2 + step * 0.9))
        pm.instruments.append(drums)

        pm.write(out_path)
        return out_path

    # ---- mido fallback ----------------------------------------------------
    try:
        import mido  # type: ignore
    except ImportError:
        raise MissingDep(
            "To turn a composition into a MIDI file I need pretty_midi (or "
            "mido). Install one with:  " + PIP + " pretty_midi"
        )

    mid = mido.MidiFile()
    ticks = mid.ticks_per_beat  # default 480
    tempo = mido.bpm2tempo(bpm)

    def _abs_events_track(events, channel, program=None, is_drum=False):
        """events: list of (start_tick, dur_tick, pitch, velocity)."""
        track = mido.MidiTrack()
        track.append(mido.MetaMessage("set_tempo", tempo=tempo, time=0))
        if program is not None and not is_drum:
            track.append(mido.Message("program_change", channel=channel,
                                      program=program, time=0))
        seq: list[tuple[int, mido.Message]] = []
        for start, dur, pitch, vel in events:
            seq.append((start, mido.Message("note_on", channel=channel,
                                            note=pitch, velocity=vel, time=0)))
            seq.append((start + dur, mido.Message("note_off", channel=channel,
                                                  note=pitch, velocity=0, time=0)))
        seq.sort(key=lambda x: x[0])
        prev = 0
        for at, msg in seq:
            msg.time = max(0, at - prev)
            prev = at
            track.append(msg)
        return track

    bar_ticks = ticks * 4
    step_ticks = ticks // 4
    chords = design["chord_progression"]
    bars = max(4, len(chords))

    chord_ev, bass_ev, lead_ev, drum_ev = [], [], [], []
    for b in range(bars):
        t0 = b * bar_ticks
        for n in chord_to_midi(chords[b % len(chords)], octave=4):
            chord_ev.append((t0, int(bar_ticks * 0.95), n, 70))
        bn = note_to_midi(design["bassline"][b % len(design["bassline"])], default=36)
        bass_ev.append((t0, int(bar_ticks * 0.9), bn, 90))
        lane_pitch = {"kick": 36, "snare": 38, "ghost_snare": 38, "hat": 42,
                      "open_hat": 46, "hat_roll": 42}
        for lane, pitch in lane_pitch.items():
            lane_data = design["drum_pattern"].get(lane)
            if not lane_data:
                continue
            res = lane_data["res"]
            lstep_ticks = max(1, bar_ticks // res)
            for (i, vel, _flags) in lane_data["steps"]:
                if i >= res:
                    continue
                drum_ev.append((t0 + i * lstep_ticks, int(lstep_ticks * 0.9),
                                pitch, max(1, min(127, vel))))
        # clap on the backbeat (beat 3)
        drum_ev.append((t0 + bar_ticks // 2, int(step_ticks * 0.9), 39, 95))
    for ev in design["melody"]:
        if not isinstance(ev, dict):
            continue
        try:
            start = int(float(ev.get("start", 0.0)) * ticks)
            dur = max(1, int(float(ev.get("dur", 0.5)) * ticks))
        except (TypeError, ValueError):
            continue
        lead_ev.append((start, dur, note_to_midi(ev.get("note"), default=72), 80))

    mid.tracks.append(_abs_events_track(chord_ev, channel=0, program=0))
    mid.tracks.append(_abs_events_track(bass_ev, channel=1, program=33))
    if lead_ev:
        mid.tracks.append(_abs_events_track(lead_ev, channel=2, program=81))
    mid.tracks.append(_abs_events_track(drum_ev, channel=9, is_drum=True))
    mid.save(out_path)
    return out_path


# ---------------------------------------------------------------------------
# Rendering MIDI -> WAV -> MP3 (fluidsynth + soundfont, else raise MissingDep)
# ---------------------------------------------------------------------------

def render_midi(mid_path: str, soundfont: str | None, out_mp3: str) -> str:
    """Render *mid_path* to an MP3 using fluidsynth (needs a GM .sf2) + ffmpeg.

    Raises MissingDep (user-facing) if fluidsynth, a soundfont, or ffmpeg is
    unavailable — the caller then just delivers the .mid file.
    """
    fs = which("fluidsynth")
    if not fs:
        raise MissingDep(
            "To render the MIDI to audio I need fluidsynth. Install it with:  "
            "brew install fluid-synth  (and a General MIDI soundfont, see below)."
        )
    sf = find_soundfont(soundfont)
    if not sf:
        raise MissingDep(
            "fluidsynth is here but I couldn't find a General MIDI soundfont "
            "(.sf2). Grab one (e.g. FluidR3_GM) and point config studio.soundfont "
            "at it, or drop it in /opt/homebrew/share/soundfonts/."
        )
    ffmpeg = which("ffmpeg")
    if not ffmpeg:
        raise MissingDep(
            "ffmpeg isn't installed, so I can't finish rendering to MP3. "
            "Install it with:  brew install ffmpeg"
        )
    wav = os.path.splitext(out_mp3)[0] + ".wav"
    # fluidsynth: -ni no shell/interactive, -F render-to-file, -r sample rate.
    fs_cmd = [fs, "-ni", "-g", "0.8", "-r", "44100", "-F", wav, sf, mid_path]
    proc = subprocess.run(fs_cmd, capture_output=True, text=True, env=_env(), timeout=300)
    if proc.returncode != 0 or not os.path.isfile(wav):
        raise MissingDep(
            "fluidsynth failed to render the MIDI: "
            + (proc.stderr or proc.stdout or "unknown error")[-200:]
        )
    ff_cmd = [ffmpeg, "-y", "-i", wav, "-codec:a", "libmp3lame", "-b:a", "192k", out_mp3]
    proc = subprocess.run(ff_cmd, capture_output=True, text=True, env=_env(), timeout=180)
    try:
        os.remove(wav)
    except OSError:
        pass
    if proc.returncode != 0 or not os.path.isfile(out_mp3):
        raise MissingDep(
            "Rendered the WAV but ffmpeg couldn't make the MP3: "
            + (proc.stderr or "")[-200:]
        )
    return out_mp3


# ===========================================================================
# CODE-BASED DRUM SYNTHESIZER (pure numpy/scipy — no samples, no GUI apps)
# ===========================================================================
#
# Everything below synthesizes drum one-shots and an 808 bass from scratch as
# numpy float32 arrays at 44100 Hz, sequences them onto the design's 16-step
# grids, mixes with the melodic fluidsynth render, and masters the result.
#
# This is 100% original synthesis: no reference recording is ingested, no
# sample library is used. Every waveform is generated by math here, so the
# output can only ever be an ORIGINAL beat in a *style*, never a clone.
#
# numpy/scipy are lazy-imported inside _np()/_signal() so that a machine
# missing them degrades cleanly to the MIDI-only path.

SR = 44100  # sample rate for all synthesis


def _np():
    """Lazy import numpy, raising a user-facing MissingDep if absent."""
    try:
        import numpy as np  # type: ignore
        return np
    except ImportError:
        raise MissingDep(
            "The code-based drum synth needs numpy. Install it with:  "
            + PIP + " numpy scipy"
        )


def _signal():
    """Lazy import scipy.signal (for filters). MissingDep if absent."""
    try:
        from scipy import signal  # type: ignore
        return signal
    except ImportError:
        raise MissingDep(
            "The drum synth needs scipy for filters. Install it with:  "
            + PIP + " scipy"
        )


# --- primitive envelopes ---------------------------------------------------

def _exp_env(n: int, decay: float):
    """Fast exponential-decay envelope of length n samples.

    decay is the time-constant in seconds; smaller = snappier."""
    np = _np()
    t = np.arange(n) / SR
    return np.exp(-t / max(1e-4, decay)).astype(np.float32)


def _noise(n: int):
    np = _np()
    return (np.random.default_rng().standard_normal(n)).astype(np.float32)


def _butter(cut, btype, order=2):
    """Design a butterworth filter, cutoff in Hz (scalar or (lo,hi))."""
    signal = _signal()  # scipy hard-depends on numpy, so no separate _np() check
    nyq = SR / 2.0
    if isinstance(cut, (tuple, list)):
        wn = [max(1e-4, min(0.999, c / nyq)) for c in cut]
    else:
        wn = max(1e-4, min(0.999, cut / nyq))
    return signal.butter(order, wn, btype=btype)


def _apply(b_a, x):
    signal = _signal()
    b, a = b_a
    return signal.lfilter(b, a, x).astype(_np().float32)


# --- drum one-shots (each returns a mono float32 array) --------------------

def synth_kick(decay: float = 0.35, f_start: float = 120.0,
               f_end: float = 50.0, click: float = 0.7):
    """Pitch-swept sine kick: ~120Hz -> 50Hz with fast exp decay + a click.

    The pitch sweep is the 'thump'; a tiny high-frequency transient at the
    top gives the beater 'click' so it cuts through a mix."""
    np = _np()
    n = int(SR * decay)
    t = np.arange(n) / SR
    # exponential pitch glide from f_start down to f_end
    k = np.log(f_end / f_start) / max(1e-4, decay)
    inst_freq = f_start * np.exp(k * t)
    phase = 2 * np.pi * np.cumsum(inst_freq) / SR
    body = np.sin(phase) * _exp_env(n, decay)
    # short click transient (a couple ms of filtered noise burst)
    cn = int(SR * 0.004)
    clk = _noise(cn) * _exp_env(cn, 0.0015) * click
    out = body.copy()
    out[:cn] += clk
    return _normalize_peak(out, 0.95)


def synth_808(midi_note: int = 36, decay: float = 0.8, drive: float = 1.6,
              glide: float = 0.0):
    """Pitched sine sub-bass (the 808). Tuned to a MIDI note, long decay,
    slight tanh distortion for harmonic warmth. Optional downward pitch glide
    (semitones) for that classic sliding 808."""
    np = _np()
    n = int(SR * decay)
    t = np.arange(n) / SR
    f0 = 440.0 * (2 ** ((midi_note - 69) / 12.0))
    if glide:
        f_start = f0 * (2 ** (glide / 12.0))
        k = np.log(f0 / f_start) / max(1e-4, decay * 0.35)
        inst = f_start * np.exp(k * np.minimum(t, decay * 0.35))
        phase = 2 * np.pi * np.cumsum(inst) / SR
    else:
        phase = 2 * np.pi * f0 * t
    env = _exp_env(n, decay)
    tone = np.sin(phase) * env
    # tanh saturation for warmth/loudness (the 808 'growl')
    tone = np.tanh(tone * drive) / np.tanh(drive)
    # tiny attack ramp to avoid a click at note start
    ramp = min(n, int(SR * 0.005))
    if ramp:
        tone[:ramp] *= np.linspace(0, 1, ramp)
    return _normalize_peak(tone.astype(np.float32), 0.95)


def synth_snare(decay: float = 0.18, tone_hz: float = 180.0):
    """Snare = a short body tone (~180Hz) + a bandpassed white-noise burst,
    both under a fast exp decay. The noise is the 'snap', the tone the 'crack'."""
    np = _np()
    n = int(SR * decay)
    t = np.arange(n) / SR
    env = _exp_env(n, decay)
    body = np.sin(2 * np.pi * tone_hz * t) * env * 0.5
    # noise through a bandpass around 1.5-8kHz for the wire rattle
    noise = _noise(n)
    noise = _apply(_butter((1200.0, 8000.0), "bandpass", order=2), noise)
    noise = noise * _exp_env(n, decay * 0.8) * 0.9
    out = body + noise
    return _normalize_peak(out.astype(np.float32), 0.9)


def synth_hat(open_hat: bool = False):
    """Closed/open hi-hat: white noise highpassed ~8kHz. Closed = very short
    decay; open = a longer ring."""
    np = _np()
    decay = 0.22 if open_hat else 0.045
    n = int(SR * decay)
    noise = _noise(n)
    noise = _apply(_butter(8000.0, "highpass", order=2), noise)
    env = _exp_env(n, decay * 0.6)
    out = noise * env
    return _normalize_peak(out.astype(np.float32), 0.7)


def synth_clap(decay: float = 0.2):
    """Clap = 3-4 stacked bandpassed noise bursts with tiny delays between
    them (simulates many hands not landing at once) + a short reverb tail."""
    np = _np()
    n = int(SR * decay)
    out = np.zeros(n, dtype=np.float32)
    delays_ms = [0.0, 9.0, 18.0, 27.0]
    gains = [1.0, 0.8, 0.65, 0.5]
    bp = _butter((1000.0, 6000.0), "bandpass", order=2)
    for dms, g in zip(delays_ms, gains):
        off = int(SR * dms / 1000.0)
        burst_n = n - off
        if burst_n <= 0:
            continue
        burst = _apply(bp, _noise(burst_n)) * _exp_env(burst_n, 0.012) * g
        out[off:off + burst_n] += burst.astype(np.float32)
    # short diffuse tail
    tail = _apply(bp, _noise(n)) * _exp_env(n, decay * 0.5) * 0.25
    out += tail.astype(np.float32)
    return _normalize_peak(out, 0.85)


# --- helpers ---------------------------------------------------------------

def _normalize_peak(x, peak: float = 0.95):
    np = _np()
    m = float(np.max(np.abs(x))) if x.size else 0.0
    if m > 1e-9:
        x = x * (peak / m)
    return x.astype(np.float32)


def _place(buss, one_shot, start_sample: int, gain: float = 1.0):
    """Add a one-shot into buss (mono float array) at start_sample, growing
    buss if needed. Returns the (possibly reallocated) buss. Robust to
    negative start (from humanization jitter) — clamped to 0."""
    np = _np()
    if one_shot is None or len(one_shot) == 0:
        return buss
    start_sample = max(0, int(start_sample))
    end = start_sample + len(one_shot)
    if end > len(buss):
        buss = np.concatenate([buss, np.zeros(end - len(buss), dtype=np.float32)])
    buss[start_sample:end] += one_shot * gain
    return buss


# --- beat sequencing -------------------------------------------------------

def _derive_808_line(design: dict, bars: int):
    """Derive an 808 line (list of MIDI notes, one per bar) from the bassline,
    falling back to chord roots, then the key tonic. Keeps the sub anchored to
    the harmony so the beat is musically coherent."""
    bassline = design.get("bassline") or []
    chords = design.get("chord_progression") or []
    key = design.get("key", "C")
    notes = []
    for b in range(bars):
        if bassline:
            notes.append(note_to_midi(bassline[b % len(bassline)], default=36))
        elif chords:
            roots = chord_to_midi(chords[b % len(chords)], octave=2)
            notes.append(roots[0] if roots else note_to_midi(f"{key}2", default=36))
        else:
            notes.append(note_to_midi(f"{key}2", default=36))
    # pull into a low 808 register (roughly MIDI 28-45)
    out = []
    for n in notes:
        while n > 45:
            n -= 12
        while n < 24:
            n += 12
        out.append(n)
    return out


# --- groove helpers: swing, humanization, per-bar variation ----------------

def _swing_offset(step: int, res: int, sec_per_beat: float,
                  swing: float) -> float:
    """Seconds to delay an off-subdivision for swing.

    swing is the ratio (0.5 = straight, 0.58 = a touch of trap swing). We push
    every ODD 8th-note subdivision later so the pairs become long-short. Only
    the "and" of each 8th moves; downbeats stay put so the pocket holds."""
    if swing <= 0.5:
        return 0.0
    # position within an 8th-note pair, in 16th units on this lane's grid
    per_eighth = res / 8.0  # grid-steps per 8th note
    if per_eighth <= 0:
        return 0.0
    pos = (step % (2 * per_eighth)) / per_eighth  # 0..2 within the pair
    # the off-8th sits at pos>=1 : delay it by (swing-0.5) of an 8th
    if pos >= 1.0:
        return (swing - 0.5) * (sec_per_beat / 2.0)
    return 0.0


def _bar_fill_mult(bar: int, total_bars: int, rng) -> float:
    """A per-bar intensity multiplier + whether this bar gets a fill.

    Every 4th bar (and the last) is a fill bar: more hats, extra kicks, a
    snare roll. Returns (density_mult, is_fill)."""
    is_fill = ((bar + 1) % 4 == 0) or (bar == total_bars - 1)
    return (1.25 if is_fill else 1.0), is_fill


def synth_drum_buss(design: dict, bars: int | None = None,
                    with_808: bool = True, swing: float = 0.57,
                    humanize: float = 1.0, seed: int | None = None) -> tuple:
    """Synthesize and sequence a REAL trap groove — not a straight-16th grid.

    Per lane we read (step, velocity) events at the lane's own resolution
    (16 for hats/kick, 48 for 32nd rolls, etc.), apply SWING to off-8ths,
    per-step VELOCITY, light micro-timing + gain humanization, per-bar
    variation and fills every 4th bar, a CLAP wired onto the backbeat, and a
    GLIDING 808 locked to the kick pattern. Returns (mono float32, note_str).

    Args:
      swing:    off-8th delay ratio (0.5 straight .. ~0.6 heavy). 0.57 default.
      humanize: 0 = robotic, 1 = subtle micro-timing/velocity jitter.
      seed:     RNG seed so candidates are reproducible/variable.

    Pure numpy/scipy — raises MissingDep if numpy/scipy are unavailable."""
    np = _np()
    rng = np.random.default_rng(seed)
    design = normalize_design(design)
    bpm = design["bpm"]
    sec_per_beat = 60.0 / bpm
    bar_sec = sec_per_beat * 4
    chords = design.get("chord_progression") or []
    if bars is None:
        bars = max(4, len(chords))

    total_sec = bars * bar_sec + 1.5   # tail for ring-out (808 decays long)
    buss = np.zeros(int(SR * total_sec), dtype=np.float32)

    grids = design["drum_pattern"]
    # pre-synth the one-shots once, reuse per hit (cheap + consistent)
    kick = synth_kick()
    snare = synth_snare()
    ghost = synth_snare(decay=0.10)
    hat_c = synth_hat(open_hat=False)
    hat_o = synth_hat(open_hat=True)
    clap = synth_clap()

    lane_shot = {"kick": kick, "snare": snare, "ghost_snare": ghost,
                 "hat": hat_c, "open_hat": hat_o, "hat_roll": hat_c}
    lane_gain = {"kick": 1.0, "snare": 0.9, "ghost_snare": 0.5,
                 "hat": 0.55, "open_hat": 0.6, "hat_roll": 0.5}
    hits = {k: 0 for k in ("kick", "snare", "hat", "clap", "808", "fills")}

    def _hum_time(t: float) -> float:
        if humanize <= 0:
            return t
        return t + float(rng.normal(0.0, 0.004 * humanize))  # ~4ms jitter

    def _hum_gain(g: float) -> float:
        if humanize <= 0:
            return g
        return g * float(1.0 + rng.normal(0.0, 0.06 * humanize))

    # gather kick steps (as beat positions) so the 808 can lock to them
    kick_lane = grids.get("kick", {"res": 16, "steps": []})
    kick_res = kick_lane["res"]
    kick_positions = sorted({s for (s, _v, _f) in kick_lane["steps"]})

    for b in range(bars):
        bar_start = b * bar_sec
        dens, is_fill = _bar_fill_mult(b, bars, rng)
        if is_fill:
            hits["fills"] += 1
        for lane in _DRUM_LANES:
            lane_data = grids.get(lane)
            if not lane_data:
                continue
            res = lane_data["res"]
            step_sec = bar_sec / res
            shot = lane_shot[lane]
            base_g = lane_gain[lane]
            for (step, vel, flags) in lane_data["steps"]:
                if step >= res:
                    continue
                # per-bar variation: drop some soft hats on non-fill bars,
                # occasionally add ghost hits; keeps bars from being identical
                v = vel
                if lane == "hat" and not is_fill and vel < 70 and rng.random() < 0.18:
                    continue  # thin out quiet hats -> bar-to-bar variety
                if is_fill and lane in ("hat", "hat_roll"):
                    v = min(127, int(vel * 1.1))
                t = bar_start + step * step_sec
                t += _swing_offset(step, res, sec_per_beat, swing)
                t = _hum_time(t)
                start = int(t * SR)
                g = _hum_gain(base_g * (v / 110.0) * dens)
                buss = _place(buss, shot, start, max(0.0, g))
                if lane == "kick":
                    hits["kick"] += 1
                elif lane in ("snare", "ghost_snare"):
                    hits["snare"] += 1
                elif lane in ("hat", "open_hat", "hat_roll"):
                    hits["hat"] += 1

        # CLAP on the backbeat (beat 3, the trap half-time hit) — layered with
        # the snare for width. This was implemented but never called before.
        clap_t = _hum_time(bar_start + sec_per_beat * 2)
        buss = _place(buss, clap, int(clap_t * SR), _hum_gain(0.55))
        hits["clap"] += 1

        # Extra snare-roll fill at the end of fill bars.
        if is_fill:
            roll_res = 32
            roll_step = bar_sec / roll_res
            for k in range(4):
                rt = bar_start + (roll_res - 4 + k) * roll_step
                rt = _hum_time(rt)
                buss = _place(buss, ghost, int(rt * SR),
                              _hum_gain(0.35 + 0.12 * k))

    # 808 sub-bass LOCKED TO THE KICK, gliding between pitch changes. This is
    # the signature plugg slide: place an 808 on each kick step, and when the
    # target pitch differs from the previous, pass real glide semitones so
    # synth_808 slides into the new note.
    if with_808:
        line = _derive_808_line(design, bars)
        # 808 pitch can move within a bar for movement: root on downbeat kicks,
        # a lift (perfect 4th / minor 3rd) on later kicks in some bars.
        prev_note = None
        kick_step_sec = bar_sec / max(1, kick_res)
        for b in range(bars):
            root = line[b]
            _dens, is_fill = _bar_fill_mult(b, bars, rng)
            positions = kick_positions or [0]
            for pi, step in enumerate(positions):
                # movement: on some kicks past the first, lift the pitch
                note = root
                if pi > 0 and (b % 2 == 1) and pi == len(positions) - 1:
                    note = root + 5  # slide up a 4th at the bar's tail
                glide = 0.0
                if prev_note is not None and note != prev_note:
                    glide = float(prev_note - note)  # semitones to slide FROM
                    glide = max(-12.0, min(12.0, glide))
                dec = min(0.9, kick_step_sec * 3.0)
                dec = max(0.28, dec)
                eight = synth_808(midi_note=note, decay=dec, glide=glide)
                t = b * bar_sec + step * kick_step_sec
                t += _swing_offset(step, kick_res, sec_per_beat, swing)
                buss = _place(buss, eight, int(t * SR), gain=0.9)
                hits["808"] += 1
                prev_note = note

    buss = _normalize_peak(buss, 0.99)
    note = (f"trap groove: {hits['kick']} kicks, {hits['snare']} snares/ghosts, "
            f"{hits['hat']} hats, {hits['clap']} claps, {hits['808']} gliding-808 "
            f"hits, {hits['fills']} fill bars over {bars} bars "
            f"(swing={swing:.2f}, humanize={humanize:.1f})")
    return buss, note


def write_wav(path: str, samples, stereo: bool = True):
    """Write a float array (mono or (n,2)) to a 16-bit PCM WAV via scipy."""
    np = _np()
    try:
        from scipy.io import wavfile  # type: ignore
    except ImportError:
        raise MissingDep(
            "Writing the drum WAV needs scipy. Install it with:  " + PIP + " scipy"
        )
    x = np.asarray(samples, dtype=np.float32)
    if stereo and x.ndim == 1:
        x = np.stack([x, x], axis=1)
    x = np.clip(x, -1.0, 1.0)
    pcm = (x * 32767.0).astype(np.int16)
    wavfile.write(path, SR, pcm)
    return path


# --- mixing drum buss + melodic render -------------------------------------

def _read_wav_float(path: str):
    """Read a WAV to a float32 array (mono or stereo), resampled to SR."""
    np = _np()
    from scipy.io import wavfile  # type: ignore
    sr, data = wavfile.read(path)
    data = np.asarray(data)
    if data.dtype.kind == "i":
        maxv = float(np.iinfo(data.dtype).max)
        data = data.astype(np.float32) / maxv
    elif data.dtype.kind == "u":
        maxv = float(np.iinfo(data.dtype).max)
        data = (data.astype(np.float32) - maxv / 2) / (maxv / 2)
    else:
        data = data.astype(np.float32)
    if data.ndim == 1:
        data = np.stack([data, data], axis=1)
    if data.shape[1] == 1:
        data = np.repeat(data, 2, axis=1)
    if sr != SR:
        # simple linear resample per channel
        n_out = int(round(data.shape[0] * SR / sr))
        idx = np.linspace(0, data.shape[0] - 1, n_out)
        lo = np.floor(idx).astype(int)
        hi = np.minimum(lo + 1, data.shape[0] - 1)
        frac = (idx - lo)[:, None]
        data = data[lo] * (1 - frac) + data[hi] * frac
        data = data.astype(np.float32)
    return data


def mix_buss_and_melodic(drum_buss, melodic_wav: str | None,
                         drum_gain: float = 0.9,
                         melodic_gain: float = 0.75):
    """Mix a mono drum/808 buss with an (optional) melodic WAV into a stereo
    float32 array. Aligns lengths (pads the shorter), balances gains, and
    normalizes to prevent clipping. Returns an (n,2) float32 array."""
    np = _np()
    # drum buss -> stereo
    if drum_buss.ndim == 1:
        drums = np.stack([drum_buss, drum_buss], axis=1)
    else:
        drums = drum_buss
    drums = drums.astype(np.float32) * drum_gain

    if melodic_wav and os.path.isfile(melodic_wav):
        try:
            mel = _read_wav_float(melodic_wav) * melodic_gain
        except Exception:  # noqa: BLE001 — melodic mix is best-effort
            mel = None
    else:
        mel = None

    if mel is None:
        mixed = drums
    else:
        n = max(len(drums), len(mel))
        if len(drums) < n:
            drums = np.concatenate(
                [drums, np.zeros((n - len(drums), 2), dtype=np.float32)])
        if len(mel) < n:
            mel = np.concatenate(
                [mel, np.zeros((n - len(mel), 2), dtype=np.float32)])
        mixed = drums + mel

    # prevent clipping: normalize to a safe peak, leave headroom for the master
    peak = float(np.max(np.abs(mixed))) if mixed.size else 0.0
    if peak > 0.99:
        mixed = mixed * (0.99 / peak)
    return mixed.astype(np.float32)


# ===========================================================================
# Full beat production: drums(synth) + melody(fluidsynth) -> mix -> master
# ===========================================================================

def render_melodic_wav(mid_path: str, soundfont: str | None,
                       out_wav: str) -> str:
    """Render ONLY the melodic parts of a MIDI to WAV via fluidsynth.

    Same engine as render_midi but stops at the WAV (we mix before mastering).
    Raises MissingDep if fluidsynth/soundfont/ffmpeg-not-needed-here is absent."""
    fs = which("fluidsynth")
    if not fs:
        raise MissingDep("fluidsynth not installed (brew install fluid-synth).")
    sf = find_soundfont(soundfont)
    if not sf:
        raise MissingDep("No General MIDI soundfont (.sf2) found.")
    fs_cmd = [fs, "-ni", "-g", "0.8", "-r", str(SR), "-F", out_wav, sf, mid_path]
    proc = subprocess.run(fs_cmd, capture_output=True, text=True,
                          env=_env(), timeout=300)
    if proc.returncode != 0 or not os.path.isfile(out_wav):
        raise MissingDep(
            "fluidsynth failed: " + (proc.stderr or proc.stdout or "?")[-200:])
    return out_wav


def _master_wav_to_mp3(src_wav: str, out_mp3: str,
                       target_lufs: float = -14.0) -> str:
    """Run the existing ffmpeg master chain on a WAV -> mastered MP3."""
    ffmpeg = which("ffmpeg")
    if not ffmpeg:
        raise MissingDep("ffmpeg not installed (brew install ffmpeg).")
    cmd = build_master_cmd(ffmpeg, src_wav, out_mp3, target_lufs=target_lufs)
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          env=_env(), timeout=420)
    if proc.returncode != 0 or not os.path.isfile(out_mp3):
        raise MissingDep("ffmpeg master failed: " + (proc.stderr or "")[-200:])
    return out_mp3


def produce_full_beat(design: dict, slug: str, soundfont: str | None,
                      target_lufs: float = -14.0) -> tuple[str, str | None, str]:
    """Full headless beat: synth drums+808, render melody via fluidsynth, mix,
    master to MP3. Returns (mid_path, mp3_path_or_None, note).

    Resilient by design:
      - always writes the .mid (raises MissingDep only if no midi lib at all);
      - a fluidsynth failure still delivers a drum-only mastered beat;
      - a drum-synth failure (no numpy/scipy) still delivers the melodic render;
      - if BOTH heavy paths fail, returns (mid, None, explanation)."""
    d = _studio_dir()
    slug = _slugify(slug)
    mid_path = str(d / f"{slug}.mid")
    build_midi(design, mid_path)  # may raise MissingDep (no midi lib) -> caller

    mp3_path = str(d / f"{slug}.mp3")
    notes: list[str] = []

    # 1) synthesize the drum + 808 buss (pure numpy/scipy)
    drum_buss = None
    try:
        drum_buss, dnote = synth_drum_buss(design, with_808=True)
        notes.append(dnote)
    except MissingDep as e:
        notes.append(f"drum synth unavailable ({e})")
    except Exception as e:  # noqa: BLE001 — synth must never crash the daemon
        notes.append(f"drum synth error ({e})")

    # 2) render the melodic parts to WAV via fluidsynth (best-effort)
    melodic_wav = None
    try:
        tmp_wav = str(d / f"{slug}.melodic.wav")
        render_melodic_wav(mid_path, soundfont, tmp_wav)
        melodic_wav = tmp_wav
        notes.append("melody rendered via fluidsynth")
    except MissingDep as e:
        notes.append(f"melodic render skipped ({e})")
    except Exception as e:  # noqa: BLE001
        notes.append(f"melodic render error ({e})")

    # If neither path produced anything, degrade to MIDI-only.
    if drum_buss is None and not melodic_wav:
        _cleanup(melodic_wav)
        return mid_path, None, "; ".join(notes)

    # 3) mix (drums + melody) or use whichever we have
    try:
        if drum_buss is not None:
            mixed = mix_buss_and_melodic(drum_buss, melodic_wav)
        else:
            # drums failed but melody exists: just master the melodic WAV
            mixed = _read_wav_float(melodic_wav)
        mix_wav = str(d / f"{slug}.mix.wav")
        write_wav(mix_wav, mixed, stereo=True)
    except MissingDep as e:
        _cleanup(melodic_wav)
        return mid_path, None, "; ".join(notes + [f"mix skipped ({e})"])
    except Exception as e:  # noqa: BLE001
        _cleanup(melodic_wav)
        return mid_path, None, "; ".join(notes + [f"mix error ({e})"])

    # 4) master to MP3 (ffmpeg loudnorm to target LUFS)
    try:
        _master_wav_to_mp3(mix_wav, mp3_path, target_lufs=target_lufs)
        notes.append(f"mastered to {target_lufs:g} LUFS")
        result = (mid_path, mp3_path, "; ".join(notes))
    except MissingDep as e:
        # No ffmpeg: still hand back the raw mix as a WAV so there's audio.
        notes.append(f"master skipped ({e})")
        result = (mid_path, mix_wav, "; ".join(notes))
    except Exception as e:  # noqa: BLE001
        notes.append(f"master error ({e})")
        result = (mid_path, mix_wav, "; ".join(notes))
    finally:
        _cleanup(melodic_wav)
        # keep mix.wav only if it's the delivered file
        if result[1] != str(d / f"{slug}.mix.wav"):
            _cleanup(str(d / f"{slug}.mix.wav"))
    return result


def _cleanup(*paths):
    for p in paths:
        if p and os.path.isfile(p):
            try:
                os.remove(p)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Compose: write MIDI + best-effort render. Returns (mid, mp3_or_None, note).
# ---------------------------------------------------------------------------

def produce_files(design: dict, slug: str, soundfont: str | None) -> tuple[str, str | None, str]:
    """Blocking: design dict -> .mid (+ .mp3 if renderable).

    Returns (mid_path, mp3_path_or_None, render_note). Raises MissingDep only
    if MIDI itself can't be written (no pretty_midi/mido) — rendering failures
    degrade to (mid, None, explanation)."""
    d = _studio_dir()
    slug = _slugify(slug)
    mid_path = str(d / f"{slug}.mid")
    build_midi(design, mid_path)  # may raise MissingDep (no midi lib)

    mp3_path = str(d / f"{slug}.mp3")
    try:
        render_midi(mid_path, soundfont, mp3_path)
        return mid_path, mp3_path, ""
    except MissingDep as e:
        return mid_path, None, str(e)


def open_in_garageband(mid_path: str) -> tuple[bool, str]:
    """Open a MIDI file in GarageBand (`open -a GarageBand <path>`).

    GarageBand imports MIDI, letting the user swap in their own instruments
    and export by hand. Returns (ok, note). Never raises."""
    if not os.path.isfile(mid_path):
        return False, "the MIDI file isn't there to open."
    try:
        proc = subprocess.run(
            ["open", "-a", "GarageBand", mid_path],
            capture_output=True, text=True, env=_env(), timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"couldn't launch GarageBand ({e})."
    if proc.returncode != 0:
        return False, ("couldn't open GarageBand: "
                       + (proc.stderr or "is it installed?").strip()[-160:])
    return True, "opened the MIDI in GarageBand."


# ---------------------------------------------------------------------------
# Reference analysis (lazy librosa) — neutral descriptors only, never audio.
# ---------------------------------------------------------------------------

_KEY_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def analyze_reference(path: str) -> dict:
    """Extract tempo (bpm), a rough key estimate, and duration from an audio
    file using librosa. Returns {} degraded-but-safe if librosa is missing or
    the file can't be read. We ONLY read abstract musical descriptors here —
    we never retain, reproduce, or output the reference recording."""
    try:
        import numpy as np  # noqa: F401
        import librosa  # type: ignore
    except ImportError:
        return {"_missing": (
            "To analyze a reference track's tempo/key I need librosa. Install "
            "it with:  " + PIP + " librosa  — or just tell me the bpm and key "
            "and I'll match them."
        )}
    try:
        y, sr = librosa.load(path, mono=True, duration=90.0)
        tempo, _ = librosa.beat.beat_track(y=y, sr=sr)
        try:
            bpm = int(round(float(tempo)))
        except (TypeError, ValueError):
            bpm = int(round(float(tempo[0]))) if hasattr(tempo, "__len__") else 0
        duration = float(librosa.get_duration(y=y, sr=sr))
        # crude key estimate: strongest chroma bin, major/minor by 3rd energy.
        chroma = librosa.feature.chroma_cqt(y=y, sr=sr)
        profile = chroma.mean(axis=1)
        tonic = int(profile.argmax())
        key = _KEY_NAMES[tonic]
        minor_third = profile[(tonic + 3) % 12]
        major_third = profile[(tonic + 4) % 12]
        scale = "minor" if minor_third >= major_third else "major"
        return {"bpm": bpm, "key": key, "scale": scale,
                "duration": round(duration, 1)}
    except Exception as e:  # noqa: BLE001 — analysis is best-effort
        return {"_error": f"couldn't analyze that audio ({e})"}


# ---------------------------------------------------------------------------
# Mastering (pure ffmpeg — works regardless of the optional libs above)
# ---------------------------------------------------------------------------

def build_master_filter(target_lufs: float = -14.0, tp: float = -1.0,
                        lra: float = 11.0) -> str:
    """Compose the ffmpeg -af mastering chain as a single filter string.

    Chain (in order):
      highpass f=30      — trim sub-rumble / DC.
      equalizer          — a gentle 'air' shelf lift and a small low-mid scoop.
      acompressor        — glue compression, soft knee, musical release.
      loudnorm           — normalize to a streaming loudness target (LUFS/TP/LRA).
    Kept exportable so it can be unit-tested offline without invoking ffmpeg.
    """
    return (
        "highpass=f=30,"
        "equalizer=f=250:t=q:w=1.2:g=-1.5,"
        "equalizer=f=3000:t=q:w=1.5:g=1.5,"
        "equalizer=f=12000:t=h:width_type=q:w=0.7:g=2,"
        "acompressor=threshold=-18dB:ratio=3:attack=20:release=250:makeup=2,"
        f"loudnorm=I={target_lufs}:TP={tp}:LRA={lra}"
    )


def build_master_cmd(ffmpeg: str, src: str, out: str,
                    target_lufs: float = -14.0) -> list[str]:
    """The full ffmpeg argv for mastering *src* -> *out* (argv list, no shell)."""
    af = build_master_filter(target_lufs=target_lufs)
    cmd = [ffmpeg, "-y", "-i", src, "-af", af]
    if out.lower().endswith(".wav"):
        cmd += ["-c:a", "pcm_s16le"]
    else:
        cmd += ["-c:a", "libmp3lame", "-b:a", "320k"]
    cmd += [out]
    return cmd


def measure_loudness(ffmpeg: str, src: str) -> float | None:
    """Return integrated loudness (LUFS) of *src* via ffmpeg ebur128, or None."""
    cmd = [ffmpeg, "-nostats", "-i", src, "-filter_complex", "ebur128",
           "-f", "null", "-"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              env=_env(), timeout=180)
    except (OSError, subprocess.SubprocessError):
        return None
    blob = proc.stderr or ""
    # The summary block prints:  I:   -14.2 LUFS
    matches = re.findall(r"I:\s*(-?\d+(?:\.\d+)?)\s*LUFS", blob)
    if matches:
        try:
            return float(matches[-1])
        except ValueError:
            return None
    return None


def master_audio(src: str, target_lufs: float = -14.0) -> tuple[str, str]:
    """Blocking: apply the mastering chain to *src*, return (out_path, note).

    Raises MissingDep if ffmpeg is absent. Reports before/after loudness when
    ffmpeg's ebur128 can measure it. This is transformative processing of the
    user's OWN audio — no third-party recording is involved."""
    ffmpeg = which("ffmpeg")
    if not ffmpeg:
        raise MissingDep(
            "Mastering needs ffmpeg. Install it with:  brew install ffmpeg"
        )
    d = _studio_dir()
    stem = _slugify(Path(src).stem, default="track")
    ext = Path(src).suffix.lower()
    out_ext = ".wav" if ext == ".wav" else ".mp3"
    out = str(d / f"{stem}-mastered{out_ext}")

    before = measure_loudness(ffmpeg, src)
    cmd = build_master_cmd(ffmpeg, src, out, target_lufs=target_lufs)
    proc = subprocess.run(cmd, capture_output=True, text=True, env=_env(), timeout=420)
    if proc.returncode != 0 or not os.path.isfile(out):
        raise MissingDep(
            "Mastering failed in ffmpeg: " + (proc.stderr or "")[-220:]
        )
    after = measure_loudness(ffmpeg, out)

    note = f"Mastered to {target_lufs:g} LUFS (streaming target), TP -1 dBTP."
    if before is not None and after is not None:
        note += f" Loudness {before:g} -> {after:g} LUFS."
    elif after is not None:
        note += f" Output measured {after:g} LUFS."
    return out, note


# ---------------------------------------------------------------------------
# Attachment helpers
# ---------------------------------------------------------------------------

_AUDIO_EXTS = {"mp3", "wav", "m4a", "aac", "flac", "ogg", "opus", "aiff",
               "aif", "wma", "mp4", "mov", "m4v"}


def first_audio(attachments) -> str | None:
    for a in attachments or []:
        if not a:
            continue
        ext = os.path.splitext(a)[1].lower().lstrip(".")
        if ext in _AUDIO_EXTS and os.path.isfile(a):
            return a
    return None
