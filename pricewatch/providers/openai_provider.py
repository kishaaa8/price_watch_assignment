from __future__ import annotations

import os
import threading

from . import ProviderError, ProviderTimeout


class OpenAIProvider:
    """OpenAI chat completions. Subclasses point the same client at another OpenAI-compatible API
    by overriding `name`, `base_url`, `key_envs` and `default_model`."""

    name = "openai"
    base_url: str | None = None
    key_envs: tuple[str, ...] = ("OPENAI_API_KEY",)
    default_model = "gpt-4o-mini"

    def __init__(self, model: str | None = None):
        try:
            from openai import OpenAI
        except ImportError as e:  # pragma: no cover
            raise ProviderError("pip install openai") from e
        key = next((os.environ[k] for k in self.key_envs if os.environ.get(k)), None)
        if not key:
            raise ProviderError(f"{' or '.join(self.key_envs)} not set")
        # max_retries=0: complete_with_retry owns retrying, and SDK retries would silently multiply our waits
        self.client = OpenAI(api_key=key, base_url=self.base_url, max_retries=0)
        self.model = model or os.environ.get("PRICEWATCH_MODEL", self.default_model)
        self._tl = threading.local()  # usage of the calling thread's last call; the harness runs threads

    def complete(self, system: str, user: str, *, metadata: dict, timeout: float = 30.0) -> str:
        assert "source_url" in metadata
        import openai
        try:
            r = self.client.chat.completions.create(
                model=self.model, timeout=timeout, temperature=0,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            )
        except openai.APITimeoutError as e:
            raise ProviderTimeout(str(e)) from e
        except openai.OpenAIError as e:
            raise ProviderError(str(e)) from e
        u = getattr(r, "usage", None)
        self._tl.usage = {"input_tokens": getattr(u, "prompt_tokens", 0) or 0,
                          "output_tokens": getattr(u, "completion_tokens", 0) or 0}
        return r.choices[0].message.content or ""

    @property
    def last_usage(self) -> dict:
        return getattr(self._tl, "usage", {})


class GeminiProvider(OpenAIProvider):
    """Google Gemini through its OpenAI-compatible endpoint (free tier via Google AI Studio keys)."""

    name = "gemini"
    base_url = "https://generativelanguage.googleapis.com/v1beta/openai/"
    key_envs = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
    default_model = "gemini-2.5-flash"


class GrokProvider(OpenAIProvider):
    """xAI Grok through its OpenAI-compatible endpoint."""

    name = "grok"
    base_url = "https://api.x.ai/v1"
    key_envs = ("XAI_API_KEY",)
    default_model = "grok-3-mini"
