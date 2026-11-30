"""
Early NSE estimates from very little history. No network.

Properties worth protecting:
  * every usable move is extracted once: the same day is never counted twice
  * a day without a trade is not treated as a calm day
  * with little data the assumption dominates; with more, the data does
  * the result is labelled early, makes no direction call, and gives way to the full forecast
"""
import csv
import os
import sys
from pathlib import Path

os.environ.setdefault("DASHBOARD_SECRET_KEY", "test-secret-123")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402
import pytest  # noqa: E402

from scripts import run_stock_analysis  # noqa: E402
from stock_analysis import early, history, intelligence, nse, service  # noqa: E402

FRIDAY, MONDAY = "2026-11-27", "2026-11-30"
SYMBOLS = [f"S{i:02d}" for i in range(15)]


def quote(symbol, price=102.0, change=2.0, volume=1000.0):
    return {"symbol": symbol, "name": symbol, "sector": "Banking", "kind": "stock", "price": price,
            "change": 0.0, "change_pct": change, "volume": volume, "currency": "KES"}


def feed(stocks, updated=MONDAY + "T10:00:00Z"):
    return {"stocks": stocks, "source": "live", "updated": updated, "note": ""}


def one_day(close=100.0, volume=500.0):
    return {s: {"dates": [FRIDAY], "close": [close], "volume": [volume]} for s in SYMBOLS}


def test_one_recorded_day_and_a_quote_give_one_move_each():
    moves = early.extract(feed([quote(s) for s in SYMBOLS]), one_day())
    assert list(moves["S00"]) == [MONDAY]
    assert moves["S00"][MONDAY][0] == pytest.approx(np.log(1.02))


def test_the_same_day_is_never_counted_twice():
    # The feed still shows Friday's price and Friday's change: that is Friday's move, not a new one.
    moves = early.extract(feed([quote("S00", price=100.0, change=1.5)]), one_day())
    assert list(moves["S00"]) == [FRIDAY]
    two = {"S00": {"dates": ["2026-11-26", FRIDAY], "close": [98.0, 100.0], "volume": [10.0, 10.0]}}
    assert len(early.extract(feed([quote("S00", price=100.0, change=2.04)]), two)["S00"]) == 1
    # Fetched again on the day it was recorded: the feed's figure replaces the recorded one.
    again = early.extract(feed([quote("S00", price=101.0, change=3.0)], FRIDAY + "T12:00:00Z"), two)
    assert list(again["S00"]) == [FRIDAY] and again["S00"][FRIDAY][0] == pytest.approx(np.log(1.03))


def test_untraded_days_gaps_and_weekends():
    assert early.extract(feed([quote("S00", change=0.0, volume=0.0)]), {}) == {}
    far = {"S00": {"dates": ["2026-09-01", FRIDAY], "close": [50.0, 100.0], "volume": [1.0, 1.0]}}
    assert early.extract(feed([]), far) == {}                      # too far apart to be a daily move
    week = {"S00": {"dates": ["2026-11-20", FRIDAY], "close": [100.0, 110.0], "volume": [1.0, 1.0]}}
    assert early.extract(feed([]), week)["S00"][FRIDAY][1] == 5    # spread over five trading days
    weekend = early.extract(feed([quote("S00")], "2026-11-28T08:00:00Z"), {})
    assert list(weekend["S00"]) == [FRIDAY]


def test_the_assumption_gives_way_to_data():
    days = [f"2026-10-{d:02d}" for d in range(1, 31)]
    calm = lambda n: {s: {d: (0.002, 1) for d in days[:n]} for s in SYMBOLS}
    first, later = early.market_variance(calm(1)), early.market_variance(calm(30))
    assert later["variance"] < first["variance"] < early.PRIOR_DAILY_VOL ** 2
    assert later["weight_on_data_pct"] > first["weight_on_data_pct"]
    wild_once, _ = early.share_variance({days[0]: (0.09, 1)}, first)
    assert first["variance"] < wild_once < 0.09 ** 2 / 4          # one big day moves it only part way
    thin = early.market_variance({s: {days[0]: (0.05, 1)} for s in SYMBOLS[:3]})
    assert thin["days"] == 0 and thin["variance"] == pytest.approx(early.PRIOR_DAILY_VOL ** 2)


def test_estimate_is_labelled_ordered_and_repeatable():
    quotes = feed([quote(s) for s in SYMBOLS] + [quote("QUIET", change=0.0, volume=0.0)])
    found = early.estimate("S00", 102.0, quotes, one_day())
    assert found["early"] and found["direction"] is None and found["calibration"] == []
    assert found["confidence"] == "Very low" and found["evidence"]["own_moves"] == 1
    assert found == early.estimate("S00", 102.0, quotes, one_day())
    assert [h["label"] for h in found["projection"]["horizons"]] == ["1 week", "1 month", "3 months"]
    widths = [h["p95"] - h["p5"] for h in found["projection"]["horizons"]]
    assert widths == sorted(widths) and found["projection"]["as_of"] == MONDAY
    quiet = early.estimate("QUIET", 102.0, quotes, one_day())
    assert quiet["evidence"]["own_moves"] == 0 and len(quiet["warnings"]) == 2
    text = intelligence.report({"symbol": "S00", "currency": "KES"},
                               {"overall": None, "pillars": [], "coverage": 0, "expected": 5}, found)
    assert any("Early estimate" in line for line in text["summary"])


def test_nothing_to_learn_from_means_no_estimate():
    assert early.estimate("S00", 100.0, feed([]), {}) is None
    assert early.estimate("S00", 100.0, feed([quote("S00")]), {}) is None      # one share is not a market


@pytest.fixture()
def stored(monkeypatch, tmp_path):
    monkeypatch.setenv("STOCKS_DATA_DIR", str(tmp_path))
    service._forecast_cache.clear()
    history._upsert([(s, FRIDAY, 100.0, 500.0) for s in SYMBOLS])
    quotes = feed([quote(s) for s in SYMBOLS])
    monkeypatch.setattr(nse, "get_quotes", lambda: quotes)
    yield tmp_path
    service._forecast_cache.clear()


def test_nse_view_falls_back_to_the_early_estimate(stored):
    view = service.forecast_view("nse", "s00")
    assert view["early"] and view["bars"] == 1 and view["needed"] == 253
    assert [p["time"] for p in view["history"]] == [FRIDAY, MONDAY]
    assert view["projection"]["fan"][0]["time"] == MONDAY


def test_full_history_replaces_the_early_estimate(stored):
    days = np.busday_offset("2025-01-01", np.arange(300), roll="forward").astype(str)
    prices = 100 * np.exp(np.cumsum(np.random.default_rng(2).normal(0, 0.01, 300)))
    history._upsert([("LONG", d, float(p), 10.0) for d, p in zip(days, prices)])
    assert not service.forecast_view("nse", "LONG").get("early")


def test_csv_export(stored, capsys):
    out = stored / "forecast.csv"
    assert run_stock_analysis.export_forecasts(out) == 0
    rows = list(csv.DictReader(out.open(encoding="utf-8")))
    assert len(rows) == len(SYMBOLS) * 3 and {r["method"] for r in rows} == {"early estimate"}
    assert "no view on direction" in capsys.readouterr().out
