"""Core message types shared by every transport and plugin."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field


@dataclass
class Message:
    """An inbound message from any transport."""

    chat_id: str  # imessage chat guid, or "web:<session>"
    text: str
    source: str  # "imessage" | "web"
    sender: str = ""
    attachments: list[str] = field(default_factory=list)  # absolute paths
    ts: float = field(default_factory=time.time)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    meta: dict = field(default_factory=dict)  # transport-set flags, e.g. voice_in


@dataclass
class Reply:
    """What a plugin hands back. Either or both fields may be set."""

    text: str = ""
    files: list[str] = field(default_factory=list)
    voice: bool = False  # also synthesize + send the text as spoken audio
    voice_only: bool = False  # send only the audio, suppress the text bubble
    #: Send this text, but do NOT keep it in the owner's long-term memory.
    #: For replies that quote someone else's words back to the owner — a guest
    #: transcript excerpt, say. The dispatcher still writes an assistant row so
    #: every exchange stays paired, but the row holds a fixed placeholder
    #: instead of the quoted text, which keeps that text out of memory.db and
    #: therefore out of facts extraction, the nightly rollups and the system
    #: prompts they feed. Default False: an ordinary reply is stored verbatim.
    ephemeral: bool = False
    #: A progress update, not an answer: the "⏳ on it…" ack and its repeats.
    #: Transports that can distinguish the two must NOT present this as the
    #: completion of the request. The owner web UI resolves a pending CONTROL
    #: command on the terminal frame, and before this flag existed an ack was
    #: indistinguishable from the answer on the wire, so the ack resolved the
    #: command and the real answer was orphaned into a hidden view.
    interim: bool = False

    def __bool__(self) -> bool:
        return bool(self.text or self.files)
