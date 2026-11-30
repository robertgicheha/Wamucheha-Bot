"""
Command-line side of the Stocks & ETFs module.

  python -m scripts.run_stock_analysis                 # both markets
  python -m scripts.run_stock_analysis --market nse    # fetches NSE prices and records today's close
  python -m scripts.run_stock_analysis --import-csv history.csv   # load older NSE closes
  python -m scripts.run_stock_analysis --nse-forecast             # price ranges for every NSE share, saved as CSV
  python -m scripts.run_stock_analysis --daily                    # the scheduled job: record, forecast, log

NSE history only grows on days when prices are fetched. On Windows, .\\schedule-nse-daily.ps1
schedules --daily for weekdays after 15:30 East Africa Time (elsewhere, use cron).
"""
import argparse
import csv
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)
except ImportError:
    pass

from stock_analysis import history, nse, service  # noqa: E402
from stock_analysis.storage import data_dir  # noqa: E402

LISTS = (("best_buy", "Best buy"), ("best_stocks", "Best stocks"), ("likely_to_rise", "Likely to rise"),
         ("speculative", "Speculative (high risk)"), ("dividends", "Top dividend yields"))


def report(market: str) -> bool:
    view = service.market_view(market)
    meta = view["meta"]
    print(f"\n=== {meta['label']} | {meta['source']} | {meta['updated'] or 'no data'} ===")
    if meta["note"]:
        print(meta["note"])
    if not view["rows"]:
        return False
    print(view["insights"]["summary"])
    if market == "nse":
        print(f"Recorded history: {meta['history_days']} trading day(s)")
    for key, title in LISTS:
        found = view["picks"][key][:5]
        names = [x["symbol"] if isinstance(x, dict) else x for x in found]
        print(f"{title:24s} {', '.join(names) or '-'}")
    print(view["disclaimer"])
    return True


def export_forecasts(path: Path, quiet: bool = False) -> int:
    rows = service.nse_forecasts()
    if not rows:
        print("No NSE forecast: there is no current price, or no price move to learn from.")
        return 1
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    except OSError as e:
        print(f"Could not save {path}: {e}")
        return 1
    month = [r for r in rows if r["horizon"] == "1 month"]
    if quiet:
        return 0
    print(f"{'Share':8s}{'Price':>10s}{'1-month low':>13s}{'high':>10s}  Basis (low to high holds 9 in 10 simulations)")
    for r in month:
        quiet = "" if r["traded_in_latest_feed"] == "yes" else ", did not trade"
        print(f"{r['symbol']:8s}{r['price_kes']:>10.2f}{r['low_5pct']:>13.2f}{r['high_95pct']:>10.2f}  "
              f"{r['method']}, {r['own_price_moves']} move(s){quiet}")
    print(f"\nSaved {len(month)} shares to {path}")
    if any(r["method"] == "early estimate" for r in rows):
        print("Early estimates are rough ranges that rest partly on assumptions. They give no view on direction.")
    return 0


def log_line(text: str) -> None:
    """The scheduled job has no window, so what it did is kept in a file beside the data."""
    line = f"{datetime.now(nse.EAT):%Y-%m-%d %H:%M} EAT  {text}"
    print(line)
    path = data_dir() / "nse_daily.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def daily(now: datetime | None = None) -> int:
    """Records the latest NSE prices and refreshes the forecast file, using at most one request.

    Safe to run repeatedly: once the closing prices are held, later runs request nothing.
    A non-zero exit means something is missing and the next scheduled run should try again.
    """
    try:
        quotes = nse.get_quotes(closing=True)
        if quotes["source"] != "live":
            log_line(f"FAILED: no current NSE prices ({quotes['note'] or quotes['source']})")
            return 1
        path = data_dir() / "nse_forecast.csv"
        if export_forecasts(path, quiet=True):
            log_line(f"FAILED: could not write the forecast file {path} (is it open in another program?)")
            return 1
        days = sorted({d for s in history.load_all().values() for d in s["dates"]})
        local = (now or datetime.now(timezone.utc)).astimezone(nse.EAT)
        note = ""
        if local >= nse.last_session_end(local) and local.date() == nse.last_session_end(local).date() \
                and local.date().isoformat() not in days:
            note = " No new day recorded: a holiday, or the feed repeated the previous day."
        log_line(f"OK: {len(days)} day(s) of history, latest {days[-1] if days else 'none'}; "
                 f"forecasts saved.{note}")
        return 0
    except Exception as e:      # with no window, an unlogged crash would go unnoticed
        log_line(f"FAILED: {type(e).__name__}: {str(e)[:200]}")
        return 1


def main() -> int:
    p = argparse.ArgumentParser(description="NSE and US stock/ETF research report")
    p.add_argument("--market", choices=["nse", "us", "all"], default="all")
    p.add_argument("--import-csv", metavar="FILE", help="load NSE history (date,symbol,close[,volume])")
    p.add_argument("--nse-forecast", nargs="?", const="", metavar="FILE",
                   help="price ranges for every NSE share, saved as CSV")
    p.add_argument("--daily", action="store_true", help="the scheduled NSE job: record prices, save forecasts, log")
    args = p.parse_args()
    if args.daily:
        return daily()
    if args.nse_forecast is not None:
        return export_forecasts(Path(args.nse_forecast) if args.nse_forecast else data_dir() / "nse_forecast.csv")
    if args.import_csv:
        try:
            print(f"Imported {history.import_csv(args.import_csv)} NSE closes.")
        except (OSError, ValueError) as e:
            print(f"Import failed: {e}")
            return 1
        return 0
    markets = ["nse", "us"] if args.market == "all" else [args.market]
    return 0 if all([report(m) for m in markets]) else 1


if __name__ == "__main__":
    sys.exit(main())
