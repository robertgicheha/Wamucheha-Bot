"""
Put a new Telegram bot token into .env without it appearing on screen or in shell history.

  1. In Telegram, open @BotFather, send /revoke and pick your bot. Copy the new token.
  2. .\\.venv\\Scripts\\python.exe scripts\\set_telegram_token.py
  3. Paste it at the prompt (nothing is shown), then restart the bots and dashboards.

The token is checked with Telegram before anything is saved.
"""
import getpass
import re
import sys
from pathlib import Path

import requests

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
SHAPE = re.compile(r"\d{5,}:[A-Za-z0-9_-]{30,}")


def replace_line(text: str, name: str, value: str) -> str:
    """The .env text with `name` set to `value`; every other line is left exactly as it was."""
    newline = "\r\n" if "\r\n" in text else "\n"
    pattern = re.compile(rf"^{name}=[^\r\n]*", re.M)
    if pattern.search(text):
        return pattern.sub(lambda _: f"{name}={value}", text)
    return text + ("" if not text or text.endswith("\n") else newline) + f"{name}={value}{newline}"


def main() -> int:
    token = getpass.getpass("New bot token (input is hidden): ").strip()
    if not SHAPE.fullmatch(token):
        print("That does not look like a bot token. Nothing was changed.")
        return 1
    try:
        reply = requests.get(f"https://api.telegram.org/bot{token}/getMe", timeout=15).json()
    except Exception:       # the error text would contain the token: never print it
        print("Could not reach Telegram to check the token. Nothing was changed.")
        return 1
    if not reply.get("ok"):
        print("Telegram rejected that token. Nothing was changed.")
        return 1
    text = ENV_FILE.read_bytes().decode("utf-8") if ENV_FILE.exists() else ""
    ENV_FILE.write_bytes(replace_line(text, "TELEGRAM_BOT_TOKEN", token).encode("utf-8"))
    print(f"Saved. The token belongs to @{reply['result'].get('username')}. "
          "Restart the bots and dashboards so they use it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
