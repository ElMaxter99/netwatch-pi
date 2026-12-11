"""Monitor residencial de solo lectura y API HTTP local."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import csv
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import logging
import os
from pathlib import Path
import signal
import sqlite3
import threading
import time
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo
import probes
import alerts

DESTINATIONS = ('1.1.1.1', '8.8.8.8')
FIELDS = ('hora_local', 'interfaz_1', 'interfaz_2', 'router_ipv4',
          'ping_router', 'tcp_1_1_1_1_443', 'tcp_8_8_8_8_443',
          'resolucion_sistema', 'estado')

def classify(ifaces, expected, gateway, ping, tcp1, tcp2, dns):
    if not all(ifaces):
        return 'SIN_RUTA_IPV4'
    if any(iface != expected for iface in ifaces):
        return 'INTERFAZ_NO_ESPERADA'
    up = sum(result.startswith('OK_') for result in (tcp1, tcp2))
    if not up:
        if gateway and ping == 'OK':
            return 'SALIDA_IPV4_FALLA'
        return 'FALLO_LOCAL_O_SALIDA'
    if up == 1:
        return 'SONDA_EXTERNA_PARCIAL'
    if dns != 'OK':
        return 'RESOLUCION_FALLA'
    if ping != 'OK':
        return 'PING_ROUTER_ANOMALO'
    return 'OK'

def measure(expected, zone, pool, last_gateway):
    ts = time.time()
    iface1, gateway1 = probes.route(DESTINATIONS[0])
    iface2, gateway2 = probes.route(DESTINATIONS[1])
    if iface1 == iface2 == expected and gateway1 == gateway2 and gateway1:
        last_gateway = gateway1
    tasks = (
        pool.submit(probes.ping_router, last_gateway),
        pool.submit(probes.tcp, DESTINATIONS[0]),
        pool.submit(probes.tcp, DESTINATIONS[1]),
        pool.submit(probes.dns),
    )
    ping, first, second, dns = (task.result() for task in tasks)
    effective = last_gateway if gateway1 == gateway2 == last_gateway else ''
    result = classify((iface1, iface2), expected, effective, ping, first, second, dns)
    if iface1 == iface2 == expected and gateway1 != gateway2:
        result = 'RUTAS_DISTINTAS'
    return (ts, datetime.fromtimestamp(ts, zone).isoformat(timespec='seconds'),
            iface1, iface2, last_gateway, ping, first, second, dns, result), last_gateway

class History:
    def __init__(self, path):
        self.path = path
        with closing(self.connect()) as db, db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('CREATE TABLE IF NOT EXISTS samples (id INTEGER PRIMARY KEY, ts REAL NOT NULL, '
                       + ', '.join(f'{name} TEXT NOT NULL' for name in FIELDS) + ')')
            db.execute('CREATE INDEX IF NOT EXISTS samples_time ON samples(ts)')
            alerts.setup(db)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def append(self, row, cutoff=None, alert_interval=None):
        with closing(self.connect()) as db, db:
            columns = ','.join(('ts', *FIELDS))
            marks = ','.join('?' for _ in row)
            db.execute(f'INSERT INTO samples ({columns}) VALUES ({marks})', row)
            if alert_interval is not None:
                alerts.observe(db, row, alert_interval)
            if cutoff is not None:
                db.execute('DELETE FROM samples WHERE ts < ?', (cutoff,))
                db.execute('DELETE FROM alert_outbox WHERE sent_at < ?', (cutoff,))

    def pending(self):
        with closing(self.connect()) as db:
            return db.execute('SELECT COUNT(*) FROM alert_outbox WHERE sent_at IS NULL').fetchone()[0]

    def latest(self):
        with closing(self.connect()) as db:
            row = db.execute('SELECT * FROM samples ORDER BY id DESC LIMIT 1').fetchone()
            return dict(row) if row is not None else None

    def export(self, since, until):
        with closing(self.connect()) as db:
            return db.execute('SELECT ' + ','.join(FIELDS) +
                              ' FROM samples WHERE ts >= ? AND ts <= ? ORDER BY ts, id',
                              (since, until)).fetchall()

def worker(db, interval, retention, expected, zone, stop, alert_enabled=False):
    last_gateway, previous = '', None
    next_purge = 0.0
    with ThreadPoolExecutor(max_workers=4) as pool:
        while not stop.is_set():
            start = time.monotonic()
            try:
                row, last_gateway = measure(expected, zone, pool, last_gateway)
                due = start >= next_purge
                db.append(row, row[0] - retention * 86400 if due else None,
                          alert_interval=interval if alert_enabled else None)
                if due:
                    next_purge = start + 3600
                if row[-1] != previous:
                    logging.info('Estado: %s (%s)', row[-1], row[1])
                    previous = row[-1]
            except Exception:
                logging.exception('No se pudo registrar la muestra')
            stop.wait(max(0, interval - (time.monotonic() - start)))

def make_handler(db, interval, expected, process_start, alert_state="off"):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(8)
            super().setup()

        def respond(self, code, body, content_type='application/json; charset=utf-8', download=False):
            self.send_response(code)
            self.send_header('Content-Type', content_type)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            if download:
                self.send_header('Content-Disposition', 'attachment; filename="netwatch.csv"')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def as_json(self, status, data):
            self.respond(status, json.dumps(data, ensure_ascii=False).encode('utf-8'))

        def do_GET(self):
            # Reduce exposición accidental a DNS rebinding desde un navegador.
            if self.headers.get('Host', '').lower() not in {
                f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}'
            }:
                return self.as_json(403, {'error': 'Solo localhost'})
            path = urlsplit(self.path)
            now = time.time()
            try:
                if path.path in ('/healthz', '/status'):
                    row = db.latest()
                    age = now - row['ts'] if row else None
                    fresh = row is not None and row['id'] > process_start and 0 <= age < interval * 3 + 5
                    response = {'monitor': 'ok' if fresh else 'sin_muestras_recientes',
                                'edad_seg': round(age, 1) if age is not None else None}
                    if path.path == '/status':
                        response['interfaz_esperada'] = expected
                        response['intervalo_seg'] = interval
                        response['alertas'] = {'proveedor': alert_state, 'pendientes': db.pending()}
                        response['ultima_muestra'] = {k: row[k] for k in FIELDS} if row else None
                    return self.as_json(200 if fresh else 503, response)
                if path.path == '/export.csv':
                    try:
                        hours = int(parse_qs(path.query).get('hours', ['24'])[0])
                        if not 1 <= hours <= 168:
                            raise ValueError()
                    except ValueError:
                        return self.as_json(400, {'error': 'hours debe ser un entero de 1 a 168'})
                    buf = io.StringIO(newline='')
                    out = csv.writer(buf)
                    out.writerow(FIELDS)
                    out.writerows(db.export(now - hours * 3600, now))
                    return self.respond(200, buf.getvalue().encode('utf-8'),
                                        'text/csv; charset=utf-8', download=True)
                return self.as_json(404, {'error': 'Ruta no disponible'})
            except sqlite3.Error:
                logging.exception('Error de SQLite')
                return self.as_json(503, {'error': 'Histórico no disponible'})

        def log_message(self, fmt, *args):
            pass

    return Handler

def env_int(name, default, lo, hi):
    val = int(os.getenv(name, str(default)))
    if not lo <= val <= hi:
        raise ValueError(f'{name} debe estar entre {lo} y {hi}')
    return val

def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    interval = env_int('CHECK_INTERVAL', 15, 10, 3600)
    retention = env_int('RETENTION_DAYS', 30, 1, 180)
    port = env_int('PORT', 8788, 1024, 65535)
    expected = os.getenv('EXPECTED_INTERFACE', 'eth0')
    zone = ZoneInfo(os.getenv('MONITOR_TZ', 'Europe/Madrid'))
    data = Path(os.getenv('DATA_DIR', './data'))
    data.mkdir(parents=True, exist_ok=True)
    db = History(data / 'netwatch.sqlite3')
    last = db.latest()
    try:
        config = alerts.Config.from_env()
        alert_state = config.provider
    except ValueError as exc:
        logging.warning('Alertas desactivadas por configuración: %s', exc)
        config = alerts.Config('off')
        alert_state = 'error_config'
    alert_enabled = config.provider != 'off'
    server = ThreadingHTTPServer(('127.0.0.1', port),
                                 make_handler(db, interval, expected, last['id'] if last else 0, alert_state))
    server.timeout = 1
    stop = threading.Event()
    sampler = threading.Thread(target=worker,
                               args=(db, interval, retention, expected, zone, stop, alert_enabled), daemon=True)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    logging.info('API local en 127.0.0.1:%s; interfaz esperada %s', port, expected)
    sampler.start()
    sender = None
    if alert_enabled:
        sender = threading.Thread(target=alerts.run_sender,
                                  args=(db.connect, config, stop), daemon=True)
        sender.start()
    try:
        while not stop.is_set():
            server.handle_request()
    finally:
        stop.set()
        server.server_close()
        sampler.join(timeout=10)
        if sender:
            sender.join(timeout=10)

if __name__ == '__main__':
    main()
