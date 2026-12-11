import json
import sqlite3
import time
import unittest
import uuid
from unittest.mock import patch

import wifi
import wifi_probe


def data(ts, **kwargs):
    return {"id": str(uuid.uuid4()), "ts": ts, "interval": 15, "route": "wifi",
            "router": "OK", "cloudflare": "OK_12ms", "google": "OK_34ms", "dns": "OK", **kwargs}


class WiFiTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        wifi.setup(self.db)
        wifi_probe.setup(self.db)

    def test_auth_and_loopback(self):
        token = "x" * 64
        self.assertTrue(wifi.authorized(token, f"Bearer {token}"))
        self.assertFalse(wifi.authorized(None, f"Bearer {token}"))
        self.assertFalse(wifi.authorized(token, f"Bearer {token}x"))
        self.assertFalse(wifi.authorized(token, "Bearer ñ"))
        self.assertEqual(wifi_probe.collector_port(wifi_probe.DEFAULT_URL), 8789)
        for url in ("http://example.test:8789/wifi/samples", "http://127.0.0.1:8789/wifi/samples?x=1",
                    "http://name@127.0.0.1:8789/wifi/samples"):
            with self.assertRaises(ValueError):
                wifi_probe.collector_port(url)

    def test_validation(self):
        now = time.time()
        valid = data(now)
        self.assertEqual(wifi.decode(json.dumps(valid).encode()), valid)
        for raw in (b"x" * (wifi.MAX_BODY + 1), b'{"a":1,"a":2}', b'[]', b'\xff'):
            with self.assertRaises(ValueError):
                wifi.decode(raw)
        for sample in ({**valid, "ts": float("nan")}, {**valid, "ts": True},
                       {**valid, "interface": "private"}, {**valid, "google": "127.0.0.1"},
                       {**valid, "route": []}):
            with self.assertRaises(ValueError):
                wifi.validate(sample)
        for ts in (now + 61, now - 86401):
            with self.assertRaises(ValueError):
                wifi.accept(self.db, data(ts), now)

    def test_receipt_not_measurement_and_duplicates(self):
        now = time.time()
        current = data(now)
        self.assertTrue(wifi.accept(self.db, current, now))
        self.assertFalse(wifi.accept(self.db, current, now + 60))
        older = data(now - 70, route="no_route")
        self.assertTrue(wifi.accept(self.db, older, now + 30))
        self.assertEqual(wifi.latest(self.db, now + 30)["estado"], "OK")
        self.assertFalse(wifi.latest(self.db, now + 30)["stale"])
        self.assertTrue(wifi.latest(self.db, now + 46)["stale"])
        wifi.prune(self.db, now + 1)
        self.assertIsNone(wifi.latest(self.db, now + 46))

    def test_outage_stays_local_until_recovery(self):
        now = time.time()
        outage = data(now - 30, route="no_route")
        current = data(now)
        wifi_probe.enqueue(self.db, outage, now)
        wifi_probe.flush(self.db, lambda _: 401, outage["id"], time.monotonic() + 3)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM queue").fetchone()[0], 1)
        wifi_probe.enqueue(self.db, current, now)
        order = []

        def send(body):
            item = wifi.decode(body)
            order.append(item["id"])
            wifi.accept(self.db, item, now)
            return 201

        wifi_probe.flush(self.db, send, current["id"], time.monotonic() + 3)
        self.assertEqual(order, [current["id"], outage["id"]])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM queue").fetchone()[0], 0)
        self.assertEqual(wifi.latest(self.db, now)["estado"], "OK")

    def test_history_includes_backfilled_failures_not_current_ok(self):
        now = time.time()
        wifi.accept(self.db, data(now), now)
        wifi.accept(self.db, data(now - 30, route="no_route"), now)
        wifi.accept(self.db, data(now - 45, dns="TIMEOUT"), now)
        wifi.accept(self.db, data(now - 60, router="SIN_RESPUESTA",
                                  cloudflare="TIMEOUT", google="TIMEOUT"), now)
        wifi.accept(self.db, data(now - 75, cloudflare="TIMEOUT", google="TIMEOUT"), now)
        failures = wifi.history(self.db, now - 80, now)
        self.assertEqual([row["estado"] for row in failures],
                         ["SIN_RUTA", "DNS_FALLO", "RED_LOCAL_O_ROUTER", "INTERNET_NO_ACCESIBLE"])
        self.assertEqual(len(wifi.history(self.db, now - 80, now - 40, limit=1)), 1)
        self.assertNotIn("id", failures[0])
        self.assertNotIn("received_at", failures[0])

    def test_route_mismatch_does_not_use_ethernet_for_comparison(self):
        with patch.object(wifi_probe.probes, "route", return_value=("eth0", "192.168.1.1")),                 patch.object(wifi_probe.probes, "tcp") as tcp:
            result = wifi_probe.sample("wlan0", 15)
        self.assertEqual(result["route"], "other")
        self.assertNotIn("192.168.1.1", str(result))
        tcp.assert_not_called()


if __name__ == "__main__":
    unittest.main()
