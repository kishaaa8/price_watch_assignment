"""The eval harness must survive everything the grader's fault-injecting provider can do."""
import json
import time
from pathlib import Path

import pytest

from pricewatch import evaluate, label_audit, providers
from pricewatch.agents import llm_extractor as L
from pricewatch.providers import ProviderError, ProviderTimeout

PAGE = "<html lang='en'><body><h1>{n}</h1><div class='big'>${p}.00</div><div>In stock</div></body></html>"
IDS = ["a-1", "a-2", "b-1", "b-2", "b-3"]


@pytest.fixture(autouse=True)
def fresh_rate_gate():
    providers._gate.clear()  # the cooldown is shared module state; keep tests independent
    yield
    providers._gate.clear()


@pytest.fixture
def dataset(tmp_path):
    snaps = tmp_path / "snaps"
    snaps.mkdir()
    rows = []
    for i, sid in enumerate(IDS):
        (snaps / f"{sid}.html").write_text(PAGE.format(n=sid, p=10 + i), encoding="utf-8")
        rows.append({"id": sid, "store": sid[0], "file": f"{sid}.html", "url": f"https://x.example/p/{sid}",
                     "expected": {"name": sid, "price_cents": (10 + i) * 100, "currency": "USD",
                                  "availability": "in_stock", "pack_size": 1}})
    labels = tmp_path / "labels.json"
    labels.write_text(json.dumps(rows), encoding="utf-8")
    return snaps, labels, rows


class Oracle:
    """Answers correctly from the labels. `faults` maps snapshot id -> how to misbehave."""
    name = "oracle"
    model = "oracle-1"

    def __init__(self, rows, faults=None):
        self.by_url = {r["url"]: r["expected"] for r in rows}
        self.faults = faults or {}
        self.calls = 0

    def complete(self, system, user, *, metadata, timeout=30.0):
        self.calls += 1
        url = metadata["source_url"]
        fault = self.faults.get(url.rsplit("/", 1)[1])
        if fault == "timeout":
            raise ProviderTimeout("slow")
        if fault == "junk":
            return "Sure! I could not find it."
        if fault == "crash":
            raise RuntimeError("boom")
        if fault == "error":
            raise ProviderError("invalid api key")
        if fault == "hang":
            time.sleep(60)
        body = json.dumps({**self.by_url[url], "compare_at_cents": None})
        return f"```json\n{body}\n```" if fault == "fenced" else body


def run(provider, dataset, tmp_path, **kw):
    snaps, labels, _ = dataset
    return evaluate.run(provider, snaps, labels, tmp_path / "out", cache_dir=tmp_path / "cache", **kw)


REQUIRED = {"provider", "model", "n", "overall", "per_store", "errors", "cost", "latency_ms", "baseline"}


def test_clean_run_has_the_required_schema(dataset, tmp_path):
    rep = run(Oracle(dataset[2]), dataset, tmp_path)
    assert REQUIRED <= rep.keys()
    assert rep["n"] == 5 and rep["overall"] == {"price_exact": 1.0, "currency": 1.0, "availability": 1.0, "pack_size": 1.0}
    assert rep["per_store"]["a"]["n"] == 2 and rep["per_store"]["b"]["n"] == 3
    assert rep["errors"] == {"timeout": 0, "malformed_output": 0, "provider_error": 0}
    assert rep["baseline"] == {"price_exact": 0.0}  # no adapter for stores "a" / "b"
    assert set(rep["cost"]) >= {"input_tokens", "output_tokens", "usd_estimate"} and rep["cost"]["input_tokens"] > 0
    assert set(rep["latency_ms"]) == {"p50", "p95"}
    for name in ("report.json", "label_issues.json"):
        assert (tmp_path / "out" / name).exists()
    assert json.loads((tmp_path / "out" / "report.json").read_text())["n"] == 5


def test_every_kind_of_fault_is_counted_and_scored_as_wrong(dataset, tmp_path):
    faults = {"a-1": "timeout", "a-2": "junk", "b-1": "crash", "b-2": "error", "b-3": "fenced"}
    rep = run(Oracle(dataset[2], faults), dataset, tmp_path)
    assert rep["errors"] == {"timeout": 1, "malformed_output": 1, "provider_error": 2}
    assert rep["n"] == 5
    assert rep["overall"]["price_exact"] == 0.2  # only the fenced reply (b-3) was usable: 1 of 5
    assert rep["overall"]["currency"] == 0.2 and rep["overall"]["availability"] == 0.2
    assert rep["per_store"]["a"]["price_exact"] == 0.0 and rep["per_store"]["b"]["price_exact"] == round(1 / 3, 4)


def test_hanging_provider_cannot_stall_the_run(dataset, tmp_path):
    t0 = time.time()
    rep = run(Oracle(dataset[2], {"a-1": "hang", "a-2": "hang"}), dataset, tmp_path, deadline_s=1.5, workers=4)
    assert time.time() - t0 < 10
    assert rep["errors"]["timeout"] == 2 and rep["overall"]["price_exact"] == 0.6


def test_results_are_cached_and_failures_are_not(dataset, tmp_path):
    p = Oracle(dataset[2], {"a-1": "timeout", "a-2": "junk"})
    run(p, dataset, tmp_path)
    assert p.calls == 5
    p2 = Oracle(dataset[2], {"a-1": "timeout", "a-2": "junk"})
    rep = run(p2, dataset, tmp_path)
    assert p2.calls == 2  # only the two failures are asked again
    assert rep["overall"]["price_exact"] == 0.6 and rep["cache_hits"] == 3
    p3 = Oracle(dataset[2])  # provider recovers: the failures are retried and now succeed
    assert run(p3, dataset, tmp_path)["overall"]["price_exact"] == 1.0 and p3.calls == 2


def test_empty_label_file_does_not_crash(tmp_path):
    (tmp_path / "labels.json").write_text("[]")
    rep = evaluate.run(Oracle([]), tmp_path, tmp_path / "labels.json", tmp_path / "out", cache_dir=tmp_path / "c")
    assert rep["n"] == 0 and rep["latency_ms"] == {"p50": 0, "p95": 0}


# ----------------------------------------------------------------------------- retry
class Flaky:
    name, model = "flaky", "m"

    def __init__(self, failures, exc=ProviderError):
        self.failures, self.exc, self.calls = failures, exc, 0

    def complete(self, system, user, *, metadata, timeout=30.0):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.exc("429 Too Many Requests: rate limit exceeded")
        return "{}"


def test_rate_limits_are_retried_with_backoff(monkeypatch):
    naps = []
    monkeypatch.setattr(providers, "_sleep", naps.append)
    f = Flaky(2)
    assert providers.complete_with_retry(f, "s", "u", {"source_url": "x"}) == "{}"
    assert f.calls == 3 and len(naps) == 2 and naps[1] > naps[0] - 1  # backoff grows (jitter aside)


def test_retry_gives_up_and_never_retries_timeouts_or_auth_errors(monkeypatch):
    monkeypatch.setattr(providers, "_sleep", lambda s: None)
    with pytest.raises(ProviderError):
        providers.complete_with_retry(Flaky(99), "s", "u", {"source_url": "x"}, attempts=3)
    t = Flaky(1, ProviderTimeout)
    with pytest.raises(ProviderTimeout):
        providers.complete_with_retry(t, "s", "u", {"source_url": "x"})
    assert t.calls == 1

    class BadKey(Flaky):
        def complete(self, *a, **k):
            self.calls += 1
            raise ProviderError("401 invalid api key")

    b = BadKey(0)
    with pytest.raises(ProviderError):
        providers.complete_with_retry(b, "s", "u", {"source_url": "x"})
    assert b.calls == 1


def test_server_retry_hint_is_honoured(monkeypatch):
    naps = []
    monkeypatch.setattr(providers, "_sleep", naps.append)

    class Hinted(Flaky):
        def complete(self, *a, **k):
            self.calls += 1
            if self.calls == 1:
                raise ProviderError("429 RESOURCE_EXHAUSTED. Please retry in 23.4s.")
            return "{}"

    providers.complete_with_retry(Hinted(0), "s", "u", {"source_url": "x"})
    assert len(naps) == 1 and 23.4 < naps[0] <= 25


def test_daily_quota_is_not_waited_on(monkeypatch):
    monkeypatch.setattr(providers, "_sleep", lambda s: pytest.fail("must not wait for a daily quota"))

    class Daily(Flaky):
        def complete(self, *a, **k):
            self.calls += 1
            raise ProviderError("429 Quota exceeded for metric requests_per_day (PerDay)")

    d = Daily(0)
    with pytest.raises(ProviderError):
        providers.complete_with_retry(d, "s", "u", {"source_url": "x"})
    assert d.calls == 1


def test_one_threads_backoff_pauses_the_next_caller(monkeypatch):
    naps = []
    monkeypatch.setattr(providers, "_sleep", naps.append)
    providers._back_off("flaky", 5.0)            # another thread was told to slow down
    providers.complete_with_retry(Flaky(0), "s", "u", {"source_url": "x"})
    assert len(naps) == 1 and 4 < naps[0] <= 5


def test_min_interval_spaces_calls(monkeypatch):
    naps = []
    monkeypatch.setattr(providers, "_sleep", naps.append)
    monkeypatch.setenv("PRICEWATCH_MIN_INTERVAL", "3")
    providers.complete_with_retry(Flaky(0), "s", "u", {"source_url": "x"})
    providers.complete_with_retry(Flaky(0), "s", "u", {"source_url": "x"})
    assert len(naps) == 1 and 2 < naps[0] <= 3   # the first call is free, the second waits out the interval


# ----------------------------------------------------------------------------- reply parsing
@pytest.mark.parametrize("raw", [
    '{"price_cents": 100}', '```json\n{"price_cents": 100}\n```', 'Here you go: {"price_cents": 100} Hope that helps!',
    '```\n{"price_cents": 100}\n```',
])
def test_parse_response_tolerates_fences_and_prose(raw):
    assert L.parse_response(raw) == {"price_cents": 100}


@pytest.mark.parametrize("raw", ["", "   ", "no json here", "[1, 2]", '{"price_cents": ', "null", None])
def test_parse_response_rejects_non_objects(raw):
    with pytest.raises(L.MalformedOutput):
        L.parse_response(raw)


def test_field_problems_degrade_the_field_not_the_whole_observation():
    o = L.observation_from_response({"name": "X", "price_cents": "12,50", "currency": "euros", "availability": "maybe",
                                     "pack_size": "lots", "compare_at_cents": -5}, "s", "https://x/p/1", "")
    assert o.price_cents is None and o.availability == "unknown" and o.pack_size == 1 and o.compare_at_cents is None
    assert o.name == "X" and o.source == "llm" and len(o.notes) >= 4


def test_valid_reply_is_normalised():
    o = L.observation_from_response({"name": " N ", "price_cents": 12999.0, "currency": "nok", "availability": "in_stock",
                                     "pack_size": 6}, "s", "https://x/p/abc/", "")
    assert (o.product_id, o.name, o.price_cents, o.currency, o.pack_size) == ("abc", "N", 12999, "NOK", 6)


def test_missing_currency_falls_back_on_page_language_for_kr():
    page = "URL: u\nPage language: nb\nPAGE TEXT:\nkr 2 926,00"
    assert L.observation_from_response({"price_cents": 292600}, "s", "https://x/p/1", page).currency == "NOK"


def test_prompt_carries_structured_data_and_survives_long_pages():
    ld = '<script type="application/ld+json">{"@type":"Product","offers":{"price":"19.99","priceCurrency":"EUR"}}</script>'
    filler = "<p>lorem ipsum dolor sit amet</p>" * 3000
    html = f"<html lang='de'><head>{ld}</head><body><h1>T</h1>{filler}<div>Preis: 19,99 €</div></body></html>"
    system, user, meta = L.build_messages("s", "https://x/p/1", html)
    assert '"priceCurrency":"EUR"' in user.replace(" ", "") and "Page language: de" in user
    assert "Preis: 19,99 €" in user  # the price line survives truncation
    assert len(user) < 16000 and meta == {"source_url": "https://x/p/1", "store": "s"}


# ----------------------------------------------------------------------------- label audit
def test_label_audit_finds_exactly_the_contradicted_labels():
    root = Path(__file__).resolve().parent.parent
    rows = json.loads((root / "eval/labels.json").read_text(encoding="utf-8"))
    ids = {i["id"] for i in label_audit.find_issues(rows, root / "eval/snapshots")}
    assert ids == {"nk-003", "nk-008", "nk-014", "nk-022", "nk-031", "bz-047", "bz-052", "bz-058", "bz-066", "bz-073"}
