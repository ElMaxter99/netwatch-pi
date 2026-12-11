"""Opt-in WAN alerts. SQLite outbox, independent sender, no web mail endpoint."""
from contextlib import closing
from dataclasses import dataclass, field
from email.headerregistry import Address
from email.errors import HeaderParseError
from email.message import EmailMessage
import json
import logging
import os
import smtplib
import ssl
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request
from uuid import uuid4

DOWN = 'SALIDA_IPV4_FALLA'
UP = {'OK', 'RESOLUCION_FALLA', 'PING_ROUTER_ANOMALO'}

def address(value, key):
    try:
        if not value.isascii() or any(c.isspace() for c in value):
            raise ValueError()
        target = Address(addr_spec=value)
        if not target.username or not target.domain:
            raise ValueError()
        return target.addr_spec
    except (ValueError, IndexError, HeaderParseError):
        raise ValueError(f'{key}: indica una dirección de correo sin nombre ni espacios') from None

@dataclass(frozen=True)
class Config:
    provider: str
    sender: str = ''
    recipient: str = ''
    host: str = ''
    port: int = 0
    security: str = ''
    user: str = field(default='', repr=False)
    password: str = field(default='', repr=False)
    api_key: str = field(default='', repr=False)

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        provider = env.get('ALERT_PROVIDER', 'off').strip().lower() or 'off'
        if provider == 'off':
            return cls(provider)
        if provider not in {'smtp', 'resend'}:
            raise ValueError('ALERT_PROVIDER debe ser off, smtp o resend')
        sender = address(env.get('ALERT_FROM', ''), 'ALERT_FROM')
        recipient = address(env.get('ALERT_TO', ''), 'ALERT_TO')
        if provider == 'resend':
            key = env.get('RESEND_API_KEY', '').strip()
            if not key or any(c.isspace() for c in key):
                raise ValueError('Falta RESEND_API_KEY o contiene espacios')
            return cls(provider, sender, recipient, api_key=key)
        host = env.get('SMTP_HOST', '').strip()
        if not host or any(c.isspace() for c in host):
            raise ValueError('Indica SMTP_HOST')
        security = env.get('SMTP_SECURITY', 'starttls').strip().lower() or 'starttls'
        if security not in {'starttls', 'ssl'}:
            raise ValueError('SMTP_SECURITY debe ser starttls o ssl')
        try:
            port = int(env.get('SMTP_PORT', '') or (465 if security == 'ssl' else 587))
            if not 1 <= port <= 65535:
                raise ValueError()
        except ValueError:
            raise ValueError('SMTP_PORT debe ser un puerto válido') from None
        user, password = env.get('SMTP_USER', ''), env.get('SMTP_PASSWORD', '')
        if bool(user) != bool(password):
            raise ValueError('Configura SMTP_USER y SMTP_PASSWORD juntos, o ninguno si el relay no pide autenticación')
        return cls(provider, sender, recipient, host, port, security, user, password)

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

class SendFailed(Exception):
    """Only non-sensitive diagnostic labels may be logged."""

def send(config, event_id, subject, body):
    if config.provider == 'smtp':
        msg = EmailMessage()
        msg['From'] = config.sender
        msg['To'] = config.recipient
        msg['Subject'] = subject
        msg['Message-ID'] = f'<{event_id}@{config.sender.rsplit("@", 1)[1]}>'
        msg.set_content(body)
        context = ssl.create_default_context()
        smtp = (smtplib.SMTP_SSL(config.host, config.port, timeout=8, context=context)
                if config.security == 'ssl' else smtplib.SMTP(config.host, config.port, timeout=8))
        try:
            if config.security == 'starttls':
                smtp.starttls(context=context)
            if config.user:
                smtp.login(config.user, config.password)
            smtp.send_message(msg)
        finally:
            smtp.close()  # An accepted DATA is success even if QUIT would fail.
        return
    if config.provider == 'resend':
        payload = {'from': config.sender, 'to': [config.recipient], 'subject': subject, 'text': body}
        req = Request('https://api.resend.com/emails', data=json.dumps(payload).encode(),
                      headers={'Authorization': 'Bearer ' + config.api_key,
                               'Content-Type': 'application/json',
                               'Idempotency-Key': 'netwatch/' + event_id,
                               'User-Agent': 'NetwatchPi/2.0'}, method='POST')
        try:
            with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=8) as response:
                payload = json.loads(response.read(65536))
                if not isinstance(payload, dict) or not payload.get('id'):
                    raise SendFailed('Respuesta Resend sin ID')
        except HTTPError as exc:
            with closing(exc):
                raise SendFailed(f'Resend HTTP {exc.code}') from None
        return
    raise SendFailed('Alertas desactivadas')

def advance(current, status, ts, stamp, interval, make_id=uuid4):
    """One outage after 3 failures; recovery after 2 good IPv4 samples."""
    state = dict(current)
    if not 0 <= ts - state.get('last', float('-inf')) <= interval * 2.5:
        state.update(fail=0, good=0)
    state['last'] = ts
    incident = state.get('incident')
    event = None
    if not incident:
        if status != DOWN:
            state['fail'] = 0
        else:
            if not state.get('fail'):
                state['since'], state['since_ts'] = stamp, ts
            state['fail'] = state.get('fail', 0) + 1
            if state['fail'] >= 3:
                incident = str(make_id())
                state.update(incident=incident, fail=0, good=0)
                event = ('down', incident, state['since'], stamp)
    else:
        if status not in UP:
            state['good'] = 0
        else:
            if not state.get('good'):
                state['first_good'] = stamp
            state['good'] = state.get('good', 0) + 1
            if state['good'] >= 2:
                event = ('up', incident, state['since'], state['first_good'])
                state.update(incident=None, fail=0, good=0)
    return state, event

def setup(db):
    db.execute('CREATE TABLE IF NOT EXISTS alert_state (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)')
    db.execute('''CREATE TABLE IF NOT EXISTS alert_outbox (
        event_id TEXT PRIMARY KEY, kind TEXT NOT NULL, started TEXT NOT NULL,
        observed TEXT NOT NULL, tries INTEGER NOT NULL DEFAULT 0,
        next_try REAL NOT NULL, sent_at REAL
    )''')

def observe(db, row, interval):
    ts, stamp, status = row[0], row[1], row[-1]
    result = db.execute('SELECT payload FROM alert_state WHERE id=1').fetchone()
    state, event = advance(json.loads(result[0]) if result else {}, status, ts, stamp, interval)
    db.execute('INSERT OR REPLACE INTO alert_state VALUES (1, ?)', (json.dumps(state),))
    if event:
        kind, incident, started, observed = event
        db.execute('INSERT INTO alert_outbox (event_id,kind,started,observed,next_try) VALUES (?,?,?,?,?)',
                   (incident + '-' + kind, kind, started, observed, ts))
        if kind == 'up':
            db.execute('UPDATE alert_outbox SET next_try=? WHERE sent_at IS NULL', (ts,))

def message(row):
    if row['kind'] == 'down':
        topic = 'Pérdida de salida IPv4'
        details = 'El router respondió, pero fallaron ambas sondas IPv4 por la interfaz configurada.'
        time_label = 'Confirmado a las'
    else:
        topic = 'Salida IPv4 recuperada'
        details = 'Las dos sondas IPv4 externas volvieron a responder.'
        time_label = 'Primera muestra recuperada'
    subject = 'Netwatch Pi | ' + topic
    body = (f'{topic}\n\nInicio observado: {row["started"]}\n'
            f'{time_label}: {row["observed"]}\n\n{details}\n'
            'Las horas son de las muestras, no del envío.\n')
    return subject, body

def attempt(connect, config, deliver=send, now=time.time):
    with closing(connect()) as db:
        row = db.execute('SELECT * FROM alert_outbox WHERE sent_at IS NULL ORDER BY rowid LIMIT 1').fetchone()
    if not row or row['next_try'] > now():
        return False
    try:
        deliver(config, row['event_id'], *message(row))
    except (SendFailed, OSError, smtplib.SMTPException, URLError, ValueError) as exc:
        # SMTP and network exception messages can contain PII; never log their text.
        code = str(exc) if isinstance(exc, SendFailed) else type(exc).__name__
        logging.warning('Alerta pendiente (%s); se reintentará', code)
        with closing(connect()) as db, db:
            delay = min(300, 10 * 2 ** min(row['tries'], 5))
            db.execute('UPDATE alert_outbox SET tries=tries+1,next_try=? WHERE event_id=?',
                       (now()+delay, row['event_id']))
        return True
    with closing(connect()) as db, db:
        db.execute('UPDATE alert_outbox SET sent_at=? WHERE event_id=?', (now(), row['event_id']))
    logging.info('Envío aceptado por %s (%s)', config.provider, row['kind'])
    return True

def run_sender(connect, config, stop):
    while not stop.is_set():
        try:
            if attempt(connect, config):
                continue
        except Exception as exc:
            logging.warning('Error del trabajador de alertas (%s)', type(exc).__name__)
        stop.wait(5)

if __name__ == '__main__':
    if sys.argv[1:] != ['--test']:
        sys.exit('Uso: python alerts.py --test')
    try:
        cfg = Config.from_env()
        send(cfg, 'test-' + str(uuid4()), 'Netwatch Pi | Correo de prueba',
             'Ha llegado el correo de prueba. No se ha registrado ningún corte.')
    except ValueError as exc:
        sys.exit(f'Configuración no válida: {exc}')
    except SendFailed as exc:
        sys.exit(f'No se envió: {exc}')
    except (OSError, smtplib.SMTPException, URLError) as exc:
        sys.exit(f'No se envió ({type(exc).__name__})')
    print(f'Correo de prueba aceptado por {cfg.provider}. Revisa la bandeja.')
