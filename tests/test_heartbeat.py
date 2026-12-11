import os
import threading
import unittest
from unittest.mock import Mock, patch

import heartbeat


URL = "https://hc-ping.com/00000000-0000-0000-0000-000000000000"


class FakeStop:
    def __init__(self, ticks):
        self.remaining = ticks

    def is_set(self):
        return self.remaining <= 0

    def wait(self, _seconds):
        self.remaining -= 1
        return self.is_set()


class HeartbeatTests(unittest.TestCase):
    def test_disabled_has_no_callback_or_network(self):
        cfg = heartbeat.Config.from_env({})
        check = Mock()
        status = heartbeat.Status()
        with patch("heartbeat._ping") as ping:
            heartbeat.run(cfg, check, threading.Event(), status)
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.interval, 60)
        check.assert_not_called()
        ping.assert_not_called()
        self.assertEqual(status.snapshot()["state"], "disabled")

    def test_rejects_noncanonical_urls_without_echoing_secret(self):
        for url in (
            URL.replace("https:", "http:"),
            URL.replace(".com", ".com.evil.test"),
            URL.replace(".com/", ".com:443/"),
            URL.replace(".com/", ".com@evil.test/"),
            URL + "/fail",
            URL + "?foo=secret",
            URL + "#secret",
            "https://hc-ping.com/key/slug",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError) as err:
                heartbeat.Config.from_env({"HEARTBEAT_URL": url})
            self.assertNotIn(url, str(err.exception))
        self.assertNotIn(URL, repr(heartbeat.Config(URL)))
        with self.assertRaisesRegex(ValueError, "must be an integer"):
            heartbeat.Config.from_env({"HEARTBEAT_INTERVAL": "secret"})

    def test_no_attempt_when_samples_stale(self):
        status = heartbeat.Status()
        with patch("heartbeat._ping") as ping:
            heartbeat.run(heartbeat.Config(URL), lambda: False, FakeStop(2), status)
        ping.assert_not_called()
        self.assertEqual(status.snapshot()["state"], "waiting")

    def test_worker_failure_recovery_and_redacted_status(self):
        status = heartbeat.Status()
        stop = threading.Event()
        observed = []

        def send(_url):
            observed.append(status.snapshot())
            if len(observed) == 1:
                raise TimeoutError(URL)
            stop.set()
            return True

        initially_stale = iter((False, True, True))
        with patch("heartbeat._ping", side_effect=send) as ping, patch(
            "heartbeat.time.monotonic", side_effect=(100, 100, 161, 161)
        ), patch("heartbeat.time.time", side_effect=(1, 62)), patch.object(
            stop, "wait", return_value=False
        ):
            heartbeat.run(
                heartbeat.Config(URL), lambda: next(initially_stale), stop, status
            )
        self.assertEqual(ping.call_count, 2)
        self.assertEqual(observed[0]["state"], "waiting")
        self.assertEqual(observed[1]["state"], "failed")
        self.assertEqual(observed[1]["last_attempt"], 1)
        self.assertIsNone(observed[1]["last_success"])
        self.assertEqual(
            status.snapshot(), dict(state="ok", last_attempt=62, last_success=62)
        )
        self.assertNotIn(URL, repr(status.snapshot()))

    def test_transport_no_payload_proxy_or_following_redirects(self):
        with patch.dict(os.environ, {"HTTPS_PROXY": "https://proxy.invalid"}):
            with patch("heartbeat.http.client.HTTPSConnection") as factory:
                conn = factory.return_value
                response = conn.getresponse.return_value
                response.status = 302
                self.assertFalse(heartbeat._ping(URL))
                factory.assert_called_once_with("hc-ping.com", timeout=5)
                conn.request.assert_called_once_with("GET", URL[19:])
                conn.close.assert_called_once()
                response.read.assert_not_called()

    def test_only_confirmed_pings_count(self):
        with patch("heartbeat.http.client.HTTPSConnection") as factory:
            response = factory.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b"not found"
            self.assertFalse(heartbeat._ping(URL))
            response.read.return_value = b"OK"
            self.assertTrue(heartbeat._ping(URL))


if __name__ == "__main__":
    unittest.main()
