"""Core voice engine: the real-time conversation loop."""

from core.engine.audio import FrameSlicer, PlaybackBuffer, convert, resample_pcm16, rms
from core.engine.context import ConversationContext, TranscriptEntry
from core.engine.events import Event, EventBus, EventType
from core.engine.session import FRAME_MS, SessionState, VoiceSession
from core.engine.text import SentenceChunker, strip_markup
from core.engine.tools import CallControl, ToolExecutionContext, ToolRegistry, ToolResult
from core.engine.turn import BargeInGate, TurnDetector, TurnState
from core.engine.vad import EnergyVAD, VADResult

__all__ = [
    "FRAME_MS",
    "BargeInGate",
    "CallControl",
    "ConversationContext",
    "EnergyVAD",
    "Event",
    "EventBus",
    "EventType",
    "FrameSlicer",
    "PlaybackBuffer",
    "SentenceChunker",
    "SessionState",
    "ToolExecutionContext",
    "ToolRegistry",
    "ToolResult",
    "TranscriptEntry",
    "TurnDetector",
    "TurnState",
    "VADResult",
    "VoiceSession",
    "convert",
    "resample_pcm16",
    "rms",
    "strip_markup",
]
