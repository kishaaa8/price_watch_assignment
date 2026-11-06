"""Eval harness for the LLM extractor.

Runs the LLM extractor over every snapshot in a directory, compares with labels.json, and
writes report.json and label_issues.json. The report schema is documented in tasks/ISSUE-3.md.

Design points (each one exists because the grader's provider misbehaves on purpose):
- A snapshot that errors is *wrong*, never skipped, and is counted under `errors`.
- Nothing a provider does (raise, return junk, hang) can abort the run: every snapshot is
  handled in its own try/except on a daemon thread, and a hard deadline marks anything still
  pending as a timeout so the run always finishes inside the caller's time limit.
- Successful, parseable provider replies are cached on disk keyed by (provider, model, prompt,
  url), so re-running costs nothing. Failures are never cached, so they are retried next time.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import queue
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from . import label_audit
from .agents import extractor
from .agents.llm_extractor import MalformedOutput, build_messages, observation_from_response, parse_response
from .http import Client
from .providers import Provider, ProviderTimeout, complete_with_retry

FIELDS = ("price_exact", "currency", "availability", "pack_size")
CALL_TIMEOUT = float(os.environ.get("PRICEWATCH_CALL_TIMEOUT", "20"))  # per provider call; slow free tiers may need more

# USD per million tokens (input, output) at list price. Unknown models cost 0 and are flagged.
# A free tier does not change the list price, so this is "what it would cost", not what you paid.
PRICES = {"gpt-4o-mini": (0.15, 0.60), "gemini-2.5-flash": (0.30, 2.50), "claude-haiku-4-5": (1.0, 5.0)}


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


# --------------------------------------------------------------------------- cache
class DiskCache:
    def __init__(self, directory: Optional[Path]):
        self.dir = directory
        if directory is not None:
            try:
                directory.mkdir(parents=True, exist_ok=True)
            except OSError:
                self.dir = None  # unwritable location: run without a cache rather than fail

    @staticmethod
    def key(provider: Provider, system: str, user: str, url: str) -> str:
        blob = json.dumps([provider.name, getattr(provider, "model", ""), system, user, url], ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def get(self, key: str) -> Optional[dict]:
        if self.dir is None:
            return None
        try:
            return json.loads((self.dir / f"{key}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def put(self, key: str, entry: dict) -> None:
        if self.dir is None:
            return
        try:
            tmp = self.dir / f".{key}.{threading.get_ident()}.tmp"
            tmp.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.dir / f"{key}.json")  # atomic: a concurrent reader never sees half a file
        except OSError:
            pass


# --------------------------------------------------------------------------- one snapshot
def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _grade(obs: Any, exp: dict) -> dict[str, bool]:
    if obs is None:
        return {f: False for f in FIELDS}
    return {
        "price_exact": obs.price_cents == exp.get("price_cents"),
        "currency": (obs.currency or "").upper() == (exp.get("currency") or "").upper(),
        "availability": obs.availability == exp.get("availability"),
        "pack_size": obs.pack_size == exp.get("pack_size"),
    }


def process_snapshot(provider: Provider, cache: DiskCache, snapshots_dir: Path, row: dict) -> dict:
    """Extract one snapshot. Never raises; the outcome is in the returned dict."""
    res: dict[str, Any] = {"id": row["id"], "store": row["store"], "error": None, "obs": None,
                           "latency_ms": None, "usage": {"input_tokens": 0, "output_tokens": 0}, "cached": False}
    try:
        html = _read(snapshots_dir / row["file"])
        system, user, meta = build_messages(row["store"], row["url"], html)
        key = DiskCache.key(provider, system, user, row["url"])
        entry = cache.get(key)
        if entry is not None:
            raw, res["cached"] = entry["raw"], True
            res["latency_ms"], res["usage"] = entry.get("latency_ms"), entry.get("usage", res["usage"])
        else:
            t0 = time.perf_counter()
            try:
                raw = complete_with_retry(provider, system, user, meta, CALL_TIMEOUT)
            finally:
                res["latency_ms"] = (time.perf_counter() - t0) * 1000
            usage = dict(getattr(provider, "last_usage", None) or {})
            res["usage"] = usage or {"input_tokens": _estimate_tokens(system + user),
                                     "output_tokens": _estimate_tokens(raw if isinstance(raw, str) else ""),
                                     "estimated": True}
        data = parse_response(raw)  # MalformedOutput if the reply is not a JSON object
        res["obs"] = observation_from_response(data, row["store"], row["url"], user)
        if not res["cached"]:  # only replies that parsed are worth keeping
            cache.put(key, {"raw": raw, "latency_ms": res["latency_ms"], "usage": res["usage"]})
    except ProviderTimeout:
        res["error"] = "timeout"
    except MalformedOutput as e:
        res["error"], res["detail"] = "malformed_output", str(e)
    except Exception as e:  # provider errors, and anything a misbehaving provider can raise
        res["error"], res["detail"] = "provider_error", f"{type(e).__name__}: {e}"[:300]
    return res


# --------------------------------------------------------------------------- scheduling
def run_all(items: list, fn: Callable[[Any], dict], workers: int, deadline_s: float,
            on_missing: Callable[[Any], dict]) -> list[dict]:
    """Run fn over items on daemon threads; anything unfinished at the deadline gets on_missing(item).

    Daemon threads (rather than ThreadPoolExecutor) so a provider call that ignores its timeout
    can neither block this function nor keep the interpreter alive at exit.
    """
    todo: queue.Queue = queue.Queue()
    for it in items:
        todo.put(it)
    done: dict[int, dict] = {}
    lock = threading.Lock()
    stop = threading.Event()

    def worker() -> None:
        while not stop.is_set():
            try:
                it = todo.get_nowait()
            except queue.Empty:
                return
            try:
                r = fn(it)
            except Exception as e:  # fn is not supposed to raise; never lose the slot if it does
                r = {"id": it["id"], "store": it["store"], "error": "provider_error", "obs": None,
                     "latency_ms": None, "usage": {}, "detail": f"harness: {e}"}
            with lock:
                done[id(it)] = r

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(max(1, min(workers, len(items) or 1)))]
    for t in threads:
        t.start()
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        with lock:
            if len(done) == len(items):
                break
        time.sleep(0.02)
    stop.set()
    with lock:
        finished = dict(done)
    return [finished.get(id(it)) or on_missing(it) for it in items]


# --------------------------------------------------------------------------- report
def _pct(values: list[float], q: float) -> int:
    if not values:
        return 0
    s = sorted(values)
    return int(round(s[min(len(s) - 1, max(0, math.ceil(q * len(s)) - 1))]))


def _rates(graded: list[dict[str, bool]]) -> dict[str, float]:
    n = max(1, len(graded))
    return {f: round(sum(g[f] for g in graded) / n, 4) for f in FIELDS}


def _usd(model: str, tin: int, tout: int) -> float:
    pin, pout = PRICES.get(model, (0.0, 0.0))
    return round((tin * pin + tout * pout) / 1_000_000, 6)


def _baseline(rows: list[dict], snapshots_dir: Path) -> dict[str, float]:
    """The rule-based extractor on the same snapshots. No adapter for a store means no answer, i.e. wrong."""
    client, ok = Client(), 0
    for row in rows:
        if row["store"] not in extractor.ADAPTERS:
            continue
        try:
            o = extractor.extract(client, row["store"], row["store"], row["url"], _read(snapshots_dir / row["file"]))
            ok += o.price_cents == row["expected"].get("price_cents")
        except Exception:
            pass
    return {"price_exact": round(ok / max(1, len(rows)), 4)}


def run(provider: Provider, snapshots_dir: str | Path, labels_path: str | Path, out_dir: str | Path,
        workers: Optional[int] = None, deadline_s: Optional[float] = None, cache_dir: Optional[str | Path] = None) -> dict:
    snapshots_dir, out_dir = Path(snapshots_dir), Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = json.loads(_read(Path(labels_path)))
    workers = workers or int(os.environ.get("PRICEWATCH_EVAL_WORKERS", "8"))
    deadline_s = deadline_s or float(os.environ.get("PRICEWATCH_EVAL_DEADLINE", "150"))
    cache = DiskCache(Path(cache_dir) if cache_dir else Path(os.environ.get("PRICEWATCH_CACHE_DIR", out_dir / "cache")))

    t0 = time.time()
    results = run_all(
        rows, lambda row: process_snapshot(provider, cache, snapshots_dir, row), workers, deadline_s,
        lambda row: {"id": row["id"], "store": row["store"], "error": "timeout", "obs": None, "latency_ms": None,
                     "usage": {}, "detail": "harness deadline reached before this snapshot finished"})

    graded = [_grade(r["obs"], row["expected"]) for r, row in zip(results, rows)]
    per_store = {}
    for store in sorted({r["store"] for r in rows}):
        idx = [i for i, r in enumerate(rows) if r["store"] == store]
        per_store[store] = {"n": len(idx), **_rates([graded[i] for i in idx])}
    errors = {"timeout": 0, "malformed_output": 0, "provider_error": 0}
    for r in results:
        if r["error"]:
            errors[r["error"]] += 1
    tin = sum(r["usage"].get("input_tokens", 0) for r in results)
    tout = sum(r["usage"].get("output_tokens", 0) for r in results)
    model = str(getattr(provider, "model", "unknown"))
    lat = [r["latency_ms"] for r in results if r["latency_ms"] is not None]

    report = {
        "provider": provider.name,
        "model": model,
        "n": len(rows),
        "overall": _rates(graded),
        "per_store": per_store,
        "errors": errors,
        "cost": {"input_tokens": tin, "output_tokens": tout, "usd_estimate": _usd(model, tin, tout),
                 "priced": model in PRICES,
                 "estimated_tokens": any(r["usage"].get("estimated") for r in results)},
        "latency_ms": {"p50": _pct(lat, 0.5), "p95": _pct(lat, 0.95)},
        "baseline": _baseline(rows, snapshots_dir),
        "cache_hits": sum(r["cached"] for r in results if "cached" in r),
        "elapsed_s": round(time.time() - t0, 2),
    }
    issues = label_audit.find_issues(rows, snapshots_dir, results)
    (out_dir / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (out_dir / "label_issues.json").write_text(json.dumps(issues, indent=2, ensure_ascii=False), encoding="utf-8")
    (out_dir / "results.jsonl").write_text(
        "".join(json.dumps({"id": r["id"], "error": r["error"], "detail": r.get("detail"),
                            "got": r["obs"].to_dict() if r["obs"] else None, "expected": row["expected"],
                            "ok": g}, ensure_ascii=False) + "\n" for r, row, g in zip(results, rows, graded)),
        encoding="utf-8")
    return report
