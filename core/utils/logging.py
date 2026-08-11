"""Logging configuration.

Two formats: a readable console format for development, and JSON lines for
production log shipping. Call IDs are attached where available so a single
call's history can be grepped out of a busy worker.
"""

from __future__ import annotations

import json
import logging
import sys
from typing import Any

#: Third-party loggers that are noisy at INFO and rarely useful.
_QUIET = (
    "aiohttp.access",
    "httpx",
    "httpcore",
    "urllib3",
    "asyncio",
    "sqlalchemy.engine.Engine",
    "watchfiles",
    "python_multipart",
)


class JSONFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        for field in ("call_id", "provider", "agent_id", "modality"):
            if (value := getattr(record, field, None)) is not None:
                payload[field] = value
        return json.dumps(payload, default=str)


class ConsoleFormatter(logging.Formatter):
    COLOURS = {
        "DEBUG": "\033[36m",
        "INFO": "\033[32m",
        "WARNING": "\033[33m",
        "ERROR": "\033[31m",
        "CRITICAL": "\033[35m",
    }
    RESET = "\033[0m"

    def __init__(self, *, colour: bool = True) -> None:
        super().__init__("%(asctime)s %(levelname)-8s %(name)-28s %(message)s", "%H:%M:%S")
        self.colour = colour

    def format(self, record: logging.LogRecord) -> str:
        if call_id := getattr(record, "call_id", None):
            record.msg = f"[{str(call_id)[:8]}] {record.msg}"
        text = super().format(record)
        if self.colour and (prefix := self.COLOURS.get(record.levelname)):
            return f"{prefix}{text}{self.RESET}"
        return text


def configure_logging(*, level: str = "INFO", json_output: bool = False) -> None:
    """Install the root handler. Idempotent - safe to call more than once."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        JSONFormatter() if json_output else ConsoleFormatter(colour=sys.stdout.isatty())
    )

    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    for name in _QUIET:
        logging.getLogger(name).setLevel(logging.WARNING)


class CallLogAdapter(logging.LoggerAdapter):
    """Attaches a call id to every record, so one call can be grepped out."""

    def __init__(self, logger: logging.Logger, call_id: str) -> None:
        super().__init__(logger, {"call_id": call_id})

    def process(self, msg: Any, kwargs: Any) -> tuple[Any, Any]:
        extra = kwargs.setdefault("extra", {})
        extra.setdefault("call_id", self.extra["call_id"])
        return msg, kwargs
