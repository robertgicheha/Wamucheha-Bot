"""
Early NSE estimates: a likely price range while there is too little history for forecast.py.

With a few days of prices, nothing can be learned about direction, and one share's own
moves say very little about how much it swings. So the estimate

  1. extracts every one-day move the data holds. A quote carries its percentage change,
     so even one recorded day yields the move from the close before it;
  2. starts from a fixed assumption about a typical daily move,
  3. adjusts it with the moves of all shares that traded (many shares, same days),
  4. then adjusts it slightly with the share's own moves.

Each new day recorded gives the data more weight and the assumption less. This is a
range only. It makes no call on direction, and with so little data it cannot be checked
against past outcomes for the share it describes.
"""
from datetime import date, datetime

import numpy as np

from stock_analysis import forecast, nse

HORIZONS = ((5, "1 week"), (21, "1 month"), (63, "3 months"))
PRIOR_DAILY_VOL = 0.02      # assumed typical daily move before looking at any data (about 32% a year)
PRIOR_DAYS = 10             # market days of data it takes to outweigh half of that assumption
OWN_PRIOR_DAYS = 20         # a share's own moves needed to outweigh half of the market figure
MOVE_LIMIT = 0.10           # larger one-day moves (often a split or a data error) are capped here
MIN_SHARES = 10             # a day with fewer traded shares says little about the market
MAX_GAP_DAYS = 10           # recorded prices further apart than this are not compared
TAIL_DF = 5                 # fat-tailed daily shocks


def _quote_day(updated) -> str | None:
    """The trading day (East Africa Time) a feed timestamp belongs to; weekends fall back to Friday."""
    try:
        moment = datetime.fromisoformat(str(updated).replace("Z", "+00:00"))
    except ValueError:
        return None
    day = (moment.astimezone(nse.EAT) if moment.tzinfo else moment).date()
    return str(np.busday_offset(day, 0, roll="backward"))


def extract(quotes: dict, recorded: dict) -> dict:
    """{symbol: {end day: (log return, weekdays it spans)}} from recorded closes and today's quotes.

    Days without a trade are left out: an unchanged price then is not evidence of calm.
    """
    moves: dict = {}
    for symbol, s in recorded.items():
        for i in range(1, len(s["dates"])):
            gap = int(np.busday_count(date.fromisoformat(s["dates"][i - 1]), date.fromisoformat(s["dates"][i])))
            if 1 <= gap <= MAX_GAP_DAYS and s["volume"][i] > 0:
                moves.setdefault(symbol, {})[s["dates"][i]] = (float(np.log(s["close"][i] / s["close"][i - 1])), gap)
    quoted = _quote_day(quotes.get("updated"))
    for q in quotes.get("stocks", []):
        change = q.get("change_pct", 0.0)
        if not quoted or not q.get("volume", 0) > 0 or not q.get("price", 0) > 0 or change <= -100:
            continue
        day, past = quoted, recorded.get(q["symbol"])
        if past and past["dates"]:
            last = past["dates"][-1]
            # Same price as the last record but a non-zero change: the feed is still showing that day's move.
            if day < last or (change and abs(q["price"] - past["close"][-1]) < 1e-9):
                day = last
        # The feed's own one-day change replaces any figure worked out for the same day.
        moves.setdefault(q["symbol"], {})[day] = (float(np.log1p(change / 100)), 1)
    return moves


def _daily_square(move: tuple) -> float:
    value, gap = move
    return float(np.clip(value / gap ** 0.5, -MOVE_LIMIT, MOVE_LIMIT) ** 2)


def market_variance(moves: dict) -> dict:
    """Typical daily variance across the market: the assumption, updated by each day observed."""
    days: dict = {}
    for own in moves.values():
        for day, move in own.items():
            days.setdefault(day, []).append(_daily_square(move))
    usable = {day: float(np.mean(v)) for day, v in days.items() if len(v) >= MIN_SHARES}
    variance = ((PRIOR_DAYS * PRIOR_DAILY_VOL ** 2 + sum(usable.values())) / (PRIOR_DAYS + len(usable)))
    return {"variance": variance, "days": len(usable),
            "moves": sum(len(days[day]) for day in usable),
            "weight_on_data_pct": round(len(usable) / (PRIOR_DAYS + len(usable)) * 100, 1)}


def share_variance(own: dict, market: dict) -> tuple:
    squares = [_daily_square(m) for m in own.values()]
    n = len(squares)
    return (OWN_PRIOR_DAYS * market["variance"] + sum(squares)) / (OWN_PRIOR_DAYS + n), n


def project(as_of: str, price: float, variance: float, own_moves: int, paths: int = 6000, seed: int = 11) -> dict:
    """The same shape as forecast.project, from a daily variance that is itself uncertain."""
    rng = np.random.default_rng(seed)
    days = HORIZONS[-1][0]
    # We do not know the true swing, so each path draws its own: less data, wider tails.
    freedom = OWN_PRIOR_DAYS + own_moves
    sigma = np.sqrt(variance * freedom / rng.chisquare(freedom, size=(paths, 1)))
    shocks = rng.standard_t(TAIL_DF, size=(paths, days)) * ((TAIL_DF - 2) / TAIL_DF) ** 0.5
    steps = np.clip(forecast.PRIOR_DRIFT / forecast.TRADING_DAYS + sigma * shocks, -MOVE_LIMIT, MOVE_LIMIT)
    prices = price * np.exp(np.cumsum(steps, axis=1))
    ahead = forecast.future_days(as_of, days)
    fan, horizons = forecast.summarise(as_of, ahead, prices, price, HORIZONS)
    yearly = round(float((variance * forecast.TRADING_DAYS) ** 0.5 * 100), 1)
    return {"price": round(float(price), 4), "as_of": as_of, "fan": fan, "horizons": horizons,
            "assumed_drift_pct": round(forecast.PRIOR_DRIFT * 100, 1),
            "volatility_now_pct": yearly, "volatility_long_pct": yearly, "fit_days": own_moves}


def estimate(symbol: str, price: float, quotes: dict, recorded: dict, moves: dict | None = None) -> dict | None:
    """An early forecast for one share, or None if there is no price move to learn from."""
    moves = extract(quotes, recorded) if moves is None else moves
    market = market_variance(moves)
    if not price > 0 or not market["days"]:
        return None
    own = moves.get(symbol, {})
    variance, n = share_variance(own, market)
    history_days = recorded.get(symbol, {}).get("dates", [])
    seen = [d for d in (_quote_day(quotes.get("updated")), history_days[-1] if history_days else None) if d]
    if not seen:
        return None
    latest = max(own) if own else None
    confidence = "Very low" if n < 20 else "Low" if n < 60 else "Fair, but still short of a full year"
    warnings = []
    if not n:
        warnings.append("This share has no traded price move on record, so its range rests entirely on the "
                        "other shares and the starting assumption. The quoted price may be old.")
    quote = next((q for q in quotes.get("stocks", []) if q["symbol"] == symbol), None)
    if quote is not None and not quote.get("volume", 0) > 0:
        warnings.append("It has not traded in the latest feed. A rarely traded share can sit still and then jump.")
    own_data = round(n / (OWN_PRIOR_DAYS + n) * 100, 1)
    return {"available": True, "early": True, "calibration": [], "direction": None,
            "projection": project(max(seen), price, variance, n),
            "confidence": confidence, "warnings": warnings,
            "evidence": {"own_moves": n, "market_days": market["days"], "market_moves": market["moves"],
                         "last_move_pct": round(float(np.expm1(own[latest][0]) * 100), 2) if latest else None,
                         "last_move_day": latest,
                         "daily_swing_pct": round(variance ** 0.5 * 100, 2),
                         "market_daily_swing_pct": round(market["variance"] ** 0.5 * 100, 2),
                         "market_data_weight_pct": market["weight_on_data_pct"],
                         "own_data_weight_pct": own_data},
            "method": f"Early estimate from {market['moves']} one-day moves over {market['days']} market day(s), "
                      f"{n} of them this share's. It starts from an assumed typical daily move of "
                      f"{PRIOR_DAILY_VOL:.0%}; observed market days carry {market['weight_on_data_pct']:.0f}% of "
                      f"the market figure, and this share's own moves {own_data:.0f}% of its figure. The "
                      f"{forecast.PRIOR_DRIFT:.0%} a year drift is an assumption. It gives no view on direction "
                      f"and has not been tested on this share. A full forecast replaces it after "
                      f"{forecast.MIN_BARS + 1} days of history."}
