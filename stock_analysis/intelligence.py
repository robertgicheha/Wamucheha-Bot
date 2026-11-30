"""
The overall assessment: five scored pillars and a plain-language summary.

Every score comes from fixed rules over figures shown elsewhere on the page, and each
point added or taken away is listed. A pillar without data is left out and lowers the
stated coverage; it is never filled with a neutral guess. This describes how a security
looks today. It does not predict where its price will go (see forecast.py for the
measured limits of that).
"""
from statistics import median

PILLARS = (("trend", "Trend"), ("momentum", "Momentum"), ("value", "Valuation"),
           ("quality", "Business quality"), ("safety", "Price safety"))
MIN_PEERS = 4
FAVOURABLE, UNFAVOURABLE = 62, 42


def _clamp(value: float) -> int:
    return int(round(max(0.0, min(100.0, value))))


class _Score:
    """Starts neutral at 50 and records why it moved."""

    def __init__(self):
        self.total, self.notes = 50.0, []

    def add(self, points: float, text: str):
        self.total += points
        self.notes.append({"text": text, "points": round(points, 1)})

    def result(self):
        return {"score": _clamp(self.total), "notes": self.notes} if self.notes else None


def peer_medians(rows: list) -> dict:
    """{sector: {"pe": median, "ps": median, "count": n}} from the securities being tracked."""
    groups: dict = {}
    for row in rows:
        if row.get("kind") == "etf":
            continue
        groups.setdefault(row.get("sector"), []).append(row.get("fund") or {})
        groups.setdefault("*", []).append(row.get("fund") or {})
    out = {}
    for sector, funds in groups.items():
        entry = {"count": len(funds)}
        for key in ("pe", "ps", "pb"):
            values = [f[key] for f in funds if (f.get(key) or 0) > 0]
            if len(values) >= MIN_PEERS:
                entry[key] = median(values)
        out[sector] = entry
    return out


def _trend(row: dict):
    # "last" is on the same (dividend-adjusted) basis as the averages; the quoted price may not be.
    a, s = row.get("analysis") or {}, _Score()
    if a.get("sma50") and a.get("last"):
        above = a["last"] > a["sma50"]
        s.add(15 if above else -15, f"Price is {'above' if above else 'below'} its 50-day average")
    if a.get("sma200") and a.get("last"):
        above = a["last"] > a["sma200"]
        s.add(15 if above else -15, f"Price is {'above' if above else 'below'} its 200-day average")
        up = a["sma50"] > a["sma200"]
        s.add(15 if up else -15, "50-day average is above the 200-day (long trend up)" if up
              else "50-day average is below the 200-day (long trend down)")
    return s.result()


def _momentum(row: dict):
    a, s = row.get("analysis") or {}, _Score()
    for key, label, weight, full in (("ret_1m", "1 month", 10, 12), ("ret_3m", "3 months", 15, 22),
                                     ("ret_6m", "6 months", 15, 32), ("ret_1y", "1 year", 10, 50)):
        v = a.get(key)
        if v is not None:
            s.add(max(-1, min(1, v / full)) * weight, f"{v:+.1f}% over {label}")
    rsi = a.get("rsi14")
    if rsi is not None and rsi >= 70:
        s.add(-10, f"RSI {rsi:.0f}: stretched after a fast rise")
    elif rsi is not None and rsi <= 30:
        s.add(-5, f"RSI {rsi:.0f}: heavily sold")
    return s.result()


def _value(row: dict, peers: dict):
    if row.get("kind") == "etf":
        return None
    fund, s = row.get("fund") or {}, _Score()
    group = peers.get(row.get("sector")) or {}
    label = f"{row.get('sector')} median"
    if "pe" not in group and "ps" not in group:
        group, label = peers.get("*") or {}, "median of all tracked companies"
    for key, name, weight in (("pe", "P/E", 25), ("ps", "Price/sales", 15), ("pb", "Price/book", 8)):
        mine, usual = fund.get(key), group.get(key)
        if mine and mine > 0 and usual:
            cheaper = (usual - mine) / usual
            s.add(max(-1, min(1, cheaper / 0.5)) * weight, f"{name} {mine:.1f} against a {label} of {usual:.1f}")
    pe, forward = fund.get("pe"), fund.get("forward_pe")
    if (fund.get("eps") or 0) < 0:
        s.add(-20, "Losing money: no meaningful P/E")
    elif pe and forward and forward > 0:
        s.add(5 if forward < pe else -5, f"Forward P/E {forward:.1f} {'below' if forward < pe else 'above'} "
                                         f"trailing {pe:.1f} (analysts' estimates)")
    return s.result()


def _quality(row: dict):
    if row.get("kind") == "etf":
        return None
    f, s = row.get("fund") or {}, _Score()
    for key, name, middle, full, weight in (
            ("net_margin_pct", "Net margin", 8, 15, 15), ("roe_pct", "Return on equity", 12, 18, 12),
            ("revenue_growth_pct", "Revenue growth", 4, 15, 12), ("eps_growth_pct", "Earnings growth", 4, 25, 8)):
        v = f.get(key)
        if v is not None:
            s.add(max(-1, min(1, (v - middle) / full)) * weight, f"{name} {v:.1f}%")
    debt = f.get("debt_to_equity")          # Yahoo reports this as a percentage
    if debt is not None:
        if debt > 200:
            s.add(-10, f"Heavy borrowing (debt is {debt:.0f}% of equity)")
        elif debt < 50:
            s.add(6, f"Light borrowing (debt is {debt:.0f}% of equity)")
    cash = f.get("free_cash_flow")
    if cash is not None:
        s.add(6 if cash > 0 else -10, "Free cash flow is positive" if cash > 0 else "Free cash flow is negative")
    return s.result()


def _safety(row: dict):
    a, s = row.get("analysis") or {}, _Score()
    vol = a.get("volatility_pct")
    if vol is not None:
        s.add(max(-1, min(1, (28 - vol) / 22)) * 30, f"Price swings of {vol:.0f}% a year")
    fall = a.get("max_drawdown_1y_pct")
    if fall is not None:
        s.add(max(-1, min(1, (fall + 20) / 20)) * 15, f"Worst fall in the last year {fall:.0f}%")
    beta = (row.get("fund") or {}).get("beta")
    if beta is not None:
        s.add(max(-1, min(1, (1 - beta) / 0.7)) * 8, f"Beta {beta:.2f}")
    return s.result()


def scorecard(row: dict, peers: dict) -> dict:
    found = {"trend": _trend(row), "momentum": _momentum(row), "value": _value(row, peers),
             "quality": _quality(row), "safety": _safety(row)}
    expected = 3 if row.get("kind") == "etf" else 5
    scored = [v["score"] for v in found.values() if v]
    coverage = len(scored)
    # Price-only evidence is not enough for an overall view of a company.
    overall = _clamp(sum(scored) / coverage) if coverage >= 3 else None
    label = ("Not enough data" if overall is None else "Favourable" if overall >= FAVOURABLE
             else "Unfavourable" if overall < UNFAVOURABLE else "Mixed")
    return {"overall": overall, "label": label, "coverage": coverage, "expected": expected,
            "pillars": [{"key": k, "label": name, **(found[k] or {"score": None, "notes": []})}
                        for k, name in PILLARS if not (row.get("kind") == "etf" and k in ("value", "quality"))],
            **{k: (v or {}).get("score") for k, v in found.items()}}


def report(row: dict, card: dict, forecast: dict | None = None, against: dict | None = None,
           backtest: dict | None = None) -> dict:
    """Summary sentences, strengths, concerns and what would change the picture."""
    name, notes = row.get("symbol"), [n for p in card["pillars"] for n in p["notes"]]
    strengths = [n["text"] for n in sorted(notes, key=lambda n: -n["points"]) if n["points"] >= 5][:5]
    concerns = [n["text"] for n in sorted(notes, key=lambda n: n["points"]) if n["points"] <= -5][:5]
    lines = []
    if card["overall"] is None:
        lines.append(f"There is not enough data to give {name} an overall view.")
    else:
        rated = [p for p in card["pillars"] if p["score"] is not None]
        best, worst = max(rated, key=lambda p: p["score"]), min(rated, key=lambda p: p["score"])
        lines.append(f"{name} looks {card['label'].lower()} overall ({card['overall']}/100 from "
                     f"{card['coverage']} of {card['expected']} measures). Strongest: {best['label'].lower()} "
                     f"({best['score']}). Weakest: {worst['label'].lower()} ({worst['score']}).")
    if against:
        side = "ahead of" if against["excess_1y_pct"] >= 0 else "behind"
        lines.append(f"Over the past year it finished {abs(against['excess_1y_pct']):.1f} points {side} "
                     f"{against['benchmark']}"
                     + (f", with a beta of {against['beta']:.2f}." if against.get("beta") is not None else "."))
    if forecast and forecast.get("early"):
        month = forecast["projection"]["horizons"][1]
        lines.append(f"Early estimate, confidence {forecast['confidence'].lower()}: in {month['label']}, 9 in 10 "
                     f"simulated prices fall between {row.get('currency', '')} {month['p5']:,.2f} and "
                     f"{month['p95']:,.2f}. It rests on {forecast['evidence']['own_moves']} price move(s) of this "
                     f"share plus assumptions, and says nothing about direction.")
    elif forecast and forecast.get("available"):
        year = forecast["projection"]["horizons"][-1]
        lines.append(f"The 1-year simulation puts 9 in 10 outcomes between {row.get('currency', '')} "
                     f"{year['p5']:,.2f} and {year['p95']:,.2f}, with a {year['prob_loss_10_pct']:.0f}% chance "
                     f"of ending at least 10% lower.")
        model = forecast.get("direction")
        if model:
            lines.append("The direction model has shown no reliable edge here." if not model["has_edge"] else
                         f"The direction model, which beat a simple guess in testing, puts the chance of a "
                         f"higher price in a month at {model['prob_up_pct']:.0f}%.")
    if backtest and backtest["rule_result"] and backtest["hold_result"]:
        rule, hold = backtest["rule_result"], backtest["hold_result"]
        if rule["cagr_pct"] is not None and hold["cagr_pct"] is not None:
            lines.append(f"Since {backtest['from'][:4]}, a 200-day trend rule returned {rule['cagr_pct']:.1f}% a "
                         f"year (worst fall {rule['max_drawdown_pct']:.0f}%) against {hold['cagr_pct']:.1f}% "
                         f"({hold['max_drawdown_pct']:.0f}%) for buy and hold.")
    watch = []
    a = row.get("analysis") or {}
    if a.get("sma200") and a.get("last"):
        gap = (a["sma200"] / a["last"] - 1) * 100
        watch.append(f"A move of {gap:+.1f}% would take the price to its 200-day average and "
                     f"{'break' if gap < 0 else 'restore'} the long trend.")
    if (a.get("rsi14") or 0) >= 70:
        watch.append("RSI falling back under 70 would show the rise cooling.")
    if card.get("coverage", 0) < card.get("expected", 5):
        watch.append("Some measures have no data, so this view is less complete than usual.")
    return {"summary": lines, "strengths": strengths, "concerns": concerns, "watch": watch}
