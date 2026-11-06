from pricewatch.agents.watcher import evaluate
from pricewatch.models import Observation


def obs(price, at, pid="P1"):
    return Observation(store="corner", product_id=pid, url="u", name="n", price_cents=price, currency="USD", observed_at=at)


def test_drop_fires():
    alerts = evaluate([obs(10000, "2026-09-01T00:00:00")], [obs(8000, "2026-09-02T00:00:00")], [{"type": "drop_pct", "pct": 10}])
    assert len(alerts) == 1 and alerts[0].rule == "drop_pct"


def test_no_history_no_alert():
    assert evaluate([], [obs(8000, "2026-09-02T00:00:00")], [{"type": "drop_pct", "pct": 10}]) == []


def test_increase_no_alert():
    assert evaluate([obs(8000, "2026-09-01T00:00:00")], [obs(10000, "2026-09-02T00:00:00")], [{"type": "drop_pct", "pct": 10}]) == []


def test_drop_pct_message_percentage():
    # 10000 -> 8000 is a 20% drop relative to the previous price. This test originally asserted
    # "25.0%", which was the buggy value (dividing by the *current* price) baked into the test.
    alerts = evaluate([obs(10000, "2026-09-01T00:00:00")], [obs(8000, "2026-09-02T00:00:00")], [{"type": "drop_pct", "pct": 10}])
    assert "20.0% drop" in alerts[0].message


def test_drop_pct_threshold_is_relative_to_previous():
    # 10000 -> 9000 is a 10% drop. Dividing by the current price gives 11.1% and would
    # (wrongly) fire at pct=11.
    rules = [{"type": "drop_pct", "pct": 11}]
    assert evaluate([obs(10000, "2026-09-01T00:00:00")], [obs(9000, "2026-09-02T00:00:00")], rules) == []


def test_unchanged_price_no_alert():
    assert evaluate([obs(8000, "2026-09-01T00:00:00")], [obs(8000, "2026-09-02T00:00:00")], [{"type": "drop_pct", "pct": 1}]) == []


def test_currency_change_is_not_a_drop():
    prev = obs(10000, "2026-09-01T00:00:00")
    cur = obs(500, "2026-09-02T00:00:00")
    cur.currency = "EUR"
    assert evaluate([prev], [cur], [{"type": "drop_pct", "pct": 10}]) == []


# ----------------------------------------------------------------------------- below_median (ISSUE-2)
from pathlib import Path

from pricewatch.agents import watcher
from pricewatch.agents.watcher import evaluate as ev
from pricewatch import config, storage

BM = [{"type": "below_median", "pct": 15, "window_days": 30}]
BOTH = [{"type": "drop_pct", "pct": 10}] + BM


def daily(*prices, start_day=1, pid="P1"):
    """One observation per day at noon, from 2026-09-<start_day>."""
    return [obs(p, f"2026-09-{start_day + i:02d}T12:00:00+00:00", pid) for i, p in enumerate(prices)]


def test_below_median_fires_exactly_on_the_threshold():
    hist = daily(10000, 10000, 10000)
    assert len(ev(hist, [obs(8500, "2026-09-10T00:00:00+00:00")], BM)) == 1     # == median * 0.85
    assert ev(hist, [obs(8501, "2026-09-10T00:00:00+00:00")], BM) == []         # one cent above


def test_below_median_alert_shape():
    (a,) = ev(daily(10000, 10000, 10000), [obs(8000, "2026-09-10T00:00:00+00:00")], BM)
    assert a.rule == "below_median" and a.previous_cents == 10000 and a.current_cents == 8000
    assert (a.store, a.product_id) == ("corner", "P1")


def test_below_median_needs_three_prior_days():
    assert ev(daily(10000, 10000), [obs(1, "2026-09-10T00:00:00+00:00")], BM) == []


def test_below_median_many_scans_in_one_day_count_once():
    # Eight observations, but only two distinct days: not enough history under the daily-close basis.
    hist = [obs(10000, f"2026-09-01T{h:02d}:00:00+00:00") for h in range(4)] + \
           [obs(10000, f"2026-09-02T{h:02d}:00:00+00:00") for h in range(4)]
    assert ev(hist, [obs(100, "2026-09-10T00:00:00+00:00")], BM) == []


def test_below_median_uses_daily_close_not_every_observation():
    # Day 1 has three cheap morning scans but closes at 10000. Over *all* observations the median
    # is 6000 (8000 is not a bargain); over daily closes it is 10000 (8000 is 20% below).
    hist = [obs(2000, f"2026-09-01T0{h}:00:00+00:00") for h in range(3)] + daily(10000, 10000, 10000)
    assert len(ev(hist, [obs(8000, "2026-09-10T00:00:00+00:00")], BM)) == 1


def test_below_median_ignores_null_prices():
    hist = daily(10000, None, 10000, None, 10000)
    assert len(ev(hist, [obs(5000, "2026-09-10T00:00:00+00:00")], BM)) == 1
    assert ev(daily(10000, None, None, 10000), [obs(5000, "2026-09-10T00:00:00+00:00")], BM) == []  # only 2 priced days


def test_below_median_current_null_does_not_fire():
    assert ev(daily(10000, 10000, 10000), [obs(None, "2026-09-10T00:00:00+00:00")], BM) == []


def test_below_median_window_is_trailing_and_inclusive_of_its_start():
    cur_at = "2026-09-30T00:00:00+00:00"
    # 2 days inside the window + 1 exactly 30 days back (counts) => fires.
    hist = [obs(10000, "2026-08-31T00:00:00+00:00"), obs(10000, "2026-09-10T00:00:00+00:00"), obs(10000, "2026-09-20T00:00:00+00:00")]
    assert len(ev(hist, [obs(5000, cur_at)], BM)) == 1
    # ... one second older than the window does not count => only 2 days left.
    hist[0] = obs(10000, "2026-08-30T23:59:59+00:00")
    assert ev(hist, [obs(5000, cur_at)], BM) == []


def test_below_median_old_prices_outside_window_do_not_drag_the_median():
    hist = [obs(20000, f"2026-06-0{d}T00:00:00+00:00") for d in range(1, 6)] + daily(10000, 10000, 10000)
    (a,) = ev(hist, [obs(8000, "2026-09-10T00:00:00+00:00")], BM)
    assert a.previous_cents == 10000


def test_below_median_excludes_the_current_observation_and_anything_later():
    hist = daily(10000, 10000, 10000) + [obs(1, "2026-09-10T00:00:00+00:00")]  # same instant as cur: excluded
    assert len(ev(hist, [obs(8000, "2026-09-10T00:00:00+00:00")], BM)) == 1


def test_below_median_currency_change_in_window_suppresses_alert_and_adds_note():
    hist = daily(10000, 10000, 10000)
    hist[1].currency = "EUR"
    cur = obs(1000, "2026-09-10T00:00:00+00:00")
    assert ev(hist, [cur], BM) == []
    assert any("currency" in n for n in cur.notes)


def test_below_median_even_count_median_is_rounded_half_up():
    (a,) = ev(daily(10000, 10001, 10000, 10001), [obs(1000, "2026-09-10T00:00:00+00:00")], BM)
    assert a.previous_cents == 10001 and isinstance(a.previous_cents, int)  # median 10000.5


def test_below_median_wins_over_drop_pct_and_only_one_alert_is_emitted():
    hist = daily(10000, 10000, 10000)
    alerts = ev(hist, [obs(8000, "2026-09-10T00:00:00+00:00")], BOTH)
    assert [a.rule for a in alerts] == ["below_median"]
    assert [a.rule for a in ev(hist, [obs(8000, "2026-09-10T00:00:00+00:00")], list(reversed(BOTH)))] == ["below_median"]


def test_drop_pct_still_fires_when_below_median_does_not():
    # 8700 is 10.3% below the last price (9700) but only 13% below the 10000 median: drop_pct fires, below_median does not.
    hist = daily(10000, 10000, 10000, 9700)
    alerts = ev(hist, [obs(8700, "2026-09-10T00:00:00+00:00")], BOTH)
    assert [a.rule for a in alerts] == ["drop_pct"]


def test_below_median_unordered_history_and_mixed_timestamp_formats():
    hist = [obs(10000, "2026-09-03T12:00:00Z"), obs(10000, "2026-09-01T12:00:00"), obs(10000, "2026-09-02T12:00:00+00:00")]
    assert len(ev(hist, [obs(5000, "2026-09-10T00:00:00+00:00")], BM)) == 1


def test_later_new_observations_see_earlier_new_ones():
    new = [obs(10000, "2026-09-04T12:00:00+00:00"), obs(5000, "2026-09-05T12:00:00+00:00")]
    alerts = ev(daily(10000, 10000), new, BM)
    assert [a.observed_at for a in alerts] == ["2026-09-05T12:00:00+00:00"]


def test_products_do_not_share_history():
    hist = daily(10000, 10000, 10000, pid="A")
    assert ev(hist, [obs(1000, "2026-09-10T00:00:00+00:00", "B")], BM) == []


def test_unknown_rule_type_is_ignored_not_fatal():
    assert ev(daily(10000), [obs(1, "2026-09-10T00:00:00+00:00")], [{"type": "nope"}]) == []


def test_a_third_rule_is_one_registration(monkeypatch):
    monkeypatch.setitem(watcher.RULES, "out_of_stock", watcher.Rule(
        lambda prior, cur, p: watcher._make_alert(cur, "out_of_stock", "gone", 0) if cur.availability == "out_of_stock" else None, 30))
    cur = obs(100, "2026-09-10T00:00:00+00:00")
    cur.availability = "out_of_stock"
    assert [a.rule for a in ev([], [cur], [{"type": "out_of_stock"}])] == ["out_of_stock"]


def test_acceptance_command_on_repo_fixtures():
    root = Path(__file__).resolve().parent.parent
    alerts = ev(storage.read_jsonl(root / "fixtures/history.jsonl"), storage.read_jsonl(root / "fixtures/new.jsonl"),
                config.load_rules(root / "alerts.yaml"))
    assert [(a.rule, a.previous_cents, a.current_cents) for a in alerts] == [("below_median", 10000, 8400)]


def test_daily_close_is_the_latest_in_time_not_the_last_in_the_list():
    from datetime import datetime, timezone
    day = [obs(9000, "2026-09-01T18:00:00+00:00"), obs(10000, "2026-09-01T09:00:00+00:00")]  # list order != time order
    closes = watcher.daily_closes(day, datetime(2026, 8, 1, tzinfo=timezone.utc), datetime(2026, 10, 1, tzinfo=timezone.utc))
    assert [c.price_cents for c in closes] == [9000]

