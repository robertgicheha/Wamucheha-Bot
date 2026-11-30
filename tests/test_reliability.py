"""
Regression tests for failures that only show up in unattended running: rejected orders,
a dropped terminal, a switched account, a second copy, and closes after midnight.
"""
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

# Bound at import time by the state manager: must never be the real trading database.
os.environ.setdefault("WAMUCHEHA_DB_PATH",
                      str(Path(tempfile.mkdtemp(prefix="wamucheha-rel-")) / "state.db"))

from core.execution_manager import _held_seconds
from core.fx_trend_broker import BrokerUnavailable, MT5Broker, Position
from core.mt5_executor import MT5Executor
from core.risk_manager import RiskManager
from core.single_instance import acquire_lock
from tests.test_fx_trend_runner import NOW, FakeBroker, bars, runner


def state_of(tmp_path):
    return json.loads((tmp_path / "data/fx_trend_state.json").read_text())


def test_rejected_entry_is_retried_then_marks_the_bar_done(tmp_path):
    b = FakeBroker({"EURUSD": bars()})
    real_open = b.open
    b.open = lambda *a: None
    rn = runner(tmp_path, b)
    assert rn.run_once(NOW)["skipped"] == "retry_pending"
    assert "last_bar" not in state_of(tmp_path)
    b.open = real_open
    rn.run_once(NOW + timedelta(minutes=1))
    assert len(b.opened) == 1
    assert rn.run_once(NOW + timedelta(minutes=2))["skipped"] == "already_processed"


def test_wide_spread_is_retried_only_inside_the_window(tmp_path):
    b = FakeBroker({"EURUSD": bars()}, spread=0.0010)
    rn = runner(tmp_path, b, max_spread_pips=3, entry_retry_hours=2)
    assert rn.run_once(NOW)["skipped"] == "retry_pending"
    rn.run_once(NOW + timedelta(hours=3))                 # window over: give up
    assert state_of(tmp_path)["last_bar"] == "2026-03-03"
    b.spread = 0.0001
    rn.run_once(NOW + timedelta(hours=4))
    assert not b.opened                                   # no late entry


def test_wide_spread_then_normal_spread_enters(tmp_path):
    b = FakeBroker({"EURUSD": bars()}, spread=0.0010)
    rn = runner(tmp_path, b, max_spread_pips=3)
    rn.run_once(NOW)
    b.spread = 0.0001
    rn.run_once(NOW + timedelta(minutes=5))
    assert len(b.opened) == 1


def test_failed_exit_is_retried_past_the_entry_window_and_alerted_once(tmp_path):
    b = FakeBroker({"EURUSD": bars()})
    b.pos.append(Position(99, "EURUSD", -1, 0.1, 1.2, 1.5))
    real_close = b.close
    b.close = lambda pos: False
    sent = []
    rn = runner(tmp_path, b)
    rn.notify = sent.append
    for hours in (0, 1, 12):
        assert rn.run_once(NOW + timedelta(hours=hours))["skipped"] == "retry_pending"
    assert sum("CLOSE FAILED" in m for m in sent) == 1
    b.close = real_close
    rn.run_once(NOW + timedelta(hours=13))
    assert b.closed == ["EURUSD"]


def test_entry_already_made_is_not_repeated_while_another_pair_retries(tmp_path):
    b = FakeBroker({"EURUSD": bars(seed=1), "GBPUSD": bars(seed=2)})
    real_open = b.open
    b.open = lambda pair, *a: None if pair == "GBPUSD" else real_open(pair, *a)
    rn = runner(tmp_path, b)
    rn.run_once(NOW)
    b.pos.clear()                                         # stopped out while GBPUSD retries
    rn.run_once(NOW + timedelta(minutes=1))
    assert [o[0] for o in b.opened] == ["EURUSD"]


def test_stop_already_passed_by_price_closes_the_position(tmp_path):
    b = FakeBroker({"EURUSD": bars()})
    b.pos.append(Position(5, "EURUSD", 1, 0.1, 1.0, 0.5))
    b.quote = lambda pair: SimpleNamespace(bid=0.6, ask=0.6001, spread_pips=1.0)
    runner(tmp_path, b).run_once(NOW)
    assert b.closed == ["EURUSD"] and not b.modified and not b.opened


def test_kill_switch_does_not_report_flat_until_it_is(tmp_path):
    b = FakeBroker({"EURUSD": bars()})
    b.pos.append(Position(99, "EURUSD", 1, 0.1, 1.2, 1.1))
    real_close = b.close
    b.close = lambda pos: False
    (tmp_path / "data").mkdir()
    (tmp_path / "data/fx_trend.KILL").write_text("x")
    rn = runner(tmp_path, b)
    assert rn.run_once(NOW)["skipped"] == "kill_pending"  # the script keeps looping
    b.close = real_close
    assert rn.run_once(NOW)["skipped"] == "kill_switch"


class _Terminal:
    def __init__(self, login=1, positions=(), trade_mode=0):
        self.info = SimpleNamespace(login=login, server="Broker-Demo", trade_mode=trade_mode, equity=100.0)
        self._positions = positions

    def account_info(self):
        return self.info

    def positions_get(self, **kw):
        return self._positions

    def last_error(self):
        return (-1, "terminal gone")


def test_terminal_error_is_not_read_as_flat():
    with mock.patch("core.fx_trend_broker.get_mt5", return_value=_Terminal(positions=None)):
        with pytest.raises(BrokerUnavailable):
            MT5Broker(magic=1).positions()


def test_account_switch_stops_the_daily_bot():
    term = _Terminal(login=1)
    with mock.patch("core.fx_trend_broker.get_mt5", return_value=term):
        broker = MT5Broker(magic=1)
        broker.ensure_ready()
        term.info = SimpleNamespace(login=2, server="Broker-Live", trade_mode=2)
        with pytest.raises(BrokerUnavailable):
            broker.ensure_ready()


@pytest.mark.parametrize("login, trade_mode, blocked", [(1, 0, False), (2, 0, True), (1, 2, True)])
def test_engine_refuses_orders_on_the_wrong_account(login, trade_mode, blocked):
    ex = MT5Executor(None, None, None, login=1, server="Broker")
    ex.require_demo = True
    assert bool(ex._account_problem(_Terminal(login=login, trade_mode=trade_mode))) is blocked


def test_engine_lot_size_is_never_rounded_up():
    info = SimpleNamespace(volume_step=0.01, volume_min=0.01, volume_max=100.0, trade_contract_size=100.0)
    ex = MT5Executor(None, None, None)
    with mock.patch("core.mt5_executor.get_mt5",
                    return_value=SimpleNamespace(symbol_info=lambda s: info)):
        assert ex._get_lot_size("XAUUSD", 7_960.0, 4_000.0) == pytest.approx(0.01)  # 0.0199 lots


def test_close_after_midnight_counts_toward_today():
    saved = {"trading_balance": 1000.0, "daily_pnl": -40.0, "daily_reset_at": "2000-01-01",
             "consecutive_losses": 0, "peak_balance": 1000.0, "payout_baseline": 1000.0}
    state = SimpleNamespace(get_risk_state=lambda: dict(saved),
                            update_risk_state=lambda **kw: saved.update(kw))
    config = {"account": {"stake_amount": 1},
              "risk": {"max_consecutive_losses": 8, "profit_policy": "split"}}
    RiskManager(state, config, mock.Mock()).on_trade_closed(-10.0)
    assert saved["daily_pnl"] == -10.0
    assert saved["daily_reset_at"] == datetime.now(timezone.utc).date().isoformat()


def test_held_seconds_accepts_the_stored_iso_time():
    an_hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    assert _held_seconds(an_hour_ago) == pytest.approx(3600, abs=5)
    assert _held_seconds(None) == 0.0


def test_only_one_copy_can_hold_the_lock(tmp_path):
    first = acquire_lock(tmp_path / "bot.lock")
    assert first is not None
    if sys.platform != "win32":
        pytest.skip("same-process flock semantics differ outside Windows")
    assert acquire_lock(tmp_path / "bot.lock") is None
    first.close()
    assert acquire_lock(tmp_path / "bot.lock") is not None
