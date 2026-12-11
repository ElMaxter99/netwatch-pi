"""Monitor residencial de solo lectura y API HTTP local."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import csv
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import logging
import math
import os
from pathlib import Path
import signal
import sqlite3
import threading
import time
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo
from uuid import uuid4
import probes
import alerts
import heartbeat
import incidents
import wifi

DESTINATIONS = ('1.1.1.1', '8.8.8.8')
UI_DIR = Path(__file__).resolve().with_name('ui')
ASSETS = {'/': ('index.html', 'text/html'), '/ui.css': ('ui.css', 'text/css'),
          '/ui.js': ('ui.js', 'text/javascript')}
MAX_RANGE = 31 * 86400

def selected_window(query, now, default_hours=168):
    items = parse_qs(query, keep_blank_values=True, max_num_fields=8)
    if any(len(v) != 1 for v in items.values()):
        raise ValueError('Parámetros repetidos')
    if 'from' in items or 'to' in items:
        if set(items) != {'from', 'to'}:
            raise ValueError('Indica las dos fechas: inicio y fin')
        try:
            since, until = float(items['from'][0]), float(items['to'][0])
        except ValueError:
            raise ValueError('Fechas no válidas') from None
        if not (math.isfinite(since) and math.isfinite(until)
                and 0 < since < min(until, now) and until <= now + 300 and until - since <= MAX_RANGE):
            raise ValueError('Selecciona un periodo pasado de hasta 31 días')
        return min(since, now), min(until, now)
    if set(items) - {'hours'}:
        raise ValueError('Parámetros del periodo no reconocidos')
    try:
        hours = int(items.get('hours', [str(default_hours)])[0])
        if not 1 <= hours <= MAX_RANGE // 3600:
            raise ValueError()
    except ValueError:
        raise ValueError('hours debe ser un entero de 1 a 744') from None
    return now - hours * 3600, now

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
            columns = {row['name'] for row in db.execute('PRAGMA table_info(samples)')}
            if 'run_id' not in columns:
                db.execute('ALTER TABLE samples ADD COLUMN run_id TEXT')
            if 'sample_interval' not in columns:
                db.execute('ALTER TABLE samples ADD COLUMN sample_interval INTEGER')
            db.execute('CREATE INDEX IF NOT EXISTS samples_time ON samples(ts)')
            alerts.setup(db)
            wifi.setup(db)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def append(self, row, cutoff=None, alert_interval=None, run_id=None, sample_interval=None):
        with closing(self.connect()) as db, db:
            columns = ','.join(('ts', *FIELDS, 'run_id', 'sample_interval'))
            values = (*row, run_id, sample_interval)
            marks = ','.join('?' for _ in values)
            db.execute(f'INSERT INTO samples ({columns}) VALUES ({marks})', values)
            if alert_interval is not None:
                alerts.observe(db, row, alert_interval)
            if cutoff is not None:
                db.execute('DELETE FROM samples WHERE ts < ?', (cutoff,))
                db.execute('DELETE FROM alert_outbox WHERE sent_at < ?', (cutoff,))
                wifi.prune(db, cutoff)

    def pending(self):
        with closing(self.connect()) as db:
            return db.execute('SELECT COUNT(*) FROM alert_outbox WHERE sent_at IS NULL').fetchone()[0]

    def latest(self):
        with closing(self.connect()) as db:
            row = db.execute('SELECT * FROM samples ORDER BY id DESC LIMIT 1').fetchone()
            return dict(row) if row is not None else None

    def scan(self, since=None, until=None):
        clauses, params = [], []
        if since is not None:
            clauses.append('ts >= ?')
            params.append(since)
        if until is not None:
            clauses.append('ts <= ?')
            params.append(until)
        where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
        with closing(self.connect()) as db:
            yield from db.execute('SELECT * FROM samples' + where + ' ORDER BY id', params)

    def wifi_state(self, now):
        with closing(self.connect()) as db:
            return wifi.latest(db, now)

    def store_wifi(self, sample, now):
        with closing(self.connect()) as db, db:
            return wifi.accept(db, sample, now)

    def wifi_history(self, since, until):
        with closing(self.connect()) as db:
            return wifi.history(db, since, until)

    def export(self, since, until):
        with closing(self.connect()) as db:
            return db.execute('SELECT ' + ','.join(FIELDS) +
                              ' FROM samples WHERE ts >= ? AND ts <= ? ORDER BY ts, id',
                              (since, until)).fetchall()

def worker(db, interval, retention, expected, zone, stop, alert_enabled=False, on_sample=None):
    last_gateway, previous = '', None
    run_id = uuid4().hex
    next_purge = 0.0
    with ThreadPoolExecutor(max_workers=4) as pool:
        while not stop.is_set():
            start = time.monotonic()
            try:
                row, last_gateway = measure(expected, zone, pool, last_gateway)
                due = start >= next_purge
                db.append(row, row[0] - retention * 86400 if due else None,
                          alert_interval=interval if alert_enabled else None,
                          run_id=run_id, sample_interval=interval)
                if on_sample is not None:
                    on_sample()
                if due:
                    next_purge = start + 3600
                if row[-1] != previous:
                    logging.info('Estado: %s (%s)', row[-1], row[1])
                    previous = row[-1]
            except Exception:
                logging.exception('No se pudo registrar la muestra')
            stop.wait(max(0, interval - (time.monotonic() - start)))

def make_handler(db, interval, expected, process_start, alert_state="off",
                 wifi_token=None, wifi_state='off', heartbeat_status=None,
                 zone=None):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(8)
            super().setup()

        def respond(self, code, body, content_type='application/json; charset=utf-8', download=False):
            self.send_response(code)
            self.send_header('Content-Type', content_type)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
            self.send_header('Referrer-Policy', 'no-referrer')
            if download:
                self.send_header('Content-Disposition', f'attachment; filename="{download}"')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def as_json(self, status, data):
            self.respond(status, json.dumps(data, ensure_ascii=False).encode('utf-8'))

        def local_host(self):
            # Reject arbitrary Host values even when traffic reaches loopback.
            return self.headers.get('Host', '').lower() in {
                f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}'}

        def do_POST(self):
            if not self.local_host():
                return self.as_json(403, {'error': 'Solo localhost'})
            if self.path != '/wifi/samples' or not wifi_token:
                return self.as_json(404, {'error': 'Ruta no disponible'})
            if not wifi.authorized(wifi_token, self.headers.get('Authorization')):
                return self.as_json(401, {'error': 'Sonda no autorizada'})
            if self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) != 1:
                return self.as_json(400, {'error': 'Tamaño de muestra no válido'})
            if self.headers.get_content_type() != 'application/json':
                return self.as_json(415, {'error': 'Se requiere application/json'})
            try:
                size = int(self.headers['Content-Length'])
                if not 1 <= size <= wifi.MAX_BODY:
                    return self.as_json(413, {'error': 'Muestra fuera del límite'})
                raw = self.rfile.read(size)
                if len(raw) != size:
                    return self.as_json(400, {'error': 'Muestra incompleta'})
                inserted = db.store_wifi(wifi.decode(raw), time.time())
                return self.as_json(201 if inserted else 200, {'registrada': inserted})
            except (ValueError, TimeoutError):
                return self.as_json(400, {'error': 'Muestra no válida'})
            except sqlite3.Error:
                logging.exception('Error guardando sonda Wi-Fi')
                return self.as_json(503, {'error': 'Histórico no disponible'})

        def do_GET(self):
            if not self.local_host():
                return self.as_json(403, {'error': 'Solo localhost'})
            now = time.time()
            try:
                path = urlsplit(self.path)
                if path.path in ASSETS:
                    file, mime = ASSETS[path.path]
                    return self.respond(200, (UI_DIR / file).read_bytes(), mime + '; charset=utf-8')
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
                        remote = db.wifi_state(now) if wifi_token else None
                        if remote:
                            remote['hora_local'] = datetime.fromtimestamp(remote['ts'], zone).astimezone(zone).isoformat(timespec='seconds')
                        response['wifi'] = {'mode': wifi_state, 'sample': remote,
                                            'fresh': bool(remote and not remote['stale'])}
                        response['heartbeat'] = heartbeat_status() if heartbeat_status else {'state': 'disabled'}
                    return self.as_json(200 if fresh else 503, response)
                if path.path in ('/incidents', '/evidence.csv'):
                    since, until = selected_window(path.query, now)
                    if path.path == '/incidents':
                        # Read in insertion order to retain clock resets and recoveries
                        # just after the selected window; no need to buffer rows.
                        data = incidents.analyze(db.scan(until=until + interval * 3),
                                                 interval=interval, since=since, until=until)
                        data.update({'from': since, 'to': until})
                        if wifi_token:
                            data['wifi_history'] = db.wifi_history(since, until)
                        return self.as_json(200, data)
                    body = incidents.redacted_csv(db.scan(since=since, until=until), expected, since, until)
                    return self.respond(200, body, 'text/csv; charset=utf-8', download='netwatch-digi.csv')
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
                                        'text/csv; charset=utf-8', download='netwatch.csv')
                return self.as_json(404, {'error': 'Ruta no disponible'})
            except ValueError as exc:
                return self.as_json(400, {'error': str(exc)})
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
    wifi_token = wifi.config_from_env()
    wifi_mode = 'enabled' if wifi_token else ('error_config' if os.getenv('WIFI_PROBE_TOKEN') else 'off')
    if wifi_mode == 'error_config':
        logging.warning('Sonda Wi-Fi desactivada: revisa WIFI_PROBE_TOKEN')
    hb_status = heartbeat.Status()
    try:
        hb_config = heartbeat.Config.from_env()
        hb_snapshot = hb_status.snapshot
    except ValueError as exc:
        logging.warning('Pulso externo desactivado: %s', exc)
        hb_config = heartbeat.Config()
        hb_snapshot = lambda: {'state': 'error_config'}
    server = ThreadingHTTPServer(('127.0.0.1', port), make_handler(
        db, interval, expected, last['id'] if last else 0, alert_state,
        wifi_token, wifi_mode, hb_snapshot, zone))
    server.timeout = 1
    stop = threading.Event()
    sample_clock = []
    def note_sample():
        sample_clock[:] = [time.monotonic()]
    def samples_are_fresh():
        return bool(sample_clock and time.monotonic() - sample_clock[0] < interval * 3 + 5)
    sampler = threading.Thread(target=worker,
                               args=(db, interval, retention, expected, zone, stop, alert_enabled, note_sample), daemon=True)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    logging.info('API local en 127.0.0.1:%s; interfaz esperada %s', port, expected)
    sampler.start()
    sender = None
    if alert_enabled:
        sender = threading.Thread(target=alerts.run_sender,
                                  args=(db.connect, config, stop), daemon=True)
        sender.start()
    heartbeat_thread = None
    if hb_config.enabled:
        heartbeat_thread = threading.Thread(target=heartbeat.run,
            args=(hb_config, samples_are_fresh, stop, hb_status), daemon=True)
        heartbeat_thread.start()
    try:
        while not stop.is_set():
            server.handle_request()
    finally:
        stop.set()
        server.server_close()
        sampler.join(timeout=10)
        if sender:
            sender.join(timeout=10)
        if heartbeat_thread:
            heartbeat_thread.join(timeout=5)

if __name__ == '__main__':
    main()
