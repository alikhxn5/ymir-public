"""Studio plugin — original music production + audio mastering for Ymir.

Intents:
  - "produce" / "beat": design and render an ORIGINAL composition in the STYLE
    of a reference song/artist or a described genre.
  - "master": apply a real ffmpeg mastering chain to an attached track.

LEGAL / ORIGINALITY POSTURE (baked into every system prompt below):
  Ymir makes ORIGINAL compositions inspired by a *style* or *vibe*. Style,
  genre, tempo, key and groove are not copyrightable — a specific recording
  is. So we NEVER clone or reproduce a particular copyrighted recording; we
  only capture the abstract feel (tempo/key/instrumentation/energy) and write
  something new. When a reference audio file is attached we read neutral
  descriptors (bpm/key/duration) from it purely as style guidance — never to
  copy the audio itself.

Pipeline (compose): brain designs a structured composition (Max-plan tool
loop) -> _studio_lib turns the JSON into a MIDI file (pretty_midi/mido) ->
optional render to MP3 via fluidsynth + a GM soundfont -> reply with the .mid
(and .mp3 if rendered) attached.

Config (extras.studio, all optional):
    artist        who the compose prompt writes for. Falls back to
                  extras.soundcloud.user, then to a neutral default. It lives
                  in the gitignored config, never in this file: the pipeline is
                  the shareable part, the owner's stage name is not.
    soundfont     GM soundfont used to render MIDI to audio
    master_lufs   loudness target for the mastering chain (default -14)

All blocking work (MIDI write, subprocess ffmpeg/fluidsynth, librosa) runs off
the loop via ctx.tasks.run_sync. Optional heavy libs/tools are lazy-imported;
when missing the plugin returns a friendly install hint and never crashes.
"""

from __future__ import annotations

import re

from .. import log
from ..events import Message, Reply
from . import _studio_lib as lib
from .base import Context, Plugin

_log = log.get("plugins.studio")

# --- system prompts (originality framing is non-negotiable) -----------------

# Display fallback only — the owner's music alias lives in the gitignored
# config.json (studio.artist, or the soundcloud.user the likes watcher already
# reads); never hardcode it here. A prompt that names the alias publishes the
# owner's stage name to everyone who reads the source, and this repository
# ships. The production pipeline is the reusable part; who the beat is for is
# one person's identity.
DEFAULT_ARTIST = "an independent artist"


def artist_credit(artist: str) -> str:
    """The single clause of the compose prompt that says who the beat is for.

    Config supplies the handle, so this file carries no clue about it. With
    nothing configured the prompt still reads naturally and the plugin works
    unchanged — the model only loses one line of context."""
    a = (artist or "").strip()
    return f"the artist (SoundCloud '{a}')" if a else DEFAULT_ARTIST


def compose_system(artist: str = "") -> str:
    """The compose system prompt, with the artist credit filled in from config.

    Substitution is a plain replace, not str.format: the prompt body is a JSON
    schema full of literal braces."""
    return _COMPOSE_SYSTEM_TMPL.replace(_ARTIST_SLOT, artist_credit(artist))


_ARTIST_SLOT = "__ARTIST__"

_COMPOSE_SYSTEM_TMPL = (
    "You are a music producer designing an ORIGINAL instrumental composition "
    f"for {_ARTIST_SLOT}. CRITICAL RULE: produce original "
    "work in the STYLE / vibe of any reference, NEVER a copy of a specific "
    "song. Style, genre, tempo, key and groove are not copyrightable; a "
    "particular recording is. Do NOT reproduce the melody, lyrics, or "
    "distinctive hook of any real copyrighted track. Instead capture the "
    "tempo, key, groove, instrumentation and mood of the genre and write "
    "something fresh.\n\n"
    "Return ONLY a JSON object with this shape:\n"
    "{\n"
    '  "bpm": <int 40-220>,\n'
    '  "key": "<e.g. C, F#, Bb>",\n'
    '  "scale": "<major|minor|dorian|...>",\n'
    '  "mood": "<short vibe words>",\n'
    '  "structure": "<e.g. intro-verse-hook-verse-outro>",\n'
    '  "chord_progression": ["Fm", "Db", "Ab", "Eb"],\n'
    '  "drum_pattern": {\n'
    '     "kick":  [[0,120],[3,90],[6,110],[10,100]],\n'
    '     "snare": [[8,118]],\n'
    '     "ghost_snare": [[6,40],[14,45]],\n'
    '     "hat":   [[0,90],[2,80],[4,95],[6,80],[8,95],[10,80],[12,95],[14,80]],\n'
    '     "open_hat": [[7,85]],\n'
    '     "hat_roll": {"res": 48, "steps": [[44,60],[45,75],[46,90],[47,110]]},\n'
    '     "808": [[0,110],[6,110],[10,100]]\n'
    "  },\n"
    '  "bassline": ["F1", "Db1", ...],\n'
    '  "melody": [{"note": "F4", "start": 0.0, "dur": 0.75}, ...]\n'
    "}\n"
    "DRUM PATTERN RULES — make it GROOVE, not a metronome:\n"
    "- Each lane is a list of steps. A step is [step_index, velocity] where "
    "velocity is 1-127 (accents loud ~110-127, ghosts soft ~30-50). A bare "
    "int also works.\n"
    "- Default grid is 16 sixteenth-steps per bar (step 0=beat1, 4=beat2, "
    "8=beat3, 12=beat4). For triplet or 32nd-note hat ROLLS use a lane object "
    '{"res": 48 or 96, "steps": [...]} so you can place fast rolls.\n'
    "- For TRAP: syncopated kick (not four-on-floor), HALF-TIME snare on beat 3 "
    "(step 8), soft ghost snares, mixed-resolution hats with velocity accents "
    "and a 32nd/triplet roll, an off-beat open_hat, and an 808 lane that "
    "follows the kick. The engine adds swing, a backbeat clap, humanization, "
    "and a gliding 808 automatically.\n"
    "- Vary velocities across steps; DO NOT make every hat the same loudness — "
    "flat identical steps sound like elevator music.\n"
    "Notes are scientific pitch (C4 = middle C). melody start/dur are in "
    "beats. Match the requested style authentically. Output the JSON only."
)


class StudioPlugin(Plugin):
    name = "studio"
    intents = ("produce", "beat", "master")
    description = (
        "Make ORIGINAL music: 'produce'/'beat' design & render an original beat "
        "or chord progression in the STYLE of a song/artist/genre (never a copy) "
        "as .mid/.mp3; 'master' applies a mastering chain to an ATTACHED track."
    )
    timeout = 360.0

    # -- routing help: distinct discriminating lines the router can pick from -
    def catalog_entries(self) -> list[dict]:
        return [
            {"intent": "produce",
             "description": "Compose an ORIGINAL beat/track/chord progression "
             "in the STYLE of a reference song, artist, or genre (never a copy); "
             "returns a MIDI (and MP3 if renderable)."},
            {"intent": "beat",
             "description": "Make an original instrumental BEAT (lo-fi, trap, "
             "house, etc.) or 'a beat like <song/artist>' — original, style-only."},
            {"intent": "master",
             "description": "MASTER an ATTACHED audio file: EQ, compression and "
             "loudness-normalize to a streaming target (-14 LUFS) via ffmpeg."},
        ]

    # ------------------------------------------------------------------ handle
    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        params = params or {}
        intent = (params.get("intent") or "").strip().lower()
        text = (msg.text or "").strip()
        attachment = lib.first_audio(msg.attachments)

        # Master when the intent says so, or when audio is attached + "master"
        # wording (but not while they're asking to *produce* something).
        wants_master = intent == "master" or bool(
            re.search(r"\bmaster(ing|ed)?\b", text.lower())
            and not re.search(r"\b(produce|make|write|compose|beat)\b", text.lower())
        )
        if wants_master or (attachment and intent not in ("produce", "beat")
                            and re.search(r"\bmaster", text.lower())):
            return await self._master(msg, attachment, ctx)

        # Otherwise: compose.
        return await self._compose(msg, params, attachment, ctx)

    # ------------------------------------------------------------------ master
    async def _master(self, msg: Message, attachment: str | None,
                      ctx: Context) -> Reply:
        if not attachment:
            return Reply(text=(
                "Attach the track you want mastered (mp3/wav/m4a/…) and say "
                "'master this'. I'll EQ, compress, and loudness-normalize it to "
                "a streaming target (-14 LUFS)."
            ))
        target = self._target_lufs(ctx)
        _log.info("master %s", log.kv(file=attachment.rsplit("/", 1)[-1], lufs=target))

        def _run():
            try:
                out, note = lib.master_audio(attachment, target_lufs=target)
                return Reply(text="🎚️ " + note, files=[out])
            except lib.MissingDep as e:
                return Reply(text=str(e))
            except Exception as e:  # noqa: BLE001 — never crash the daemon
                _log.exception("master failed")
                return Reply(text=f"Sorry, mastering failed: {e}")

        return await ctx.tasks.run_sync(_run)

    # ----------------------------------------------------------------- compose
    async def _compose(self, msg: Message, params: dict, attachment: str | None,
                       ctx: Context) -> Reply:
        # Compose needs the Max-plan tool loop to design the composition.
        if not ctx.brain.cc:
            return Reply(text=(
                "Composing a beat needs the Claude Max-plan backend (the design "
                "step runs a `claude -p` reasoning call). That backend isn't "
                "active right now."
            ))

        brief = (params.get("style") or params.get("prompt")
                 or msg.text or "").strip()
        if not brief:
            brief = "an original chill lo-fi hip hop beat"

        # If a reference track is attached, pull neutral descriptors (bpm/key/
        # duration) to steer the ORIGINAL design — never to copy the audio.
        ref_note = ""
        ref = {}
        if attachment:
            ref = await ctx.tasks.run_sync(lib.analyze_reference, attachment)
            if ref.get("bpm") and ref.get("key"):
                ref_note = (f" Match the reference's feel: ~{ref['bpm']} bpm, "
                            f"key {ref['key']} {ref.get('scale', '')}"
                            f" (style guidance only — write something new, do "
                            f"not copy the recording).")
            elif ref.get("_missing"):
                ref_note = ""  # librosa absent; degrade silently, design anyway

        design_prompt = (
            f"Design an ORIGINAL composition for this request: {brief}.{ref_note}\n"
            "Remember: original in the STYLE only, never a clone of a specific "
            "copyrighted track. Return the JSON object per the schema."
        )

        try:
            raw = await ctx.brain.agent(
                design_prompt,
                system=compose_system(self._artist(ctx)),
                tools=["Read", "WebSearch"],  # style research, no file writes
                chat_id=msg.chat_id,
            )
        except Exception as e:  # noqa: BLE001
            _log.exception("compose design call failed")
            return Reply(text=f"Couldn't design the beat: {e}")

        design = ctx.brain._extract_json(raw)
        if not isinstance(design, dict):
            # Fall back to a sane default so the user still gets a file.
            design = {}
            _log.warning("compose: no JSON from design call, using defaults")
        design = lib.normalize_design(design)

        slug = self._slug_for(brief, design)
        soundfont = self._soundfont(ctx)
        target_lufs = self._target_lufs(ctx)
        wants_gb = self._wants_garageband(msg.text or "")

        def _make():
            try:
                # Full headless beat: synth drums+808 -> render melody ->
                # mix -> master. Resilient: partial failures still deliver
                # audio; only a total lack of a MIDI lib degrades to a msg.
                mid, mp3, render_note = lib.produce_full_beat(
                    design, slug, soundfont, target_lufs=target_lufs)
            except lib.MissingDep as e:
                return None, None, str(e)
            except Exception as e:  # noqa: BLE001
                _log.exception("beat build failed")
                return None, None, f"Couldn't build the beat: {e}"
            return mid, mp3, render_note

        mid, mp3, note = await ctx.tasks.run_sync(_make)
        if not mid:
            # note here is the MissingDep / error message (e.g. pip install).
            return Reply(text=note)

        summary = self._summary(design)
        files = [mid]
        if mp3:
            files.append(mp3)
            if mp3.lower().endswith(".mp3"):
                summary += " Full beat rendered & mastered to MP3 (drums+808+melody)."
            else:
                summary += " Rendered a full mix (drums+808+melody)."
        else:
            summary += (" I made the MIDI. " + note) if note else (
                " I made the MIDI (couldn't render audio this time).")

        # GarageBand handoff: open the .mid so they can add their own sounds.
        if wants_gb:
            ok, gb_note = await ctx.tasks.run_sync(lib.open_in_garageband, mid)
            summary += (" 🎛️ Also " + gb_note + " Add your own instruments "
                        "and export from there.") if ok else (" (GarageBand: "
                        + gb_note + ")")
        else:
            summary += (" Want to finish it by hand? Say “open it in "
                        "GarageBand” and I'll load the MIDI there for you.")
        return Reply(text=summary, files=files)

    # -------------------------------------------------------------- utilities
    @staticmethod
    def _summary(design: dict) -> str:
        bits = [
            f"🎹 Made an original {design.get('mood', 'beat')} idea",
            f"{design.get('bpm')} bpm",
            f"key {design.get('key')} {design.get('scale', '')}".strip(),
        ]
        prog = design.get("chord_progression") or []
        if prog:
            bits.append("chords " + " - ".join(str(c) for c in prog[:8]))
        return " | ".join(b for b in bits if b) + "."

    @staticmethod
    def _slug_for(brief: str, design: dict) -> str:
        base = re.sub(r"\b(a|an|the|beat|in|of|style|like|make|produce|write)\b",
                      " ", brief.lower())
        base = re.sub(r"[^a-z0-9]+", "-", base).strip("-")[:40]
        return base or f"{design.get('mood', 'beat')}-{design.get('bpm', 90)}"

    def _extras(self, ctx: Context) -> dict:
        block = (ctx.extras or {}).get("studio")
        return block if isinstance(block, dict) else {}

    def _target_lufs(self, ctx: Context) -> float:
        try:
            return float(self._extras(ctx).get("master_lufs", -14.0))
        except (TypeError, ValueError):
            return -14.0

    def _artist(self, ctx: Context) -> str:
        """The owner's music alias, from config only.

        `studio.artist` wins; otherwise the `soundcloud.user` handle the likes
        watcher already reads, so the alias is configured in one place. Empty
        when neither is set, and `artist_credit` degrades to the neutral
        default."""
        name = self._extras(ctx).get("artist")
        if isinstance(name, str) and name.strip():
            return name.strip()
        sc = (ctx.extras or {}).get("soundcloud")
        sc = sc if isinstance(sc, dict) else {}
        user = sc.get("user")
        return user.strip() if isinstance(user, str) and user.strip() else ""

    def _soundfont(self, ctx: Context) -> str | None:
        sf = self._extras(ctx).get("soundfont")
        return sf if isinstance(sf, str) and sf.strip() else None

    @staticmethod
    def _wants_garageband(text: str) -> bool:
        """True if the user asked to hand the MIDI off to GarageBand."""
        t = (text or "").lower()
        return bool(
            "garageband" in t
            or "garage band" in t
            or "finish in gb" in t
            or re.search(r"\bin gb\b", t)
            or re.search(r"\bopen (it |this |the beat )?in\b", t)
        )
