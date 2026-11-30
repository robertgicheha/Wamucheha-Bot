"""
Forecasting, risk, assessment and comparison. Synthetic prices with known properties, no network.

Properties worth protecting:
  * no look-ahead: later prices cannot change what an earlier date would have forecast
  * ranges are calibrated on data whose behaviour is known
  * the direction model claims no edge on pure noise, and finds one that really exists
  * short histories are refused, and missing figures are left out rather than scored
"""
import os
import sys
from datetime import date, timedelta
from pathlib import Path

os.environ.setdefault("DASHBOARD_SECRET_KEY", "test-secret-123")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402
import pytest  # noqa: E402

from stock_analysis import analytics, forecast, intelligence, risk, service, us  # noqa: E402


def days(n):
    start = date(2015, 1, 1)
    return [(start + timedelta(days=i)).isoformat() for i in range(n)]


def walk(n=2000, vol=0.012, drift=0.0003, seed=3):
    rng = np.random.default_rng(seed)
    return (100 * np.exp(np.cumsum(rng.normal(drift, vol, n)))).tolist()      # plain floats, like real data


def test_short_history_is_refused():
    result = forecast.forecast(days(100), walk(100), 100.0)
    assert result["available"] is False and "100 available" in result["reason"]
    assert forecast.forecast([], [], 50.0)["available"] is False


def test_projection_is_ordered_widens_and_repeats_exactly():
    closes = walk()
    a = forecast.project(days(len(closes)), closes, closes[-1])
    assert a == forecast.project(days(len(closes)), closes, closes[-1])
    widths = [h["p95"] - h["p5"] for h in a["horizons"]]
    assert widths == sorted(widths)
    for h in a["horizons"]:
        assert h["p5"] < h["p25"] < h["p50"] < h["p75"] < h["p95"]
        assert h["prob_dips_10_pct"] >= h["prob_loss_10_pct"]       # dipping is easier than ending lower
    assert all(date.fromisoformat(p["time"]).weekday() < 5 for p in a["fan"][1:])


def test_a_huge_past_rally_does_not_become_the_assumed_drift():
    closes = walk(drift=0.003)                                       # about +110% a year
    assert forecast.project(days(len(closes)), closes, 100.0)["assumed_drift_pct"] <= 15.0


def test_replayed_ranges_are_calibrated_on_a_known_process():
    found = forecast.calibration(walk(3000), 21)
    assert found["tests"] >= 80
    assert 80 <= found["inside_90_pct"] <= 98
    assert 36 <= found["inside_50_pct"] <= 66


def test_replay_never_sees_the_future(monkeypatch):
    seen = []
    real = forecast._fit
    monkeypatch.setattr(forecast, "_fit", lambda r: seen.append(len(r)) or real(r))
    closes = walk(1500)
    found = forecast.calibration(closes, 21)
    origins = list(range(len(closes) - 1 - 21, len(closes) - 1 - 21 - 21 * found["tests"], -21))[::-1]
    assert seen == origins                                           # each fit stops where its test starts


def test_features_use_only_past_prices():
    closes = np.array(walk(800))
    changed = closes.copy()
    changed[600:] *= 3
    np.testing.assert_allclose(forecast._features(closes)[:600], forecast._features(changed)[:600])


def test_direction_model_claims_no_edge_on_noise():
    results = [forecast.direction_model(walk(2800, drift=0.0, seed=s)) for s in range(8)]
    assert sum(r["has_edge"] for r in results) == 0
    assert all(0 <= r["prob_up_pct"] <= 100 for r in results)


def test_direction_model_finds_a_real_pattern():
    t = np.arange(2800)
    cycle = 100 * np.exp(0.15 * np.sin(2 * np.pi * t / 126) + np.random.default_rng(1).normal(0, 0.002, len(t)))
    found = forecast.direction_model(list(cycle))
    assert found["has_edge"] and found["accuracy_pct"] > found["naive_accuracy_pct"] + 10


def test_risk_measures_on_known_prices():
    found = risk.measures([100] * 30 + [50] + [100] * 30)
    assert found["max_drawdown_pct"] == -50.0 and found["total_return_pct"] == 0.0
    assert found["cagr_pct"] is None                                 # under a year: not annualised


def test_trend_backtest_acts_the_day_after_the_signal():
    closes = [100.0] * 500 + [200.0]                                 # one jump on the last day
    result = risk.trend_backtest(days(len(closes)), closes)
    assert result["hold_result"]["total_return_pct"] == 100.0
    assert result["rule_result"]["total_return_pct"] == 0.0          # was in cash when it jumped


def test_portfolio_of_identical_holdings_and_of_opposites():
    n = 400
    r = np.random.default_rng(5).normal(0, 0.01, n)
    up, down = list(100 * np.cumprod(1 + r)), list(100 * np.cumprod(1 - r))
    same = risk.portfolio({"A": {"dates": days(n), "close": up}, "B": {"dates": days(n), "close": up}}, {"A": 1, "B": 1})
    assert same["correlation"][0][1] == 1.0 and same["risk_share_pct"] == [50.0, 50.0]
    hedged = risk.portfolio({"A": {"dates": days(n), "close": up}, "B": {"dates": days(n), "close": down}},
                            {"A": 3, "B": 3})
    assert hedged["correlation"][0][1] == -1.0 and hedged["combined"]["volatility_pct"] == 0.0
    assert hedged["weights_pct"] == [50.0, 50.0]


def test_indicator_series_have_matching_dates_and_bounds():
    closes = walk(300)
    x = risk.indicator_series(days(300), closes)
    assert len(x["price"]) == 300 and x["price"][-1]["time"] == x["rsi"][-1]["time"] == x["macd"]["line"][-1]["time"]
    assert all(0 <= p["value"] <= 100 for p in x["rsi"]) and all(p["value"] <= 0 for p in x["drawdown"])
    assert x["rsi"][-1]["value"] == pytest.approx(analytics.rsi(closes), abs=0.1)


def _row(**fund):
    closes = walk(500, drift=0.001)
    return {"symbol": "TEST", "kind": "stock", "sector": "Technology", "price": closes[-1], "currency": "USD",
            "fund": fund, "analysis": analytics.analyze(closes)}


def test_scorecard_leaves_out_what_it_does_not_know():
    card = intelligence.scorecard(_row(), {})
    assert card["value"] is None and card["quality"] is None and card["coverage"] == 3
    empty = {"symbol": "NEW", "kind": "stock", "sector": "x", "price": 1, "fund": {}, "analysis": {}}
    card = intelligence.scorecard(empty, {})
    assert card["overall"] is None and card["label"] == "Not enough data"
    assert "not enough data" in intelligence.report(empty, card)["summary"][0]


def test_scorecard_rewards_cheaper_and_more_profitable():
    peers = {"Technology": {"pe": 30.0, "ps": 8.0}}
    good = intelligence.scorecard(_row(pe=15, ps=4, net_margin_pct=30, roe_pct=40, free_cash_flow=1), peers)
    bad = intelligence.scorecard(_row(pe=60, ps=16, net_margin_pct=-20, roe_pct=-10, free_cash_flow=-1), peers)
    assert good["value"] > 70 > 40 > bad["value"] and good["quality"] > 70 > 40 > bad["quality"]
    etf = intelligence.scorecard({**_row(), "kind": "etf"}, peers)
    assert etf["expected"] == 3 and {p["key"] for p in etf["pillars"]} == {"trend", "momentum", "safety"}


@pytest.fixture()
def client(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from dashboard import admin
    from dashboard.app import app
    monkeypatch.setenv("STOCKS_DATA_DIR", str(tmp_path))
    us._cache.clear()
    us._failed.clear()
    service._forecast_cache.clear()
    service._row_cache.clear()

    def download(symbols, period=""):
        out = {}
        for s in symbols:
            if s != "NOPE":
                c = walk(900, seed=sum(map(ord, s)))
                out[s] = {"dates": days(900), "open": c, "high": c, "low": c, "close": c, "adj": c,
                          "volume": [1000.0] * 900, "dividends": []}
        return out
    monkeypatch.setattr(us, "_download", download)
    monkeypatch.setattr(service.fundamentals, "us_one", lambda s: {})
    monkeypatch.setattr(service.fundamentals, "us_many", lambda s: ({}, 0))
    admin._fail_log.clear()
    yield TestClient(app)
    admin._fail_log.clear()
    us._cache.clear()
    service._row_cache.clear()


def test_new_routes_need_the_key(client):
    for path in ("forecast?market=us&symbol=AAPL", "analysis?market=us&symbol=AAPL", "compare?symbols=AAPL,MSFT"):
        assert client.get("/api/admin/stocks/" + path).status_code == 401


def test_forecast_analysis_and_compare_routes(client):
    from dashboard import admin
    admin._fail_log.clear()
    h = {"X-Dashboard-Key": os.environ["DASHBOARD_SECRET_KEY"]}
    get = lambda path: client.get("/api/admin/stocks/" + path, headers=h)

    f = get("forecast?market=us&symbol=aapl").json()
    assert f["available"] and f["projection"]["horizons"][0]["days"] == 21 and f["calibration"]
    a = get("analysis?market=us&symbol=AAPL").json()
    assert a["report"]["summary"] and a["versus"]["benchmark"] == "SPY" and a["backtest"] and a["indicators"]
    c = get("compare?market=us&symbols=AAPL,MSFT,SPY&weights=50,30,20").json()
    assert c["weights_pct"] == [50.0, 30.0, 20.0] and c["forecast"]["available"] and "Portfolio" in c["lines"]
    for bad in ("compare?symbols=AAPL", "compare?symbols=AAPL,MSFT&weights=1", "compare?symbols=AAPL,MSFT&weights=1,-1",
                "compare?symbols=AAPL,MSFT&weights=nan,1", "compare?symbols=A,B,C,D,E,F,G", "forecast?market=us&symbol=a%20b"):
        assert get(bad).status_code == 400, bad
    assert get("forecast?market=us&symbol=NOPE").status_code == 404
    view = get("market?market=us").json()
    assert all("score" in r for r in view["rows"]) and "top_rated" in view["picks"]
