"""Tells the control plane that this worker is up and registered with LiveKit.

``GET /numbers/{id}/selftest`` reads it. A worker that runs but lost LiveKit answers
no call, and from outside that looks like a fault of the carrier.
"""

from __future__ import annotations

import logging
import threading
import time

import httpx

logger = logging.getLogger(__name__)

EVERY_S = 15.0
TIMEOUT_S = 5.0
#: The health endpoint of livekit-agents: 200 while registered, 503 when not. It is
#: on this port with ``start``; ``dev`` takes any free one.
HEALTH_URL = "http://127.0.0.1:8081/"


def registered(client: httpx.Client, url: str = HEALTH_URL) -> bool | None:
    """None when it cannot be told."""
    try:
        status = client.get(url).status_code
    except httpx.HTTPError:
        return None
    return {200: True, 503: False}.get(status)


def beat(client: httpx.Client, control_plane_url: str, service_token: str) -> None:
    """One heartbeat. Raises ``httpx.HTTPError`` when it did not arrive."""
    client.post(
        f"{control_plane_url}/internal/v1/worker/heartbeat",
        headers={"X-Service-Token": service_token},
        json={"registered": registered(client)},
    ).raise_for_status()


def start_heartbeat(control_plane_url: str, service_token: str) -> threading.Thread:
    """For as long as this process lives. A thread, like the report drainer: calls run
    in child processes, and the main one gives us no loop."""

    def run() -> None:
        failing = False
        with httpx.Client(timeout=TIMEOUT_S, trust_env=False) as client:
            while True:
                try:
                    beat(client, control_plane_url, service_token)
                    failing = False
                except Exception as exc:  # noqa: BLE001
                    if not failing:  # once per outage
                        logger.warning("heartbeat not delivered: %s", type(exc).__name__)
                    failing = True
                time.sleep(EVERY_S)

    thread = threading.Thread(target=run, name="heartbeat", daemon=True)
    thread.start()
    return thread
