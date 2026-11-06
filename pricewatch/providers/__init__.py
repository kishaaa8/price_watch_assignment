"""LLM providers behind one tiny interface.

    provider.complete(system, user, metadata={"source_url": ...}, timeout=30) -> str

`metadata["source_url"]` is REQUIRED on every call: test providers use it to decide what to
answer, and logging/caching key off it. Providers raise `ProviderTimeout` or `ProviderError`;
they never return partial output.

Select a provider with `--provider NAME` or `PRICEWATCH_PROVIDER=NAME`. If the env var
`PRICEWATCH_PROVIDER_PATH` points at a Python file exposing `make_provider()`, that file is
loaded instead of the built-ins (used to inject test providers).
"""
from __future__ import annotations

import importlib.util
import os
import random
import re
import threading
import time
from typing import Protocol


class ProviderError(Exception):
    pass


class ProviderTimeout(ProviderError):
    pass


class Provider(Protocol):
    name: str

    def complete(self, system: str, user: str, *, metadata: dict, timeout: float = 30.0) -> str: ...


class EchoProvider:
    """Local stand-in so the pipeline runs without a key. Always answers 'no price found'."""

    name = "echo"

    def complete(self, system: str, user: str, *, metadata: dict, timeout: float = 30.0) -> str:
        assert "source_url" in metadata, "metadata.source_url is required"
        return '{"name": null, "price_cents": null, "currency": null, "availability": "unknown", "pack_size": 1, "compare_at_cents": null}'


_RETRYABLE = re.compile(r"(?i)(429|503|529)|rate.?limit|overload|temporar|try again|resource.?exhausted")
_DAILY = re.compile(r"(?i)per.?day|daily")  # a daily quota will not clear within this run: do not wait on it
_RETRY_HINT = re.compile(r"(?i)retry(?:Delay)?\W{1,6}(?:in\W+)?(\d+(?:\.\d+)?)\s*s")
_sleep = time.sleep  # tests replace this so waits do not actually wait

# One shared "not before" time per provider, so when the API says slow down, ALL threads pause
# together instead of each backing off alone while the others keep hammering it.
_gate_lock = threading.Lock()
_gate: dict[str, float] = {}


def _wait_for_slot(name: str, min_interval: float) -> None:
    with _gate_lock:
        now = time.monotonic()
        start = max(now, _gate.get(name, 0.0))
        _gate[name] = start + min_interval  # reserve the next slot
    if start > now:
        _sleep(start - now)


def _back_off(name: str, delay: float) -> None:
    with _gate_lock:
        _gate[name] = max(_gate.get(name, 0.0), time.monotonic() + delay)


def complete_with_retry(provider: Provider, system: str, user: str, metadata: dict, timeout: float = 30.0,
                        attempts: int = 4) -> str:
    """provider.complete with exponential backoff on rate-limit / overload errors only.

    Timeouts are not retried (a retry would just burn the caller's time budget) and neither are
    other provider errors (auth, bad request) or exhausted daily quotas: those will not fix
    themselves. When the error says how long to wait ("retry in 23s") we wait that long, for all
    threads. PRICEWATCH_MIN_INTERVAL (seconds) spaces calls out up front for strict free tiers.
    """
    min_interval = float(os.environ.get("PRICEWATCH_MIN_INTERVAL", "0") or 0)
    for attempt in range(attempts):
        _wait_for_slot(provider.name, min_interval)
        try:
            return provider.complete(system, user, metadata=metadata, timeout=timeout)
        except ProviderTimeout:
            raise
        except ProviderError as e:
            msg = str(e)
            if attempt == attempts - 1 or not _RETRYABLE.search(msg) or _DAILY.search(msg):
                raise
            hint = _RETRY_HINT.search(msg)
            delay = min(60.0, float(hint.group(1)) + 1.0) if hint else min(30.0, 2.0 * 2 ** attempt) + random.random()
            _back_off(provider.name, delay)
    raise AssertionError("unreachable")  # pragma: no cover


def load_provider(name: str | None = None) -> Provider:
    path = os.environ.get("PRICEWATCH_PROVIDER_PATH")
    if path:
        spec = importlib.util.spec_from_file_location("pw_injected_provider", path)
        mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        return mod.make_provider()
    name = name or os.environ.get("PRICEWATCH_PROVIDER", "echo")
    if name == "echo":
        return EchoProvider()
    if name == "openai":
        from .openai_provider import OpenAIProvider
        return OpenAIProvider()
    if name == "gemini":
        from .openai_provider import GeminiProvider
        return GeminiProvider()
    if name == "grok":
        from .openai_provider import GrokProvider
        return GrokProvider()
    if name == "anthropic":
        from .anthropic_provider import AnthropicProvider
        return AnthropicProvider()
    raise ProviderError(f"unknown provider {name!r}")
