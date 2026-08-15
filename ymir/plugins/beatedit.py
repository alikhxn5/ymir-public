"""beatedit — cut video ON the beat of a song (librosa + ffmpeg).

Teaches Ymir to edit to a rhythm. Send it:
  • a SONG (audio) → get back a beat-aligned CUT SHEET (exact timestamps to cut
    on, ready to follow in CapCut / Premiere / any editor).
  • a SONG + one or more CLIPS → Ymir auto-assembles a 9:16 montage where every
    cut lands on a beat, with the song as the audio bed.
  • a single VIDEO (with its own audio) → a cut sheet for its own beat.

Cut styles (say it in the message): "every bar"/"bars" (land reveals on the
downbeat), "fast"/"double" (two cuts per beat), "half" (slower), "on the drop"/
"dynamic" (cut on energy drops + downbeats), default = every beat.

Analysis is offline (librosa); assembly is ffmpeg. Output under WORK/beatedit.
"""

from __future__ import annotations


from .. import log
from ..events import Message, Reply
from . import _beatedit_lib as be
from . import _studio_lib as studio
from .base import Context, Plugin

_log = log.get("beatedit")

_STYLE_KEYWORDS = [
    (("on the drop", "on drops", "drop", "dynamic", "energy"), "dynamic"),
    (("every bar", "on the bar", "bars", "downbeat", "reveal"), "bar"),
    (("double", "super fast", "rapid", "machine gun", "fastest"), "double"),
    (("fast", "quick", "snappy"), "beat"),
    (("half", "slow", "chill", "held", "cinematic"), "half"),
    (("onset", "on hits", "hits"), "onset"),
]


def _style_from_text(text: str) -> str:
    low = (text or "").lower()
    for keys, style in _STYLE_KEYWORDS:
        if any(k in low for k in keys):
            return style
    return "beat"


def _meter_from_text(text: str) -> int:
    """Beats-per-bar override (default 4/4). '3/4'/'waltz' → 3; '6/8' → 6."""
    low = (text or "").lower()
    if "3/4" in low or "waltz" in low or "three four" in low:
        return 3
    if "6/8" in low or "six eight" in low:
        return 6
    return 4


class BeatEditPlugin(Plugin):
    name = "beatedit"
    intents = ("beatedit", "editonbeat", "cutsheet", "onbeat")
    description = (
        "Edit video ON THE BEAT of a song. Send a song → get exact beat-aligned"
        " cut timestamps (a cut sheet). Send a song + clips → Ymir auto-builds a"
        " 9:16 montage cut to the beat. Styles: every bar, fast/double, on the"
        " drop, half/cinematic."
    )
    timeout = 300.0

    def catalog_entries(self) -> list[dict]:
        # Advertise ONE line. `editonbeat`, `cutsheet` and `onbeat` are pure
        # aliases: whether you get a cut sheet or a finished montage is decided
        # by what you ATTACHED, not by which intent the router picked, so a
        # separate `cutsheet` line would have advertised a choice the handler
        # does not honour. They stay in `intents` and stay dispatchable.
        return [{"intent": "beatedit", "description": self.description}]

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        song = studio.first_audio(msg.attachments)
        clips = be.video_files(msg.attachments)
        style = _style_from_text(msg.text or "")

        # No song? A single video can be cut to its OWN beat.
        source_for_beat = song
        extracted = False
        if not song and clips:
            try:
                source_for_beat = await ctx.tasks.run_sync(be.extract_audio, clips[0])
                extracted = True
            except Exception as e:  # noqa: BLE001
                _log.warning("audio extract failed: %s", e)
                return Reply(text="I couldn't read that video's audio — try sending the song as a separate audio file.")

        if not source_for_beat:
            return Reply(text=(
                "Send me the song (an audio file) and I'll give you exact"
                " beat-aligned cut points — or send the song plus a few clips and"
                " I'll cut the montage to the beat for you. Say “every bar”,"
                " “fast”, or “on the drop” for the cut style."
            ))

        # Analyze the beat grid (meter defaults to 4/4; override via keyword).
        meter = _meter_from_text(msg.text or "")
        try:
            analysis = await ctx.tasks.run_sync(be.analyze, source_for_beat, meter)
        except Exception as e:  # noqa: BLE001
            _log.warning("analyze failed: %s", e)
            return Reply(text="I couldn't detect a clear beat in that audio — is it music with a steady rhythm?")

        sheet = be.cut_sheet(analysis, style=style)
        if not sheet:
            return Reply(text="I detected the audio but couldn't build a cut sheet — try a different song section.")

        # Song + clips (and more than one distinct clip, OR clips beyond the one
        # we pulled audio from) → assemble the montage.
        assemble_clips = clips if song else clips[1:] if extracted else clips
        if assemble_clips:
            try:
                out = await ctx.tasks.run_sync(
                    be.assemble_dir, assemble_clips, source_for_beat, sheet,
                    str(be.BEATEDIT_DIR / f"montage_{msg.id}.mp4"),
                )
            except Exception as e:  # noqa: BLE001
                _log.warning("assemble failed: %s", e)
                # Fall back to just the cut sheet so the user still gets value.
                return Reply(text=(
                    "I built the beat map but couldn't auto-assemble the"
                    " montage. Here's the cut sheet so you can edit it"
                    " yourself:\n\n" + be.edl_text(analysis, sheet)
                ))
            caption = (
                f"🎬 Cut to the beat — {analysis['bpm']:.0f} BPM, {len(sheet)}"
                f" cuts, style: {style}. Every cut lands on a beat."
            )
            return Reply(text=caption, files=[out])

        # Song only → return the cut-sheet EDL text + editor-importable files.
        stem = str(be.BEATEDIT_DIR / f"cutsheet_{msg.id}")
        files: list[str] = []
        try:
            files.append(await ctx.tasks.run_sync(be.markers_csv, sheet, stem + ".csv"))
            files.append(await ctx.tasks.run_sync(be.edl_cmx3600, sheet, stem + ".edl"))
        except Exception as e:  # noqa: BLE001 — files are a bonus; text still ships
            _log.warning("cut-sheet export failed: %s", e)
        extra = "\n\n(Attached: a CSV of the markers + a .edl you can import into Premiere/DaVinci Resolve — every cut lands on a beat.)" if files else ""
        return Reply(text=be.edl_text(analysis, sheet) + extra, files=files)
