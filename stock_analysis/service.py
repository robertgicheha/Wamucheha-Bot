"""Builds the market view and per-security detail for the admin console and the CLI."""
from datetime import date, datetime, timezone

import yaml

from stock_analysis import (analytics, early, forecast, fundamentals, history, intelligence, metrics, nse, risk as risk_tools,
                            screener, screens, us)
from stock_analysis.storage import ROOT

CONFIG_PATH = ROOT / "config" / "stocks.yaml"
MARKETS = ("nse", "us")
ANALYSIS_BARS = 1260      # scores and the outlook look at the last five years
INTRADAY_RANGES = ("1d", "5d")
BENCHMARK = "SPY"         # US securities are compared with the S&P 500 fund
MAX_COMPARE = 6
_forecast_cache: dict = {}


def load_config() -> dict:
    try:
        return yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as e:
        print(f"[stocks] could not read {CONFIG_PATH.name}: {e}")
        return {}


def universe(config: dict) -> dict:
    """{ticker: (name, kind)} for the configured US list."""
    cfg = config.get("us") or {}
    return {str(sym).upper(): (str(name), kind)
            for key, kind in (("stocks", "stock"), ("etfs", "etf"))
            for sym, name in (cfg.get(key) or {}).items()}


def nse_dividend(entry, price: float) -> dict | None:
    """A user-entered dividend figure; ignored unless it is a positive number."""
    try:
        per_share = float(entry["dividend_per_share"])
    except (TypeError, KeyError, ValueError):
        return None
    if per_share <= 0 or price <= 0:
        return None
    return {"annual_per_share": per_share, "yield_pct": round(per_share / price * 100, 2),
            "book_closure": str(entry.get("book_closure") or ""), "note": str(entry.get("note") or ""),
            "source": "entered in config/stocks.yaml"}


_NO_FIGURES: dict = {}
_row_cache: dict = {}   # symbol -> (what the row was built from, the row)


def _us_row(symbol: str, name: str, kind: str, series: dict, figures: dict) -> dict:
    """Rebuilt only when its prices or figures change. Price updates replace the series and
    figures objects rather than editing them, so identity is enough to notice."""
    hit = _row_cache.get(symbol)
    key = (name, kind, date.today())
    if hit and hit[0][0] is series and hit[0][1] is figures and hit[0][2] == key:
        return hit[1]
    row = _build_us_row(symbol, name, kind, series, figures)
    _row_cache[symbol] = ((series, figures, key), row)
    return row


def _build_us_row(symbol: str, name: str, kind: str, series: dict, figures: dict) -> dict:
    close, prev = series["close"][-1], series["close"][-2] if len(series["close"]) > 1 else None
    fund = {k: v for k, v in figures.items() if k != "about"}
    fund["all_time_high"], fund["all_time_low"] = round(max(series["high"]), 4), round(min(series["low"]), 4)
    sector = "ETF" if kind == "etf" else fund.get("sector") or "US stock"
    return {"symbol": symbol, "name": name, "kind": kind, "sector": sector,
            "price": round(close, 2), "change_pct": round((close / prev - 1) * 100, 2) if prev else None,
            "change": round(close - prev, 2) if prev else None,
            "volume": series["volume"][-1], "currency": "USD", "as_of": series["dates"][-1], "fund": fund,
            "metrics": metrics.row_metrics(series, close, series["volume"][-1]),
            "analysis": analytics.analyze(series["adj"][-ANALYSIS_BARS:], series["volume"][-ANALYSIS_BARS:]),
            "dividend": us.dividend_summary(series)}


def nse_overlay(row: dict, figures: dict) -> None:
    """Lays the user's CSV figures over an NSE row and derives what follows from them."""
    price = row["price"]
    fund = {k: v for k, v in figures.items() if k != "about"}
    if "market_cap" not in fund and fund.get("shares_outstanding"):
        fund["market_cap"] = fund["shares_outstanding"] * price
    if "pe" not in fund and (fund.get("eps") or 0) > 0:
        fund["pe"] = round(price / fund["eps"], 2)
    row["fund"] = fund
    m = row["metrics"]
    for key in m["perf"]:
        if f"perf_{key}_pct" in fund:
            m["perf"][key] = fund[f"perf_{key}_pct"]
    for key, column in (("high_52w", "high_52w"), ("low_52w", "low_52w"), ("rsi", "rsi"),
                        ("rel_vol", "rel_vol"), ("volatility_1m", "volatility_pct")):
        if column in fund:
            m[key] = fund[column]
    if not row.get("dividend"):
        row["dividend"] = nse_dividend({"dividend_per_share": fund.get("dividend_per_share"),
                                        "book_closure": fund.get("book_closure", "")}, price)
        if row["dividend"]:
            row["dividend"]["source"] = "config/nse_fundamentals.csv"
        elif (fund.get("div_yield_pct") or 0) > 0:
            row["dividend"] = {"yield_pct": fund["div_yield_pct"], "source": "config/nse_fundamentals.csv",
                               "annual_per_share": round(price * fund["div_yield_pct"] / 100, 4)}


def _nse_rows(config: dict, risk: str) -> tuple:
    quotes = nse.get_quotes()
    recorded = history.load_all()
    dividends = config.get("nse_dividends") or {}
    table = fundamentals.nse_table()
    rows = []
    for s in quotes["stocks"]:
        past = recorded.get(s["symbol"])
        row = {**s, "analysis": analytics.analyze(past["close"], past["volume"]) if past
               else {"bars": 0, "enough_history": False},
               "metrics": metrics.row_metrics(past, s["price"], s["volume"]),
               "dividend": nse_dividend(dividends.get(s["symbol"]), s["price"])}
        nse_overlay(row, table.get(s["symbol"], {}))
        row.update(screener.score_stock(s, risk))
        rows.append(row)
    return rows, quotes, recorded


def _check(market: str, risk: str = "balanced") -> None:
    if market not in MARKETS:
        raise ValueError(f"market must be one of {MARKETS}")
    if risk not in screener.RISKS:
        raise ValueError(f"risk must be one of {screener.RISKS}")


def market_view(market: str, risk: str = "balanced", live: bool = False) -> dict:
    _check(market, risk)
    config = load_config()
    waiting = 0
    if market == "nse":
        rows, quotes, recorded = _nse_rows(config, risk)
        status = nse.market_status()
        meta = {"label": "Kenya (NSE)", "currency": "KES", "source": quotes["source"],
                "provider": "RapidAPI Nairobi Stock Exchange feed", "updated": quotes["updated"],
                "note": quotes["note"], "status": status["message"], "is_open": status["is_open"],
                "history_days": max((len(v["dates"]) for v in recorded.values()), default=0),
                "with_fundamentals": sum(bool(r["fund"]) for r in rows)}
        # Sokowatch-Web's screener: best profile fit, available from the first day.
        top = sorted((r for r in rows if r["verdict"] == "BUY"), key=lambda r: (-r["match_score"], r["symbol"]))
        screen = [r["symbol"] for r in top[:10]]
    else:
        listed = universe(config)
        if live:
            us.refresh_latest(list(listed))
        series, stale, error = us.get_series(list(listed))
        figures, waiting = fundamentals.us_many(list(series))
        rows = [_us_row(sym, name, kind, series[sym], figures.get(sym, _NO_FIGURES))
                for sym, (name, kind) in listed.items() if sym in series]
        missing = [s for s in listed if s not in series]
        notes = ([error] if error else []) + ([f"No data for: {', '.join(missing)}"] if missing else [])
        meta = {"label": "United States", "currency": "USD",
                "source": "unavailable" if not rows else "stale" if stale else "live",
                "provider": "Yahoo Finance (may be delayed)",
                "updated": max((r["as_of"] for r in rows), default=None),
                "note": "; ".join(notes), "status": "", "is_open": None, "history_days": None}
        ranked = sorted((r for r in rows if r["analysis"].get("buy_score") is not None),
                        key=lambda r: (-r["analysis"]["buy_score"], r["symbol"]))
        screen = [r["symbol"] for r in ranked[:10]]
    meta["fundamentals_waiting"] = waiting
    meta["refreshing"] = market == "us" and us.busy()

    peers = intelligence.peer_medians(rows)
    for row in rows:
        row["score"] = intelligence.scorecard(row, peers)

    lists = analytics.picks(rows)
    lists["best_stocks"] = screen
    rated = sorted((r for r in rows if r["score"]["overall"] is not None),
                   key=lambda r: (-r["score"]["overall"], r["symbol"]))
    lists["top_rated"] = [r["symbol"] for r in rated if r["score"]["label"] == "Favourable"][:10]
    return {"market": market, "risk": risk, "meta": meta, "rows": rows, "picks": lists,
            "screens": screens.run(rows, market),
            "insights": screener.market_insights(rows, "NSE" if market == "nse" else "US", meta["currency"]),
            "disclaimer": analytics.DISCLAIMER}


def warm_up() -> None:
    """Gets the US list ready before anyone opens the tab. The NSE feed is left alone:
    its request quota is only spent when it is actually viewed."""
    try:
        config = load_config()
        listed = list(universe(config))
        if listed:
            series, _, _ = us.get_series(listed)
            fundamentals.us_many(list(series))
            market_view("us", live=True)
    except Exception as e:
        print(f"[stocks] warm-up failed: {e}")


def _candles(series: dict) -> list:
    close = series["close"]
    opens, highs, lows = (series.get(k) or close for k in ("open", "high", "low"))
    return [{"time": day, "open": round(opens[i], 4), "high": round(highs[i], 4), "low": round(lows[i], 4),
             "close": round(close[i], 4), "volume": series["volume"][i]} for i, day in enumerate(series["dates"])]


def _symbol(market: str, symbol: str) -> str:
    symbol = symbol.strip().upper()
    if market == "us" and not us.SYMBOL_RE.match(symbol):
        raise ValueError("that is not a valid US ticker")
    return symbol


def _us_series(symbol: str) -> dict:
    series, _, error = us.get_series([symbol])
    if symbol not in series:
        raise LookupError(f"no data for {symbol}" + (f": {error}" if error else ""))
    return series[symbol]


def _us_kind(config: dict, symbol: str, figures: dict) -> tuple:
    listed = universe(config).get(symbol)
    if listed:
        return listed
    # A looked-up ticker: Yahoo only reports assets under management for funds.
    return figures.get("long_name", symbol), "etf" if figures.get("aum") else "stock"


def detail(market: str, symbol: str, risk: str = "balanced", live: bool = False) -> dict:
    """One security with its full daily history. Raises LookupError for an unknown symbol."""
    _check(market, risk)
    symbol = _symbol(market, symbol)
    config = load_config()
    if market == "nse":
        rows, quotes, recorded = _nse_rows(config, risk)
        row = next((r for r in rows if r["symbol"] == symbol), None)
        if row is None:
            raise LookupError(f"no current NSE price for {symbol}")
        series = recorded.get(symbol) or {"dates": [], "close": [], "volume": []}
        about = fundamentals.nse_table().get(symbol, {}).get("about", "")
        status = nse.market_status()
        info = {"status": status["message"], "is_open": status["is_open"], "updated": quotes["updated"],
                "source": quotes["source"], "exchange": "NSE Kenya"}
    else:
        if live:
            us.refresh_latest([symbol], wait=True)      # one ticker is quick
        series = _us_series(symbol)
        figures = fundamentals.us_one(symbol)
        name, kind = _us_kind(config, symbol, figures)
        row = _us_row(symbol, name, kind, series, figures)
        about = figures.get("about", "")
        info = {"status": "", "is_open": None, "updated": row["as_of"], "source": "live",
                "exchange": figures.get("exchange", "US")}
    return {"market": market, "row": row, "chart": _candles(series), "ohlc": market == "us",
            "about": about, "info": info,
            "technicals": metrics.technicals(series["close"], series.get("high"), series.get("low")),
            "seasonals": metrics.seasonals(series["dates"], series["close"]),
            "speculative": analytics.speculative_reasons(row), "disclaimer": analytics.DISCLAIMER}


def intraday(market: str, symbol: str, days: str = "1d") -> dict:
    """Points for the 1-day and 5-day charts."""
    _check(market)
    if days not in INTRADAY_RANGES:
        raise ValueError(f"range must be one of {INTRADAY_RANGES}")
    symbol = _symbol(market, symbol)
    day = lambda p: datetime.fromtimestamp(p["time"], timezone.utc).date()
    if market == "us":
        series = _us_series(symbol)
        try:
            points = us.intraday(symbol, days)
        except Exception as e:
            raise LookupError(f"no intraday data for {symbol}: {str(e)[:120]}")
        first = min((day(p).isoformat() for p in points), default="")
        earlier = [c for d, c in zip(series["dates"], series["close"]) if d < first]
        return {"points": points, "previous_close": round(earlier[-1], 4) if earlier else None, "note": ""}
    quote = next((s for s in nse.get_quotes()["stocks"] if s["symbol"] == symbol), None)   # may add a point
    shift = int(nse.EAT.utcoffset(None).total_seconds())
    found = [{"time": ts + shift, "value": price, "volume": volume} for ts, price, volume in history.ticks(symbol)]
    keep = sorted({day(p) for p in found})[-(1 if days == "1d" else 5):]
    return {"points": [p for p in found if day(p) in keep],
            "previous_close": round(quote["price"] - quote["change"], 2) if quote else None,
            "note": "NSE points are the prices this bot has fetched (about one an hour while the market is open), "
                    "not every trade."}


def financials(market: str, symbol: str, quarterly: bool = False) -> dict:
    """Statements for a company, or holdings and sector mix for a fund."""
    _check(market)
    symbol = _symbol(market, symbol)
    if market == "nse":
        return {"statements": [], "fund": None, "note": "The NSE feed has no financial statements. "
                "Headline figures you add to config/nse_fundamentals.csv appear under Overview."}
    figures = fundamentals.us_one(symbol)
    _, kind = _us_kind(load_config(), symbol, figures)
    try:
        if kind == "etf":
            return {"statements": [], "fund": fundamentals.fund_profile(symbol), "note": ""}
        found = fundamentals.statements(symbol, quarterly)
    except Exception as e:
        raise LookupError(f"Yahoo returned no financials for {symbol}: {str(e)[:120]}")
    return {"statements": found, "fund": None, "note": "" if found else "No statements available."}


def news(market: str, symbol: str) -> dict:
    _check(market)
    symbol = _symbol(market, symbol)
    if market == "nse":
        quote = next((s for s in nse.get_quotes()["stocks"] if s["symbol"] == symbol), None)
        return fundamentals.nse_news(symbol, quote["name"] if quote else "")
    try:
        items = fundamentals.us_news(symbol)
    except Exception as e:
        raise LookupError(f"no news for {symbol}: {str(e)[:120]}")
    return {"items": items, "note": "" if items else "No recent headlines."}


# ---------- analysis, forecast and comparison ----------
def _price_history(market: str, symbol: str) -> tuple:
    """(series with the best closes for analysis, latest quoted price)."""
    if market == "us":
        s = _us_series(symbol)
        return {"dates": s["dates"], "close": s["adj"], "quoted": s["close"], "high": s["high"],
                "low": s["low"]}, s["close"][-1]
    recorded = history.load_all().get(symbol)
    quote = next((x for x in nse.get_quotes()["stocks"] if x["symbol"] == symbol), None)
    if not recorded and not quote:
        raise LookupError(f"no NSE data for {symbol}")
    s = recorded or {"dates": [], "close": []}
    return {"dates": s["dates"], "close": s["close"], "quoted": s["close"]}, \
        quote["price"] if quote else s["close"][-1]


def _forecast(key: tuple, dates: list, closes: list, price: float) -> dict:
    """Cached until the history or the price changes: the replay of past forecasts is the slow part."""
    stamp = (len(closes), dates[-1] if dates else "", round(price, 4))
    hit = _forecast_cache.get(key)
    if hit and hit[0] == stamp:
        return hit[1]
    result = forecast.forecast(dates, closes, price)
    if len(_forecast_cache) > 200:
        _forecast_cache.clear()
    _forecast_cache[key] = (stamp, result)
    return result


def _best_forecast(market: str, symbol: str, series: dict, price: float) -> dict:
    """The full forecast, or for an NSE share without a year of history, an early estimate."""
    result = _forecast((market, symbol), series["dates"], series["close"], price)
    if result["available"] or market != "nse":
        return result
    found = early.estimate(symbol, price, nse.get_quotes(), history.load_all())
    return {**found, "bars": result["bars"], "needed": result["needed"]} if found else result


def nse_forecasts() -> list:
    """One forecast row per quoted NSE share and horizon, for the command line and CSV export."""
    quotes, recorded = nse.get_quotes(), history.load_all()
    moves = early.extract(quotes, recorded)
    out = []
    for q in sorted(quotes["stocks"], key=lambda q: q["symbol"]):
        past = recorded.get(q["symbol"]) or {"dates": [], "close": []}
        result = _forecast(("nse", q["symbol"]), past["dates"], past["close"], q["price"])
        if not result["available"]:
            result = early.estimate(q["symbol"], q["price"], quotes, recorded, moves)
        if not result:
            continue
        evidence = result.get("evidence")
        for z in result["projection"]["horizons"]:
            out.append({"symbol": q["symbol"], "name": q["name"], "price_kes": q["price"],
                        "method": "early estimate" if evidence else "full forecast",
                        "confidence": result.get("confidence", ""),
                        "own_price_moves": evidence["own_moves"] if evidence else result["projection"]["fit_days"],
                        "traded_in_latest_feed": "yes" if q["volume"] > 0 else "no",
                        "as_of": result["projection"]["as_of"], "horizon": z["label"], "target_date": z["date"],
                        "low_5pct": z["p5"], "low_25pct": z["p25"], "middle": z["p50"], "high_75pct": z["p75"],
                        "high_95pct": z["p95"], "chance_of_ending_10pct_lower": z["prob_loss_10_pct"],
                        "chance_of_ending_10pct_higher": z["prob_gain_10_pct"]})
    return out


def forecast_view(market: str, symbol: str) -> dict:
    _check(market)
    symbol = _symbol(market, symbol)
    series, price = _price_history(market, symbol)
    result = _best_forecast(market, symbol, series, price)
    recent = [{"time": d, "value": round(v, 4)} for d, v in
              zip(series["dates"][-252:], series["quoted"][-252:])]
    if result.get("early"):         # the estimate may start from a quote newer than the last recorded day
        as_of = result["projection"]["as_of"]
        recent = [p for p in recent if p["time"] < as_of] + [{"time": as_of, "value": round(price, 4)}]
    note = ("" if market == "us" else "NSE history is only what this bot recorded or you imported "
            "(python -m scripts.run_stock_analysis --import-csv history.csv); splits are not adjusted.")
    return {"symbol": symbol, "history": recent, "note": note, "disclaimer": analytics.DISCLAIMER, **result}


def _peers(market: str, config: dict, rows: list | None = None) -> dict:
    if rows is None:
        listed = universe(config)
        figures, _ = fundamentals.us_many(list(listed))
        rows = [{"kind": kind, "fund": figures.get(sym, {}),
                 "sector": "ETF" if kind == "etf" else figures.get(sym, {}).get("sector") or "US stock"}
                for sym, (_, kind) in listed.items()]
    return intelligence.peer_medians(rows)


def analysis_view(market: str, symbol: str, risk: str = "balanced") -> dict:
    """The assessment, risk measures and graph data for one security."""
    _check(market, risk)
    found = detail(market, symbol, risk)
    row, symbol = found["row"], found["row"]["symbol"]
    config = load_config()
    peers = _peers(market, config, _nse_rows(config, risk)[0] if market == "nse" else None)
    card = intelligence.scorecard(row, peers)
    series, price = _price_history(market, symbol)
    closes, dates = series["close"], series["dates"]
    predicted = _best_forecast(market, symbol, series, price)
    against = backtest = None
    if market == "us" and symbol != BENCHMARK:
        try:
            bench = _us_series(BENCHMARK)
            against = risk_tools.versus(series, {"dates": bench["dates"], "close": bench["adj"]}, BENCHMARK)
        except LookupError:
            pass            # the comparison is optional; everything else still stands
    if closes:
        backtest = risk_tools.trend_backtest(dates, closes)
    return {"symbol": symbol, "scorecard": card,
            "report": intelligence.report(row, card, predicted, against, backtest),
            "periods": risk_tools.by_period(closes),
            "indicators": risk_tools.indicator_series(dates, closes) if len(closes) >= 30 else None,
            "histogram": risk_tools.histogram(closes),
            # Levels are compared with the quoted price, so they use quoted figures.
            "levels": risk_tools.levels(series["quoted"], series.get("high"), series.get("low"))
            if series["quoted"] else [],
            "versus": against, "backtest": backtest, "bars": len(closes), "disclaimer": analytics.DISCLAIMER}


def compare_view(market: str, symbols: str, weights: str = "") -> dict:
    """2 to 6 securities side by side, and as one weighted portfolio."""
    _check(market)
    names = list(dict.fromkeys(_symbol(market, s) for s in symbols.split(",") if s.strip()))
    if not 2 <= len(names) <= MAX_COMPARE:
        raise ValueError(f"choose between 2 and {MAX_COMPARE} different symbols")
    given = [w.strip() for w in weights.split(",") if w.strip()]
    try:
        values = [float(w) for w in given] if given else [1.0] * len(names)
    except ValueError:
        raise ValueError("weights must be numbers") from None
    if len(values) != len(names) or not all(0 < v < 1e9 for v in values):
        raise ValueError("give one positive weight for each symbol, or none")
    series = {}
    for name in names:
        history_, _ = _price_history(market, name)
        series[name] = {"dates": history_["dates"], "close": history_["close"]}
    result = risk_tools.portfolio(series, dict(zip(names, values)))
    if result is None:
        short = ", ".join(f"{n} ({len(s['dates'])} days)" for n, s in series.items())
        raise LookupError(f"these securities share fewer than 60 days of history: {short}")
    curve = result.pop("curve")
    # The portfolio is forecast as one series, so the way its holdings move together is kept.
    predicted = _forecast((market, "portfolio", tuple(names), tuple(values)), curve["dates"], curve["close"], 100.0)
    return {**result, "forecast": predicted, "disclaimer": analytics.DISCLAIMER}

