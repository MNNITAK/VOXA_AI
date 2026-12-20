"""Worker routes for connector tools and the keypad PIN, under ``/internal/v1`` (§7.2, §7.3).

Besides ``SERVICE_TOKEN`` each request needs the token of the call it is about.
The handlers read the body themselves: the framework's validation errors quote
the input, which here could be a PIN or a message, and the worker logs errors.
"""

from __future__ import annotations

import json
import logging
from typing import Annotated, Any, Literal, TypeVar

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select

from control_plane.connectors import executor
from control_plane.db.models import Call, UserProfile
from control_plane.db.session import session_scope
from control_plane.security.pin import MAX_DIGITS, caller_key, check_pin
from control_plane.services.inbound import to_assistant, unlock
from control_plane.tenancy import with_scope
from core.config.enums import Principal
from core.utils.clock import system_clock

logger = logging.getLogger(__name__)

router = APIRouter(tags=["internal"])

MAX_BODY_BYTES = 64_000

CallToken = Annotated[str | None, Header(alias="X-Call-Token")]


class ToolExecuteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    call_id: str = Field(max_length=36)
    #: Dotted catalog name, e.g. ``telegram.send_message``.
    tool: str = Field(max_length=200)
    arguments: dict[str, Any] = Field(default_factory=dict)
    #: From an earlier ``confirm`` answer, after ``/tools/confirm`` said yes.
    confirmation_token: str | None = Field(default=None, max_length=200)
    #: What the caller said last, oldest first. Times are only taken from here.
    heard: list[Annotated[str, Field(max_length=1_000)]] = Field(default_factory=list, max_length=30)


class ToolExecuteResponse(BaseModel):
    #: ``unknown``: an action was started and may or may not have happened.
    status: Literal["ok", "failed", "unknown", "denied", "confirm", "pin_required"]
    #: For the model.
    content: str
    #: ``confirm`` only: spoken word for word by the engine, not by the model.
    readback: str | None = None
    #: ``confirm`` only: kept by the worker, never shown to the model.
    confirmation_token: str | None = None
    #: Something was changed or sent.
    acted: bool = False
    #: ``confirm`` only: the arguments as read back. The worker sends these with the token.
    arguments: dict[str, Any] | None = None


class ToolConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    call_id: str = Field(max_length=36)
    confirmation_token: str = Field(max_length=200)
    #: The caller's words right after the read-back, from the transcript.
    reply: str = Field(max_length=2_000)
    #: Seconds since the read-back had played to its end.
    waited_s: float | None = Field(default=None, ge=0)


class ToolConfirmResponse(BaseModel):
    answer: Literal["yes", "no", "unclear"]


class PinRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: Keypad (DTMF) digits only.
    digits: str = Field(max_length=32)


class PinResponse(BaseModel):
    ok: bool
    #: Whether the caller may try again now.
    retry: bool = False
    #: To be spoken.
    message: str
    #: Trusted context for the model, only after success.
    context: str | None = None
    #: The plan that replaces a ``pin_required`` one: the user's own assistant.
    plan: dict[str, Any] | None = None


class AssistantResponse(BaseModel):
    #: A ``CallPlan`` that waits for the PIN.
    plan: dict[str, Any]


M = TypeVar("M", bound=BaseModel)


def _documented(model: type[BaseModel]) -> dict[str, Any]:
    """OpenAPI for a body the handler parses itself."""
    content = {"application/json": {"schema": model.model_json_schema()}}
    return {"requestBody": {"required": True, "content": content}}


async def _read(request: Request, model: type[M]) -> M:
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(413, "The request is too large.")
    try:
        return model.model_validate(json.loads(body))
    except ValidationError as exc:
        # Only names of our own: an unknown field's name is input too.
        named = {error["loc"][0] for error in exc.errors() if error["loc"]}
        fields = sorted(str(name) for name in named if name in model.model_fields)
        detail = f"Invalid request: {', '.join(fields) or 'body'}."
    except (ValueError, RecursionError):
        detail = "Invalid request: body."
    raise HTTPException(422, detail)


def _refuse(exc: executor.CallRefused) -> HTTPException:
    return HTTPException(exc.status, exc.detail)


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


@router.post(
    "/tools/execute",
    response_model=ToolExecuteResponse,
    openapi_extra=_documented(ToolExecuteRequest),
    dependencies=[Depends(_no_store)],
)
async def execute_tool(request: Request, x_call_token: CallToken = None) -> dict[str, Any]:
    """Run a connector tool for a live call, or say what has to happen first."""
    body = await _read(request, ToolExecuteRequest)
    try:
        outcome = await executor.execute(
            body.call_id,
            x_call_token,
            body.tool,
            body.arguments,
            confirmation_token=body.confirmation_token,
            heard=body.heard,
        )
    except executor.CallRefused as exc:
        raise _refuse(exc) from None
    return vars(outcome)


@router.post(
    "/tools/confirm",
    response_model=ToolConfirmResponse,
    openapi_extra=_documented(ToolConfirmRequest),
    dependencies=[Depends(_no_store)],
)
async def confirm_tool(request: Request, x_call_token: CallToken = None) -> dict[str, Any]:
    """Judge the caller's reply to a read-back. Only a clear yes opens the action."""
    body = await _read(request, ToolConfirmRequest)
    try:
        answer = await executor.confirm(
            body.call_id, x_call_token, body.confirmation_token, body.reply, waited_s=body.waited_s
        )
    except executor.CallRefused as exc:
        raise _refuse(exc) from None
    return {"answer": answer.value}


_PIN_MESSAGES = {
    "wrong": "That PIN is not right. Please enter it again on the keypad, then press hash.",
    "locked": "There were too many wrong attempts. Please try again later, or ask for a call from the dashboard.",
    "too_many": "There were too many wrong attempts. Please try again in a day, or ask for a call from the dashboard.",
    "not_set": "No PIN is set up for this account. You can set one in the dashboard.",
}


@router.post(
    "/calls/{call_id}/pin",
    response_model=PinResponse,
    openapi_extra=_documented(PinRequest),
    dependencies=[Depends(_no_store)],
)
async def submit_pin(call_id: str, request: Request, x_call_token: CallToken = None) -> dict[str, Any]:
    """Check keypad digits for the user this call is with."""
    try:
        call = await executor.live_call(call_id, x_call_token)
    except executor.CallRefused as exc:
        raise _refuse(exc) from None
    body = await _read(request, PinRequest)
    if call.principal != Principal.USER or not call.principal_user_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This call is not with a user who has a PIN.")

    digits = body.digits
    now = system_clock.now()
    with with_scope(call.workspace_id, user_id=call.principal_user_id):
        async with session_scope() as session:
            if not digits.isascii() or not digits.isdigit() or len(digits) > MAX_DIGITS:
                # Cannot be anybody's PIN, so it is not worth an attempt.
                return {"ok": False, "retry": True, "message": _PIN_MESSAGES["wrong"]}
            result = await check_pin(
                session,
                user_id=call.principal_user_id,
                caller=caller_key(call.direction, call.phone_number),
                call_id=call.id,
                digits=digits,
                now=now,
            )
            if not result.ok:
                logger.info("call %s: PIN not accepted (%s)", call.id, result.reason)
                return {
                    "ok": False,
                    "retry": result.reason == "wrong",
                    "message": _PIN_MESSAGES[result.reason],
                }
            row = (
                await session.execute(
                    select(Call).where(Call.id == call.id, Call.workspace_id == call.workspace_id)
                )
            ).scalar_one()
            row.pin_verified_at = now
            profile = (
                await session.execute(
                    select(UserProfile).where(
                        UserProfile.user_id == call.principal_user_id,
                        UserProfile.workspace_id == call.workspace_id,
                    )
                )
            ).scalar_one()
            answer = {
                "ok": True,
                "message": "Thank you, you are verified. How can I help?",
                "context": personal_context(profile),
            }
    if (call.call_metadata or {}).get("route") == "personal":
        try:
            plan = await unlock(call, now=now)
        except Exception as exc:  # noqa: BLE001 - the message could quote the plan
            logger.error("call %s: verified, but not unlocked: %s", call.id, type(exc).__name__)
            plan = None
        if plan is None:
            answer["message"] = "Thank you, you are verified, but your assistant is not available. Please try again later."
        else:
            answer["plan"] = plan.model_dump(mode="json")
    return answer


@router.post(
    "/calls/{call_id}/assistant", response_model=AssistantResponse, dependencies=[Depends(_no_store)]
)
async def switch_to_assistant(call_id: str, x_call_token: CallToken = None) -> dict[str, Any]:
    """The caller pressed ``*`` while one of their own business agents answered (§10).
    The plan asks for the PIN and knows nothing about them yet."""
    try:
        call = await executor.live_call(call_id, x_call_token)
    except executor.CallRefused as exc:
        raise _refuse(exc) from None
    plan = await to_assistant(call, now=system_clock.now())
    if plan is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "This call cannot go on with the caller's assistant.")
    return {"plan": plan.model_dump(mode="json")}


def personal_context(profile: UserProfile) -> str:
    """What the model may know once the caller has proven who they are.

    The briefing (calendar, tasks) joins here with P1 and P6.
    """
    lines = ["The caller has entered the correct PIN and is the account owner."]
    if profile.display_name:
        name = " ".join(profile.display_name.split())[:80]
        lines.append(f"Their name is {name}.")
    if profile.timezone:
        lines.append(f"Their time zone is {profile.timezone[:64]}.")
    return " ".join(lines)
