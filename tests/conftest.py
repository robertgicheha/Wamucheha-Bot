"""
Tests must never touch a running bot. Several modules bind their data paths when first
imported, so setting an environment variable inside one test file is too late whenever
another import got there first. That once sent a test "resume" command to a live engine.

This file is loaded before any test module: it points every path at a throwaway folder
and imports the modules at once, so the choice cannot be lost to import order.
"""
import os
import tempfile
from pathlib import Path

_SANDBOX = Path(tempfile.mkdtemp(prefix="wamucheha-tests-"))
os.environ["WAMUCHEHA_DB_PATH"] = str(_SANDBOX / "state.db")
os.environ["CONTROL_DIR"] = str(_SANDBOX / "control")

from core import control_channel, state_manager, structured_logger  # noqa: E402,F401

structured_logger.LOG_DIR = _SANDBOX / "logs"
structured_logger.LOG_DIR.mkdir()
structured_logger.ERROR_LOG = structured_logger.LOG_DIR / "errors.log"
structured_logger.HEARTBEAT_PATH = _SANDBOX / "engine_heartbeat.json"
structured_logger.heartbeat.path = structured_logger.HEARTBEAT_PATH

assert control_channel.CONTROL_DIR == _SANDBOX / "control", "tests would command the live engine"
assert state_manager.DB_PATH == _SANDBOX / "state.db", "tests would use the live database"
