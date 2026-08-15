"""On-device voice transcription: graceful, offline, fail-soft."""

import os
import tempfile
import unittest
from unittest import mock

from ymir import transcribe as t


def _tmp_audio() -> str:
    fd, path = tempfile.mkstemp(suffix=".m4a")
    os.close(fd)
    return path


class IsAudioTest(unittest.TestCase):
    def test_true_for_audio_extensions(self):
        for name in ("a.m4a", "b.webm", "c.WAV", "d.opus", "e.mp3"):
            self.assertTrue(t.is_audio(name), name)

    def test_false_for_non_audio(self):
        for name in ("a.txt", "b.pdf", "c", "d.jpg"):
            self.assertFalse(t.is_audio(name), name)


class EnabledTest(unittest.TestCase):
    """_enabled reads raw config values. Missing means on."""

    def test_missing_means_on(self):
        self.assertTrue(t._enabled(None))

    def test_on_shapes(self):
        for v in (True, 1, "true", "True", "yes", "on", "anything"):
            self.assertTrue(t._enabled(v), repr(v))

    def test_off_shapes(self):
        for v in (False, 0, "false", "False", "FALSE", "0",
                  "no", "No", "off", "OFF", " false "):
            self.assertFalse(t._enabled(v), repr(v))


class FfmpegPathTest(unittest.TestCase):
    def test_repeated_calls_do_not_grow_path(self):
        # When ffmpeg is genuinely absent, each call used to prepend the same
        # Homebrew dirs again, growing PATH without bound in the daemon.
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):
            with mock.patch("shutil.which", return_value=None):
                t._ensure_ffmpeg_on_path()
                once = os.environ["PATH"]
                t._ensure_ffmpeg_on_path()
                t._ensure_ffmpeg_on_path()
                self.assertEqual(os.environ["PATH"], once)


class TranscribeTest(unittest.IsolatedAsyncioTestCase):
    async def test_non_audio_returns_none_without_touching_model(self):
        with mock.patch.object(t, "_transcribe_blocking",
                               side_effect=AssertionError("model must not run")):
            self.assertIsNone(await t.transcribe("/tmp/x.txt"))

    async def test_missing_file_returns_none(self):
        with mock.patch.object(t, "_transcribe_blocking",
                               side_effect=AssertionError("model must not run")):
            self.assertIsNone(await t.transcribe("/tmp/nope-abc-123.m4a"))

    async def test_returns_text_when_model_succeeds(self):
        path = _tmp_audio()
        try:
            with mock.patch.object(t, "_transcribe_blocking",
                                   return_value="hello world"):
                self.assertEqual(await t.transcribe(path), "hello world")
        finally:
            os.unlink(path)

    async def test_returns_none_when_model_raises(self):
        path = _tmp_audio()
        try:
            with mock.patch.object(t, "_transcribe_blocking",
                                   side_effect=RuntimeError("boom")):
                self.assertIsNone(await t.transcribe(path))
        finally:
            os.unlink(path)

    async def test_glossary_prompt_reaches_the_model(self):
        path = _tmp_audio()
        captured = {}

        def fake_blocking(p, model, prompt):
            captured["prompt"] = prompt
            return "ok"

        try:
            with mock.patch.object(t, "_transcribe_blocking", fake_blocking):
                await t.transcribe(path, prompt="Ymir, Alikhan.")
            self.assertEqual(captured["prompt"], "Ymir, Alikhan.")
        finally:
            os.unlink(path)


class MergeTranscriptsTest(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _fake(value):
        async def fake(path, model=t.DEFAULT_MODEL, timeout=60.0, prompt=t.DEFAULT_PROMPT):
            return value
        return fake

    async def test_audio_folds_into_text(self):
        with mock.patch.object(t, "transcribe", self._fake("hello there")):
            out = await t.merge_transcripts("", ["/tmp/a.m4a"])
        self.assertIn("[voice transcript: hello there]", out)

    async def test_typed_text_kept_before_transcript(self):
        with mock.patch.object(t, "transcribe", self._fake("spoken")):
            out = await t.merge_transcripts("typed", ["/tmp/a.m4a"])
        self.assertTrue(out.startswith("typed"))
        self.assertIn("[voice transcript: spoken]", out)

    async def test_non_audio_attachment_unchanged(self):
        async def boom(path, model=t.DEFAULT_MODEL, timeout=60.0, prompt=t.DEFAULT_PROMPT):
            raise AssertionError("non-audio must not be transcribed")
        with mock.patch.object(t, "transcribe", boom):
            out = await t.merge_transcripts("hi", ["/tmp/a.pdf"])
        self.assertEqual(out, "hi")

    async def test_failed_transcription_leaves_text_unchanged(self):
        with mock.patch.object(t, "transcribe", self._fake(None)):
            out = await t.merge_transcripts("hi", ["/tmp/a.m4a"])
        self.assertEqual(out, "hi")

    async def test_disabled_leaves_text_unchanged(self):
        async def boom(path, model=t.DEFAULT_MODEL, timeout=60.0, prompt=t.DEFAULT_PROMPT):
            raise AssertionError("must not run when disabled")
        with mock.patch.object(t, "transcribe", boom):
            out = await t.merge_transcripts("hi", ["/tmp/a.m4a"], enabled=False)
        self.assertEqual(out, "hi")

    async def test_string_false_disables(self):
        # config.json is JSON, but a hand-edited "enabled": "false" used to
        # count as enabled. The raw value now goes through _enabled.
        async def boom(path, model=t.DEFAULT_MODEL, timeout=60.0, prompt=t.DEFAULT_PROMPT):
            raise AssertionError("must not run when disabled")
        with mock.patch.object(t, "transcribe", boom):
            out = await t.merge_transcripts("hi", ["/tmp/a.m4a"],
                                            enabled="false")
        self.assertEqual(out, "hi")

    async def test_no_attachments_unchanged(self):
        out = await t.merge_transcripts("hi", [])
        self.assertEqual(out, "hi")
