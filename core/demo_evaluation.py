"""
Demo evaluation mode: let the 15-minute strategy trade on an MT5 DEMO account so that
its real performance can be measured.

Two filters otherwise stop nearly all of its entries: `execution.no_new_entries`, and the
"risk-off" rule, whose 0.7 score requirement is far above what the strategy produces.
With `execution.demo_evaluation: true` both are lifted, but only for MT5 orders on an
account the BROKER reports as demo. Live money never qualifies. Loss limits, the loss
cool-down, position caps and stops are not touched.
"""

RISK_OFF_TAG = " (risk-off)"       # lets the console report these trades separately


def active(execution_cfg: dict, live_trading: bool, mt5_demo_orders: bool) -> bool:
    return bool(execution_cfg.get("demo_evaluation")) and mt5_demo_orders and not live_trading


def blocked_symbols(execution_cfg: dict, exchange: str, evaluating: bool) -> set:
    """Symbols that must not get new entries on this venue."""
    if evaluating and exchange == "mt5":
        return set()
    return set(execution_cfg.get("no_new_entries") or [])


def risk_off_filter(signal: dict, market_regime: dict | None, allow: bool) -> dict | None:
    """The existing risk-off rule; when allowed through for evaluation the trade is labelled."""
    if not market_regime or market_regime.get("regime") != "risk_off" or signal.get("score", 0) >= 0.7:
        return signal
    if not allow:
        return None
    return {**signal, "regime": f"{signal.get('regime') or 'unknown'}{RISK_OFF_TAG}"}
