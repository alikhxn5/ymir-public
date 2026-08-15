"""Tests for the beatedit engine — beat detection + cut-sheet alignment.

Synthesizes a click track at a KNOWN bpm (ground truth) and asserts librosa
recovers it and that cut-sheet boundaries snap to detected beats. Assembly
(ffmpeg) is smoke-tested only when ffmpeg is present.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_beatedit -v
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from ymir.plugins import _beatedit_lib as be
from ymir.plugins.beatedit import _style_from_text

SR = 44100
BPM = 128.0
BEAT = 60.0 / BPM
BEATS = 16  # 4 bars


def _synth_click(path: str) -> None:
    import numpy as np
    import soundfile as sf

    dur = BEATS * BEAT
    n = int(dur * SR)
    y = np.zeros(n, dtype=np.float32)
    t = np.arange(int(0.12 * SR)) / SR
    kick = (np.sin(2 * np.pi * 70 * t) * np.exp(-t * 30)).astype(np.float32)
    for b in range(BEATS):
        pos = int(b * BEAT * SR)
        end = min(pos + len(kick), n)
        y[pos:end] += kick[: end - pos]
    y = 0.9 * y / (float(np.max(np.abs(y))) + 1e-9)
    sf.write(path, y, SR)


class AnalyzeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="beatedit_test_")
        cls.song = os.path.join(cls.tmp, "song.wav")
        _synth_click(cls.song)
        cls.analysis = be.analyze(cls.song)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_tempo_recovered(self):
        bpm = self.analysis["bpm"]
        # allow octave error (half/double) which is a known beat-tracking ambiguity
        self.assertTrue(
            min(abs(bpm - BPM), abs(bpm - 2 * BPM), abs(bpm - BPM / 2)) <= 4,
            f"detected {bpm} vs truth {BPM}",
        )

    def test_beats_detected(self):
        self.assertGreaterEqual(len(self.analysis["beat_times"]), BEATS - 4)

    def test_cut_sheet_snaps_to_beats(self):
        sheet = be.cut_sheet(self.analysis, style="bar")
        self.assertTrue(sheet)
        beats = self.analysis["beat_times"]
        for c in sheet[1:]:  # first boundary is the forced start
            off = min(abs(c["start"] - b) for b in beats)
            self.assertLess(off, 0.05, f"cut at {c['start']} not on a beat (off {off})")

    def test_cut_sheet_respects_min_shot(self):
        sheet = be.cut_sheet(self.analysis, style="double", min_shot=0.25)
        for c in sheet:
            self.assertGreaterEqual(c["dur"], 0.24)

    def test_edl_text_renders(self):
        sheet = be.cut_sheet(self.analysis, style="beat")
        txt = be.edl_text(self.analysis, sheet, "t")
        self.assertIn("BPM", txt)
        self.assertIn("shot", txt)

    def test_styles_change_cut_count(self):
        bar = be.cut_sheet(self.analysis, style="bar")
        dbl = be.cut_sheet(self.analysis, style="double", min_shot=0.05)
        self.assertGreater(len(dbl), len(bar))


class StyleParseTest(unittest.TestCase):
    def test_keywords(self):
        self.assertEqual(_style_from_text("cut it on the drop"), "dynamic")
        self.assertEqual(_style_from_text("every bar please"), "bar")
        self.assertEqual(_style_from_text("make it double time"), "double")
        self.assertEqual(_style_from_text("slow cinematic edit"), "half")
        self.assertEqual(_style_from_text("just cut it"), "beat")


def _synth_metered(path: str, bpb: int, beats: int = 24) -> None:
    """Click track with accented downbeats every `bpb` beats (for meter tests)."""
    import numpy as np
    import soundfile as sf

    dur = beats * BEAT
    n = int(dur * SR)
    y = np.zeros(n, dtype=np.float32)
    t = np.arange(int(0.12 * SR)) / SR
    kick = (np.sin(2 * np.pi * 70 * t) * np.exp(-t * 30)).astype(np.float32)
    for b in range(beats):
        amp = 1.0 if b % bpb == 0 else 0.4
        pos = int(b * BEAT * SR)
        end = min(pos + len(kick), n)
        y[pos:end] += kick[: end - pos] * amp
    y = 0.9 * y / (float(np.max(np.abs(y))) + 1e-9)
    sf.write(path, y, SR)


class MeterAndExportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="beatedit_meter_")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_default_meter_is_four(self):
        p = os.path.join(self.tmp, "common.wav")
        _synth_metered(p, 4)
        self.assertEqual(be.analyze(p)["beats_per_bar"], 4)

    def test_meter_override_honored(self):
        # explicit 3/4 → downbeats every 3rd beat
        p = os.path.join(self.tmp, "waltz.wav")
        _synth_metered(p, 3)
        a = be.analyze(p, beats_per_bar=3)
        self.assertEqual(a["beats_per_bar"], 3)
        beats = a["beat_times"]
        # downbeats should be a subset spaced ~3 beats apart
        if len(a["downbeat_times"]) >= 2 and len(beats) >= 4:
            span = a["downbeat_times"][1] - a["downbeat_times"][0]
            beat_gap = beats[1] - beats[0]
            self.assertAlmostEqual(span, beat_gap * 3, delta=beat_gap)

    def test_meter_keyword_parse(self):
        from ymir.plugins.beatedit import _meter_from_text
        self.assertEqual(_meter_from_text("cut it, it's a 3/4 waltz"), 3)
        self.assertEqual(_meter_from_text("normal trap beat"), 4)
        self.assertEqual(_meter_from_text("this is 6/8"), 6)

    def test_timecode(self):
        self.assertEqual(be._sec_to_tc(1.0, 30), "00:00:01:00")
        self.assertEqual(be._sec_to_tc(61.5, 30), "00:01:01:15")

    def test_csv_and_edl_exports(self):
        p = os.path.join(self.tmp, "s.wav")
        _synth_metered(p, 4)
        a = be.analyze(p)
        sheet = be.cut_sheet(a, style="bar")
        csv = be.markers_csv(sheet, os.path.join(self.tmp, "m.csv"))
        self.assertTrue(os.path.exists(csv))
        self.assertIn("start_sec", open(csv).readline())
        edl = be.edl_cmx3600(sheet, os.path.join(self.tmp, "m.edl"))
        body = open(edl).read()
        self.assertIn("TITLE:", body)
        self.assertRegex(body, r"\d\d:\d\d:\d\d:\d\d")


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
class AssembleSmokeTest(unittest.TestCase):
    def test_assemble_produces_reel(self):
        import subprocess
        tmp = tempfile.mkdtemp(prefix="beatedit_asm_")
        try:
            song = os.path.join(tmp, "song.wav")
            _synth_click(song)
            analysis = be.analyze(song)
            sheet = be.cut_sheet(analysis, style="bar")
            clips = []
            for c in ("red", "green"):
                p = os.path.join(tmp, f"{c}.mp4")
                subprocess.run(
                    ["ffmpeg", "-y", "-f", "lavfi", "-i",
                     f"color=c={c}:s=320x240:d=2:r=30", "-c:v", "libx264",
                     "-pix_fmt", "yuv420p", p],
                    capture_output=True,
                )
                clips.append(p)
            out = os.path.join(tmp, "out.mp4")
            be.assemble_dir(clips, song, sheet, out)
            self.assertTrue(os.path.exists(out))
            self.assertGreater(be.probe_duration(out), 1.0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
