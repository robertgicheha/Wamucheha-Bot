"""
Outside heartbeat: ping a monitor (healthchecks.io or similar) while a bot is healthy.
The monitor alerts you when the pings STOP: server down, bot dead or hung, MT5 lost.
A dead machine cannot send its own alert.

Optional (no URL = off). One check per bot, or a healthy bot hides another's outage.
Never raises into a trading loop, and never logs the URL, which is a secret.
"""
import logging
import time

import requests

logger = logging.getLogger("healthcheck")


class Pinger:
    def __init__(self, url: str | None, every: float = 60.0, clock=time.monotonic):
        self.url, self.every, self.clock = (url or "").strip(), every, clock
        self._last = None
        self._failing = False

    def beat(self, healthy: bool = True) -> None:
        """Call on every loop. Sends at most one ping per `every` seconds, only while healthy."""
        if not self.url or not healthy:
            return
        now = self.clock()
        if self._last is not None and now - self._last < self.every:
            return
        self._last = now
        try:
            res = requests.get(self.url, timeout=5)
            why = "" if res.ok else f"HTTP {res.status_code}"
        except Exception as e:      # the exception text can contain the URL
            why = type(e).__name__
        if why and not self._failing:
            logger.warning("heartbeat ping failed: %s", why)
        self._failing = bool(why)
