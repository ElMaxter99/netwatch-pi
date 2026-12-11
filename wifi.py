"""Private ingest and persistence for one independent Wi-Fi comparison probe."""
import hmac
import json
import math
import os
import re
import uuid

MAX_BODY = 4096
MAX_BACKLOG_AGE = 86400
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{32,128}")
TCP_PATTERN = re.compile(r"(?:OK_[0-9]{1,6}ms|TIMEOUT|ERROR_(?:-?[0-9]{1,6}|SOCKET))")
PING = {"OK", "50%_PERDIDA", "100%_PERDIDA", "SIN_RESPUESTA", "ERROR_PING", "TIMEOUT", "SIN_GATEWAY"}
DNS = {"OK", "FALLO", "TIMEOUT"}
FIELDS = {"id", "ts", "interval", "route", "router", "cloudflare", "google", "dns"}


def config_from_env():
    token = os.environ.get("WIFI_PROBE_TOKEN", "")
    return token if TOKEN_PATTERN.fullmatch(token) else None


def authorized(config, authorization_header):
    if not config or not isinstance(authorization_header, str):
        return False
    scheme, sep, token = authorization_header.partition(" ")
    return bool(sep and scheme.lower() == "bearer" and TOKEN_PATTERN.fullmatch(token)
                and hmac.compare_digest(config, token))


def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS wifi_samples (
        id TEXT PRIMARY KEY, ts REAL NOT NULL, received_at REAL NOT NULL,
        interval INTEGER NOT NULL, route TEXT NOT NULL, router TEXT NOT NULL,
        cloudflare TEXT NOT NULL, google TEXT NOT NULL, dns TEXT NOT NULL
    )""")
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS wifi_samples_time ON wifi_samples(ts)")


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate Wi-Fi sample key")
        result[key] = value
    return result


def decode(raw):
    if not raw or len(raw) > MAX_BODY:
        raise ValueError("invalid Wi-Fi sample size")
    try:
        sample = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid Wi-Fi sample JSON") from exc
    return validate(sample)


def validate(sample):
    if not isinstance(sample, dict) or set(sample) != FIELDS:
        raise ValueError("invalid Wi-Fi sample fields")
    if any(not isinstance(sample[key], str) for key in FIELDS - {"ts", "interval"}):
        raise ValueError("invalid Wi-Fi sample text")
    if len(sample["id"]) != 36:
        raise ValueError("invalid Wi-Fi sample id")
    identifier = uuid.UUID(sample["id"])
    if str(identifier) != sample["id"] or identifier.version != 4:
        raise ValueError("invalid Wi-Fi sample id")
    ts = sample["ts"]
    if type(ts) not in (int, float) or not 0 < ts < 100_000_000_000 or not math.isfinite(ts):
        raise ValueError("invalid Wi-Fi sample time")
    if type(sample["interval"]) is not int or not 10 <= sample["interval"] <= 120:
        raise ValueError("invalid Wi-Fi sample interval")
    if sample["route"] not in {"wifi", "no_route", "other"} or sample["router"] not in PING:
        raise ValueError("invalid Wi-Fi sample route")
    if not TCP_PATTERN.fullmatch(sample["cloudflare"]) or not TCP_PATTERN.fullmatch(sample["google"]):
        raise ValueError("invalid Wi-Fi sample TCP status")
    if sample["dns"] not in DNS:
        raise ValueError("invalid Wi-Fi sample DNS status")
    return sample


def accept(db, sample, received_at):
    validate(sample)
    if not received_at - MAX_BACKLOG_AGE <= sample["ts"] <= received_at + 60:
        raise ValueError("Wi-Fi sample timestamp outside permitted range")
    cur = db.execute("""INSERT OR IGNORE INTO wifi_samples
        (id, ts, received_at, interval, route, router, cloudflare, google, dns)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (sample["id"], sample["ts"], received_at, sample["interval"], sample["route"],
         sample["router"], sample["cloudflare"], sample["google"], sample["dns"]))
    return cur.rowcount == 1


def classify(route, router, cloudflare, google, dns):
    if route == "no_route":
        return "SIN_RUTA"
    if route != "wifi":
        return "INTERFAZ_DISTINTA"
    first, second = cloudflare.startswith("OK_"), google.startswith("OK_")
    if not first and not second:
        return "INTERNET_NO_ACCESIBLE" if router == "OK" else "RED_LOCAL_O_ROUTER"
    if dns != "OK":
        return "DNS_FALLO"
    if not (first and second) or router != "OK":
        return "DEGRADADO"
    return "OK"


def latest(db, now):
    row = db.execute("""SELECT ts, received_at, interval, route, router, cloudflare, google, dns
                        FROM wifi_samples ORDER BY ts DESC LIMIT 1""").fetchone()
    if row is None:
        return None
    ts, receipt, interval, route, router, cloudflare, google, dns = row
    age = max(0, now - ts, now - receipt)
    return {
        "ts": ts, "received_at": receipt, "age_seconds": round(age, 1),
        "stale": age > max(45, 3 * interval),
        "estado": classify(route, router, cloudflare, google, dns), "route": route,
        "ping_router": router, "tcp_1_1_1_1_443": cloudflare,
        "tcp_8_8_8_8_443": google, "resolucion_sistema": dns,
    }


def prune(db, cutoff):
    db.execute("DELETE FROM wifi_samples WHERE ts < ?", (cutoff,))


def history(db, since, until, limit=120):
    """Return bounded non-OK observations, most recent first, in UTC epoch seconds."""
    limit = min(500, max(1, int(limit)))
    # This predicate mirrors exactly the OK classification in classify().
    rows = db.execute("""SELECT ts, route, router, cloudflare, google, dns
        FROM wifi_samples WHERE ts >= ? AND ts <= ?
        AND NOT (route = 'wifi' AND router = 'OK' AND cloudflare GLOB 'OK_*'
                 AND google GLOB 'OK_*' AND dns = 'OK')
        ORDER BY ts DESC LIMIT ?""", (since, until, limit))
    return [
        {"ts": ts, "estado": classify(route, router, cloudflare, google, dns),
         "route": route, "ping_router": router, "tcp_1_1_1_1_443": cloudflare,
         "tcp_8_8_8_8_443": google, "resolucion_sistema": dns}
        for ts, route, router, cloudflare, google, dns in rows
    ]
