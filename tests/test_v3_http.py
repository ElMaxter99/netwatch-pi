import csv
from datetime import datetime
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request
from uuid import uuid4
from zoneinfo import ZoneInfo
import netwatch
import wifi_probe

class V3HTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = netwatch.History(Path(self.tmp.name) / 'data.sqlite3')
        self.clock = int(time.time()) - 120
        self.zone = ZoneInfo('Europe/Madrid')
        self.token = 'demo-token-for-unit-tests-only-123'
        self.hb = {'state': 'ok', 'last_success': int(time.time())}
        self.s = netwatch.ThreadingHTTPServer(('127.0.0.1', 0), netwatch.make_handler(
            self.db, 15, 'eth0', 0, wifi_token=self.token, wifi_state='enabled',
            heartbeat_status=lambda: self.hb, zone=self.zone))
        self.base = 'http://127.0.0.1:' + str(self.s.server_port)
        self.open = build_opener(ProxyHandler({})).open
        self.thread = threading.Thread(target=self.s.serve_forever)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.s.shutdown()
        self.s.server_close()
        self.thread.join()

    def get(self, path):
        with self.open(self.base+path, timeout=4) as response:
            return response.status, response.headers, response.read()

    def add(self, sec, status):
        ts = self.clock + sec
        stamp = datetime.fromtimestamp(ts, self.zone).isoformat()
        probe = 'TIMEOUT' if status != 'OK' else 'OK_10ms'
        self.db.append((ts, stamp, 'eth0', 'eth0', '192.0.2.1', 'OK', probe, probe, 'OK', status))

    def test_dashboard_and_evidence_with_email_off(self):
        self.add(0, 'OK')
        for n in (15, 30, 45):
            self.add(n, 'SALIDA_IPV4_FALLA')
        self.add(60, 'OK')
        self.add(75, 'OK')
        self.add(120, 'OK')
        code, headers, body = self.get('/')
        self.assertIn(b'Netwatch Pi', body)
        self.assertIn('frame-ancestors', headers['Content-Security-Policy'])
        self.assertEqual(self.get('/ui.js')[0], 200)
        q = '/incidents?from=%s&to=%s' % (self.clock, self.clock+120)
        data = json.loads(self.get(q)[2])
        self.assertEqual(data['incident_count'], 1)
        self.assertEqual(data['gap_count'], 1)
        incident = data['incidents'][0]
        self.assertEqual(incident['start_ts'], self.clock+15)
        self.assertEqual(incident['recovery_ts'], self.clock+60)
        self.assertEqual(self.db.pending(), 0)
        code, headers, body = self.get('/evidence.csv?hours=1')
        self.assertEqual(headers['Content-Disposition'], 'attachment; filename="netwatch-digi.csv"')
        self.assertNotIn(b'192.0.2.1', body)
        self.assertNotIn(b'eth0', body)
        rows = list(csv.DictReader(io.StringIO(body.decode())))
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[1]['medio_conexion'], 'Ethernet')
        self.assertEqual(json.loads(self.get('/status')[2])['heartbeat']['state'], 'ok')
        for query in ('from=NaN&to=10', 'hours=99999', 'hours=1&hours=2', 'from=1'):
            with self.assertRaises(HTTPError) as error:
                self.get('/incidents?' + query)
            self.assertEqual(error.exception.code, 400)

    def test_real_wifi_ingest_contract(self):
        bad = Request(self.base+'/wifi/samples', data=b'{}', headers={'Content-Type':'application/json'})
        with self.assertRaises(HTTPError) as error:
            self.open(bad, timeout=3)
        self.assertEqual(error.exception.code, 401)
        self.add(118, 'OK')
        payload = {'id':str(uuid4()), 'ts': time.time()-2, 'interval':15,
                   'route':'wifi', 'router':'SIN_RESPUESTA', 'cloudflare':'TIMEOUT',
                   'google':'TIMEOUT', 'dns':'FALLO'}
        port = self.s.server_port
        incoming = json.dumps(payload).encode()
        self.assertEqual(wifi_probe.transmit(port,self.token,incoming,f'127.0.0.1:{port}'), 201)
        self.assertEqual(wifi_probe.transmit(port,self.token,incoming,f'127.0.0.1:{port}'), 200)
        state = json.loads(self.get('/status')[2])
        self.assertTrue(state['wifi']['fresh'])
        self.assertEqual(state['wifi']['sample']['estado'], 'RED_LOCAL_O_ROUTER')
        self.assertNotIn(self.token, json.dumps(state))
        history = json.loads(self.get('/incidents?hours=24')[2])['wifi_history']
        self.assertEqual(len(history), 1)
        self.assertNotIn(payload['id'], json.dumps(history))

if __name__ == '__main__':
    unittest.main()
