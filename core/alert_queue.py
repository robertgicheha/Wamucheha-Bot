"""
Sends alerts on a background thread, so a slow Telegram, Discord or mail server never
holds up the trading loop. One worker keeps alerts in the order they were raised.
"""
import atexit
import functools
import logging
import queue
import threading
import time

from core.log_redact import redact

logger = logging.getLogger("notifier")


class AlertQueue:
    def __init__(self, maxsize: int = 500):
        self._items: queue.Queue = queue.Queue(maxsize)
        self._thread = threading.Thread(target=self._run, name="alert-sender", daemon=True)
        self._thread.start()
        atexit.register(self.flush)

    def wrap(self, send):
        """A version of `send` that returns at once. Called from the worker itself (one
        sender using another) it runs straight through, which keeps the order."""
        @functools.wraps(send)
        def deliver(*args, **kwargs):
            if threading.current_thread() is self._thread:
                return send(*args, **kwargs)
            try:
                self._items.put_nowait((send, args, kwargs))
            except queue.Full:
                # Only after hundreds are stuck. Every alert is still in the local event log.
                logger.error(f"alert queue is full: dropped one {send.__name__}")
        return deliver

    def _run(self) -> None:
        while True:
            send, args, kwargs = self._items.get()
            try:
                send(*args, **kwargs)
            except Exception as e:
                logger.error(f"Notifier channel failed ({send.__name__}): {redact(e)}")
            finally:
                self._items.task_done()

    def flush(self, timeout: float = 15.0) -> bool:
        """Waits for queued alerts (used at exit, so a final "stopped" still goes out)."""
        deadline = time.monotonic() + timeout
        while self._items.unfinished_tasks:
            if time.monotonic() > deadline:
                return False
            time.sleep(0.05)
        return True
