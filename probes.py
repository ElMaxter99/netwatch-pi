"""Pruebas de conectividad IPv4; no modifican la red."""
import json
import os
import re
import socket
import subprocess
import time

def run(args, timeout=4):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, env={**os.environ, "LC_ALL": "C"})

def route(target):
    try:
        p = run(['ip', '-4', '-j', 'route', 'get', target])
        row = json.loads(p.stdout)[0] if p.returncode == 0 else {}
        return row.get('dev', ''), row.get('gateway', '')
    except (subprocess.TimeoutExpired, ValueError, IndexError):
        return '', ''

def ping_router(gateway):
    if not gateway:
        return 'SIN_GATEWAY'
    try:
        p = run(['ping', '-n', '-c', '2', '-W', '1', gateway])
        loss = re.search(r'(\d+(?:\.\d+)?)% packet loss', p.stdout)
        if p.returncode in (0, 1) and loss:
            count = float(loss[1])
            return 'OK' if count == 0 else '%g%%_PERDIDA' % count
        return 'OK' if p.returncode == 0 else ('SIN_RESPUESTA' if p.returncode == 1 else 'ERROR_PING')
    except subprocess.TimeoutExpired:
        return 'TIMEOUT'

def tcp(host):
    start = time.monotonic()
    try:
        with socket.create_connection((host, 443), timeout=3):
            return 'OK_%dms' % round((time.monotonic() - start) * 1000)
    except socket.timeout:
        return 'TIMEOUT'
    except OSError as e:
        return 'ERROR_%s' % (e.errno if e.errno is not None else 'SOCKET')

def dns():
    try:
        return 'OK' if run(['getent', 'ahostsv4', 'example.com']).returncode == 0 else 'FALLO'
    except subprocess.TimeoutExpired:
        return 'TIMEOUT'

