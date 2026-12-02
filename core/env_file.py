"""
Read and edit the project's .env file safely, for the dashboard.

  * Comments, blank lines and the order of the file are kept; only the value of the edited
    line changes (an inline "# note" after the value stays).
  * Secrets are never sent to the browser in full: only a masked hint (last 4 characters).
  * Writes are atomic (temp file + replace) and the previous file is kept as `.env.previous`.
  * Some keys can never be changed from a web page (see PROTECTED), and a few have rules
    (see validate()), so a typo cannot lock you out or switch real trading on.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

ENV_PATH = Path(os.environ.get("ENV_FILE", Path(__file__).parent.parent / ".env"))
KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
LINE_RE = re.compile(r"^(?P<lead>\s*)(?P<key>[A-Za-z_][A-Za-z0-9_]*)(?P<eq>\s*=\s*)(?P<rest>.*)$")
SECRET_HINTS = ("PASSWORD", "PASSPHRASE", "SECRET", "TOKEN", "KEY", "LOGIN", "URL", "WEBHOOK", "SEED", "PRIVATE")

# Changing these from a web page could lock the owner out or put real money at risk.
PROTECTED = {
    "DASHBOARD_SECRET_KEY": "this is the dashboard's own password: change it in the file, then restart",
    "LIVE_TRADING": "turning real trading ON is deliberately not possible from a web page: "
                    "edit .env on the server and restart",
}
NUMERIC_NONNEGATIVE = {"STAKE_AMOUNT", "TRADING_BALANCE", "INITIAL_TRADING_BALANCE"}
BOOLEANS = {"MT5_DEMO_ORDERS", "VERBOSE_LOGGING", "DASHBOARD_READONLY"}


def is_secret(key: str) -> bool:
    k = key.upper()
    return any(h in k for h in SECRET_HINTS)


def _split_value(rest: str) -> tuple[str, str]:
    """('value', '   # inline comment') for the text after '='."""
    s = rest.rstrip("\r\n")
    if s[:1] in ("'", '"'):
        end = s.find(s[0], 1)
        if end != -1:
            return s[: end + 1], s[end + 1:]
    m = re.search(r"\s+#", s)
    if m:
        return s[: m.start()].rstrip(), s[m.start():]
    return s.rstrip(), ""


def _unquote(v: str) -> str:
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        return v[1:-1]
    return v


def mask(value: str) -> str:
    if not value:
        return ""
    return "••••" + (value[-4:] if len(value) > 8 else "")


def parse(text: str) -> list[dict]:
    """Every active KEY=value line, in file order."""
    out = []
    for i, line in enumerate(text.splitlines()):
        if line.lstrip().startswith("#"):
            continue
        m = LINE_RE.match(line)
        if not m:
            continue
        value, comment = _split_value(m.group("rest"))
        out.append({"key": m.group("key"), "value": _unquote(value), "comment": comment.strip(), "line": i})
    return out


def read_text(path: Path | None = None) -> str:
    try:
        return (path or ENV_PATH).read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def view(path: Path | None = None) -> list[dict]:
    """What the browser may see: secrets masked, everything else in full."""
    rows = []
    for e in parse(read_text(path)):
        secret = is_secret(e["key"])
        rows.append({"key": e["key"],
                     "value": mask(e["value"]) if secret else e["value"],
                     "secret": secret, "set": bool(e["value"]),
                     "note": e["comment"].lstrip("# ").strip(),
                     "locked": e["key"] in PROTECTED,
                     "why_locked": PROTECTED.get(e["key"], "")})
    return rows


def validate(key: str, value: str) -> str | None:
    """Return a reason the change is refused, or None if it is fine."""
    if not KEY_RE.match(key):
        return "key must be UPPER_CASE letters, digits and underscores"
    if key in PROTECTED:
        return PROTECTED[key]
    if "\n" in value or "\r" in value or "\x00" in value:
        return "value must be a single line"
    if len(value) > 2000:
        return "value is too long"
    if key in NUMERIC_NONNEGATIVE:
        try:
            if float(value) < 0 or float(value) != float(value) or float(value) > 1e9:
                raise ValueError
        except ValueError:
            return f"{key} must be a number of 0 or more"
    if key in BOOLEANS and value.lower() not in ("true", "false"):
        return f"{key} must be true or false"
    return None


def _format(value: str) -> str:
    # Quote only when the value would otherwise be misread (spaces around, '#', quotes).
    if value == "" or not (value != value.strip() or "#" in value or value[:1] in ("'", '"')):
        return value
    return '"' + value.replace('"', "'") + '"'


def set_value(key: str, value: str, path: Path | None = None) -> dict:
    """Change one key (or add it at the end). Returns {"changed": bool, "added": bool}."""
    path = path or ENV_PATH
    why = validate(key, value)
    if why:
        raise ValueError(why)
    text = read_text(path)
    lines = text.splitlines(keepends=True)
    new_value = _format(value)
    added, changed = True, True
    for i, line in enumerate(lines):
        if line.lstrip().startswith("#"):
            continue
        m = LINE_RE.match(line)
        if m and m.group("key") == key:
            old, comment = _split_value(m.group("rest"))
            nl = "\r\n" if line.endswith("\r\n") else "\n"
            changed = _unquote(old) != value
            lines[i] = f"{m.group('lead')}{key}{m.group('eq')}{new_value}{comment}{nl}"
            added = False
            break
    if added:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.append(f"{key}={new_value}\n")
    if changed:
        _write("".join(lines), path)
    return {"changed": changed, "added": added}


def remove_key(key: str, path: Path | None = None) -> bool:
    path = path or ENV_PATH
    why = PROTECTED.get(key)
    if why:
        raise ValueError(why)
    lines = read_text(path).splitlines(keepends=True)
    keep, found = [], False
    for line in lines:
        m = None if line.lstrip().startswith("#") else LINE_RE.match(line)
        if m and m.group("key") == key:
            found = True
            continue
        keep.append(line)
    if found:
        _write("".join(keep), path)
    return found


def _write(text: str, path: Path) -> None:
    if path.exists():
        previous = path.with_name(path.name + ".previous")
        previous.write_bytes(path.read_bytes())
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="")
    tmp.replace(path)
