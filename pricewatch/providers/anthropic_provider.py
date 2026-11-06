from __future__ import annotations

import os
import threading

from . import ProviderError, ProviderTimeout


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, model: str | None = None):
        try:
            import anthropic
        except ImportError as e:  # pragma: no cover
            raise ProviderError("pip install anthropic") from e
        if not os.environ.get("ANTHROPIC_API_KEY"):
            raise ProviderError("ANTHROPIC_API_KEY not set")
        self.client = anthropic.Anthropic()
        self.model = model or os.environ.get("PRICEWATCH_MODEL", "claude-haiku-4-5")
        self._tl = threading.local()

    def complete(self, system: str, user: str, *, metadata: dict, timeout: float = 30.0) -> str:
        assert "source_url" in metadata
        import anthropic
        try:
            r = self.client.messages.create(
                model=self.model, max_tokens=512, temperature=0, system=system, timeout=timeout,
                messages=[{"role": "user", "content": user}],
            )
        except anthropic.APITimeoutError as e:
            raise ProviderTimeout(str(e)) from e
        except anthropic.AnthropicError as e:
            raise ProviderError(str(e)) from e
        u = getattr(r, "usage", None)
        self._tl.usage = {"input_tokens": getattr(u, "input_tokens", 0) or 0,
                          "output_tokens": getattr(u, "output_tokens", 0) or 0}
        return "".join(getattr(b, "text", "") for b in r.content)

    @property
    def last_usage(self) -> dict:
        return getattr(self._tl, "usage", {})
