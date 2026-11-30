"""
Probabilistic price forecasts, and a record of how good they would have been.

Two separate questions, answered separately:

1. How wide is the range of likely prices?  (project)
   Filtered historical simulation: today's volatility (EWMA), drifting back to the
   long-run level, with shocks resampled in blocks from this security's own past, so
   fat tails and short clusters survive. This is the part that can be forecast
   reasonably well.

2. Which way will it go?  (direction_model)
   A small logistic regression on trend, momentum and volatility, tested walk-forward.
   Direction is close to unpredictable, so the model is only reported as useful when it
   beats "guess the usual outcome" on data it never saw.

The drift (average direction) cannot be measured reliably from a few years of prices,
so it is pulled hard towards a modest fixed assumption. calibration() replays the
range forecast on past dates using only what was known then.

Inputs are dividend-adjusted closes where available. Nothing here is certain.
"""
from datetime import date, timedelta

import numpy as np

TRADING_DAYS = 252
HORIZONS = ((21, "1 month"), (63, "3 months"), (126, "6 months"), (252, "1 year"))
MIN_BARS = 252              # a year of returns before any range is offered
MAX_FIT_BARS = 2520         # ten years: older volatility says little about today
EWMA_LAMBDA = 0.94
VOL_PERSISTENCE = 0.97      # how fast today's volatility returns to normal, per day
PRIOR_DRIFT = 0.05          # assumed yearly log return before looking at the data
PRIOR_YEARS = 20            # how many years of data it takes to outweigh half the assumption
DRIFT_LIMITS = (-0.10, 0.15)
BLOCK = 5
QUANTILES = (5, 25, 50, 75, 95)

MODEL_HORIZON = 21
MODEL_MIN_TRAIN = 500
MODEL_RIDGE = 10.0
MIN_TEST_SAMPLES = 30       # non-overlapping outcomes needed before claiming any edge
FEATURE_NAMES = ("1-week return", "1-month return", "3-month return", "1-year return",
                 "distance from 50-day average", "distance from 200-day average", "RSI",
                 "volatility versus its yearly norm")


def log_returns(closes) -> np.ndarray:
    c = np.asarray(closes, dtype=float)
    return np.diff(np.log(c))


def _fit(returns: np.ndarray) -> dict:
    """Everything the simulation needs, learned from these returns only."""
    r = returns[-MAX_FIT_BARS:]
    years = len(r) / TRADING_DAYS
    weight = years / (years + PRIOR_YEARS)
    annual = weight * r.mean() * TRADING_DAYS + (1 - weight) * PRIOR_DRIFT
    annual = float(np.clip(annual, *DRIFT_LIMITS))
    centred = r - r.mean()
    long_var = float(np.mean(centred ** 2))
    var = np.empty(len(r))
    var[0] = long_var
    for i in range(1, len(r)):
        var[i] = EWMA_LAMBDA * var[i - 1] + (1 - EWMA_LAMBDA) * centred[i - 1] ** 2
    now_var = EWMA_LAMBDA * var[-1] + (1 - EWMA_LAMBDA) * centred[-1] ** 2
    shocks = centred[20:] / np.sqrt(np.maximum(var[20:], 1e-12))   # skip the EWMA warm-up
    shocks = (shocks - shocks.mean()) / (shocks.std() or 1.0)
    return {"mu": annual / TRADING_DAYS, "annual_drift": annual, "long_var": long_var,
            "now_var": float(now_var), "shocks": shocks}


def _simulate(fit: dict, days: int, paths: int, seed: int) -> np.ndarray:
    """Cumulative log returns, shape (paths, days). Seeded: the same data gives the same forecast."""
    rng = np.random.default_rng(seed)
    shocks = fit["shocks"]
    blocks = -(-days // BLOCK)
    starts = rng.integers(0, len(shocks) - BLOCK, size=(paths, blocks))
    drawn = shocks[(starts[:, :, None] + np.arange(BLOCK)).reshape(paths, -1)[:, :days]]
    ahead = fit["long_var"] + (fit["now_var"] - fit["long_var"]) * VOL_PERSISTENCE ** np.arange(days)
    return np.cumsum(fit["mu"] + np.sqrt(ahead) * drawn, axis=1)


def future_days(last: str, n: int) -> list:
    """The next n weekdays. Holidays are not known, so dates far out are approximate."""
    day, out = date.fromisoformat(last), []
    while len(out) < n:
        day += timedelta(days=1)
        if day.weekday() < 5:
            out.append(day.isoformat())
    return out


def summarise(as_of: str, ahead: list, prices: np.ndarray, price: float, wanted: tuple) -> tuple:
    """(fan of likely prices by day, odds at each horizon) from simulated price paths."""
    bands = np.percentile(prices, QUANTILES, axis=0)
    fan = [{"time": as_of, **{f"p{q}": round(float(price), 4) for q in QUANTILES}}]
    fan += [{"time": ahead[i], **{f"p{q}": round(float(bands[k][i]), 4) for k, q in enumerate(QUANTILES)}}
            for i in range(len(ahead))]
    horizons = []
    for n, label in wanted:
        end, low = prices[:, n - 1], prices[:, :n].min(axis=1)
        horizons.append({
            "days": n, "label": label, "date": ahead[n - 1],
            **{f"p{q}": round(float(np.percentile(end, q)), 2) for q in QUANTILES},
            "median_change_pct": round((float(np.median(end)) / price - 1) * 100, 1),
            "prob_up_pct": round(float((end > price).mean() * 100), 1),
            "prob_gain_10_pct": round(float((end >= price * 1.10).mean() * 100), 1),
            "prob_loss_10_pct": round(float((end <= price * 0.90).mean() * 100), 1),
            "prob_dips_10_pct": round(float((low <= price * 0.90).mean() * 100), 1)})
    return fan, horizons


def project(dates: list, closes: list, price: float, paths: int = 4000, seed: int = 11) -> dict | None:
    """The fan of likely prices from `price`, or None without a year of history."""
    if len(closes) < MIN_BARS + 1:
        return None
    fit = _fit(log_returns(closes))
    days = HORIZONS[-1][0]
    cumulative = _simulate(fit, days, paths, seed)
    prices = price * np.exp(cumulative)
    fan, horizons = summarise(dates[-1], future_days(dates[-1], days), prices, price, HORIZONS)
    return {"price": round(float(price), 4), "as_of": dates[-1], "fan": fan, "horizons": horizons,
            "assumed_drift_pct": round(fit["annual_drift"] * 100, 1),
            "volatility_now_pct": round(float(np.sqrt(fit["now_var"] * TRADING_DAYS) * 100), 1),
            "volatility_long_pct": round(float(np.sqrt(fit["long_var"] * TRADING_DAYS) * 100), 1),
            "fit_days": min(len(closes) - 1, MAX_FIT_BARS)}


def calibration(closes: list, horizon: int, max_tests: int = 100, paths: int = 1500) -> dict | None:
    """Replays the range forecast from past dates, using only prices known on each date.

    Test windows do not overlap, so each is a separate outcome. A well calibrated
    forecast holds the result inside its 50% range about half the time and inside its
    90% range about nine times in ten.
    """
    r = log_returns(closes)
    first = max(MIN_BARS * 2, len(r) - max_tests * horizon)
    origins = list(range(len(r) - horizon, first - 1, -horizon))[::-1]
    if len(origins) < 10:
        return None
    inside50 = inside90 = below90 = above90 = 0
    error = naive = 0.0
    for k, i in enumerate(origins):
        end = _simulate(_fit(r[:i]), horizon, paths, 100 + k)[:, -1]
        actual = float(r[i:i + horizon].sum())
        p5, p25, p50, p75, p95 = np.percentile(end, QUANTILES)
        inside50 += p25 <= actual <= p75
        inside90 += p5 <= actual <= p95
        below90 += actual < p5
        above90 += actual > p95
        error += abs(actual - p50)
        naive += abs(actual)                      # "the price will not move"
    n = len(origins)
    cover90, cover50 = inside90 / n * 100, inside50 / n * 100
    if n < 20:
        verdict = "Too few past tests to judge"
    elif cover90 < 80:
        verdict = "Ranges have been too narrow: expect surprises more often than shown"
    elif cover90 > 97 or cover50 > 68:
        verdict = "Ranges have been wider than needed"
    elif cover50 < 35:
        verdict = "The middle range has been too narrow"
    else:
        verdict = "Ranges have matched past outcomes reasonably well"
    return {"horizon_days": horizon, "tests": n, "inside_50_pct": round(cover50, 1),
            "inside_90_pct": round(cover90, 1), "below_range_pct": round(below90 / n * 100, 1),
            "above_range_pct": round(above90 / n * 100, 1),
            # Positive: the middle of the forecast beat "no change". Near zero is normal.
            "error_vs_no_change_pct": round((1 - error / naive) * 100, 1) if naive else 0.0,
            "verdict": verdict}


def _rolling_mean(values: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(values), np.nan)
    if len(values) >= n:
        total = np.cumsum(np.insert(values, 0, 0.0))
        out[n - 1:] = (total[n:] - total[:-n]) / n
    return out


def _features(closes: np.ndarray) -> np.ndarray:
    """One row per day, using that day and earlier only. NaN while warming up."""
    n = len(closes)
    log = np.log(closes)

    def back(k):
        out = np.full(n, np.nan)
        out[k:] = log[k:] - log[:-k]
        return out

    step = np.diff(closes, prepend=closes[0])
    gain, loss = _rolling_mean(np.maximum(step, 0), 14), _rolling_mean(np.maximum(-step, 0), 14)
    strength = np.where(gain + loss > 0, gain / np.maximum(gain + loss, 1e-12), 0.5) - 0.5
    daily = np.diff(log, prepend=log[0])
    squares = daily ** 2
    month, year = np.sqrt(_rolling_mean(squares, 21)), np.sqrt(_rolling_mean(squares, 252))
    return np.column_stack([back(5), back(21), back(63), back(252),
                            closes / _rolling_mean(closes, 50) - 1, closes / _rolling_mean(closes, 200) - 1,
                            strength, month / np.maximum(year, 1e-12) - 1])


def _train(x: np.ndarray, y: np.ndarray) -> tuple:
    """Ridge-penalised logistic regression by Newton's method."""
    mean, scale = x.mean(axis=0), x.std(axis=0)
    scale[scale == 0] = 1.0
    z = np.column_stack([np.ones(len(x)), np.clip((x - mean) / scale, -4, 4)])
    penalty = np.eye(z.shape[1]) * MODEL_RIDGE
    penalty[0, 0] = 0.0                       # the base rate itself is not shrunk
    w = np.zeros(z.shape[1])
    for _ in range(25):
        p = 1 / (1 + np.exp(-np.clip(z @ w, -30, 30)))
        gradient = z.T @ (p - y) + penalty @ w
        hessian = (z * (p * (1 - p))[:, None]).T @ z + penalty + np.eye(len(w)) * 1e-9
        step = np.linalg.solve(hessian, gradient)
        w -= step
        if np.abs(step).max() < 1e-6:
            break
    return w, mean, scale


def _predict(model: tuple, x: np.ndarray) -> np.ndarray:
    w, mean, scale = model
    z = np.column_stack([np.ones(len(x)), np.clip((x - mean) / scale, -4, 4)])
    return 1 / (1 + np.exp(-np.clip(z @ w, -30, 30)))


def direction_model(closes: list, horizon: int = MODEL_HORIZON) -> dict | None:
    """Chance the price is higher `horizon` days on, with its out-of-sample record.

    Walk-forward: each block of days is predicted by a model trained only on outcomes
    that had already happened before the block began.
    """
    c = np.asarray(closes[-(MAX_FIT_BARS + 300):], dtype=float)
    x = _features(c)
    usable = ~np.isnan(x).any(axis=1)
    if not usable.any():
        return None
    start = int(np.argmax(usable))
    known = len(c) - horizon                      # rows whose outcome is in the data
    if known - start < MODEL_MIN_TRAIN + horizon * 12:
        return None
    y = np.zeros(len(c))
    y[:known] = c[horizon:] > c[:known]
    predicted, base, actual = [], [], []
    for block in range(start + MODEL_MIN_TRAIN + horizon, known, 63):
        train = slice(start, block - horizon + 1)      # outcomes complete before the block
        test = slice(block, min(block + 63, known))
        model = _train(x[train], y[train])
        predicted.extend(_predict(model, x[test]))
        base.extend([y[train].mean()] * (test.stop - test.start))
        actual.extend(y[test])
    p, b, a = np.array(predicted), np.array(base), np.array(actual)
    accuracy = float(((p > 0.5) == a).mean() * 100)
    naive = float(((b > 0.5) == a).mean() * 100)
    brier, brier_base = float(np.mean((p - a) ** 2)), float(np.mean((b - a) ** 2))
    skill = (1 - brier / brier_base) * 100 if brier_base else 0.0
    independent = len(a) // horizon
    # Overlapping windows leave few separate outcomes, so ask for a margin that luck rarely gives.
    margin = 100 * 0.5 / max(independent, 1) ** 0.5
    edge = independent >= MIN_TEST_SAMPLES and skill > 1.0 and accuracy - naive > margin
    final = _train(x[start:known], y[start:known])
    chance = float(_predict(final, x[-1:])[0] * 100)
    z = np.clip((x[-1] - final[1]) / final[2], -4, 4)
    drivers = sorted(zip(FEATURE_NAMES, (final[0][1:] * z).tolist()), key=lambda d: -abs(d[1]))[:4]
    return {"horizon_days": horizon, "prob_up_pct": round(chance, 1),
            "usual_up_pct": round(float(y[start:known].mean() * 100), 1),
            "tested_days": len(a), "independent_samples": independent,
            "accuracy_pct": round(accuracy, 1), "naive_accuracy_pct": round(naive, 1),
            "skill_pct": round(skill, 2), "has_edge": bool(edge),
            "drivers": [{"name": name, "pushes": "up" if value > 0 else "down",
                         "weight": round(value, 3)} for name, value in drivers],
            "verdict": ("Beat guessing the usual outcome on past data it had not seen. That can stop working."
                        if edge else
                        "No demonstrated edge: it did not clearly beat guessing the usual outcome, "
                        "so do not act on this probability.")}


def forecast(dates: list, closes: list, price: float) -> dict:
    """Everything the Forecast tab shows."""
    projection = project(dates, closes, price)
    if projection is None:
        return {"available": False, "bars": len(closes), "needed": MIN_BARS + 1,
                "reason": f"A forecast needs at least {MIN_BARS + 1} days of price history; "
                          f"{len(closes)} available."}
    tests = [t for t in (calibration(closes, n) for n in (21, 63)) if t]
    return {"available": True, "projection": projection, "calibration": tests,
            "direction": direction_model(closes),
            "method": "Ranges are simulated from this security's own past daily moves, scaled to current "
                      f"volatility. Average direction is assumed to be {projection['assumed_drift_pct']:+.1f}% "
                      "a year (history blended heavily with a fixed assumption, because it cannot be "
                      "measured reliably). Figures include reinvested dividends where Yahoo reports them. "
                      "News, earnings surprises and crashes unlike the past are not modelled."}
