"""Derive WAN incident history from sampled observations, not the alert outbox."""
from collections import deque
import csv
from datetime import datetime
import io
import re

DOWN = 'SALIDA_IPV4_FALLA'
UP = frozenset({'OK', 'RESOLUCION_FALLA', 'PING_ROUTER_ANOMALO'})
AMBIGUOUS = frozenset({'FALLO_LOCAL_O_SALIDA', 'SIN_RUTA_IPV4',
                       'INTERFAZ_NO_ESPERADA', 'SONDA_EXTERNA_PARCIAL'})
MAX_RESULTS = 500


def analyze(rows, interval=15, since=None, until=None):
    """Stream rows in insertion order (including optional out-of-range context).

    Return the most recent 500 incidents/gaps in the requested inclusive window,
    with total counts, oldest first. Duration is the time between observations,
    not independently verified downtime. Missing coverage is never an outage.
    """
    if interval <= 0 or since is not None and until is not None and since > until:
        raise ValueError('Intervalo o rango no válido')
    window_start = float('-inf') if since is None else since
    window_end = float('inf') if until is None else until
    tolerance = 2.5 * interval
    incidents, gaps = deque(maxlen=MAX_RESULTS), deque(maxlen=MAX_RESULTS)
    sample_count = incident_count = gap_count = 0
    prev_ts = previous_good = last_failed = first_good = active = None
    pending = 0
    last_run = None
    previous_tolerance = tolerance

    def gap(a, b, reason):
        nonlocal gap_count
        low, high = max(a, window_start), min(b, window_end)
        if high <= low and not (reason == 'clock_reset' and low == high):
            return
        gaps.append({'start_ts': low, 'end_ts': high, 'seconds': high - low,
                     'reason': reason, 'clipped_start': low != a, 'clipped_end': high != b})
        gap_count += 1

    def finish(state, observed_end=None):
        nonlocal active, incident_count
        if active is None:
            return
        start = active['start_ts']
        recovery = first_good if state == 'recovered' else None
        # An unknown-ended run has no confirmed activity after its last failed row.
        # Leave its duration blank, rather than counting missing coverage as failure.
        end = recovery[0] if recovery else active['last_failed_ts']
        # A first up sample awaiting confirmation does not close an incident yet.
        overlap_end = max(end, observed_end) if state == 'open' else end
        if start <= window_end and overlap_end >= window_start:
            active.update({
                'state': state,
                'recovery_ts': recovery[0] if recovery else None,
                'recovery': recovery[1] if recovery else None,
                'duration_seconds': max(0, recovery[0] - start) if recovery else None,
                'clipped_start': start < window_start,
                'clipped_end': overlap_end > window_end,
                'context_start_ts': start - 60,
                'context_end_ts': max(end, observed_end or end) + 60,
            })
            incidents.append(active)
            incident_count += 1
        active = None

    for row in rows:
        ts = float(row['ts'])
        observation = (ts, row['hora_local'])
        run = row['run_id'] if 'run_id' in row.keys() else None
        recorded = row['sample_interval'] if 'sample_interval' in row.keys() else None
        row_tolerance = 2.5 * (recorded if recorded is not None and recorded > 0 else interval)
        if window_start <= ts <= window_end:
            sample_count += 1
        if prev_ts is None:
            if since is not None and ts > since:
                gap(since, ts, 'missing_start')
        elif ts <= prev_ts or ts - prev_ts > previous_tolerance or run != last_run:
            finish('unknown')
            reason = ('clock_reset' if ts <= prev_ts else
                      'monitor_restart' if run != last_run else 'missing_samples')
            gap(min(ts, prev_ts), max(ts, prev_ts), reason)
            previous_good = first_good = None
            pending = 0
        prev_ts, last_run, previous_tolerance = ts, run, row_tolerance
        status = row['estado']
        if status == DOWN:
            first_good = None
            if not pending:
                last_failed = observation
            pending += 1
            if active is None and pending >= 3:
                active = {
                    'start_ts': last_failed[0], 'start': last_failed[1],
                    'previous_good_ts': previous_good[0] if previous_good else None,
                    'previous_good': previous_good[1] if previous_good else None,
                    'confirmed_ts': ts, 'confirmed': observation[1],
                    'failed_samples': 2,
                }
            if active is not None:
                active.update(last_failed_ts=ts, last_failed=observation[1])
                active['failed_samples'] += 1
        elif status in UP:
            pending = 0
            previous_good = observation
            if active is not None:
                if first_good is None:
                    first_good = observation
                else:
                    active['recovery_confirmed_ts'] = ts
                    finish('recovered')
                    first_good = None
        else:
            pending = 0
            finish('unknown')
            first_good = previous_good = None

    stale = until is not None and prev_ts is not None and until - prev_ts > previous_tolerance
    if active is not None:
        finish('unknown' if stale else 'open', prev_ts)
    if since is not None and until is not None and prev_ts is None:
        gap(since, until, 'no_samples')
    elif stale:
        gap(prev_ts, until, 'missing_end')
    return {
        'incidents': list(incidents),
        'gaps': list(gaps),
        'sample_count': sample_count,
        'incident_count': incident_count,
        'gap_count': gap_count,
        'results_truncated': incident_count > MAX_RESULTS or gap_count > MAX_RESULTS,
    }


SAFE_ROUTER = re.compile(r'(?:OK|SIN_GATEWAY|SIN_RESPUESTA|ERROR_PING|TIMEOUT|[0-9]{1,3}(?:\.[0-9]{1,3})?%_PERDIDA)')
SAFE_TCP = re.compile(r'(?:OK_[0-9]{1,7}ms|TIMEOUT|ERROR_(?:[0-9]{1,6}|SOCKET))')
SAFE_DNS = re.compile(r'(?:OK|FALLO|TIMEOUT)')
WIRED = re.compile(r'(?:eth[0-9]+|en[opsx][a-zA-Z0-9]+)')


def safe(pattern, value):
    return value if isinstance(value, str) and pattern.fullmatch(value) else 'DESCONOCIDO'


def iso(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.isoformat() if parsed.tzinfo else ''
    except (ValueError, TypeError):
        return ''


def redacted_csv(rows, expected_interface='eth0', since=None, until=None):
    """Build support evidence with fixed categories, never addresses/interfaces."""
    output = io.StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow(('hora_local', 'medio_conexion', 'ping_router',
                     'tcp_1_1_1_1_443', 'tcp_8_8_8_8_443',
                     'resolucion_sistema', 'estado'))
    for row in rows:
        ts = float(row['ts'])
        if since is not None and ts < since or until is not None and ts > until:
            continue
        if row['interfaz_1'] == row['interfaz_2'] == expected_interface:
            medium = 'Ethernet' if WIRED.fullmatch(expected_interface) else 'RUTA_ESPERADA'
        elif not row['interfaz_1'] or not row['interfaz_2']:
            medium = 'SIN_RUTA_COMPLETA'
        else:
            medium = 'RUTA_DISTINTA'
        state = row['estado']
        writer.writerow((iso(row['hora_local']), medium, safe(SAFE_ROUTER, row['ping_router']),
                         safe(SAFE_TCP, row['tcp_1_1_1_1_443']),
                         safe(SAFE_TCP, row['tcp_8_8_8_8_443']),
                         safe(SAFE_DNS, row['resolucion_sistema']),
                         state if state == DOWN or state in UP or state in AMBIGUOUS else 'DESCONOCIDO'))
    return output.getvalue().encode('utf-8')
