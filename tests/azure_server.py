"""Answers like Azure's v1 chat completions. Each deployment has a fault of its own."""

from __future__ import annotations

import json
from typing import Any

from aiohttp import web

KEY = "azure-secret-key"


def _refuse(status: int, code: str, message: str, **headers: str) -> web.Response:
    return web.json_response({"error": {"code": code, "message": message}}, status=status, headers=headers)


class FakeAzure:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    async def chat(self, request: web.Request) -> web.StreamResponse:
        body = await request.json()
        self.requests.append(body)
        model = body["model"]
        assert "max_tokens" not in body and "authorization" not in request.headers
        if request.headers.get("api-key") != KEY:
            return _refuse(401, "401", f"Access denied for {request.headers.get('api-key')}")
        if model == "missing":
            return _refuse(404, "DeploymentNotFound", "The API deployment for this resource does not exist.")
        if model == "busy":
            return _refuse(429, "429", "Rate limit exceeded", **{"Retry-After": "17"})
        if model == "filtered":
            return _refuse(400, "content_filter", "Filtered by Azure OpenAI's content management policy.")
        if model == "picky" and "temperature" in body:
            return _refuse(400, "unsupported_value", "Unsupported value: 'temperature' does not support 0.2")
        if model in ("picky", "gpt-5-mini") and body.get("reasoning_effort") == "none":
            return _refuse(
                400, "unsupported_value",
                "Unsupported value: 'reasoning_effort' does not support 'none'. Supported values are: 'minimal', 'low'.",
            )
        usage = {"prompt_tokens": 1000, "completion_tokens": 100}
        call = {"id": "c1", "function": {"name": body["tools"][0]["function"]["name"]}} if body.get("tools") else None
        arguments = '{"text": "call Ravi", "when": "after three minutes"}'
        if not body["stream"]:
            message: dict[str, Any] = {"content": '{"ok": true}' if "response_format" in body else "Hello there."}
            if call:
                message = {"content": None, "tool_calls": [{**call, "function": {**call["function"], "arguments": arguments}}]}
            choice = {"message": message, "finish_reason": "stop"}
            if model == "filtered-answer":
                choice = {"message": {"content": ""}, "finish_reason": "content_filter"}
            return web.json_response({"choices": [choice], "usage": usage, "model": "gpt-5.6-luna-2026"})

        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)

        async def send(chunk: dict[str, Any]) -> None:
            await response.write(f"data: {json.dumps(chunk)}\n\n".encode())

        await send({"choices": [], "prompt_filter_results": []})
        if model == "broken":
            await send({"error": {"code": "server_error", "message": "oops"}})
        elif model == "filtered-answer":
            await send({"choices": [{"delta": {}, "finish_reason": "content_filter"}]})
        elif call:
            await send({"choices": [{"delta": {"tool_calls": [{"index": 0, **call}]}}]})
            for part in (arguments[:20], arguments[20:]):
                await send({"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": part}}]}}]})
            await send({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
        else:
            for word in ("Hello ", "there."):
                await send({"choices": [{"delta": {"content": word}}]})
            await send({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        await send({"choices": [], "usage": usage})
        await response.write(b"data: [DONE]\n\n")
        return response

    async def start(self) -> tuple[web.AppRunner, str]:
        app = web.Application()
        app.router.add_post("/openai/v1/chat/completions", self.chat)
        runner = web.AppRunner(app, shutdown_timeout=0.2)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        return runner, f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/openai/v1"
