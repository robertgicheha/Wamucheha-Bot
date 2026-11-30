"""
Risk and return measures, indicator series for the graphs, a trend-rule backtest, and
side-by-side comparison of several securities as a portfolio.

All computed from daily closes (dividend-adjusted where available). A "series" is
{"dates": [...], "close": [...]} in date order.
"""
import numpy as np

from stock_analysis.metrics import ema_series

DAYS = 252
CHART_BARS = 1260
SWITCH_COST = 0.001       # 0.10% each time the backtest moves between the security and cash
PERIODS = (("1 year", DAYS), ("3 years", DAYS * 3), ("5 years", DAYS * 5))


def _returns(close: np.ndarray) -> np.ndarray:
    return close[1:] / close[:-1] - 1


def _drawdown(close: np.ndarray) -> np.ndarray:
    return close / np.maximum.accumulate(close) - 1


def measures(close) -> dict | None:
    """Return and risk for one window of closes. Cash is assumed to earn nothing."""
    c = np.asarray(close, dtype=float)
    if len(c) < 40:
        return None
    r = _returns(c)
    years = len(r) / DAYS
    cagr = (c[-1] / c[0]) ** (1 / years) - 1 if years >= 0.99 else None
    vol = r.std(ddof=1) * np.sqrt(DAYS)
    downside = np.sqrt(np.mean(np.minimum(r, 0) ** 2) * DAYS)
    mean = r.mean() * DAYS
    var95 = np.percentile(r, 5)
    return {"total_return_pct": round(float(c[-1] / c[0] - 1) * 100, 2),
            "cagr_pct": None if cagr is None else round(float(cagr) * 100, 2),
            "volatility_pct": round(float(vol) * 100, 1),
            "max_drawdown_pct": round(float(_drawdown(c).min()) * 100, 1),
            "sharpe": round(float(mean / vol), 2) if vol > 0 else None,
            "sortino": round(float(mean / downside), 2) if downside > 0 else None,
            # One day in twenty has been this bad or worse; the second is the average of those days.
            "daily_var95_pct": round(float(-var95) * 100, 2),
            "daily_cvar95_pct": round(float(-r[r <= var95].mean()) * 100, 2),
            "best_day_pct": round(float(r.max()) * 100, 2), "worst_day_pct": round(float(r.min()) * 100, 2),
            "up_days_pct": round(float((r > 0).mean()) * 100, 1)}


def by_period(close: list) -> list:
    return [{"period": label, **found} for label, n in PERIODS
            if len(close) > n and (found := measures(close[-(n + 1):]))]


def align(series: dict) -> tuple:
    """(dates, {name: closes}) on the days every series has a price."""
    shared = None
    for s in series.values():
        shared = set(s["dates"]) if shared is None else shared & set(s["dates"])
    days = sorted(shared or ())
    out = {}
    for name, s in series.items():
        lookup = dict(zip(s["dates"], s["close"]))
        out[name] = np.array([lookup[d] for d in days], dtype=float)
    return days, out


def versus(stock: dict, benchmark: dict, name: str, window: int = DAYS * 3) -> dict | None:
    """Beta, correlation and relative performance against a benchmark."""
    days, closes = align({"a": stock, "b": benchmark})
    if len(days) < 60:
        return None
    days = days[-(window + 1):]
    a, b = closes["a"][-len(days):], closes["b"][-len(days):]
    ra, rb = _returns(a), _returns(b)
    spread = rb.var(ddof=1)
    year = min(DAYS, len(days) - 1)
    return {"benchmark": name, "days": len(days) - 1,
            "beta": round(float(np.cov(ra, rb)[0, 1] / spread), 2) if spread > 0 else None,
            "correlation": round(float(np.corrcoef(ra, rb)[0, 1]), 2) if spread > 0 and ra.std() > 0 else None,
            "excess_1y_pct": round(float((a[-1] / a[-1 - year] - b[-1] / b[-1 - year]) * 100), 1),
            "relative": [{"time": d, "stock": round(float(x / a[0] - 1) * 100, 2),
                          "benchmark": round(float(y / b[0] - 1) * 100, 2)} for d, x, y in zip(days, a, b)]}


def indicator_series(dates: list, close: list, bars: int = CHART_BARS) -> dict:
    """Bollinger bands, RSI, MACD, drawdown and rolling volatility for the graphs."""
    c = np.asarray(close, dtype=float)
    n = len(c)
    start = max(n - bars, 0)
    point = lambda i, v: {"time": dates[i], "value": round(float(v), 4)}
    bands = {"upper": [], "middle": [], "lower": []}
    for i in range(max(start, 19), n):
        window = c[i - 19:i + 1]
        mid, wide = window.mean(), 2 * window.std()
        for key, value in (("upper", mid + wide), ("middle", mid), ("lower", mid - wide)):
            bands[key].append(point(i, value))
    rsi = []
    if n > 14:
        step = np.diff(c)
        gain, loss = np.maximum(step, 0)[:14].mean(), np.maximum(-step, 0)[:14].mean()
        for i in range(14, n):
            if i > 14:
                gain = (gain * 13 + max(step[i - 1], 0)) / 14
                loss = (loss * 13 + max(-step[i - 1], 0)) / 14
            if i >= start:
                rsi.append(point(i, 100 - 100 / (1 + gain / loss) if loss else 100.0 if gain else 50.0))
    macd = {"line": [], "signal": [], "histogram": []}
    if n >= 35:
        values = list(map(float, c))
        slow = ema_series(values, 26)
        line = [f - s for f, s in zip(ema_series(values, 12)[-len(slow):], slow)]
        trigger = ema_series(line, 9)
        line = line[-len(trigger):]
        for offset, (value, signal) in enumerate(zip(line, trigger)):
            i = n - len(trigger) + offset
            if i >= start:
                macd["line"].append(point(i, value))
                macd["signal"].append(point(i, signal))
                macd["histogram"].append(point(i, value - signal))
    vol = []
    if n > 22:
        r = _returns(c)
        vol = [point(i, r[i - 21:i].std(ddof=1) * np.sqrt(DAYS) * 100) for i in range(max(start, 21), n)]
    fall = _drawdown(c[start:]) * 100
    return {"price": [point(i, c[i]) for i in range(start, n)], "bollinger": bands, "rsi": rsi, "macd": macd,
            "drawdown": [point(start + i, v) for i, v in enumerate(fall)], "volatility": vol}


def histogram(close: list, bins: int = 31) -> list:
    """How often each size of daily move happened over the last five years."""
    c = np.asarray(close[-(CHART_BARS + 1):], dtype=float)
    if len(c) < 60:
        return []
    r = _returns(c) * 100
    limit = float(np.percentile(np.abs(r), 99)) or 1.0
    counts, edges = np.histogram(np.clip(r, -limit, limit), bins=bins, range=(-limit, limit))
    return [{"from": round(float(edges[i]), 2), "to": round(float(edges[i + 1]), 2), "days": int(v)}
            for i, v in enumerate(counts)]


def levels(close: list, high: list | None = None, low: list | None = None) -> list:
    """Recent highs and lows that traders often watch. Descriptive, not predictive."""
    high, low = high or close, low or close
    out = []
    for label, n in (("1-month", 21), ("3-month", 63), ("1-year", DAYS)):
        if len(close) >= n:
            out.append({"label": f"{label} high", "price": round(max(high[-n:]), 2)})
            out.append({"label": f"{label} low", "price": round(min(low[-n:]), 2)})
    for n in (50, 200):
        if len(close) >= n:
            out.append({"label": f"{n}-day average", "price": round(sum(close[-n:]) / n, 2)})
    price = close[-1] if close else 0
    for item in out:
        item["distance_pct"] = round((item["price"] / price - 1) * 100, 1) if price else None
    return sorted(out, key=lambda x: -x["price"])


def trend_backtest(dates: list, close: list, window: int = 200, years: int = 10) -> dict | None:
    """Hold while the close is above its 200-day average, otherwise cash, against buy and
    hold. The signal from one day's close is applied from the next day: no hindsight."""
    c = np.asarray(close, dtype=float)
    if len(c) < window + DAYS:
        return None
    first = max(window, len(c) - DAYS * years - 1)
    total = np.cumsum(np.insert(c, 0, 0.0))
    average = (total[window:] - total[:-window]) / window        # average[i] ends at c[i + window - 1]
    held = (c[window - 1:] > average).astype(float)[first - window + 1:-1]
    r = _returns(c[first:])
    switches = np.abs(np.diff(np.insert(held, 0, 0.0)))
    equity = np.cumprod(np.insert(1 + held * r - switches * SWITCH_COST, 0, 1.0))
    passive = c[first:] / c[first]
    days = dates[first:]
    return {"rule": f"Hold above the {window}-day average, otherwise cash",
            "from": days[0], "to": days[-1], "switches": int(switches.sum()),
            "time_invested_pct": round(float(held.mean()) * 100, 1),
            "invested_now": bool(c[-1] > average[-1]),
            "rule_result": measures(equity), "hold_result": measures(passive),
            "curve": [{"time": d, "rule": round(float(a - 1) * 100, 2), "hold": round(float(b - 1) * 100, 2)}
                      for d, a, b in zip(days, equity, passive)]}


def portfolio(series: dict, weights: dict, years: int = 5) -> dict | None:
    """Several securities side by side and as one portfolio rebalanced daily to `weights`."""
    days, closes = align(series)
    if len(days) < 60:
        return None
    days = days[-(DAYS * years + 1):]
    closes = {k: v[-len(days):] for k, v in closes.items()}
    names = list(series)
    total = sum(weights[n] for n in names)
    share = np.array([weights[n] / total for n in names])
    matrix = np.column_stack([_returns(closes[n]) for n in names])
    blended = matrix @ share
    curve = np.cumprod(np.insert(1 + blended, 0, 1.0))
    together = np.atleast_2d(np.corrcoef(matrix, rowvar=False)) if len(names) > 1 else np.array([[1.0]])
    covariance = np.atleast_2d(np.cov(matrix, rowvar=False))
    variance = float(share @ covariance @ share)
    parts = share * (covariance @ share) / variance if variance > 0 else share
    return {"symbols": names, "from": days[0], "to": days[-1],
            "weights_pct": [round(float(w) * 100, 1) for w in share],
            "risk_share_pct": [round(float(p) * 100, 1) for p in parts],
            "each": [{"symbol": n, **(measures(closes[n]) or {})} for n in names],
            "combined": measures(curve),
            "correlation": [[None if np.isnan(v) else round(float(v), 2) for v in row] for row in together],
            "lines": {**{n: [{"time": d, "value": round(float(v / closes[n][0] - 1) * 100, 2)}
                             for d, v in zip(days, closes[n])] for n in names},
                      "Portfolio": [{"time": d, "value": round(float(v - 1) * 100, 2)} for d, v in zip(days, curve)]},
            "curve": {"dates": days, "close": [float(v) for v in curve]}}
