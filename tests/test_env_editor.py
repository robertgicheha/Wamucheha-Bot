"""
Dashboard .env editor and trading-amount control.

Properties worth protecting:
  * a secret is never sent to the browser in full
  * editing keeps comments, order and the other lines untouched; the old file is kept
  * real trading cannot be switched on, nor the dashboard password changed, from a web page
  * a bad amount is refused before it reaches the engine; setting one queues a command
  * the audit trail never contains a value
"""
import json
import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="wamucheha-env-")
os.environ["WAMUCHEHA_DB_PATH"] = str(Path(_TMP) / "state.db")
os.environ["CONTROL_DIR"] = str(Path(_TMP) / "control")
os.environ["DASHBOARD_SECRET_KEY"] = "test-secret-123"
os.environ["ENV_FILE"] = str(Path(_TMP) / ".env")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from core import control_channel, env_file  # noqa: E402

H = {"X-Dashboard-Key": "test-secret-123"}
SAMPLE = (
    "# === Account ===\n"
    "STAKE_AMOUNT=0          # never traded\n"
    "TRADING_BALANCE=10\n"
    "\n"
    "LIVE_TRADING=false\n"
    "OKX_API_SECRET=supersecretvalue1234\n"
    "OKX_PASSPHRASE=hunter2\n"
    "MT5_SERVER=FusionMarkets-Demo  # demo\n"
    "# COMMENTED_KEY=1\n"
    "NOTE=\"a # b\"\n"
)


@pytest.fixture()
def envfile():
    p = Path(os.environ["ENV_FILE"])
    p.write_text(SAMPLE, encoding="utf-8")
    p.with_name(p.name + ".previous").unlink(missing_ok=True)
    return p


@pytest.fixture()
def client(envfile):
    from dashboard import admin, app as appmod
    admin._fail_log.clear()
    control_channel.poll_commands()
    return TestClient(appmod.app)


def test_view_masks_secrets_and_shows_the_rest(envfile):
    rows = {r["key"]: r for r in env_file.view()}
    assert rows["OKX_API_SECRET"]["value"] == "••••1234" and rows["OKX_API_SECRET"]["secret"]
    assert rows["OKX_PASSPHRASE"]["value"] == "••••"                 # short secret: no hint at all
    assert "supersecret" not in json.dumps(list(rows.values()))
    assert rows["TRADING_BALANCE"]["value"] == "10" and rows["MT5_SERVER"]["note"] == "demo"
    assert rows["NOTE"]["value"] == "a # b"
    assert "COMMENTED_KEY" not in rows


def test_edit_keeps_comments_order_and_other_lines(envfile):
    env_file.set_value("TRADING_BALANCE", "25")
    env_file.set_value("STAKE_AMOUNT", "0")                          # unchanged: no rewrite needed
    text = envfile.read_text(encoding="utf-8")
    assert "TRADING_BALANCE=25\n" in text and "STAKE_AMOUNT=0          # never traded" in text
    assert text.splitlines()[0] == "# === Account ===" and "# COMMENTED_KEY=1" in text
    assert envfile.with_name(".env.previous").read_text(encoding="utf-8") == SAMPLE


def test_inline_comment_survives_a_value_edit(envfile):
    env_file.set_value("MT5_SERVER", "FusionMarkets-Live")
    assert "MT5_SERVER=FusionMarkets-Live  # demo" in envfile.read_text(encoding="utf-8")


def test_new_key_is_appended_and_a_value_with_hash_is_quoted(envfile):
    env_file.set_value("MY_NOTE", "a # b")
    assert env_file.read_text().endswith('MY_NOTE="a # b"\n')
    assert {r["key"]: r["value"] for r in env_file.view()}["MY_NOTE"] == "a # b"


def test_remove_key(envfile):
    assert env_file.remove_key("TRADING_BALANCE") and "TRADING_BALANCE" not in env_file.read_text()
    assert env_file.remove_key("TRADING_BALANCE") is False


@pytest.mark.parametrize("key,value", [
    ("LIVE_TRADING", "true"), ("DASHBOARD_SECRET_KEY", "x"), ("lower", "1"), ("A-B", "1"),
    ("TRADING_BALANCE", "-5"), ("TRADING_BALANCE", "abc"), ("TRADING_BALANCE", "nan"),
    ("MT5_DEMO_ORDERS", "maybe"), ("ANY", "line1\nline2"),
])
def test_unsafe_changes_are_refused(envfile, key, value):
    assert env_file.validate(key, value)
    with pytest.raises(ValueError):
        env_file.set_value(key, value)
    assert envfile.read_text(encoding="utf-8") == SAMPLE


# ---------- HTTP ----------
def test_api_needs_the_dashboard_key(client):
    assert client.get("/api/admin/env").status_code == 401
    assert client.post("/api/admin/env", json={"key": "A", "value": "1"}).status_code == 401


def test_api_never_returns_a_secret(client):
    r = client.get("/api/admin/env", headers=H)
    assert r.status_code == 200 and "supersecretvalue" not in r.text and "hunter2" not in r.text


def test_api_edit_plain_setting_and_audit_has_no_value(client, envfile):
    r = client.post("/api/admin/env", json={"key": "TRADING_BALANCE", "value": "42"}, headers=H)
    assert r.status_code == 200 and r.json()["changed"]
    assert "TRADING_BALANCE=42" in envfile.read_text(encoding="utf-8")
    last = control_channel.read_audit(1)[0]
    assert last["command"] == "env set TRADING_BALANCE" and "42" not in json.dumps(last)


def test_api_secret_needs_typed_word(client, envfile):
    body = {"key": "OKX_API_SECRET", "value": "newsecret"}
    assert client.post("/api/admin/env", json=body, headers=H).status_code == 400
    assert client.post("/api/admin/env", json={**body, "confirm": "SAVE"}, headers=H).status_code == 200
    assert "OKX_API_SECRET=newsecret" in envfile.read_text(encoding="utf-8")


def test_api_cannot_turn_live_on_or_change_the_password(client, envfile):
    for k, v in (("LIVE_TRADING", "true"), ("LIVE_TRADING", "false"), ("DASHBOARD_SECRET_KEY", "new")):
        assert client.post("/api/admin/env", json={"key": k, "value": v, "confirm": "SAVE"}, headers=H).status_code == 400
    assert client.delete("/api/admin/env/LIVE_TRADING?confirm=DELETE", headers=H).status_code == 400
    assert envfile.read_text(encoding="utf-8") == SAMPLE


def test_api_delete_needs_confirmation(client, envfile):
    assert client.delete("/api/admin/env/TRADING_BALANCE", headers=H).status_code == 400
    assert client.delete("/api/admin/env/TRADING_BALANCE?confirm=DELETE", headers=H).status_code == 200
    assert client.delete("/api/admin/env/NOPE?confirm=DELETE", headers=H).status_code == 404


def test_read_only_dashboard_cannot_edit(client, monkeypatch):
    monkeypatch.setenv("DASHBOARD_READONLY", "true")
    assert client.post("/api/admin/env", json={"key": "A", "value": "1"}, headers=H).status_code == 403
    assert client.get("/api/admin/env", headers=H).status_code == 200


# ---------- trading amount ----------
def test_set_balance_queues_a_command_with_the_amount(client):
    r = client.post("/api/admin/control", json={"command": "set_balance", "amount": 10, "confirm": "SET"}, headers=H)
    assert r.status_code == 200
    cmd = control_channel.poll_commands()[0]
    assert cmd["command"] == "set_balance" and cmd["args"] == {"amount": 10.0}


@pytest.mark.parametrize("amount", [None, 0, -5, 1_000_001])
def test_bad_amounts_never_reach_the_engine(client, amount):
    r = client.post("/api/admin/control", json={"command": "set_balance", "amount": amount, "confirm": "SET"}, headers=H)
    assert r.status_code == 400 and control_channel.poll_commands() == []


def test_set_balance_needs_typed_word(client):
    r = client.post("/api/admin/control", json={"command": "set_balance", "amount": 10}, headers=H)
    assert r.status_code == 400 and control_channel.poll_commands() == []


def test_live_mode_caps_what_the_dashboard_may_set(client, monkeypatch):
    monkeypatch.setenv("LIVE_TRADING", "true")
    r = client.post("/api/admin/control", json={"command": "set_balance", "amount": 5000, "confirm": "SET"}, headers=H)
    assert r.status_code == 400
    r = client.post("/api/admin/control", json={"command": "set_balance", "amount": 50, "confirm": "SET"}, headers=H)
    assert r.status_code == 200


def test_engine_handler_refuses_while_a_position_is_open():
    src = (Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8")
    block = src[src.index('verb == "set_balance"'):src.index('verb == "dry_test"')]
    assert block.index("get_open_positions()") < block.index("update_risk_state(trading_balance=amount")
    assert "0 < amount <= 1_000_000" in block
