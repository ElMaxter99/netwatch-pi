"""Opt-in Healthchecks.io heartbeat; no payload and no implicit destinations."""

import http.client
import os
import re
import time
from dataclasses import dataclass, field
from threading import Lock


_HOST = "hc-ping.com"
_URL = re.compile(
    r"https://hc-ping\.com/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


@dataclass(frozen=True)
class Config:
    url: str = field(default="", repr=False)
    interval: int = 60

    def __post_init__(self):
        if self.url and not _URL.fullmatch(self.url):
            raise ValueError("HEARTBEAT_URL must be an HTTPS Healthchecks.io UUID ping URL")
        if not isinstance(self.interval, int) or not 15 <= self.interval <= 86400:
            raise ValueError("HEARTBEAT_INTERVAL must be between 15 and 86400 seconds")

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        try:
            interval = int(env.get("HEARTBEAT_INTERVAL", "60"))
        except (ValueError, TypeError):
            raise ValueError("HEARTBEAT_INTERVAL must be an integer in seconds") from None
        return cls(env.get("HEARTBEAT_URL", "").strip(), interval)

    @property
    def enabled(self):
        return bool(self.url)


class Status:
    """Only non-sensitive heartbeat metadata, safe for the local status API."""

    def __init__(self):
        self._lock = Lock()
        self._state = "disabled"
        self._last_attempt = None
        self._last_success = None

    def _record(self, state, attempt=None):
        with self._lock:
            self._state = state
            if attempt is not None:
                self._last_attempt = attempt
                if state == "ok":
                    self._last_success = attempt

    def snapshot(self):
        with self._lock:
            return dict(
                state=self._state,
                last_attempt=self._last_attempt,
                last_success=self._last_success,
            )


def _ping(url):
    # Direct TLS to the sole permitted host; http.client never follows redirects
    # or consults proxy environment variables. Do not send measurements or logs.
    connection = http.client.HTTPSConnection(_HOST, timeout=5)
    try:
        connection.request("GET", url[len("https://" + _HOST):])
        response = connection.getresponse()
        # The provider also uses HTTP 200 for unrecognised checks and rate limits.
        return response.status == 200 and response.read(64).strip() == b"OK"
    finally:
        connection.close()


def run(config, is_fresh, stop, status):
    """Run on a separate thread. is_fresh only checks local persisted samples."""
    if not config.enabled:
        return
    status._record("waiting")
    next_attempt = 0.0
    while not stop.is_set():
        if not is_fresh():
            status._record("waiting")
            if stop.wait(1):
                return
            continue
        remaining = next_attempt - time.monotonic()
        if remaining > 0:
            stop.wait(min(remaining, 1))
            continue
        if stop.is_set():
            return
        attempt = int(time.time())
        try:
            success = _ping(config.url)
        except (OSError, http.client.HTTPException):
            # Neither exceptions nor response bodies are ever stored or logged.
            success = False
        status._record("ok" if success else "failed", attempt)
        next_attempt = time.monotonic() + config.interval
