"""
Saves downloaded US price histories, so a restart shows them at once instead of fetching
decades of prices again.

Stored as plain NumPy arrays and read with pickle disabled: loading the file can never
run code, whatever is in it.
"""
import json
import os
import time

import numpy as np

from stock_analysis.storage import data_dir

FORMAT = 1
MAX_AGE = 7 * 24 * 3600          # older than this is not worth showing, even briefly
_NUMBERS = ("open", "high", "low", "close", "adj", "volume")


def _path():
    return data_dir() / "us_history.npz"


def save(cache: dict, history_start: str) -> None:
    """`cache` is {symbol: (fetched time, series)}. A read-only or busy disk is not an error."""
    arrays, fetched = {}, {}
    for symbol, (stamp, series) in cache.items():
        fetched[symbol] = stamp
        arrays[f"{symbol}|dates"] = np.array(series["dates"], dtype="U10")
        for key in _NUMBERS:
            arrays[f"{symbol}|{key}"] = np.array(series[key], dtype=np.float64)
        arrays[f"{symbol}|div_dates"] = np.array([d for d, _ in series["dividends"]], dtype="U10")
        arrays[f"{symbol}|div_amounts"] = np.array([a for _, a in series["dividends"]], dtype=np.float64)
    arrays["meta"] = np.array(json.dumps({"format": FORMAT, "start": history_start, "fetched": fetched}))
    temp = _path().with_name(f"us_history.{os.getpid()}.tmp")
    try:
        temp.parent.mkdir(parents=True, exist_ok=True)
        with open(temp, "wb") as handle:
            np.savez(handle, **arrays)
        os.replace(temp, _path())
    except OSError as e:
        print(f"[stocks] could not save price history: {e}")
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def load(history_start: str, now: float | None = None) -> dict:
    """{symbol: (fetched time, series)}; empty if missing, old, damaged or from other settings."""
    now = time.time() if now is None else now
    try:
        with np.load(_path(), allow_pickle=False) as stored:
            meta = json.loads(str(stored["meta"]))
            if meta.get("format") != FORMAT or meta.get("start") != history_start:
                return {}
            out = {}
            for symbol, stamp in meta["fetched"].items():
                if now - stamp > MAX_AGE:
                    continue
                series = {"dates": stored[f"{symbol}|dates"].tolist()}
                series.update({key: stored[f"{symbol}|{key}"].tolist() for key in _NUMBERS})
                series["dividends"] = list(zip(stored[f"{symbol}|div_dates"].tolist(),
                                               stored[f"{symbol}|div_amounts"].tolist()))
                if series["dates"] and all(len(series[k]) == len(series["dates"]) for k in _NUMBERS):
                    out[symbol] = (stamp, series)
            return out
    except Exception:          # any damage just means downloading again
        return {}
