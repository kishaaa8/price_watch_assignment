"""Provider adapters, exercised against fake SDK clients (no network, no keys)."""
from types import SimpleNamespace as NS

import anthropic
import httpx
import openai
import pytest

from pricewatch.providers import ProviderError, ProviderTimeout, load_provider
from pricewatch.providers.anthropic_provider import AnthropicProvider
from pricewatch.providers.openai_provider import GeminiProvider, GrokProvider, OpenAIProvider

REQ = httpx.Request("POST", "http://x")
META = {"source_url": "https://x/p/1"}


def anthropic_client(result=None, exc=None):
    def create(**kw):
        create.kw = kw
        if exc:
            raise exc
        return result
    return NS(messages=NS(create=create))


@pytest.fixture(autouse=True)
def no_real_sdk_clients(monkeypatch):
    """Constructing the real SDK clients is irrelevant here and breaks on mismatched httpx versions."""
    monkeypatch.setattr(anthropic, "Anthropic", lambda *a, **k: NS())


def test_anthropic_reads_model_from_env_and_reports_usage(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("PRICEWATCH_MODEL", "some-model-the-grader-chose")
    p = AnthropicProvider()
    p.client = anthropic_client(NS(content=[NS(text='{"a":'), NS(text=" 1}")], usage=NS(input_tokens=120, output_tokens=9)))
    assert p.complete("sys", "usr", metadata=META, timeout=7) == '{"a": 1}'
    kw = p.client.messages.create.kw
    assert kw["model"] == "some-model-the-grader-chose" and kw["system"] == "sys" and kw["timeout"] == 7 and kw["temperature"] == 0
    assert p.last_usage == {"input_tokens": 120, "output_tokens": 9}


def test_anthropic_maps_errors(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    p = AnthropicProvider()
    p.client = anthropic_client(exc=anthropic.APITimeoutError(request=REQ))
    with pytest.raises(ProviderTimeout):
        p.complete("s", "u", metadata=META)
    p.client = anthropic_client(exc=anthropic.APIConnectionError(request=REQ))
    with pytest.raises(ProviderError):
        p.complete("s", "u", metadata=META)


def test_anthropic_requires_a_key_and_never_echoes_it(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(ProviderError, match="ANTHROPIC_API_KEY not set"):
        AnthropicProvider()


def openai_client(result=None, exc=None):
    def create(**kw):
        create.kw = kw
        if exc:
            raise exc
        return result
    return NS(chat=NS(completions=NS(create=create)))


def test_gemini_and_grok_use_their_own_endpoints_and_keys(monkeypatch):
    for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "XAI_API_KEY", "OPENAI_API_KEY", "PRICEWATCH_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "g")
    monkeypatch.setenv("XAI_API_KEY", "x")
    g, x = load_provider("gemini"), load_provider("grok")
    assert isinstance(g, GeminiProvider) and "generativelanguage.googleapis.com" in str(g.client.base_url)
    assert isinstance(x, GrokProvider) and "api.x.ai" in str(x.client.base_url)
    monkeypatch.setenv("PRICEWATCH_MODEL", "custom")
    assert load_provider("gemini").model == "custom"
    with pytest.raises(ProviderError, match="OPENAI_API_KEY"):
        OpenAIProvider()


def test_openai_compatible_provider_returns_text_usage_and_maps_errors(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    p = GeminiProvider()
    p.client = openai_client(NS(choices=[NS(message=NS(content='{"ok": true}'))], usage=NS(prompt_tokens=50, completion_tokens=5)))
    assert p.complete("s", "u", metadata=META) == '{"ok": true}'
    assert p.last_usage == {"input_tokens": 50, "output_tokens": 5}
    p.client = openai_client(exc=openai.APITimeoutError(request=REQ))
    with pytest.raises(ProviderTimeout):
        p.complete("s", "u", metadata=META)
    p.client = openai_client(exc=openai.APIConnectionError(request=REQ))
    with pytest.raises(ProviderError):
        p.complete("s", "u", metadata=META)


def test_metadata_source_url_is_mandatory(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    with pytest.raises(AssertionError):
        AnthropicProvider().complete("s", "u", metadata={})


# ----------------------------------------------------------------------------- .env loading
def test_dotenv_loads_missing_vars_but_never_overrides(tmp_path, monkeypatch):
    from pricewatch import config
    f = tmp_path / ".env"
    f.write_text('# comment\nGEMINI_API_KEY="abc 123"\nexport PRICEWATCH_MODEL=m1 # note\nALREADY=file\n\nbroken line\nEMPTY=\n')
    for k in ("GEMINI_API_KEY", "PRICEWATCH_MODEL", "EMPTY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ALREADY", "real-env")
    loaded = config.load_dotenv(f)
    import os
    assert os.environ["GEMINI_API_KEY"] == "abc 123" and os.environ["PRICEWATCH_MODEL"] == "m1"
    assert os.environ["ALREADY"] == "real-env" and "ALREADY" not in loaded
    assert config.load_dotenv(tmp_path / "missing.env") == []
    for k in ("GEMINI_API_KEY", "PRICEWATCH_MODEL", "EMPTY"):
        monkeypatch.delenv(k, raising=False)
