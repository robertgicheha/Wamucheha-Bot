"""
The scheduled NSE job. No network.

Properties worth protecting:
  * the closing prices are fetched once; later runs spend no request
  * a price fetched before the close is not accepted as the closing price
  * a holiday repeat is not recorded as a trading day
  * every failure is logged and exits non-zero, so the next run tries again
"""
import json
import os
import sys
from datetime import datetime
from pathlib import Path

os.environ.setdefault("DASHBOARD_SECRET_KEY", "test-secret-123")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402

from scripts import run_stock_analysis as job  # noqa: E402
from stock_analysis import history, nse, service  # noqa: E402

SYMBOLS = [f"S{i:02d}" for i in range(15)]


def at(text):
    return datetime.fromisoformat(text).replace(tzinfo=nse.EAT).timestamp()


def payload(fetched, price="102.0", volume="1000"):
    return {"rows": [{"ticker": s, "name": s, "sector": "Banking", "price": price, "change": "2.00",
                      "volume": volume} for s in SYMBOLS],
            "fetched_at": fetched, "updated": datetime.fromtimestamp(fetched, nse.EAT).isoformat()}


@pytest.fixture()
def feed(monkeypatch, tmp_path):
    """A controllable clock and upstream feed. Starts at Monday 15:35 East Africa Time."""
    monkeypatch.setenv("STOCKS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("RAPIDAPI_KEY", "test-key")
    nse._cache.clear()
    service._forecast_cache.clear()
    monkeypatch.setattr(nse, "_backoff_until", 0.0)
    state = {"now": at("2026-11-30T15:35"), "calls": 0, "price": "102.0", "fail": False, "dir": tmp_path}

    def fetch(key):
        state["calls"] += 1
        if state["fail"]:
            raise RuntimeError("NSE API error: HTTP 429")
        return payload(state["now"], state["price"])
    monkeypatch.setattr(nse, "_fetch_upstream", fetch)
    monkeypatch.setattr(nse.time, "time", lambda: state["now"])
    history._upsert([(s, "2026-11-27", 100.0, 500.0) for s in SYMBOLS])
    yield state
    nse._cache.clear()
    service._forecast_cache.clear()


def run(state):
    return job.daily(datetime.fromtimestamp(state["now"], nse.EAT))


def log(state):
    return (state["dir"] / "nse_daily.log").read_text(encoding="utf-8").splitlines()


def test_records_forecasts_and_then_spends_no_more_requests(feed):
    assert run(feed) == 0
    assert (feed["dir"] / "nse_forecast.csv").exists()
    assert history.load_all()["S00"]["dates"] == ["2026-11-27", "2026-11-30"]
    for later in ("2026-11-30T16:35", "2026-11-30T20:00"):
        feed["now"] = at(later)
        nse._cache.clear()                       # each scheduled run is a new process
        assert run(feed) == 0
    assert feed["calls"] == 1
    assert "OK: 2 day(s)" in log(feed)[-1] and "No new day" not in log(feed)[-1]


def test_a_price_from_before_the_close_is_not_taken_as_final(feed):
    (feed["dir"] / "nse_last.json").write_text(json.dumps(payload(at("2026-11-30T15:10"))), encoding="utf-8")
    assert nse.get_quotes()["source"] == "live" and feed["calls"] == 0      # fine for the dashboard
    assert run(feed) == 0 and feed["calls"] == 1                            # not for the daily record


def test_a_request_already_spent_by_another_process_is_reused(feed):
    nse._cache.update(payload(at("2026-11-27T16:00")))                      # this process's old copy
    (feed["dir"] / "nse_last.json").write_text(json.dumps(payload(feed["now"] - 60)), encoding="utf-8")
    assert nse.get_quotes()["source"] == "live" and feed["calls"] == 0


def test_a_holiday_repeat_is_not_recorded(feed):
    stocks = [{"symbol": s, "price": 100.0, "volume": 500.0} for s in SYMBOLS]
    assert history.record("2026-11-30", stocks) == 0
    assert history.load_all()["S00"]["dates"] == ["2026-11-27"]
    stocks[0]["volume"] = 501.0                                             # one real change is enough
    assert history.record("2026-11-30", stocks) == len(SYMBOLS)


def test_failure_is_logged_and_the_next_run_recovers(feed, monkeypatch):
    feed["fail"] = True
    assert run(feed) == 1 and "FAILED" in log(feed)[-1] and "429" in log(feed)[-1]
    feed["fail"], feed["now"] = False, at("2026-11-30T16:35")
    monkeypatch.setattr(nse, "_backoff_until", 0.0)
    assert run(feed) == 0


def test_an_unexpected_error_is_logged(feed, monkeypatch):
    monkeypatch.setattr(job.nse, "get_quotes", lambda **kw: 1 / 0)
    assert run(feed) == 1 and "ZeroDivisionError" in log(feed)[-1]
