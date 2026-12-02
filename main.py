"""
Main entry point — run this on the VPS.

Wires together state, risk, execution, and alerting for two asset classes:
- Crypto (Binance, OKX, Bybit via ccxt)
- Gold (XAUUSD via MT5)

Architecture layers:
  Strategy: 20-strategy adaptive ensemble (10 categories)
  Aggregation: Signal aggregator with conflict resolution
  Risk: Portfolio-level risk (correlation, asset-class caps, position reconciliation)
  Execution: ccxt (crypto) / MT5 (gold) with slippage tracking
  Data: Feature store with indicator caching
  Monitoring: Structured JSON logging, API failure tracking, strategy performance
"""
import os
import sys
import time
import yaml
import pandas as pd
from dotenv import load_dotenv

from core.state_manager import StateManager
from core.risk_manager import RiskManager
from core.execution_manager import ExecutionManager
from core.mt5_executor import MT5Executor
from core.feature_store import init_feature_store, get_feature_store
from core.fee_manager import FeeModel
from core.structured_logger import (
    slippage_tracker, api_failure_tracker, strategy_perf_tracker,
    log_trade_open, log_trade_close, log_signal, log_risk_event, log_system_event,
    heartbeat, install_error_capture,
)
from core import control_channel, dry_test
from alerts.notifier import Notifier
# Imported as `fm`, not `f`: this module already binds `f` to a file handle
# (the config load below, and the retrain stamp), and because both are
# module-scope that second binding silently replaces this one. The engine then
# died at start-up with "'TextIOWrapper' object has no attribute 'venue_name'".
from alerts import formatting as fm
from data_feeds.feed_router import FeedRouter, find_symbol
from strategy.technical_strategy import (
    detect_cross_exchange_arbitrage, detect_triangular_arbitrage,
    generate_portfolio_rotation_signal, generate_dca_signal,
    generate_safe_haven_rotation_signal,
)
from strategy.signal_aggregator import SignalAggregator
from strategy import decision
from ml.lstm_predictor import LSTMPricePredictor
from core.position_monitor import check_and_close_positions
from core.market_hours import market_is_open
from reporting.hourly_report import HourlyReporter
from reporting.session_report import SessionReporter
from reporting.trade_digest import TradeDigest
from core import demo_evaluation
from core.single_instance import acquire_lock
from core.healthcheck import Pinger
from core.market_intelligence import MarketIntelligence

load_dotenv()

LIVE_TRADING = os.environ.get("LIVE_TRADING", "false").lower() == "true"

with open("config/config.yaml") as f:
    CONFIG = yaml.safe_load(f)

_env_stake = os.environ.get("STAKE_AMOUNT")
if _env_stake is not None:
    try:
        CONFIG["account"]["stake_amount"] = float(_env_stake)
        print(f"Stake amount overridden by .env: ${float(_env_stake):.2f}")
    except ValueError:
        print(f"WARNING: Invalid STAKE_AMOUNT '{_env_stake}' in .env — using config.yaml default")

# Separate from the stake: how much capital you're actually choosing to
# trade with. Only takes effect on true first run (see StateManager) — on
# every later start this is a no-op and the persisted, accumulated balance
# is what's used, same as before this existed.
_env_initial_balance = os.environ.get("TRADING_BALANCE")
INITIAL_TRADING_BALANCE = 0.0
if _env_initial_balance is not None:
    try:
        INITIAL_TRADING_BALANCE = float(_env_initial_balance)
    except ValueError:
        print(f"WARNING: Invalid TRADING_BALANCE '{_env_initial_balance}' in .env — treating as unset")

# Fallback seed for a fresh state DB, applied in main() once peak_balance
# is still 0. Independent of INITIAL_TRADING_BALANCE, which StateManager
# consumes at construction.
_env_balance = os.environ.get("TRADING_BALANCE")
if _env_balance is not None:
    try:
        CONFIG["account"]["trading_balance"] = float(_env_balance)
    except ValueError:
        print(f"WARNING: Invalid TRADING_BALANCE '{_env_balance}' in .env — using config.yaml default")


# DISABLE_VENUES=okx,binance switches venues off without editing config.yaml. The native
# engine uses it to stop simulated OKX crypto while crypto trades on the MT5 demo instead;
# the Docker engine (no MT5) leaves it blank.
_disabled_venues = {v.strip().lower() for v in os.environ.get("DISABLE_VENUES", "").split(",") if v.strip()}
for _ex in CONFIG.get("execution", {}).get("exchanges", []):
    if _ex.get("name", "").lower() in _disabled_venues and _ex.get("enabled"):
        _ex["enabled"] = False
        print(f"Venue '{_ex['name']}' disabled by DISABLE_VENUES")


def build_notifier():
    return Notifier(
        telegram_token=os.environ.get("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID"),
        email_cfg={
            "address": os.environ.get("EMAIL_ADDRESS"),
            "app_password": os.environ.get("EMAIL_APP_PASSWORD"),
            "to": os.environ.get("EMAIL_TO"),
            "smtp_host": os.environ.get("EMAIL_SMTP_HOST"),
            "smtp_port": int(os.environ.get("EMAIL_SMTP_PORT", 587)),
        },
    )


def load_ml_models(config: dict) -> dict:
    """Load trained ML models for symbols that have them."""
    if not config.get("ml", {}).get("use_lstm", True):
        print("  ML LSTM filter is disabled in config.")
        return {}
    models = {}
    symbols_to_check = []
    for ex_cfg in config.get("execution", {}).get("exchanges", []):
        if ex_cfg.get("enabled"):
            symbols_to_check.extend(ex_cfg.get("markets", []))
    mt5_markets = config.get("execution", {}).get("mt5_markets", [])
    symbols_to_check.extend(mt5_markets)

    for symbol in symbols_to_check:
        predictor = LSTMPricePredictor(symbol=symbol)
        if predictor.load():
            models[symbol] = predictor
            print(f"  Loaded LSTM model for {symbol}")
    return models


def maybe_retrain_models(config: dict, feed_router: FeedRouter, ml_models: dict):
    """Periodically retrain ML models to avoid staleness."""
    if not config.get("ml", {}).get("use_lstm", True):
        return          # LSTM filter is off: nothing to retrain
    retrain_hours = config.get("ml", {}).get("auto_retrain_hours", 168)
    min_samples = config.get("ml", {}).get("min_train_samples", 500)
    retrain_file = "data/.last_retrain"
    os.makedirs("data", exist_ok=True)

    if os.path.exists(retrain_file):
        last = float(open(retrain_file).read().strip())
        if (time.time() - last) < retrain_hours * 3600:
            return

    print("Auto-retraining ML models...")
    all_symbols = []
    for ex_cfg in config.get("execution", {}).get("exchanges", []):
        if ex_cfg.get("enabled"):
            all_symbols.extend(ex_cfg.get("markets", []))
    all_symbols.extend(config.get("execution", {}).get("mt5_markets", []))

    for symbol in all_symbols:
        try:
            df = feed_router.get_ohlcv(symbol, timeframe="15m", limit=min_samples + 200)
            if df is None or len(df) < min_samples:
                continue
            predictor = LSTMPricePredictor(symbol=symbol)
            result = predictor.train(df, epochs=20, verbose=False)
            if result["test_accuracy"] > result["naive_baseline_accuracy"] + 0.02:
                predictor.save()
                ml_models[symbol] = predictor
                print(f"  Retrained {symbol}: acc={result['test_accuracy']:.3f}")
            else:
                print(f"  Skipped {symbol}: no edge (acc={result['test_accuracy']:.3f})")
        except Exception as e:
            print(f"  Retrain failed for {symbol}: {e}")

    with open(retrain_file, "w") as f:
        f.write(str(time.time()))


def get_strategy_signal(feed_router: FeedRouter, symbol: str, trading_balance: float,
                         risk_fraction: float, ml_models: dict = None,
                         market_regime: dict = None,
                         news_sentiment=None,
                         strategy_cfg: dict = None,
                         feature_store=None,
                         signal_aggregator: SignalAggregator = None,
                         allow_risk_off: bool = False) -> dict | None:
    """Strategy signal with FeatureStore caching, ML filter, sentiment, regime
    adjustment, and (if signal_aggregator is passed) a category-level
    conflict veto. Routed through strategy.decision.evaluate() so this is
    the exact same decision logic strategy/backtester.py exercises."""
    cfg = strategy_cfg or CONFIG.get("strategy", {})
    ml_confidence = CONFIG.get("ml", {}).get("lstm_min_confidence", 0.6)
    min_aggregator_confidence = cfg.get("min_aggregator_confidence", 0.3)

    # Use feature store for cached indicators (avoids recomputing every tick)
    has_indicators = feature_store is not None
    if feature_store:
        df = feature_store.get(symbol, "15m", 200)
    else:
        try:
            df = feed_router.get_ohlcv(symbol, timeframe="15m", limit=200)
        except Exception as e:
            api_failure_tracker.record_failure(symbol.split("/")[0], e, "get_ohlcv")
            return None

    if df is None or len(df) < 50:
        return None

    # Volatility guard: no new entry on a symbol whose latest 15m candle moved violently.
    candle = df.iloc[-1]
    limit_pct = CONFIG.get("risk", {}).get("volatility_circuit_breaker_pct", 0)
    if limit_pct and (candle["high"] - candle["low"]) / candle["open"] * 100 >= limit_pct:
        return None

    predictor = ml_models.get(symbol) if ml_models else None

    # Fetch sentiment for this symbol if available
    sentiment_score = None
    if news_sentiment and CONFIG.get("intelligence", {}).get("news_sentiment_enabled", True):
        try:
            sentiment = news_sentiment.get_sentiment(symbol, limit=5)
            if sentiment and sentiment.get("avg_sentiment") is not None:
                sentiment_score = sentiment["avg_sentiment"]
        except Exception:
            pass

    signal = decision.evaluate(
        df, risk_fraction, trading_balance,
        cfg=cfg,
        sentiment_score=sentiment_score,
        lstm_predictor=predictor,
        ml_min_confidence=ml_confidence,
        aggregator=signal_aggregator,
        min_aggregator_confidence=min_aggregator_confidence,
        _df_has_indicators=has_indicators,
        symbol=symbol,
    )

    if signal is None:
        return None

    # Log the signal
    log_signal(symbol, signal["side"], signal.get("score", 0),
               [], market_regime.get("regime", "unknown") if market_regime else "unknown",
               signal.get("strategies", []))

    # Market regime filter: reduce confidence in risk-off environments
    return demo_evaluation.risk_off_filter(signal, market_regime, allow_risk_off)


def mt5_account_is_demo(server: str = "") -> bool:
    """True only if the BROKER says the connected MT5 account is a demo account.

    MT5 reports this itself (account trade_mode 0 = demo), which is far more reliable than
    guessing from the server name: Exness demo servers are called "...MT5Trial9", with no
    "demo" in them. A server name that says "demo" is accepted too. Any doubt -> False.
    """
    try:
        from core.mt5_client import get_mt5
        info = get_mt5().account_info()
        if not info:
            return False
        return int(getattr(info, "trade_mode", 2)) == 0 or "demo" in str(server).lower()
    except Exception:
        return False


def sync_demo_balance(state, tolerance_pct: float = 0.5):
    """Align the trading balance with the MT5 DEMO account's balance.

    Only used for a demo server with MT5_DEMO_ORDERS=true: the dashboard should then
    show the demo money, and position sizing (a % of trading balance) should size from
    it. Skipped while a position is open (it would distort P&L). Resets the peak and
    payout baseline too, otherwise the jump would read as an instant profit or drawdown.
    Returns the new balance, or None if nothing changed.
    """
    try:
        from core.mt5_client import get_mt5
        info = get_mt5().account_info()
        if not info:
            return None
        bal = float(info.balance)
        rs = state.get_risk_state()
        cur = float(rs.get("trading_balance") or 0.0)
        if bal <= 0 or (cur and abs(bal - cur) / cur * 100 < tolerance_pct):
            return None
        if state.get_open_positions():
            return None
        state.update_risk_state(trading_balance=bal, peak_balance=bal, payout_baseline=bal,
                                daily_pnl=0.0, consecutive_losses=0)
        return bal
    except Exception as e:
        print(f"  MT5 demo balance sync skipped: {e}")
        return None


RESTART_EXIT_CODE = 3      # "start me again": keep-alive and systemd/Docker relaunch on it


def main():
    lock = acquire_lock("data/engine.lock")
    if lock is None:
        sys.exit("Another engine is already running from this folder.")
    main._lock = lock          # held for the life of the process
    notifier = build_notifier()
    notifier.start_background_delivery()     # a slow alert server must not delay trading
    state = StateManager(
        stake_amount=CONFIG["account"]["stake_amount"],
        initial_trading_balance=INITIAL_TRADING_BALANCE,
    )
    risk = RiskManager(state, CONFIG, notifier)

    # One cost model for the whole process. Every executor prices its fills
    # through this, and the notifier reads it to report the day's gas spend,
    # so a fee can never be counted in one place and forgotten in another.
    fee_model = FeeModel(CONFIG.get("fees"))
    notifier.attach_state(state, fee_model)
    fee_model.reset_daily()

    # A fresh state DB starts at trading_balance=0, and the risk manager
    # rejects every trade at 0. Fund it once (peak_balance 0 = never funded);
    # an existing balance — including one drawn down by losses — is left alone.
    risk_state = state.get_risk_state()
    initial_balance = float(CONFIG["account"].get("trading_balance") or 0)
    if risk_state["peak_balance"] <= 0 and initial_balance > 0:
        state.update_risk_state(trading_balance=initial_balance, peak_balance=initial_balance)
        print(f"Fresh state DB — trading balance set to ${initial_balance:.2f}")

    risk_state = state.get_risk_state()
    notifier.update_start_balance(risk_state.get("trading_balance", 0))

    if risk_state.get("trading_balance", 0) <= 0:
        print(
            "\n*** WARNING: trading_balance is $0 — every trade will be blocked by the "
            "risk manager (RiskManager.pre_trade_check refuses to size a position against "
            "a zero-or-negative balance) until you fund it. This is separate from "
            "STAKE_AMOUNT (which stays protected and is never traded). Set "
            "INITIAL_TRADING_BALANCE in .env and restart to seed it on first run — this "
            "only takes effect once, on true first run; it will NOT touch an existing, "
            "already-funded balance. ***\n"
        )

    feed_router = FeedRouter(CONFIG)
    log_system_event("startup", f"Active feeds: {list(feed_router.get_available_feeds().keys())}")

    # Initialize feature store (precomputed indicator cache)
    strategy_cfg = CONFIG.get("strategy", {})
    feature_store = init_feature_store(feed_router, strategy_cfg)
    log_system_event("startup", "Feature store initialized (indicator caching active)")

    # Initialize signal aggregator (conflict resolution)
    signal_aggregator = SignalAggregator(CONFIG.get("strategy", {}))
    log_system_event("startup", "Signal aggregator initialized (conflict resolution active)")

    log_system_event("startup", "Loading ML models...")
    ml_models = load_ml_models(CONFIG)

    market_intel = MarketIntelligence(CONFIG)

    executors = {}

    def venue_enabled(venue: str) -> bool:
        """Is a venue switched on in config.yaml?

        Every executor must gate on this. OANDA, Alpaca and MT5 are built in
        separate hardcoded blocks rather than the loop below, so without this
        check a venue left `enabled: false` would still construct an executor
        and could trade if its markets were ever listed. That matters because
        ALPACA_PAPER / OANDA_PRACTICE are independent of LIVE_TRADING: they can
        point at production endpoints while the bot is in dry-run, so flipping
        LIVE_TRADING alone would put real money at risk with no second prompt.
        """
        return any(
            ex.get("name") == venue and ex.get("enabled")
            for ex in CONFIG.get("execution", {}).get("exchanges", [])
        )

    # ccxt executors (Binance, OKX, etc.)
    for ex_cfg in CONFIG["execution"]["exchanges"]:
        if not ex_cfg["enabled"]:
            continue
        name = ex_cfg["name"]
        if name in ("binance", "okx", "kraken", "coinbase", "bybit"):
            api_key = os.environ.get(f"{name.upper()}_API_KEY", "")
            api_secret = os.environ.get(f"{name.upper()}_API_SECRET", "")
            passphrase = os.environ.get(f"{name.upper()}_PASSPHRASE", "") or os.environ.get(f"{name.upper()}_API_PASSPHRASE", "")
            executors[name] = ExecutionManager(
                exchange_id=name,
                api_key=api_key,
                api_secret=api_secret,
                state_manager=state,
                risk_manager=risk,
                notifier=notifier,
                dry_run=not LIVE_TRADING,
                fee_model=fee_model,
            )
            if passphrase:
                executors[name].exchange.password = passphrase
            print(f"  {name.upper()} executor initialized")

    # MT5 executor. The server name decides whether this is demo or live:
    # "MetaQuotes-Demo" is a demo server, so capital cannot reach it, but a
    # real broker server name would be live with no separate flag to check.
    mt5_login = int(os.environ.get("MT5_LOGIN", "0") or "0")
    mt5_password = os.environ.get("MT5_PASSWORD", "")
    mt5_server = os.environ.get("MT5_SERVER", "")
    # Opt-in: send REAL orders to the MT5 DEMO account (play money). It only switches on
    # AFTER the broker confirms the connected account is a demo (mt5_account_is_demo), so
    # it can never put real money at risk; it is independent of LIVE_TRADING (which stays
    # false and keeps crypto simulated). Until verified, MT5 orders are simulated.
    mt5_demo_requested = os.environ.get("MT5_DEMO_ORDERS", "false").lower() == "true"
    mt5_demo_orders = False
    if mt5_login and venue_enabled("mt5"):
        print(f"  MT5: login={mt5_login} server={mt5_server} (checking demo/live with the broker...)")
        mt5_exec = MT5Executor(
            state_manager=state,
            risk_manager=risk,
            notifier=notifier,
            login=mt5_login,
            password=mt5_password,
            server=mt5_server,
            dry_run=not LIVE_TRADING,
            allow_min_lot=CONFIG["execution"].get("mt5_allow_min_lot", False),
            # Bridge-side guards, enforced on the Windows box independently of
            # the engine so a compromised engine still cannot place a runaway
            # order. Sized well above what the risk manager allows in normal
            # operation, so they bite on a malfunction rather than on a signal.
            max_lot=CONFIG.get("risk", {}).get("mt5_max_lot", 0),
            max_open_trades=CONFIG.get("risk", {}).get("mt5_max_open_trades", 0),
            max_daily_loss_pct=CONFIG.get("risk", {}).get("mt5_max_daily_loss_pct", 0),
            fee_model=fee_model,
        )
        if mt5_exec.connect():
            executors["mt5"] = mt5_exec
            is_demo = mt5_account_is_demo(mt5_server)
            mt5_exec.is_demo = is_demo
            print(f"  MT5 account is a {'DEMO account (play money)' if is_demo else 'LIVE account (REAL MONEY)'}")
            if mt5_demo_requested and not LIVE_TRADING:
                if is_demo:
                    mt5_demo_orders = True
                    mt5_exec.dry_run = False
                    mt5_exec.require_demo = True
                    mt5_exec.allow_min_lot = True
                else:
                    print("  MT5_DEMO_ORDERS ignored: the broker says this is NOT a demo account, "
                          "so MT5 orders stay simulated.")
            print("  MT5 executor initialized"
                  + (" (DEMO orders ENABLED: real orders on the demo account, no real money)"
                     if mt5_demo_orders else ""))
            if mt5_demo_orders:
                synced = sync_demo_balance(state)
                if synced:
                    print(f"  Trading balance synced to the MT5 demo account: ${synced:,.2f}")
        else:
            print("  WARNING: MT5 connection failed")

    if demo_evaluation.active(CONFIG["execution"], LIVE_TRADING, mt5_demo_orders):
        print("  DEMO EVALUATION: MT5 demo entries are allowed on blocked markets and in risk-off. "
              "Loss limits stay on. Live money is unaffected.")

    # Build unified market list
    all_markets = []
    for ex_cfg in CONFIG["execution"]["exchanges"]:
        if ex_cfg.get("enabled"):
            for symbol in ex_cfg.get("markets", []):
                all_markets.append((ex_cfg["name"], symbol))

    for symbol in CONFIG.get("execution", {}).get("mt5_markets", []):
        all_markets.append(("mt5", symbol))

    # A market whose venue has no executor (MT5 inside Linux/Docker, MT5 not logged in,
    # a venue that failed to connect) can never trade. Say so once and drop it, rather
    # than polling it forever or reporting it as a market the bot is trading.
    skipped = [f"{v}:{s}" for v, s in all_markets if v not in executors]
    if skipped:
        print(f"  Skipping markets with no connected venue: {', '.join(skipped)}")
    all_markets = [(v, s) for v, s in all_markets if v in executors]

    print(f"\nTrading {len(all_markets)} symbols across {len(executors)} exchanges/brokers")
    if LIVE_TRADING:
        mode_str = "LIVE — REAL MONEY"
    elif mt5_demo_orders:
        _sim = [n for n in executors if n != "mt5"]
        mode_str = ("DEMO TRADING (real orders on the MT5 demo account, play money"
                    + (f"; {', '.join(_sim)} simulated" if _sim else "") + ")")
    else:
        mode_str = "DRY-RUN (simulated, no real orders)"
    print(f"*** MODE: {mode_str} ***")
    print(f"Strategy: 20-strategy adaptive ensemble (10 categories) + portfolio-level strategies")
    print(f"Costs: taker {fee_model.taker_bps:.0f}bps base, network fee "
          f"~{fee_model.network_fee_for():.2f} USD on {fee_model.network}")
    log_system_event("startup",
        f"Bot started in {mode_str}. {len(all_markets)} symbols, {len(executors)} brokers, "
        f"{len(ml_models)} ML models. 20-strategy adaptive ensemble + feature store + "
        f"signal aggregation + portfolio risk active.")
    # Startup is one of the few messages that earns its place: it is the only
    # time the operator learns which mode, which venues and which cost model
    # the process actually came up with — all three of which can differ from
    # what the .env appears to say.
    # Startup is the one message where the reader has no other source: it is
    # the only time they learn which mode, which venues and which cost model
    # the process actually came up with, and all three can differ from what
    # the .env appears to say. So it says the real balance, the real venue
    # count, and what the money is already committed to — not a summary of
    # settings the operator set deliberately.
    venue_lines = []
    for v, x in executors.items():
        live = not getattr(x, "dry_run", True)
        venue_lines.append(
            f"{fm.venue_name(v)} ({'LIVE' if live else 'paper'})")
    notifier.notify(
        "startup",
        f"{'🟢' if LIVE_TRADING else '🟡'} {mode_str}\n"
        f"🏦 Venues: {', '.join(venue_lines) or 'none'}\n"
        f"📊 Markets: {len(all_markets)}\n"
        f"⛽ Cost model: {fee_model.taker_bps:.0f}bps taker base · gas ~"
        f"{fee_model.network_fee_for():.2f} USD on {fee_model.network}\n"
        f"💼 Balance: {risk_state.get('trading_balance', 0):.2f} USD",
        priority="high" if LIVE_TRADING else "normal",
    )

    # Control is done from the dashboard (/admin), not chat bots.

    # 6-hour and 24-hour reports. The old 60-minute reporter fired 24 times a
    # day, almost all of them reporting no change, and that is exactly how a
    # notification channel gets trained into being ignored.
    session_reporter = SessionReporter(
        state, notifier, risk_manager=risk,
        window_hours=CONFIG.get("reporting", {}).get("window_report_hours", 6),
        day_hours=CONFIG.get("reporting", {}).get("day_report_hours", 24),
    )

    # The 5-minute trade digest. Trades are batched into it rather than
    # messaged one at a time, and a window with no closed trades sends
    # nothing at all — see reporting/trade_digest.py for why that silence is
    # the feature and not a gap.
    trade_digest = TradeDigest(
        state, notifier,
        interval_seconds=CONFIG.get("reporting", {}).get("digest_interval_seconds", 300),
        risk_manager=risk,
    )

    # Record the run start before anything else can fail. Without this the
    # 24-hour report has no uptime to report, and a bot that dies during
    # start-up leaves no evidence it was ever attempted.
    install_error_capture()
    heartbeat.beat(health="starting", force=True)

    pinger = Pinger(os.environ.get("ENGINE_HEALTHCHECK_URL"))
    mt5_expected = bool(mt5_login) and venue_enabled("mt5")     # also unhealthy if it never connected

    last_retrain_check = 0
    news = None            # news sentiment (NewsAPI) was removed; the strategy runs without it

    standby = False
    forced_dry = False          # set by the dashboard "dry_run" verb; cleared only by a restart

    def mode_label() -> str:
        live = LIVE_TRADING and not forced_dry
        if live:
            return "LIVE - REAL MONEY"
        if mt5_demo_orders and not forced_dry:
            sim = [n for n in executors if n != "mt5"]
            return "DEMO TRADING: MT5 demo orders (play money)" + (f"; {', '.join(sim)} simulated" if sim else "")
        return "DRY-RUN (simulated)"

    def publish_mode():
        """Tell the dashboard what mode we are in and whether the kill switch is armed."""
        rs = state.get_risk_state()
        heartbeat.extra.update({
            "mode": mode_label(), "live": bool(LIVE_TRADING and not forced_dry),
            "mt5_demo": bool(mt5_demo_orders and not forced_dry),
            "kill_switch": str(rs.get("halt_reason") or "").startswith("KILL SWITCH"),
            "markets": [f"{v}:{sym}" for v, sym in all_markets],
        })

    def close_all_positions(reason: str) -> int:
        closed = 0
        for pos in state.get_open_positions():
            ex = executors.get(pos["exchange"])
            if ex is None:
                continue
            try:
                px = feed_router.latest_price(pos["symbol"])
                ex.close_trade(pos["client_order_id"], px, reason)
                # close_trade keeps the position when the broker refuses: count real closes only.
                if pos["client_order_id"] not in {p["client_order_id"] for p in state.get_open_positions()}:
                    closed += 1
            except Exception as e:
                print(f"Kill switch: could not close {pos['symbol']}: {e}")
        return closed

    def apply_dashboard_commands():
        """Execute queued dashboard commands. Returns True if the engine must exit."""
        nonlocal standby, forced_dry
        for cmd in control_channel.poll_commands():
            verb = cmd["command"]
            args = cmd.get("args") or {}
            log_system_event("dashboard_command", f"{verb} by {cmd.get('by')}", cmd)
            control_channel.append_audit(cmd)
            if verb == "halt":
                state.update_risk_state(trading_halted=1,
                                        halt_reason=f"Dashboard halt ({cmd.get('by')})")
            elif verb == "resume":
                locked = str(state.get_risk_state().get("halt_reason") or "").startswith("KILL SWITCH")
                if locked and not args.get("release_kill"):
                    print("Resume refused: kill switch is armed (needs release_kill).")
                    continue
                standby = False
                streak = state.get_risk_state()["consecutive_losses"]
                if streak >= CONFIG["risk"]["max_consecutive_losses"]:
                    # Without resetting the streak the next signal would halt again at once.
                    risk.resume_trading(cmd.get("by"))
                else:
                    state.update_risk_state(trading_halted=0, halt_reason=None)
            elif verb == "standby":
                standby = True
                state.update_risk_state(trading_halted=1,
                                        halt_reason=f"Dashboard standby ({cmd.get('by')})")
            elif verb == "kill":
                state.update_risk_state(trading_halted=1,
                                        halt_reason=f"KILL SWITCH ({cmd.get('by')})")
                closed = close_all_positions("kill_switch") if args.get("close_positions") else 0
                left = len(state.get_open_positions()) if args.get("close_positions") else 0
                notifier.notify("kill_switch", f"KILL SWITCH engaged by {cmd.get('by')}. "
                                f"{closed} position(s) closed."
                                + (f" WARNING: {left} STILL OPEN, close them in the broker now."
                                   if left else ""), priority="high")
            elif verb == "dry_run":
                forced_dry = True
                for ex in executors.values():
                    if hasattr(ex, "dry_run"):
                        ex.dry_run = True
                notifier.notify("mode_change", "Dashboard switched the engine to DRY-RUN "
                                "(simulated orders).", priority="high")
            elif verb == "set_balance":
                try:
                    amount = float(args.get("amount"))
                except (TypeError, ValueError):
                    amount = 0.0
                if not (0 < amount <= 1_000_000):
                    print(f"set_balance refused: invalid amount {args.get('amount')!r}.")
                    control_channel.append_audit({**cmd, "command": "set_balance REFUSED (bad amount)"})
                elif state.get_open_positions():
                    print("set_balance refused: close open positions first (it would distort P&L).")
                    notifier.notify("mode_change", "Trading amount NOT changed: a position is open. "
                                    "Try again when it is closed.", priority="high")
                    control_channel.append_audit({**cmd, "command": "set_balance REFUSED (position open)"})
                else:
                    state.update_risk_state(trading_balance=amount, peak_balance=amount,
                                            payout_baseline=amount, daily_pnl=0.0)
                    CONFIG["account"]["trading_balance"] = amount
                    notifier.update_start_balance(amount)
                    notifier.notify("mode_change", f"Trading amount set to ${amount:,.2f} from the dashboard.",
                                    priority="high")
            elif verb == "dry_test":
                def _sig(symbol):
                    return get_strategy_signal(
                        feed_router, symbol,
                        trading_balance=state.get_risk_state()["trading_balance"],
                        risk_fraction=CONFIG["risk"]["max_position_pct"] / 100,
                        ml_models=ml_models, market_regime=None, news_sentiment=news,
                        strategy_cfg=CONFIG.get("strategy", {}), feature_store=feature_store,
                        signal_aggregator=signal_aggregator)
                try:
                    dry_test.run_dry_test(executors, feed_router, all_markets, _sig, mode_label())
                except Exception as e:
                    print(f"Dry test failed: {e}")
            elif verb == "test_trade":
                ex = executors.get("mt5")
                if LIVE_TRADING or forced_dry or not mt5_demo_orders or ex is None:
                    print("test_trade refused: only allowed in MT5 demo mode with a connected MT5 venue.")
                    continue
                gold = next((s for s in CONFIG["execution"].get("mt5_markets", [])
                             if s.upper().startswith(("XAU", "GOLD"))), None)
                if gold is None:
                    print("test_trade refused: no gold symbol in execution.mt5_markets.")
                    continue
                try:
                    px = feed_router.latest_price(gold)
                    rs = state.get_risk_state()
                    amount = rs["trading_balance"] * CONFIG["risk"]["max_position_pct"] / 100
                    res = ex.open_trade(symbol=gold, side="buy", proposed_amount=amount,
                                        entry_price=px, stop_loss_pct=CONFIG["risk"]["stop_loss_pct"],
                                        take_profit_pct=CONFIG["risk"]["take_profit_pct"],
                                        strategies=["manual_test"], score=0.0, regime="test")
                    print(f"test_trade: {'opened' if res else 'not opened (see rejection alert)'} {gold} @ {px}")
                except Exception as e:
                    print(f"test_trade failed: {e}")
            elif verb == "stop":
                heartbeat.beat(health="stopped", force=True)
                print("Dashboard requested stop; exiting.")
                return 0
            elif verb == "restart":
                heartbeat.beat(health="restarting", force=True)
                print("Dashboard requested restart; exiting for supervisor to relaunch.")
                return RESTART_EXIT_CODE
        publish_mode()
        return None

    while True:
        exit_code = apply_dashboard_commands()
        if exit_code is not None:
            sys.exit(exit_code)
        risk_state = state.get_risk_state()

        # Liveness first, and unconditionally. A halted bot is still a running
        # bot: it still has to answer "are you up, and what is the state of the
        # account", and the 24-hour report has to say HALTED rather than go
        # silent for a day. Skipping these while halted would turn a deliberate
        # risk stop into an indistinguishable outage.
        heartbeat.beat(health="standby" if standby else
                       "halted" if risk_state.get("trading_halted") else "running")
        try:
            session_reporter.maybe_report()
        except Exception as e:
            print(f"Session reporter error: {e}")
        try:
            trade_digest.maybe_digest()
        except Exception as e:
            print(f"Trade digest error: {e}")

        # A restarted MT5 terminal must not leave the engine blind until someone notices.
        if "mt5" in executors:
            try:
                executors["mt5"].ensure_connected()
            except Exception as e:
                print(f"MT5 reconnect error: {e}")
        # Outside monitor: pings stop if the process or machine dies, hangs, or loses MT5.
        pinger.beat(not mt5_expected or ("mt5" in executors and executors["mt5"].healthy()))

        # Also while halted: broker-side stops can fire at any time and must be counted.
        for ex in executors.values():
            if hasattr(ex, "sync_broker_closes"):
                try:
                    ex.sync_broker_closes()
                except Exception as e:
                    print(f"Broker sync error: {e}")
        risk_state = state.get_risk_state()

        if risk_state["trading_halted"]:
            control_channel.wait(5)     # short, so a dashboard "resume" takes effect promptly
            continue

        now = time.time()

        # Auto-retrain ML models (once per cycle)
        if now - last_retrain_check >= 3600:
            try:
                maybe_retrain_models(CONFIG, feed_router, ml_models)
                last_retrain_check = now
            except Exception as e:
                print(f"Retrain check error: {e}")

        # Get market regime
        market_regime = None
        try:
            market_regime = market_intel.get_market_regime(feed_router)
        except Exception as e:
            print(f"Market intel error: {e}")

        # Check open positions for exits
        try:
            check_and_close_positions(
                state, executors, feed_router,
                trailing_activate_pct=CONFIG["risk"].get("trailing_stop_activate_pct", 1.5),
                trailing_distance_pct=CONFIG["risk"].get("trailing_stop_distance_pct", 1.0),
                strategy_cfg=CONFIG.get("strategy", {}),
            )
        except Exception as e:
            print(f"Position monitor error: {e}")

        # Look for new entries (single-symbol ensemble)
        # One position per symbol per broker — the loop runs every 15s, so a
        # signal that persists would otherwise re-open the same trade each tick.
        open_keys = {(p["exchange"], p["symbol"]) for p in state.get_open_positions()}
        cooling_off = risk.loss_cooldown_remaining() > 0     # exits above still run
        # On a broker-confirmed demo account, evaluation mode lifts the two entry filters.
        evaluating = demo_evaluation.active(CONFIG["execution"], LIVE_TRADING, mt5_demo_orders and not forced_dry)
        for exchange_name, symbol in ([] if cooling_off else all_markets):
            executor = executors.get(exchange_name)
            if executor is None:
                continue
            # Markets this engine watches and manages but must not open new trades on.
            no_entry = demo_evaluation.blocked_symbols(CONFIG["execution"], exchange_name, evaluating)
            if (exchange_name, symbol) in open_keys or symbol in no_entry:
                continue
            if not market_is_open(exchange_name, symbol, executor):
                continue

            # One broker/feed error must not take down the whole loop.
            try:
                signal = get_strategy_signal(
                    feed_router, symbol,
                    trading_balance=risk_state["trading_balance"],
                    risk_fraction=CONFIG["risk"]["max_position_pct"] / 100,
                    ml_models=ml_models,
                    market_regime=market_regime,
                    news_sentiment=news,
                    strategy_cfg=CONFIG.get("strategy", {}),
                    feature_store=feature_store,
                    signal_aggregator=signal_aggregator,
                    allow_risk_off=evaluating and exchange_name == "mt5",
                )

                if signal:
                    executor.open_trade(
                        symbol=symbol,
                        side=signal["side"],
                        proposed_amount=signal["amount"],
                        entry_price=signal["entry_price"],
                        stop_loss_pct=CONFIG["risk"]["stop_loss_pct"],
                        take_profit_pct=CONFIG["risk"]["take_profit_pct"],
                        strategies=signal.get("strategies", []),
                        score=signal.get("score", 0),
                        regime=signal.get("regime", ""),
                    )
            except Exception as e:
                print(f"Entry error {exchange_name} {symbol}: {e}")
                api_failure_tracker.record_failure(exchange_name, e, f"entry_{symbol}")

        # --- Portfolio-Level Strategies ---

        # Cross-exchange arbitrage (crypto only, runs every 5 minutes)
        last_arb_check = getattr(main, "_last_arb_check", 0)
        if now - last_arb_check >= 300:
            # Timed from the attempt, not from success: a failure must not retry every loop.
            main._last_arb_check = now
            try:
                arb_prices = {}
                for ex_name in ["binance", "okx", "kraken"]:
                    ex_executor = executors.get(ex_name)
                    if ex_executor is None:
                        continue
                    ex_prices = {}
                    for _, sym in all_markets:
                        if _ == ex_name:
                            try:
                                ex_prices[sym] = feed_router.latest_price(sym)
                            except Exception:
                                pass
                    if ex_prices:
                        arb_prices[ex_name] = ex_prices

                min_spread = CONFIG.get("strategy", {}).get("cross_exchange_min_spread_pct", 0.3)
                arb_opps = detect_cross_exchange_arbitrage(arb_prices, min_spread_pct=min_spread)
                for opp in arb_opps:
                    print(f"  ARBITRAGE: {opp['symbol']} — buy on {opp['buy_exchange']} "
                          f"({opp['buy_price']:.2f}), sell on {opp['sell_exchange']} "
                          f"({opp['sell_price']:.2f}), spread {opp['spread_pct']:.2f}%")
                    notifier.notify("arbitrage_opportunity",
                        f"Arb: {opp['symbol']} | {opp['buy_exchange']} -> {opp['sell_exchange']} "
                        f"| spread {opp['spread_pct']:.2f}%")

                # Triangular arbitrage
                tri_prices = {}
                for _, sym in all_markets:
                    try:
                        tri_prices[sym] = feed_router.latest_price(sym)
                    except Exception:
                        pass
                tri_opps = detect_triangular_arbitrage(tri_prices,
                    min_profit_pct=CONFIG.get("strategy", {}).get("triangular_min_profit_pct", 0.1))
                for opp in tri_opps:
                    print(f"  TRI-ARB: {' -> '.join(opp['path'])} ({opp['direction']}), "
                          f"profit {opp['profit_pct']:.3f}%")
                    notifier.notify("arbitrage_opportunity",
                        f"Triangular: {' -> '.join(opp['path'])} | {opp['profit_pct']:.3f}%")

            except Exception as e:
                print(f"Arbitrage detection error: {e}")

        # Safe-haven watch (crypto drawdown vs tokenised gold, every 15 minutes; alert only)
        last_sh_check = getattr(main, "_last_sh_check", 0)
        if now - last_sh_check >= 900:
            # Timed from the attempt, not from success: a failure must not retry every loop.
            main._last_sh_check = now
            try:
                active = [sym for _, sym in all_markets]
                btc = find_symbol("BTC/USDT", active)
                gold = find_symbol("PAXG/USDT", active)
                equity_df = feed_router.get_ohlcv(btc, timeframe="1h", limit=100) if btc else None
                gold_df = feed_router.get_ohlcv(gold, timeframe="1h", limit=100) if gold else None
                if equity_df is not None and gold_df is not None:
                    threshold = CONFIG.get("strategy", {}).get("safe_haven_drawdown_threshold", -5.0)
                    sh_signal = generate_safe_haven_rotation_signal(equity_df, gold_df, threshold)
                    if sh_signal:
                        print(f"  SAFE-HAVEN: {sh_signal['action']} "
                              f"(equity DD: {sh_signal['equity_drawdown_pct']:.1f}%, "
                              f"gold: {sh_signal['gold_momentum_pct']:.1f}%)")
                        notifier.notify("portfolio_rotation",
                            f"Safe-Haven: {sh_signal['action']} | "
                            f"Equity DD {sh_signal['equity_drawdown_pct']:.1f}% | "
                            f"Gold momentum {sh_signal['gold_momentum_pct']:.1f}%")
            except Exception as e:
                print(f"Safe-haven rotation error: {e}")

        # DCA signals (runs every 4 hours for configured DCA symbols)
        last_dca_check = getattr(main, "_last_dca_check", 0)
        if now - last_dca_check >= 14400:
            # Timed from the attempt, not from success: a failure must not retry every loop.
            main._last_dca_check = now
            try:
                dca_symbols = CONFIG.get("strategy", {}).get("dca_symbols", ["BTC/USDT", "ETH/USDT"])
                dca_cfg = {
                    "dca_base_amount": CONFIG.get("strategy", {}).get("dca_base_amount", 100),
                    "dca_volatility_sizing": CONFIG.get("strategy", {}).get("dca_volatility_sizing", True),
                }
                active = [sym for _, sym in all_markets]
                for dca_sym in filter(None, (find_symbol(s, active) for s in dca_symbols)):
                    df = feed_router.get_ohlcv(dca_sym, timeframe="1h", limit=200)
                    if df is not None and len(df) >= 50:
                        dca_signal = generate_dca_signal(df, cfg=dca_cfg)
                        if dca_signal:
                            print(f"  DCA: {dca_sym} — amount ${dca_signal['amount']:.2f} "
                                  f"(vol_scale={dca_signal['vol_scale']:.2f})")
            except Exception as e:
                print(f"DCA signal error: {e}")

        # Portfolio position reconciliation (check exchange balances vs tracked state)
        try:
            risk.maybe_reconcile_positions(executors)
        except Exception as e:
            print(f"Position reconciliation error: {e}")

        control_channel.wait(15)    # same cycle length; a dashboard command cuts it short


if __name__ == "__main__":
    main()
