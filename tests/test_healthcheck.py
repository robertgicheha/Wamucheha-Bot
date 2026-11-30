from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from dotenv import dotenv_values

from core.healthcheck import Pinger

URL = "https://ping.example/secret-id"


def test_pings_only_while_healthy_and_not_on_every_loop():
    now = [0.0]
    pinger = Pinger(URL, every=60, clock=lambda: now[0])
    with mock.patch("core.healthcheck.requests.get", return_value=SimpleNamespace(ok=True)) as get:
        pinger.beat(False)
        assert get.call_count == 0
        pinger.beat()
        pinger.beat()
        now[0] = 61
        pinger.beat()
        assert get.call_count == 2


def test_off_without_a_url():
    with mock.patch("core.healthcheck.requests.get") as get:
        Pinger(None).beat()
        Pinger("  ").beat()
    assert get.call_count == 0


def test_a_failing_monitor_never_raises_or_logs_the_link(caplog):
    now = [0.0]
    pinger = Pinger(URL, every=1, clock=lambda: now[0])
    with mock.patch("core.healthcheck.requests.get", side_effect=ConnectionError(f"cannot reach {URL}")):
        for now[0] in (0.0, 2.0, 4.0):
            pinger.beat()
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 1 and "secret-id" not in messages[0]


def test_example_env_never_turns_a_comment_into_a_value():
    values = dotenv_values(Path(__file__).resolve().parent.parent / ".env.example")
    assert [k for k, v in values.items() if (v or "").lstrip().startswith("#")] == []
    assert values["MT5_RPC_HOST"] == ""      # anything here sends Windows down the Linux path
