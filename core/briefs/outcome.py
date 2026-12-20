"""What a SIP result means for the call (ARCHITECTURE §2.1 L6).

The one mapping, shared by the dialer, the simulator and the worker's report.
It decides who is called again, so "declined" is never folded into a status
that retries.
"""

from __future__ import annotations

from core.config.enums import CallStatus

#: ``create_sip_participant``'s ``ringing_timeout`` (§5.2 step 5).
RINGING_TIMEOUT_S = 30.0

#: SIP 487: the caller gave up. It is our own hang-up coming back, so it says
#: nothing about the person and never replaces a report that does.
REQUEST_TERMINATED = 487

#: The carrier had no capacity for the call: too many requests, or no free channel.
CONGESTION_CODES = frozenset({429, 503})

ANSWERED = "answered"

#: The callee was reached, or at least rung, and did not pick up.
UNANSWERED_STATUSES = frozenset({CallStatus.BUSY, CallStatus.NO_ANSWER, CallStatus.DECLINED})

_BY_CODE: dict[int, CallStatus] = {
    486: CallStatus.BUSY,
    600: CallStatus.BUSY,
    408: CallStatus.NO_ANSWER,
    480: CallStatus.NO_ANSWER,
    487: CallStatus.NO_ANSWER,
    603: CallStatus.DECLINED,
    607: CallStatus.DECLINED,  # "unwanted" (RFC 8197)
    608: CallStatus.DECLINED,  # rejected on the callee's behalf (RFC 8688)
}

#: LiveKit's reason for the SIP participant leaving. Coarser than the code:
#: ``USER_REJECTED`` also covers busy, so it maps to the status that never
#: redials until the dialer's SIP code says otherwise.
_BY_DISCONNECT: dict[str, CallStatus] = {
    "USER_REJECTED": CallStatus.DECLINED,
    "SIP_TRUNK_FAILURE": CallStatus.FAILED,
    "MEDIA_FAILURE": CallStatus.FAILED,
}


def call_status_for(sip_code: int) -> str:
    """``answered``, or the :class:`CallStatus` of a dial that was not."""
    if 200 <= sip_code < 300:
        return ANSWERED
    return str(_BY_CODE.get(sip_code, CallStatus.FAILED))


def call_status_for_disconnect(reason: str | None) -> str:
    """The status of a call whose line closed before it was answered."""
    return str(_BY_DISCONNECT.get((reason or "").upper(), CallStatus.NO_ANSWER))
