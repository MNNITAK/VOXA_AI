"""Reports about a call that must reach the control plane (ARCHITECTURE §2.1 L8).

A report is written to a spool file first, posted, and deleted only when the
control plane answers that it is stored. So it survives a control plane that is
down and a worker that is killed while posting. The control plane ignores a
report it already has, which makes sending one again harmless.

Spool files hold a transcript and that call's token (never ``SERVICE_TOKEN``, and
no provider key). They are readable by this user only and deleted after three
days.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Literal

import httpx

from core.utils.jsonsafe import json_safe

logger = logging.getLogger(__name__)

Kind = Literal["started", "not-answered", "ended", "heartbeat"]

#: How a call ended. Only one of them may reach the control plane.
_FINAL = {"not-answered": "ended", "ended": "not-answered"}

#: A long call's record is large; the control plane answers after its commit.
TIMEOUT_S = 15.0
RETRY_DELAYS_S = (1.0, 3.0, 9.0)
DRAIN_EVERY_S = 30.0
#: A spooled report is left to the process that wrote it for this long.
DRAIN_MIN_AGE_S = 90.0
MAX_AGE_S = 3 * 86_400.0


class Delivery:
    def __init__(
        self,
        base_url: str,
        service_token: str | None,
        spool_dir: Path,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.spool_dir = spool_dir
        self._service_headers = {"X-Service-Token": service_token} if service_token else {}
        self._transport = transport

    def hold(self, call_id: str, call_token: str, kind: Kind, body: dict[str, Any]) -> None:
        """Spool a report without sending it. A later :meth:`send` of its kind replaces
        it, and so does one of the other way to end: the line may close unanswered
        after the engine gave up.

        If this process dies first, a later worker sends what is here.
        """
        self._spool({"call_id": call_id, "call_token": call_token, "kind": kind, "body": json_safe(body)})

    async def send(
        self, call_id: str, call_token: str, kind: Kind, body: dict[str, Any], *, durable: bool = True
    ) -> bool:
        """Deliver one report. False: it stays in the spool, or is lost if not ``durable``."""
        report = {"call_id": call_id, "call_token": call_token, "kind": kind, "body": json_safe(body)}
        path = self._spool(report) if durable else None
        for delay in (*RETRY_DELAYS_S, None):
            problem = await self._post(report)
            if problem is None:
                if path is not None:
                    path.unlink(missing_ok=True)
                return True
            logger.warning("call %s: %s report not stored: %s", call_id, kind, problem)
            if delay is not None:
                await asyncio.sleep(delay)
        if path is not None:
            logger.error("call %s: %s report kept in %s", call_id, kind, path)
        elif durable:
            logger.error("call %s: %s report LOST", call_id, kind)
        return False

    async def beat(self, call_id: str, call_token: str) -> None:
        """Say that the call is alive. The next one makes up for a lost one."""
        report = {"call_id": call_id, "call_token": call_token, "kind": "heartbeat", "body": {}}
        if problem := await self._post(report):
            logger.warning("call %s: heartbeat not accepted: %s", call_id, problem)

    async def _post(self, report: dict[str, Any]) -> str | None:
        """None once acknowledged, else what went wrong."""
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=self._transport) as client:
                response = await client.post(
                    f"{self.base_url}/internal/v1/calls/{report['call_id']}/{report['kind']}",
                    headers={**self._service_headers, "X-Call-Token": report["call_token"]},
                    json=report["body"],
                )
        except (httpx.HTTPError, ValueError) as exc:
            return f"unreachable: {exc!r}"
        # 202 is a control plane from before reports were acknowledged: it says
        # so even when saving failed, so it is all the certainty there is.
        return None if response.status_code < 300 else f"HTTP {response.status_code}"

    def _spool(self, report: dict[str, Any]) -> Path | None:
        """Write it whole or not at all. A full disk must not stop the post."""
        temporary = None
        try:
            self.spool_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            # mkstemp creates the file with mode 0600.
            handle, temporary = tempfile.mkstemp(dir=self.spool_dir, prefix=".", suffix=".tmp")
            with os.fdopen(handle, "w") as file:
                json.dump(report, file)
                file.flush()
                os.fsync(file.fileno())
            path = self.spool_dir / f"{report['call_id']}.{report['kind']}.json"
            os.replace(temporary, path)
            if other := _FINAL.get(report["kind"]):
                path.with_name(f"{report['call_id']}.{other}.json").unlink(missing_ok=True)
            return path
        except (OSError, TypeError, ValueError) as exc:
            logger.error("call %s: could not spool the report: %s", report["call_id"], exc)
            if temporary is not None:
                with contextlib.suppress(OSError):
                    os.unlink(temporary)
            return None

    async def drain(self, *, min_age_s: float = DRAIN_MIN_AGE_S) -> int:
        """Send what earlier attempts left behind, oldest first. Returns how many went."""
        sent = 0
        for path in self._waiting():
            try:
                age = time.time() - path.stat().st_mtime
                if age < min_age_s:
                    continue
                if age > MAX_AGE_S:
                    logger.error("report %s was never accepted; deleted", path.name)
                    path.unlink(missing_ok=True)
                    continue
                if path.suffix == ".tmp":
                    path.unlink(missing_ok=True)  # its writer was killed half-way
                    continue
                report = json.loads(path.read_text())
                problem = await self._post(report)
            except FileNotFoundError:
                continue  # delivered by the process that wrote it
            except (OSError, ValueError, KeyError, TypeError) as exc:
                logger.error("unreadable report %s: %s", path.name, exc)
                continue
            if problem is None:
                path.unlink(missing_ok=True)
                sent += 1
                logger.info("delivered spooled report %s", path.name)
            else:
                logger.warning("spooled report %s: %s", path.name, problem)
                if problem.startswith("unreachable"):
                    break
        return sent

    def _waiting(self) -> list[Path]:
        def age(path: Path) -> float:
            with contextlib.suppress(OSError):
                return path.stat().st_mtime
            return 0.0

        if not self.spool_dir.is_dir():
            return []
        return sorted((p for p in self.spool_dir.iterdir() if p.suffix in (".json", ".tmp")), key=age)


def start_drainer(delivery: Delivery) -> threading.Thread:
    """Drain in the background for as long as this process lives.

    A thread with its own loop: calls run in child processes, and the worker's
    main process does not give us a loop.
    """

    def run() -> None:
        while True:
            try:
                asyncio.run(delivery.drain())
            except Exception:  # noqa: BLE001
                logger.exception("could not drain the report spool")
            time.sleep(DRAIN_EVERY_S)

    thread = threading.Thread(target=run, name="report-drainer", daemon=True)
    thread.start()
    return thread
