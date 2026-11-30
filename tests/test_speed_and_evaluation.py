"""
Speed changes and demo evaluation mode.

Properties worth protecting:
  * evaluation mode can never lift an entry block for live money or a non-demo account
  * alerts do not hold up the caller, keep their order, and one failure does not stop the rest
  * a dashboard command ends the engine's pause early, without letting the loop spin
  * stocks: saved history is shown at once while it refreshes behind; a damaged file is ignored
"""
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402
import yaml  # noqa: E402

from core import control_channel, demo_evaluation as demo  # noqa: E402
from core.alert_queue import AlertQueue  # noqa: E402
from stock_analysis import service, snapshot, us  # noqa: E402

EXEC = {"no_new_entries": ["XAUUSD"], "demo_evaluation": True}


@pytest.mark.parametrize("cfg,live,demo_orders,expected", [
    (EXEC, False, True, True),
    (EXEC, True, True, False),                              # live money
    (EXEC, False, False, False),                            # broker has not confirmed demo orders
    ({**EXEC, "demo_evaluation": False}, False, True, False),
    ({"no_new_entries": ["XAUUSD"]}, False, True, False)])  # off unless asked for
def test_evaluation_needs_a_confirmed_demo_account(cfg, live, demo_orders, expected):
    assert demo.active(cfg, live, demo_orders) is expected


def test_only_mt5_is_unblocked_and_risk_off_trades_are_labelled():
    assert demo.blocked_symbols(EXEC, "mt5", True) == set()
    assert demo.blocked_symbols(EXEC, "okx", True) == demo.blocked_symbols(EXEC, "mt5", False) == {"XAUUSD"}
    signal, fearful = {"score": 0.15, "regime": "trending"}, {"regime": "risk_off"}
    assert demo.risk_off_filter(signal, fearful, allow=False) is None
    assert demo.risk_off_filter(signal, fearful, allow=True)["regime"] == "trending (risk-off)"
    assert demo.risk_off_filter(signal, {"regime": "neutral"}, allow=False) == signal
    assert signal["regime"] == "trending"


def test_engine_keeps_its_loss_limits_and_uses_the_background_sender():
    source = (ROOT / "main.py").read_text(encoding="utf-8")
    assert "notifier.start_background_delivery()" in source and "risk.loss_cooldown_remaining()" in source
    assert "time.sleep(15)" not in source and "control_channel.wait(15)" in source
    risk = yaml.safe_load((ROOT / "config" / "config.yaml").read_text(encoding="utf-8"))["risk"]
    assert risk["max_daily_loss_pct"] > 0 and risk["max_consecutive_losses"] > 0 and risk["max_drawdown_pct"] > 0


def test_alerts_return_at_once_in_order_and_survive_a_failure():
    sender, gate, got = AlertQueue(), threading.Event(), []

    def slow(n):
        gate.wait(5)
        if n == 2:
            raise RuntimeError("server down")
        got.append(n)

    send = sender.wrap(slow)
    started = time.perf_counter()
    for n in (1, 2, 3):
        send(n)
    assert time.perf_counter() - started < 0.5 and got == []
    gate.set()
    assert sender.flush(5) and got == [1, 3]


def test_a_dashboard_command_ends_the_pause_early(tmp_path, monkeypatch):
    monkeypatch.setattr(control_channel, "CONTROL_DIR", tmp_path)
    naps = []
    assert control_channel.wait(15, sleep=naps.append) is False and sum(naps) == 15

    def command_arrives(seconds):
        naps.append(seconds)
        if len(naps) == 2:
            (tmp_path / "cmd_1_x.json").write_text("{}")
    naps.clear()
    assert control_channel.wait(15, sleep=command_arrives) is True and sum(naps) == 2
    naps.clear()
    assert control_channel.wait(15, sleep=naps.append) is True and naps == [1.0]   # never zero sleep


# ---------- stocks ----------
def _series(last=10.0):
    return {"dates": ["2026-11-24", "2026-11-25"], "open": [9.0, last], "high": [9.0, last], "low": [9.0, last],
            "close": [9.0, last], "adj": [9.0, last], "volume": [1.0, 2.0], "dividends": [("2026-11-24", 0.5)]}


@pytest.fixture
def clean_us(tmp_path, monkeypatch):
    monkeypatch.setenv("STOCKS_DATA_DIR", str(tmp_path))
    for store in (us._cache, us._failed, us._live, us._inflight):
        store.clear()
    monkeypatch.setattr(us, "_restored", False)
    yield tmp_path
    us._cache.clear()


def test_snapshot_round_trip_rejects_old_damaged_or_mismatched_files(clean_us):
    snapshot.save({"X": (1000.0, _series())}, "1970-01-02")
    assert snapshot.load("1970-01-02", now=1100)["X"] == (1000.0, _series())
    assert snapshot.load("2000-01-01", now=1100) == {}
    assert snapshot.load("1970-01-02", now=1000 + snapshot.MAX_AGE + 1) == {}
    (clean_us / "us_history.npz").write_bytes(b"not a zip")
    assert snapshot.load("1970-01-02", now=1100) == {}


def test_saved_history_is_returned_at_once_and_replaced_behind(clean_us, monkeypatch):
    snapshot.save({"X": (time.time() - us.CACHE_TTL - 5, _series(10.0))}, us.HISTORY_START)
    release = threading.Event()

    def slow_download(symbols, period=""):
        release.wait(5)
        return {s: _series(99.0) for s in symbols}
    monkeypatch.setattr(us, "_download", slow_download)
    started = time.perf_counter()
    found, stale, _ = us.get_series(["X"])
    assert time.perf_counter() - started < 1 and found["X"]["close"][-1] == 10.0 and stale == ["X"] and us.busy()
    us.get_series(["X"])                                    # no second download while one is running
    assert list(us._inflight) == ["X"]
    release.set()
    for _ in range(100):
        if not us.busy():
            break
        time.sleep(0.05)
    assert us.get_series(["X"])[0]["X"]["close"][-1] == 99.0


def test_two_first_requests_share_one_download(clean_us, monkeypatch):
    calls = []

    def download(symbols, period=""):
        calls.append(list(symbols))
        time.sleep(0.3)
        return {s: _series() for s in symbols}
    monkeypatch.setattr(us, "_download", download)
    results = []
    threads = [threading.Thread(target=lambda: results.append(us.get_series(["X"])[0])) for _ in range(2)]
    for thread in threads:
        thread.start()
        time.sleep(0.05)
    for thread in threads:
        thread.join(5)
    assert calls == [["X"]] and all("X" in r for r in results) and len(results) == 2


def test_rows_are_rebuilt_only_when_their_data_changes():
    series, figures = _series(), {}
    first = service._us_row("CACHE", "n", "stock", series, figures)
    assert service._us_row("CACHE", "n", "stock", series, figures) is first
    assert service._us_row("CACHE", "n", "stock", _series(11.0), figures)["price"] == 11.0
    assert service._us_row("CACHE", "n", "stock", series, {"beta": 2})["fund"]["beta"] == 2


def test_dashboard_compresses_large_replies():
    from fastapi.testclient import TestClient
    from dashboard.app import app
    reply = TestClient(app).get("/stocks-assets/stocks.js", headers={"Accept-Encoding": "gzip"})
    assert reply.headers.get("content-encoding") == "gzip"
