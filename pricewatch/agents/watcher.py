"""Watcher agent: compares new observations against history and raises alerts.

Rules come from alerts.yaml. Each rule type is a function registered in `RULES`; adding a new
one means writing the function and adding one `@rule("name", priority=N)` line.
"""
from __future__ import annotations

import logging
import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from typing import Callable, Iterable, Optional

from ..models import Alert, Observation

log = logging.getLogger("pricewatch")

# A rule gets the product's prior observations (oldest first, none of them after `cur`), the
# observation being evaluated, and its own settings from alerts.yaml. It returns an Alert or None.
RuleFn = Callable[[list[Observation], Observation, dict], Optional[Alert]]


@dataclass(frozen=True)
class Rule:
    fn: RuleFn
    priority: int  # lower wins when several rules fire for the same observation


RULES: dict[str, Rule] = {}


def rule(name: str, priority: int):
    def deco(fn: RuleFn) -> RuleFn:
        RULES[name] = Rule(fn, priority)
        return fn
    return deco


# --------------------------------------------------------------------------- helpers
def _key(o: Observation) -> tuple[str, str]:
    return (o.store, o.product_id)


def _ts(o: Observation) -> datetime:
    """Parse `observed_at` into an aware UTC datetime. Naive timestamps are taken to be UTC.

    Sorting and windowing must use parsed times: comparing the raw strings misorders values
    that differ in offset notation ("...Z" vs "...+00:00" vs naive).
    """
    try:
        t = datetime.fromisoformat(o.observed_at.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return datetime.min.replace(tzinfo=timezone.utc)
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _by_product(history: Iterable[Observation]) -> dict[tuple[str, str], list[Observation]]:
    out: dict[tuple[str, str], list[Observation]] = defaultdict(list)
    for o in history:
        out[_key(o)].append(o)
    for v in out.values():
        v.sort(key=_ts)
    return out


def _make_alert(cur: Observation, rule_name: str, message: str, previous: int) -> Alert:
    return Alert(store=cur.store, product_id=cur.product_id, rule=rule_name, message=message,
                 previous_cents=previous, current_cents=cur.price_cents, observed_at=cur.observed_at)


# --------------------------------------------------------------------------- rules
def rule_drop_pct(prev: Observation, cur: Observation, pct: float) -> Alert | None:
    if prev.price_cents is None or cur.price_cents is None:
        return None
    if cur.price_cents >= prev.price_cents:
        return None
    if prev.price_cents <= 0 or prev.currency != cur.currency:
        return None  # a percentage against zero is meaningless; a currency change is not a price drop
    # Relative to where the price *was*: 100 -> 80 is a 20% drop, not 25%.
    drop = (prev.price_cents - cur.price_cents) / prev.price_cents * 100
    if drop >= pct:
        return _make_alert(cur, "drop_pct", f"{cur.name or cur.product_id}: {prev.price_cents} -> {cur.price_cents} ({drop:.1f}% drop)",
                           prev.price_cents)
    return None


@rule("drop_pct", priority=20)
def _drop_pct(prior: list[Observation], cur: Observation, params: dict) -> Alert | None:
    return rule_drop_pct(prior[-1], cur, float(params.get("pct", 10))) if prior else None


# Median basis (declared as `median_basis` in DECISION_LOG.md): the median is taken over the
# *daily closing price* (the last observation of each UTC day) in the window, so a day with
# many scans weighs the same as a day with one. A "prior observation" count of 3 therefore
# means 3 distinct days with a price.
MIN_PRIOR_DAYS = 3


def daily_closes(prior: list[Observation], start: datetime, end: datetime) -> list[Observation]:
    """Last priced observation per UTC day with `start <= observed_at < end`.

    Does not rely on `prior` being sorted: a new observation older than some history is appended
    after it by `evaluate`, so "last in the list" is not "latest in time". Ties go to the later entry.
    """
    closes: dict[object, tuple[datetime, Observation]] = {}
    for o in prior:
        t = _ts(o)
        if o.price_cents is None or not (start <= t < end):
            continue
        best = closes.get(t.date())
        if best is None or t >= best[0]:
            closes[t.date()] = (t, o)
    return [o for _, o in closes.values()]


@rule("below_median", priority=10)
def _below_median(prior: list[Observation], cur: Observation, params: dict) -> Alert | None:
    if cur.price_cents is None:
        return None
    pct = Fraction(str(params.get("pct", 15)))
    window_days = float(params.get("window_days", 30))
    end = _ts(cur)
    window = [o for o in prior if o.price_cents is not None and end - timedelta(days=window_days) <= _ts(o) < end]
    if any(o.currency != cur.currency for o in window):
        note = f"below_median skipped: currency changed within the last {window_days:g} days"
        log.info("%s/%s: %s", cur.store, cur.product_id, note)
        cur.notes.append(note)
        return None
    closes = daily_closes(window, end - timedelta(days=window_days), end)
    if len(closes) < MIN_PRIOR_DAYS:
        return None
    median = Fraction(statistics.median(o.price_cents for o in closes))  # exact: halves are possible
    # current <= median * (1 - pct/100), kept in exact arithmetic so a price exactly on the line fires.
    if cur.price_cents * 100 <= median * (100 - pct):
        previous = int(median + Fraction(1, 2))  # round half up
        below = (1 - Fraction(cur.price_cents) / median) * 100 if median else Fraction(0)
        return _make_alert(cur, "below_median",
                           f"{cur.name or cur.product_id}: {cur.price_cents} is {float(below):.1f}% below the {window_days:g}-day median {previous}",
                           previous)
    return None


# --------------------------------------------------------------------------- evaluation
def evaluate(history: list[Observation], new: list[Observation], rules: list[dict]) -> list[Alert]:
    """Evaluate `rules` for each observation in `new` against `history` (which must not include `new`).

    At most one alert is raised per observation: if several rules fire, the one with the lowest
    `priority` wins (below_median over drop_pct).
    """
    alerts: list[Alert] = []
    hist = _by_product(history)
    for cur in sorted(new, key=_ts):
        prior = hist.get(_key(cur), [])
        fired: list[tuple[int, Alert]] = []
        for params in rules:
            r = RULES.get(params.get("type"))
            if r is None:
                log.warning("unknown alert rule type %r ignored", params.get("type"))
                continue
            a = r.fn(prior, cur, params)
            if a:
                fired.append((r.priority, a))
        if fired:
            alerts.append(min(fired, key=lambda pa: pa[0])[1])  # min is stable: ties keep config order
        hist[_key(cur)] = prior + [cur]
    return alerts
