"""Compare language models on the conversations our agents have (ARCHITECTURE §13).

Asks every model the same things (``bench/llm_cases.py``), one request at a time, the way
the engine asks: streamed, with tools. It **costs money**, so it needs a cap.

    python -m bench.llm_compare --max-usd 0.50 \\
        --model groq:openai/gpt-oss-120b --key groq=env:GROQ_API_KEY \\
        --model azure:gpt-5.6-luna --key azure=file:/run/secrets/azure \\
        --azure-endpoint https://example.openai.azure.com --price azure:gpt-5.6-luna=0.25,2

Keys are read only from what ``--key`` names and are never printed. A model without a
known price is counted at its provider's highest; ``--price`` sets it, in USD per million
tokens in and out. Reported per model: time to the first token or tool call (median, p95),
time to the whole reply, replies with the right tool and arguments, in the right language,
and with nothing wrong in them, and their length.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import core.providers  # noqa: F401 - registers the adapters
from bench.live_latency import HARD_CAP_USD, Budget, OverBudget, Refused, _Redact
from bench.llm_cases import CASES, Case, wrong_language
from core.config.enums import Modality
from core.config.schemas import ProviderLink
from core.providers import registry
from core.providers.base import LLMProvider, Message, Pricing, ProviderError, ToolCall, Usage
from core.providers.llm import azure
from core.providers.registry import DictCredentialResolver

MAX_TOKENS = 250
TEMPERATURE = 0.4
TIMEOUT_S = 30.0
#: UTF-8 bytes per token, deliberately low, so that the cap holds.
_BYTES_PER_TOKEN = 2.5


@dataclass
class Answer:
    case: str
    text: str = ""
    tools: list[ToolCall] = field(default_factory=list)
    first_ms: float | None = None
    total_ms: float = 0.0
    error: str | None = None
    #: None: the case is not about it.
    tool_right: bool | None = None
    arguments_right: bool | None = None
    language_right: bool | None = None
    wrong: list[str] = field(default_factory=list)


def judge(case: Case, answer: Answer) -> None:
    """Fill in what is right and wrong. Silence is wrong, and so is a tool nobody needed."""
    called = [call.name for call in answer.tools]
    if case.tools:
        answer.tool_right = called == ([case.tool] if case.tool else [])
        if not answer.tool_right:
            answer.wrong.append(f"called {', '.join(called) or 'no tool'}, not {case.tool or 'none'}")
    if case.tool:
        given = answer.tools[0].arguments if answer.tool_right else {}
        bad = [
            name for name, pattern in case.arguments.items()
            if not re.search(pattern, str(given.get(name, "")), re.I)
        ]
        answer.arguments_right = not bad
        if answer.tool_right and bad:
            answer.wrong.append(f"wrong {', '.join(bad)}")
    text = answer.text.strip()
    if text:
        problem = wrong_language(text, case.language)
        answer.language_right = problem is None
        answer.wrong += [p for p in (problem, *(check(text) for check in case.checks)) if p]
        if (words := len(text.split())) > case.max_words:
            answer.wrong.append(f"{words} words")
    elif not answer.tools:
        answer.wrong.append("said nothing")


async def ask(model: LLMProvider, pricing: Pricing, case: Case, budget: Budget) -> Answer:
    messages = case.messages()
    sent = json.dumps([[m.content for m in messages], case.tools], ensure_ascii=False).encode()
    bound = pricing.cost(Usage(prompt_tokens=int(len(sent) / _BYTES_PER_TOKEN) + 50, completion_tokens=MAX_TOKENS))
    answer = Answer(case.name)
    with budget.reserve(bound):
        started = time.perf_counter()
        try:
            async with asyncio.timeout(TIMEOUT_S):
                async for delta in model.stream(
                    messages, temperature=TEMPERATURE, max_tokens=MAX_TOKENS, tools=list(case.tools) or None
                ):
                    if answer.first_ms is None and (delta.text or delta.tool_call):
                        answer.first_ms = (time.perf_counter() - started) * 1000
                    answer.text += delta.text
                    if delta.tool_call:
                        answer.tools.append(delta.tool_call)
        except TimeoutError:
            answer.error = f"no full reply within {TIMEOUT_S:g} s"
        except ProviderError as exc:
            answer.error = str(exc)
        answer.total_ms = (time.perf_counter() - started) * 1000
    used = None if answer.error else getattr(model, "last_usage", None)
    # Without a count from the provider, the most it can have been.
    budget.spent_usd += pricing.cost(used) if used and used.total_tokens else bound
    if not answer.error:
        judge(case, answer)
    return answer


def _p95(values: list[float]) -> float | None:
    return sorted(values)[math.ceil(0.95 * len(values)) - 1] if values else None


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def summary(answers: list[Answer]) -> dict[str, Any]:
    done = [a for a in answers if not a.error]
    first = [a.first_ms for a in done if a.first_ms is not None]
    total = [a.total_ms for a in done]
    words = [float(len(a.text.split())) for a in done if a.text.strip()]

    def share(name: str) -> str | None:
        marks = [getattr(a, name) for a in done if getattr(a, name) is not None]
        return f"{sum(marks)}/{len(marks)}" if marks else None

    return {
        "asked": len(answers),
        "errors": len(answers) - len(done),
        "first_token_ms": {"median": _median(first), "p95": _p95(first)},
        "full_reply_ms": {"median": _median(total), "p95": _p95(total)},
        "right_tool": share("tool_right"),
        "right_arguments": share("arguments_right"),
        "right_language": share("language_right"),
        "nothing_wrong": f"{sum(not a.wrong for a in done)}/{len(done)}",
        "words": {"median": _median(words), "p95": _p95(words)},
    }


async def compare(
    models: dict[str, tuple[LLMProvider, Pricing]], budget: Budget, *, repeat: int, cases: tuple[Case, ...] = CASES
) -> dict[str, Any]:
    """One request at a time, the models taking turns, so that all meet the same network."""
    answers: dict[str, list[Answer]] = {name: [] for name in models}
    stopped = False
    try:
        # A call finds the connection open and knows what the model refuses.
        for model, pricing in models.values():
            await ask(model, pricing, Case("warm-up", "Answer with one word.", ("Hello?",), "english"), budget)
        for _ in range(repeat):
            for case in cases:
                for name, (model, pricing) in models.items():
                    answers[name].append(await ask(model, pricing, case, budget))
    except OverBudget:
        stopped = True
    return {
        "stopped_by_cap": stopped,
        "spent_usd": round(budget.spent_usd, 5),
        "cap_usd": budget.cap_usd,
        "models": {name: summary(found) for name, found in answers.items()},
        "answers": {
            name: [
                {
                    "case": a.case, "text": a.text, "error": a.error, "wrong": a.wrong, "first_ms": a.first_ms,
                    "total_ms": a.total_ms, "tools": [{"name": t.name, "arguments": t.arguments} for t in a.tools],
                }
                for a in found
            ]
            for name, found in answers.items()
        },
    }


def show(result: dict[str, Any], *, replies: bool) -> None:
    def ms(value: float | None) -> str:
        return "-" if value is None else f"{value:.0f}"

    head = ("first ms", "p95", "full ms", "p95", "tool", "args", "lang", "all right", "words", "errors")
    print("".join(f"{title:>10}" for title in head))
    for name, s in result["models"].items():
        cells = (
            ms(s["first_token_ms"]["median"]), ms(s["first_token_ms"]["p95"]), ms(s["full_reply_ms"]["median"]),
            ms(s["full_reply_ms"]["p95"]), s["right_tool"] or "-", s["right_arguments"] or "-",
            s["right_language"] or "-", s["nothing_wrong"], ms(s["words"]["median"]), str(s["errors"]),
        )
        print(f"{name}\n" + "".join(f"{cell:>10}" for cell in cells))
    for name, answers in result["answers"].items():
        for a in answers:
            if replies or a["wrong"] or a["error"]:
                said = a["error"] or a["text"] or json.dumps(a["tools"], ensure_ascii=False)
                print(f"\n{name} · {a['case']}: {'; '.join(a['wrong']) or ('failed' if a['error'] else 'ok')}\n  {said}")
    print(f"\nspent at most ${result['spent_usd']} of ${result['cap_usd']:g}")
    if result["stopped_by_cap"]:
        print("stopped early: the spending cap was reached")


# --------------------------------------------------------------------------- #
#  Command line
# --------------------------------------------------------------------------- #


def read_key(source: str) -> str:
    """``env:NAME`` or ``file:/path``. Errors name the place, never what is in it."""
    kind, _, where = source.partition(":")
    if kind == "env" and where:
        key = os.environ.get(where, "")
    elif kind == "file" and where:
        try:
            key = Path(where).read_text()
        except (OSError, UnicodeDecodeError):
            raise Refused(f"cannot read the key file {where}") from None
    else:
        # It may be the key itself.
        raise Refused("--key takes PROVIDER=env:NAME or PROVIDER=file:/path, not the key")
    if not (key := key.strip()):
        raise Refused(f"no key in {kind}:{where}")
    return key


def _pair(text: str) -> tuple[str, str]:
    name, _, value = text.partition("=")
    return name.strip(), value.strip()


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="bench.llm_compare", description=__doc__.split("\n")[0])
    p.add_argument("--model", action="append", default=[], metavar="PROVIDER:MODEL", help="repeat for each")
    p.add_argument("--key", action="append", default=[], metavar="PROVIDER=env:NAME|file:PATH")
    p.add_argument("--azure-endpoint", help="of the resource, as copied from the portal")
    p.add_argument("--price", action="append", default=[], metavar="PROVIDER:MODEL=IN,OUT", help="USD per 1M tokens")
    p.add_argument("--max-usd", type=float, help="stop before spending more than this")
    p.add_argument("--repeat", type=int, default=3, help="times each conversation is asked")
    p.add_argument("--show-replies", action="store_true", help="also those with nothing wrong")
    p.add_argument("--out", type=Path, help="write everything as JSON")
    return p


def _models(args: argparse.Namespace, keys: dict[str, str]) -> dict[str, tuple[LLMProvider, Pricing]]:
    options = {}
    if "azure" in keys:
        try:
            options = {registry.key_id("azure", Modality.LLM): {"endpoint": azure.base_of(args.azure_endpoint or "")}}
        except ValueError as exc:
            raise Refused(f"--azure-endpoint: {exc}") from None
    resolver = DictCredentialResolver(
        {registry.key_id(p, Modality.LLM): key for p, key in keys.items()}, options
    )
    prices = {}
    for text in args.price:
        name, value = _pair(text)
        try:
            into, out = (float(part) for part in value.split(","))
        except ValueError:
            into = out = math.nan
        if not (0 < into < math.inf and 0 < out < math.inf):
            raise Refused("--price takes PROVIDER:MODEL=IN,OUT, in USD per million tokens")
        prices[name] = Pricing(per_1m_input_tokens=into, per_1m_output_tokens=out)
    if unknown := set(prices) - set(args.model):
        raise Refused(f"--price for a model that is not compared: {', '.join(sorted(unknown))}")
    found: dict[str, tuple[LLMProvider, Pricing]] = {}
    for name in args.model:
        provider, _, model = name.partition(":")
        if not model or not registry.is_registered(Modality.LLM, provider):
            raise Refused(f"--model {name}: not PROVIDER:MODEL with a provider we have")
        if provider.lower() not in keys:
            raise Refused(f"no --key for {provider}")
        info = registry.get_class(Modality.LLM, provider).info
        # A price we only guess must be a high one: the provider's dearest.
        known = prices.get(name) or info.pricing.get(model) or max(
            info.pricing.values(), key=lambda p: p.per_1m_output_tokens, default=Pricing()
        )
        if known.per_1m_output_tokens <= 0:
            raise Refused(f"no price is known for {name}: give --price")
        found[name] = (registry.build(Modality.LLM, ProviderLink(provider=provider, model=model), resolver), known)
    return found


async def run(args: argparse.Namespace) -> dict[str, Any]:
    if not args.model:
        raise Refused("name at least one --model")
    if args.repeat < 1:
        raise Refused("--repeat must be at least 1")
    if args.max_usd is None or not 0 < args.max_usd <= HARD_CAP_USD:
        raise Refused(f"this costs money: pass --max-usd, above 0 and at most {HARD_CAP_USD:g}")
    keys = {}
    for text in args.key:
        provider, source = _pair(text)
        keys[provider.lower()] = read_key(source)
    redact = _Redact(list(keys.values()))
    for handler in logging.getLogger().handlers:
        handler.addFilter(redact)
    models = _models(args, keys)
    try:
        result = await compare(models, Budget(args.max_usd), repeat=args.repeat)
    finally:
        for model, _ in models.values():
            await model.aclose()
    # A provider's error may quote the key it was sent.
    return json.loads(redact.clean(json.dumps(result, ensure_ascii=False)))


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    try:
        result = asyncio.run(run(args))
    except Refused as exc:
        print(f"not run: {exc}", file=sys.stderr)
        return 2
    show(result, replies=args.show_replies)
    if args.out:
        args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
