"""
MetaTrader 5 (MT5) execution manager.

Connects to a locally-running MT5 terminal via the MetaTrader5 Python package.
Supports all major forex pairs, gold (XAUUSD), crypto (BTCUSD), and CFDs.

Key differences from ccxt/OANDA:
- MT5 uses a symbol-based model (XAUUSD, EURUSD, etc.)
- Volume is in lots, not units or notional
- Stop-loss/take-profit are attached at order time
- Requires the MetaTrader5 terminal to be running on the same machine
"""
import os
import math
import uuid
import logging
from datetime import datetime, timezone

from core.mt5_client import get_mt5
from core.fee_manager import FeeModel

logger = logging.getLogger("mt5_executor")

# Fallback contract size when the broker has not published symbol_info yet.
# 100,000 units/lot is the standard for FX majors; gold is 100. Used only for
# notional estimates, never to place an order.
_DEFAULT_CONTRACT_SIZE = 100000.0


class MT5Executor:
    def __init__(self, state_manager, risk_manager, notifier,
                 login: int = 0, password: str = "", server: str = "",
                 dry_run: bool = True, allow_min_lot: bool = False,
                 max_lot: float = 0, max_open_trades: int = 0,
                 max_daily_loss_pct: float = 0, fee_model=None):
        self.state = state_manager
        # Bridge-side hard guards. The engine already runs a risk manager, but
        # it lives on the Ubuntu host — if that host is compromised, misbehaves,
        # or the RPC link is replayed, these are the last thing standing
        # between a bad order and a filled one. The Windows side enforces them
        # independently.
        self.max_lot = max_lot
        self.max_open_trades = max_open_trades
        self.max_daily_loss_pct = max_daily_loss_pct
        self._bridge_rejected_today = 0
        # MT5's smallest order (0.01 lot) is ~$1,000 of EURUSD / ~$4,000 of gold.
        # When the risk-sized position is smaller, skip the trade unless the
        # oversized minimum lot is explicitly allowed (e.g. on a demo account).
        self.allow_min_lot = allow_min_lot
        self._min_lot_alerted = {}  # symbol -> date, so the 15s loop alerts once a day
        self.risk = risk_manager
        self.notifier = notifier
        self.dry_run = dry_run
        # One cost model for the whole process, shared with the ccxt
        # executors. MT5 charges no separate commission — its cost is in the
        # spread, which is already inside the fill prices — so the configured
        # rate is 0. It still goes through FeeModel so that a broker that DOES
        # levy a commission (or an operator who models spread as a bps cost) is
        # priced, and so the reported $0.00 is a stated zero rather than an
        # argument nobody passed.
        self.fees = fee_model or FeeModel()
        self.login = login
        self.password = password
        self.server = server
        self._connected = False
        # Set by the engine for demo-order mode: every real order then re-checks that the
        # terminal is still on a demo account, not just at start-up.
        self.require_demo = False

    def ensure_connected(self) -> bool:
        """Reconnect after a terminal restart or network drop. Cheap when healthy."""
        try:
            if get_mt5().account_info() is not None:
                return True
        except Exception:
            pass
        self._connected = False
        logger.warning("MT5 not answering, reconnecting")
        return self.connect()

    def healthy(self) -> bool:
        """For the outside heartbeat: terminal online and still on the configured account."""
        try:
            mt5 = get_mt5()
            term = mt5.terminal_info()
            return bool(term) and bool(getattr(term, "connected", True)) and not self._account_problem(mt5)
        except Exception:
            return False

    def _account_problem(self, mt5) -> str:
        """Why an order must NOT be sent to the account the terminal is on right now, or ''.
        The terminal is shared and can be switched to another (real money) account while
        the engine runs."""
        if not self.login and not self.require_demo:
            return ""
        info = mt5.account_info()
        if info is None:
            return "MT5 gives no account information"
        if self.login and int(info.login) != int(self.login):
            return f"the terminal is on account {info.login}, not the configured {self.login}"
        if self.require_demo and int(getattr(info, "trade_mode", 2)) != 0 \
                and "demo" not in str(self.server).lower():
            return "the terminal's account is not a demo account"
        return ""

    def connect(self) -> bool:
        """Initialize connection to the MT5 terminal."""
        try:
            mt5 = get_mt5()
            # Pin the terminal (several installs may exist) and bound the wait so a
            # missing/unresponsive terminal fails fast instead of hanging startup.
            kwargs = {"timeout": 30000}
            term_path = os.environ.get("MT5_TERMINAL_PATH", "").strip()
            if term_path:
                kwargs["path"] = term_path
            initialized = mt5.initialize(**kwargs)
        except ImportError:
            logger.error("MetaTrader5 package not installed (Windows only). "
                         "On Linux set MT5_RPC_HOST to the mt5 container.")
            return False
        except Exception as e:
            logger.error(f"MT5 bridge unreachable: {e}")
            return False

        if not initialized:
            logger.error(f"MT5 initialize failed: {mt5.last_error()}")
            return False

        info0 = mt5.account_info()
        already = bool(info0 and self.login and int(info0.login) == int(self.login))
        if self.login and not already:
            authorized = mt5.login(self.login, password=self.password, server=self.server)
            if not authorized:
                logger.error(f"MT5 login failed: {mt5.last_error()}")
                mt5.shutdown()
                return False

        self._connected = True
        info = mt5.account_info()
        if info:
            logger.info(f"MT5 connected: {info.login} @ {info.server}, "
                       f"Balance: {info.balance}, Leverage: 1:{info.leverage}")
        return True

    def shutdown(self):
        try:
            mt5 = get_mt5()
            mt5.shutdown()
        except Exception:
            pass
        self._connected = False

    def _new_client_order_id(self, symbol: str) -> str:
        return f"bot-mt5-{symbol}-{uuid.uuid4().hex[:12]}"

    @staticmethod
    def _filling_mode(mt5, info) -> int:
        """Pick a filling mode the broker supports for this symbol (bit 1 = FOK, bit 2 = IOC)."""
        if info.filling_mode & 1:
            return mt5.ORDER_FILLING_FOK
        if info.filling_mode & 2:
            return mt5.ORDER_FILLING_IOC
        return mt5.ORDER_FILLING_RETURN

    def _get_lot_size(self, symbol: str, notional_usd: float, price: float) -> float:
        """Convert USD notional to lot size for the given symbol."""
        try:
            mt5 = get_mt5()
            info = mt5.symbol_info(symbol)
            if info is None:
                return 0.0
            lot_step = info.volume_step
            min_lot = info.volume_min
            max_lot = info.volume_max

            # For forex: 1 lot = 100,000 units. For gold: 1 lot = 100 oz.
            # Volume in lots = notional_usd / (lot_size_in_units * price)
            # Simplified: lots = notional_usd / (contract_size * price)
            contract_size = info.trade_contract_size
            if contract_size and price > 0:
                lots = notional_usd / (contract_size * price)
            else:
                lots = notional_usd / (price * 100000) if price > 0 else 0

            if lots < min_lot:
                unit_value = (contract_size or 100000) * price
                if not self.allow_min_lot:
                    today = datetime.now(timezone.utc).date()
                    if self._min_lot_alerted.get(symbol) == today:
                        return 0.0
                    self._min_lot_alerted[symbol] = today
                    self.notifier.notify("trade_rejected",
                        f"MT5 {symbol} skipped: position ${notional_usd:.2f} is below the minimum "
                        f"{min_lot} lot (~${min_lot * unit_value:,.0f}). Raise the trading balance "
                        f"or set execution.mt5_allow_min_lot: true (demo accounts).")
                    return 0.0
                logger.warning(f"MT5 {symbol}: using minimum lot {min_lot} "
                               f"(~${min_lot * unit_value:,.0f}) for a ${notional_usd:.2f} position")

            # Round DOWN to the lot step: rounding up would exceed the approved size.
            lots = max(min_lot, min(max_lot, lots))
            lots = math.floor(lots / lot_step + 1e-9) * lot_step
            return round(max(min_lot, lots), 8)
        except Exception as e:
            logger.error(f"Failed to calculate lot size: {e}")
            return 0.0

    def _contract_size(self, symbol: str) -> float:
        """Units per lot for this symbol, as the broker publishes it."""
        try:
            mt5 = get_mt5()
            info = mt5.symbol_info(symbol)
            size = float(getattr(info, "trade_contract_size", 0) or 0) if info else 0.0
            return size or _DEFAULT_CONTRACT_SIZE
        except Exception:
            return _DEFAULT_CONTRACT_SIZE

    def _notional_usd(self, symbol: str, lots: float, price: float) -> float:
        """USD value of a lot-denominated position.

        MT5 sizes in lots, so price x amount is meaningless on its own: 0.1
        lots of XAUUSD moving $10 is $100 of profit, not $1. Every notional
        figure the reports show (size, fee, P&L) has to go through here or it
        is off by the contract size.
        """
        if not lots or not price:
            return 0.0
        return float(lots) * self._contract_size(symbol) * float(price)

    def _bridge_guard(self, symbol: str, lots: float) -> str:
        """Hard limits enforced independently of the engine's risk manager.
        Returns a reason string if the order must be refused, else ''. These
        caps are deliberately redundant: the bridge must not trust the caller,
        because the caller's host is the thing that might be compromised."""
        if self.max_lot and lots > self.max_lot:
            return f"lot {lots} exceeds bridge max_lot {self.max_lot}"
        if self.max_open_trades:
            open_n = len([p for p in self.state.get_open_positions()
                          if (p.get("exchange") or "").lower() == "mt5"])
            if open_n >= self.max_open_trades:
                return f"bridge max_open_trades {self.max_open_trades} reached ({open_n} open)"
        if self.max_daily_loss_pct:
            rs = self.state.get_risk_state()
            balance = rs.get("trading_balance", 0) or 0
            daily_pnl = rs.get("daily_pnl", 0) or 0
            limit = -abs(balance * self.max_daily_loss_pct / 100)
            if daily_pnl <= limit:
                return f"daily PnL {daily_pnl:.2f} breached bridge limit {limit:.2f}"
        return ""

    def _alert_bridge_reject(self, reason: str):
        """One alert per rejection burst. The 15s loop would otherwise emit the
        same message thousands of times a day and bury everything else."""
        today = datetime.now(timezone.utc).date()
        if self._bridge_rejected_today == today:
            return
        self._bridge_rejected_today = today
        logger.error(f"MT5 bridge guard rejected: {reason}")
        self.notifier.notify("trade_rejected",
                             f"MT5 BRIDGE GUARD refused an order: {reason}. The bridge is "
                             f"enforcing its own limits and is not trusting the engine.",
                             priority="high")

    def open_trade(self, symbol: str, side: str, proposed_amount: float,
                    entry_price: float, stop_loss_pct: float, take_profit_pct: float,
                    strategies: list = None, score: float = 0, regime: str = ""):
        decision = self.risk.pre_trade_check(proposed_amount, symbol=symbol, venue="mt5")
        if not decision.allowed:
            self.notifier.notify("trade_rejected", f"MT5 {symbol} {side} rejected: {decision.reason}")
            return None

        client_order_id = self._new_client_order_id(symbol)

        if side in ("buy",):
            sl_price = entry_price * (1 - stop_loss_pct / 100)
            tp_price = entry_price * (1 + take_profit_pct / 100)
            order_type = "buy"
        else:
            sl_price = entry_price * (1 + stop_loss_pct / 100)
            tp_price = entry_price * (1 - take_profit_pct / 100)
            order_type = "sell"

        if self.dry_run:
            fill_price = entry_price
            lots = self._get_lot_size(symbol, decision.position_size, entry_price)
            if lots <= 0:
                return None
        else:
            try:
                mt5 = get_mt5()
                if not self._connected:
                    self.connect()
                problem = self._account_problem(mt5)
                if problem:
                    self._alert_bridge_reject(problem)
                    return None

                mt5.symbol_select(symbol, True)  # must be in Market Watch to trade/quote
                lots = self._get_lot_size(symbol, decision.position_size, entry_price)
                if lots <= 0:
                    return None

                # Re-check the bridge guards against the lot size that was
                # actually resolved, immediately before sending.
                blocked = self._bridge_guard(symbol, lots)
                if blocked:
                    self._alert_bridge_reject(blocked)
                    return None

                info = mt5.symbol_info(symbol)
                tick = mt5.symbol_info_tick(symbol)
                # Stops are set from the live quote: the signal price is the last candle's
                # and a stale one puts the stop at the wrong distance or gets it rejected.
                quote = tick.ask if order_type == "buy" else tick.bid
                direction = 1 if order_type == "buy" else -1
                sl_price = quote * (1 - direction * stop_loss_pct / 100)
                tp_price = quote * (1 + direction * take_profit_pct / 100)
                request = {
                    "action": mt5.TRADE_ACTION_DEAL,
                    "symbol": symbol,
                    "volume": lots,
                    "type": mt5.ORDER_TYPE_BUY if order_type == "buy" else mt5.ORDER_TYPE_SELL,
                    "price": tick.ask if order_type == "buy" else tick.bid,
                    "sl": round(sl_price, info.digits),
                    "tp": round(tp_price, info.digits),
                    "deviation": 20,
                    "magic": 202401,
                    "comment": client_order_id[:31],
                    "type_time": mt5.ORDER_TIME_GTC,
                    "type_filling": self._filling_mode(mt5, info),
                }
                result = mt5.order_send(request)
                partial = getattr(mt5, "TRADE_RETCODE_DONE_PARTIAL", 10010)
                if result is None or result.retcode not in (mt5.TRADE_RETCODE_DONE, partial):
                    err = result.comment if result else "No result"
                    logger.error(f"MT5 order failed: {err}")
                    self.notifier.notify("trade_rejected", f"MT5 order failed: {err}")
                    return None
                # A partial fill IS an open position and must be tracked at its real size.
                if result.retcode == partial:
                    lots = float(getattr(result, "volume", 0) or lots)
                # Some brokers report price 0 on market orders: never record a 0 entry.
                fill_price = result.price or quote
            except Exception as e:
                logger.error(f"MT5 order error: {e}")
                self.notifier.notify("trade_rejected", f"MT5 error: {e}")
                return None

        # The cost of getting in, priced on the USD notional the lot size
        # actually represents. Stored so the close can subtract the real round
        # trip instead of reporting this venue as free.
        entry_notional = self._notional_usd(symbol, lots, fill_price)
        entry_fee = self.fees.cost_for_fill("mt5", symbol, entry_notional)["cost"]
        fee_rate = self.fees.rate_for("mt5", symbol)

        self.state.record_trade_open(
            client_order_id, "mt5", symbol, side, lots,
            fill_price, sl_price, tp_price,
            strategies=strategies, score=score, regime=regime,
            entry_fee=entry_fee, fee_rate=fee_rate,
        )
        self.notifier.notify_trade_opened(
            symbol=symbol, side=side, amount=lots,
            entry_price=fill_price, stop_loss=sl_price,
            take_profit=tp_price, exchange="mt5",
            dry_run=self.dry_run, strategies=strategies,
            score=score, regime=regime,
            entry_fee=entry_fee,
            round_trip_fee=self.fees.cost_estimate("mt5", symbol, entry_notional),
        )
        return client_order_id

    def close_trade(self, client_order_id: str, exit_price: float, reason: str = ""):
        positions = {p["client_order_id"]: p for p in self.state.get_open_positions()}
        pos = positions.get(client_order_id)
        if not pos:
            return

        broker_close = None
        if not self.dry_run:
            try:
                mt5 = get_mt5()
                problem = self._account_problem(mt5)
                if problem:
                    raise RuntimeError(problem)
                ticket = self._find_position_ticket(pos["symbol"], client_order_id)
                if ticket:
                    close_type = mt5.ORDER_TYPE_SELL if pos["side"] == "buy" else mt5.ORDER_TYPE_BUY
                    info = mt5.symbol_info(pos["symbol"])
                    tick = mt5.symbol_info_tick(pos["symbol"])

                    request = {
                        "action": mt5.TRADE_ACTION_DEAL,
                        "symbol": pos["symbol"],
                        "volume": pos["amount"],
                        "type": close_type,
                        "position": ticket,
                        "price": tick.bid if pos["side"] == "buy" else tick.ask,
                        "deviation": 20,
                        "magic": 202401,
                        "comment": f"close-{client_order_id}"[:31],
                        "type_time": mt5.ORDER_TIME_GTC,
                        "type_filling": self._filling_mode(mt5, info),
                    }
                    result = mt5.order_send(request)
                    if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
                        raise RuntimeError(result.comment if result else f"No result {mt5.last_error()}")
                else:
                    # No open position found. Record a close only if the broker's deal
                    # history confirms one; otherwise keep it open and retry.
                    broker_close = self._broker_close(pos)
                    if broker_close is None:
                        logger.warning(f"MT5 {pos['symbol']}: no open position and no closing "
                                       f"deal yet; keeping it open")
                        return
            except Exception as e:
                # Leave the position open so the monitor retries next tick.
                logger.error(f"MT5 close error: {e}")
                self.notifier.notify("trade_rejected", f"MT5 {pos['symbol']} close failed: {e}",
                                     priority="high")
                return

        if broker_close is not None:
            reason = broker_close["reason"]
        self._record_close(pos, exit_price, reason, broker_close)

    def sync_broker_closes(self) -> int:
        """Record trades the BROKER closed (its stop-loss / take-profit fired, or a manual
        close in the terminal). Without this, a stop hit while price later recovers is never
        recorded, so the loss is missing from the balance, the daily loss limit and the
        consecutive-loss breaker. Returns the number of closes recorded."""
        if self.dry_run:
            return 0
        recorded = 0
        for pos in self.state.get_open_positions():
            if (pos.get("exchange") or "").lower() != "mt5":
                continue
            try:
                if self._find_position_ticket(pos["symbol"], pos["client_order_id"]):
                    continue
                closed = self._broker_close(pos)
            except Exception as e:
                logger.warning(f"MT5 broker sync {pos['symbol']}: {e}")
                continue
            if closed is not None:
                self._record_close(pos, closed["exit_price"], closed["reason"], closed)
                recorded += 1
        return recorded

    def _broker_close(self, pos: dict) -> dict | None:
        """The realised result of a position from MT5 deal history, or None if the history
        does not show it fully closed. Never estimates."""
        mt5 = get_mt5()
        now = int(datetime.now(timezone.utc).timestamp())
        try:
            start = int(datetime.fromisoformat(pos["opened_at"]).timestamp())
        except (KeyError, TypeError, ValueError):
            start = now - 90 * 86400
        # Wide window: deal times are in broker server time, not UTC.
        deals = mt5.history_deals_get(start - 2 * 86400, now + 2 * 86400) or ()
        tag = pos["client_order_id"][:31]
        entry = next((d for d in deals if d.symbol == pos["symbol"] and d.entry == 0
                      and d.comment == tag), None)
        if entry is None:
            return None
        legs = [d for d in deals if d.position_id == entry.position_id]
        exits = [d for d in legs if d.entry != 0]
        volume = sum(d.volume for d in exits)
        if volume + 1e-9 < float(pos["amount"]):
            return None                                   # still (partly) open
        net = sum(d.profit + d.swap + d.commission + getattr(d, "fee", 0.0) for d in legs)
        return {
            "pnl": float(net),
            "exit_price": sum(d.price * d.volume for d in exits) / volume,
            "reason": {4: "stop_loss_hit", 5: "take_profit_hit"}.get(exits[-1].reason,
                                                                    "closed_at_broker"),
        }

    def _record_close(self, pos: dict, exit_price: float, reason: str,
                      broker_close: dict = None):
        client_order_id = pos["client_order_id"]

        # ── Gross vs net ───────────────────────────────────────────────
        # `amount` is lots, so a raw (exit - entry) * amount is wrong by the
        # contract size — 0.1 lots of gold moving $10 is $100, not $1. Gross is
        # the price move on the real notional; the broker's own calculation is
        # the authority on what actually landed in the account, because it also
        # applies contract size, currency conversion and the spread.
        direction = 1 if pos["side"] == "buy" else -1
        lots = float(pos["amount"])
        contract_size = self._contract_size(pos["symbol"])
        gross_pnl = direction * (exit_price - pos["entry_price"]) * lots * contract_size
        if broker_close is not None:               # the fill the broker actually reports
            exit_price = broker_close["exit_price"]
            gross_pnl = direction * (exit_price - pos["entry_price"]) * lots * contract_size
        exit_notional = self._notional_usd(pos["symbol"], lots, exit_price)

        entry_fee = float(pos.get("entry_fee") or 0.0)
        exit_fee_info = self.fees.cost_for_fill("mt5", pos["symbol"], exit_notional)
        exit_fee = exit_fee_info["cost"]

        broker_pnl = broker_close["pnl"] if broker_close is not None else None
        if broker_pnl is None:
            try:
                mt5 = get_mt5()
                open_type = mt5.ORDER_TYPE_BUY if pos["side"] == "buy" else mt5.ORDER_TYPE_SELL
                calc = mt5.order_calc_profit(open_type, pos["symbol"], lots,
                                             pos["entry_price"], exit_price)
                if calc is not None:
                    broker_pnl = float(calc)
            except Exception as e:
                logger.warning(f"MT5 order_calc_profit failed, using modelled P&L: {e}")

        if broker_pnl is not None:
            # The broker's realized figure is already net of the spread and any
            # commission it charged, so it is the number the balance, the daily
            # P&L and the circuit breakers must run on. Report the gap between
            # it and the price move as the cost actually taken, floored at zero
            # (a favourable fill is a better price, not a negative fee).
            pnl = broker_pnl
            measured_cost = gross_pnl - broker_pnl
            if measured_cost > 0:
                gross_pnl = broker_pnl + measured_cost
                exit_fee = measured_cost
        else:
            pnl = gross_pnl - entry_fee - exit_fee
        total_fees = entry_fee + exit_fee

        # Get trade metadata
        from sqlalchemy.orm import Session
        from core.state_manager import TradeRow, engine
        strategies = None
        with Session(engine) as session:
            trade = session.query(TradeRow).filter_by(client_order_id=client_order_id).first()
            if trade and trade.strategies:
                import json
                strategies = json.loads(trade.strategies)

        self.state.record_trade_close(client_order_id, exit_price, pnl, reason,
                                      exit_fee=exit_fee,
                                      fees_are_estimated=exit_fee_info["estimated"])
        self.risk.on_trade_closed(pnl)

        self.notifier.notify_trade_closed(
            symbol=pos["symbol"], side=pos["side"], amount=pos["amount"],
            entry_price=pos["entry_price"], exit_price=exit_price,
            pnl=pnl, exchange="mt5", reason=reason,
            strategies=strategies,
            gross_pnl=gross_pnl, entry_fee=entry_fee, exit_fee=exit_fee,
            fees_are_estimated=exit_fee_info["estimated"],
            opened_at=pos.get("opened_at"),
        )
        logger.info(f"MT5 {pos['symbol']} closed: gross {gross_pnl:.2f}, fees {total_fees:.2f}, "
                    f"net {pnl:.2f}")

    def _find_position_ticket(self, symbol: str, client_order_id: str = "") -> int:
        """Find the ticket of the position this bot order opened (matched by comment)."""
        mt5 = get_mt5()
        positions = mt5.positions_get(symbol=symbol)
        if positions is None:
            # An error is not "no position": treating it as closed would drop a live trade.
            raise RuntimeError(f"MT5 positions_get failed: {mt5.last_error()}")
        for p in positions:
            if client_order_id and p.comment == client_order_id[:31]:
                return p.ticket
        # Fallback: brokers may rewrite comments — take our own (magic) position, but never
        # one still tagged as a different order of this bot.
        for p in positions:
            if p.magic == 202401 and not str(p.comment).startswith("bot-mt5-"):
                return p.ticket
        return 0
