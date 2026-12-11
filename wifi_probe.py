"""Collect on a separate Linux Wi-Fi device; post only over a local SSH tunnel.

Start the tunnel separately:
    ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 \
        -o ServerAliveCountMax=3 -L 127.0.0.1:8789:127.0.0.1:8788 USER@PI_LAN_IP
Configure WIFI_PROBE_TOKEN in a private environment file on both hosts.
Do not expose the HTTP collector publicly. Requires iproute2 and iputils-ping.
"""
import argparse
from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import urlsplit
import uuid

import probes
import wifi

DEFAULT_URL = "http://127.0.0.1:8789/wifi/samples"
MAX_QUEUE = 8640
MAX_UPLOAD_PER_CYCLE = 16


def collector_port(url):
    address = urlsplit(url)
    if (address.scheme != "http" or address.hostname != "127.0.0.1"
            or address.username is not None or address.password is not None
            or address.path != "/wifi/samples" or address.query or address.fragment
            or not address.port):
        raise ValueError("WIFI_COLLECTOR_URL must be http://127.0.0.1:PORT/wifi/samples")
    return address.port


def sample(expected, interval):
    ts = time.time()
    first, router = probes.route("1.1.1.1")
    second, _ = probes.route("8.8.8.8")
    route = "wifi" if first == second == expected else "no_route" if not (first or second) else "other"
    return {
        "id": str(uuid.uuid4()), "ts": ts, "interval": interval, "route": route,
        # If traffic would leave through another interface, do not report its results as Wi-Fi.
        "router": probes.ping_router(router) if route == "wifi" else "SIN_GATEWAY",
        "cloudflare": probes.tcp("1.1.1.1") if route == "wifi" else "ERROR_SOCKET",
        "google": probes.tcp("8.8.8.8") if route == "wifi" else "ERROR_SOCKET",
        "dns": probes.dns() if route == "wifi" else "FALLO",
    }


def setup(db):
    db.execute("CREATE TABLE IF NOT EXISTS queue (id TEXT PRIMARY KEY, ts REAL NOT NULL, sample BLOB NOT NULL)")
    db.execute("CREATE INDEX IF NOT EXISTS queue_time ON queue(ts)")


def enqueue(db, data, now):
    raw = json.dumps(wifi.validate(data), separators=(",", ":"), allow_nan=False).encode()
    db.execute("INSERT INTO queue VALUES (?, ?, ?)", (data["id"], data["ts"], raw))
    db.execute("DELETE FROM queue WHERE ts < ?", (now - wifi.MAX_BACKLOG_AGE + 60,))
    db.execute("""DELETE FROM queue WHERE id IN
        (SELECT id FROM queue ORDER BY ts DESC LIMIT -1 OFFSET ?)""", (MAX_QUEUE,))


def transmit(port, token, body, target_host_header):
    # http.client neither follows redirects nor reads HTTP_PROXY.
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=1.5)) as connection:
        connection.request("POST", "/wifi/samples", body, {
            "Host": target_host_header, "Content-Type": "application/json",
            "Authorization": "Bearer " + token, "Connection": "close",
        })
        return connection.getresponse().status


def flush(db, send, current_id, deadline):
    rows = db.execute("""SELECT id, sample FROM queue
        ORDER BY (id = ?) DESC, ts ASC LIMIT ?""", (current_id, MAX_UPLOAD_PER_CYCLE)).fetchall()
    for identifier, body in rows:
        if time.monotonic() >= deadline:
            return
        try:
            status = send(body)
        except (OSError, http.client.HTTPException):
            return
        if status not in {200, 201, 202, 204, 409}:
            return
        with db:
            db.execute("DELETE FROM queue WHERE id = ?", (identifier,))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="collect once and attempt upload")
    args = parser.parse_args()
    token = wifi.config_from_env()
    if not token:
        parser.error("set WIFI_PROBE_TOKEN (32-128 URL-safe ASCII characters)")
    try:
        forward = collector_port(os.getenv("WIFI_COLLECTOR_URL", DEFAULT_URL))
        port = int(os.getenv("WIFI_COLLECTOR_PORT", "8788"))
        interval = int(os.getenv("WIFI_PROBE_INTERVAL", "15"))
        if not (10 <= interval <= 120 and 0 < port <= 65535):
            raise ValueError("invalid collector port or sample interval (10-120 s)")
    except ValueError as exc:
        # Never log a malformed URL, which could contain a credential.
        parser.error("invalid collector port, local URL or sample interval")
    iface = os.getenv("WIFI_PROBE_IFACE", "wlan0")
    if not re.fullmatch(r"[a-zA-Z0-9._-]{1,15}", iface):
        parser.error("invalid WIFI_PROBE_IFACE")
    state = Path(os.getenv("WIFI_PROBE_DB", str(Path.home() / ".local/state/netwatch-wifi/queue.sqlite3")))
    os.umask(0o077)
    state.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(state)) as db:
        with db:
            setup(db)
        while True:
            next_cycle = time.monotonic() + interval
            current = sample(iface, interval)
            with db:
                enqueue(db, current, time.time())
            deadline = max(time.monotonic() + 0.1, next_cycle - 1.5)
            flush(db, lambda body: transmit(forward, token, body, f"127.0.0.1:{port}"),
                  current["id"], deadline)
            if args.once:
                return
            time.sleep(max(0, next_cycle - time.monotonic()))


if __name__ == "__main__":
    main()
