"""
Command-line side of the Stocks & ETFs module.

  python -m scripts.run_stock_analysis                 # both markets
  python -m scripts.run_stock_analysis --market nse    # fetches NSE prices and records today's close
  python -m scripts.run_stock_analysis --import-csv history.csv   # load older NSE closes
  python -m scripts.run_stock_analysis --nse-forecast             # price ranges for every NSE share, saved as CSV

NSE history only grows on days when prices are fetched. Schedule the --market nse form on
weekdays after 15:30 East Africa Time (Task Scheduler or cron) so no day is missed.
"""
import argparse
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)
except ImportError:
    pass

from stock_analysis import history, service  # noqa: E402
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


def export_forecasts(path: Path) -> int:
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
    print(f"{'Share':8s}{'Price':>10s}{'1-month low':>13s}{'high':>10s}  Basis (low to high holds 9 in 10 simulations)")
    for r in month:
        quiet = "" if r["traded_in_latest_feed"] == "yes" else ", did not trade"
        print(f"{r['symbol']:8s}{r['price_kes']:>10.2f}{r['low_5pct']:>13.2f}{r['high_95pct']:>10.2f}  "
              f"{r['method']}, {r['own_price_moves']} move(s){quiet}")
    print(f"\nSaved {len(month)} shares to {path}")
    if any(r["method"] == "early estimate" for r in rows):
        print("Early estimates are rough ranges that rest partly on assumptions. They give no view on direction.")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="NSE and US stock/ETF research report")
    p.add_argument("--market", choices=["nse", "us", "all"], default="all")
    p.add_argument("--import-csv", metavar="FILE", help="load NSE history (date,symbol,close[,volume])")
    p.add_argument("--nse-forecast", nargs="?", const="", metavar="FILE",
                   help="price ranges for every NSE share, saved as CSV")
    args = p.parse_args()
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
