"""Calling models through LiteLLM, with an ordered fallback chain.

LiteLLM gives one `acompletion()` call for OpenAI, Anthropic, Gemini, Bedrock,
Ollama and many more providers, so switching a tenant's model is config, not code.

MOCK_LLM=true passes LiteLLM's `mock_response`, so the full pipeline (token
counting, cost lookup, response objects) runs without any provider key.
Models listed in MOCK_FAIL_MODELS raise as if the provider were down, which
makes the fallback path easy to demo and test.
"""

import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import litellm

from app.config import get_settings

litellm.suppress_debug_info = True
litellm.telemetry = False
logging.getLogger("LiteLLM").setLevel(logging.WARNING)


@dataclass
class LLMResult:
    content: str
    model_used: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    latency_ms: int
    fallback_used: bool
    attempts: list[str] = field(default_factory=list)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class LLMUnavailableError(Exception):
    def __init__(self, errors: list[str]):
        super().__init__("All models failed: " + " | ".join(errors))
        self.errors = errors


class MockProviderDownError(Exception):
    pass


def _mock_answer(model: str, messages: list[dict]) -> str:
    question = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
    system = next((m["content"] for m in messages if m["role"] == "system"), "")
    q = " ".join(question.split())[:300].rstrip("?.! ")
    parts = [f"Mock answer from {model}."]
    if system:
        context = " ".join(system.split("\n", 1)[-1].split())[:400]
        parts.append(f"According to the context: {context}")
    parts.append(f"Regarding {q}: this is a deterministic placeholder; set MOCK_LLM=false to call a real model.")
    return " ".join(parts)


def estimate_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    """USD cost from LiteLLM's price map; 0 for models it has no price for."""
    try:
        prompt_cost, completion_cost = litellm.cost_per_token(
            model=model, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens
        )
        return float(prompt_cost + completion_cost)
    except Exception:
        return 0.0


def estimate_tokens(model: str, messages: list[dict], max_tokens: int | None) -> int:
    """Upper-bound guess used to reserve budget before a call."""
    try:
        prompt = litellm.token_counter(model=model, messages=messages)
    except Exception:
        prompt = sum(len(m["content"]) for m in messages) // 3 + 8
    return prompt + (max_tokens or get_settings().budget_reserve_completion_tokens)


def _kwargs(candidate: str, messages: list[dict], temperature: float | None,
            max_tokens: int | None) -> dict:
    s = get_settings()
    kwargs: dict = {
        "model": candidate,
        "messages": messages,
        "timeout": s.llm_timeout_seconds,
        "num_retries": 0,  # we handle failover ourselves, across models
    }
    if temperature is not None:
        kwargs["temperature"] = temperature
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
    if s.mock_llm:
        if candidate in s.mock_fail_model_list:
            raise MockProviderDownError(f"{candidate} is unavailable (simulated outage)")
        kwargs["mock_response"] = _mock_answer(candidate, messages)
    return kwargs


def _result(candidate: str, requested: str, messages: list[dict], content: str, usage,
            started: float, errors: list[str]) -> LLMResult:
    prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
    completion_tokens = getattr(usage, "completion_tokens", 0) or 0
    if get_settings().mock_llm or not usage:
        # Mock usage numbers are placeholders (and some streams omit usage): count instead.
        prompt_tokens = litellm.token_counter(model=candidate, messages=messages)
        completion_tokens = litellm.token_counter(model=candidate, text=content)
    return LLMResult(
        content=content,
        model_used=candidate,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cost_usd=estimate_cost(candidate, prompt_tokens, completion_tokens),
        latency_ms=int((time.perf_counter() - started) * 1000),
        fallback_used=candidate != requested,
        attempts=errors,
    )


def _chain(model: str, fallbacks: list[str] | None) -> list[str]:
    return [model] + [m for m in (fallbacks or []) if m != model]


def _fail(errors: list[str], candidate: str, exc: Exception) -> None:
    errors.append(f"{candidate}: {type(exc).__name__}: {str(exc)[:200]}")


async def chat(
    model: str,
    messages: list[dict],
    *,
    fallbacks: list[str] | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> LLMResult:
    errors: list[str] = []
    started = time.perf_counter()
    for candidate in _chain(model, fallbacks):
        try:
            resp = await litellm.acompletion(**_kwargs(candidate, messages, temperature, max_tokens))
        except Exception as exc:  # provider errors, timeouts, bad model names
            _fail(errors, candidate, exc)
            continue
        content = resp.choices[0].message.content or ""
        return _result(candidate, model, messages, content, getattr(resp, "usage", None),
                       started, errors)
    raise LLMUnavailableError(errors)


async def chat_stream(
    model: str,
    messages: list[dict],
    *,
    fallbacks: list[str] | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> AsyncIterator[tuple[str, str | LLMResult]]:
    """Yields ("model", name) once, then ("delta", text) pieces, then ("done", LLMResult).

    Failover only happens *before* the first piece of text: once the client has
    started receiving one model's answer we cannot switch to another mid-sentence.
    Raises LLMUnavailableError (before yielding anything) if every model fails.
    """
    errors: list[str] = []
    started = time.perf_counter()
    for candidate in _chain(model, fallbacks):
        try:
            kwargs = _kwargs(candidate, messages, temperature, max_tokens)
            stream = await litellm.acompletion(
                **kwargs, stream=True, stream_options={"include_usage": True}
            )
            chunks = stream.__aiter__()
            first = await chunks.__anext__()
        except StopAsyncIteration:
            _fail(errors, candidate, RuntimeError("empty stream"))
            continue
        except Exception as exc:
            _fail(errors, candidate, exc)
            continue

        yield "model", candidate
        parts: list[str] = []
        usage = None
        chunk = first
        while True:
            if chunk.choices and chunk.choices[0].delta.content:
                text = chunk.choices[0].delta.content
                parts.append(text)
                yield "delta", text
            if getattr(chunk, "usage", None) and chunk.usage.completion_tokens:
                usage = chunk.usage
            try:
                chunk = await chunks.__anext__()
            except StopAsyncIteration:
                break
        yield "done", _result(candidate, model, messages, "".join(parts), usage, started, errors)
        return

    raise LLMUnavailableError(errors)
