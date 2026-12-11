import csv
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request

import netwatch

OK = ('eth0', 'eth0', '192.0.2.1', 'OK', 'OK_14ms', 'OK_15ms', 'OK', 'OK')
DOWN = (*OK[:4], 'TIMEOUT', 'TIMEOUT', 'TIMEOUT', 'SALIDA_IPV4_FALLA')

class Tests(unittest.TestCase):
    def test_patterns(self):
        def status(tcp1='OK_1ms', tcp2='OK_3ms', dns='OK', ping='OK', iface2='eth0'):
            return netwatch.classify(('eth0', iface2), 'eth0', '192.0.2.1',
                                     ping, tcp1, tcp2, dns)
        self.assertEqual(status(), 'OK')
        self.assertEqual(status('TIMEOUT', 'TIMEOUT'), 'SALIDA_IPV4_FALLA')
        self.assertEqual(status('TIMEOUT', 'OK_1ms'), 'SONDA_EXTERNA_PARCIAL')
        self.assertEqual(status(dns='FALLO'), 'RESOLUCION_FALLA')
        self.assertEqual(status(iface2='wlan0'), 'INTERFAZ_NO_ESPERADA')
        self.assertEqual(status(iface2=''), 'SIN_RUTA_IPV4')
        self.assertEqual(status('TIMEOUT', 'TIMEOUT', ping='TIMEOUT'), 'FALLO_LOCAL_O_SALIDA')

    def test_history_reopen_and_retention(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / 'history.sqlite3'
            db = netwatch.History(file)
            now = time.time()
            db.append((now-100000, 'muestra-antigua', *OK))
            db.append((now, 'muestra-actual', *DOWN), now-86400)
            history = netwatch.History(file)
            self.assertEqual(history.latest()['estado'], 'SALIDA_IPV4_FALLA')
            self.assertEqual(len(history.export(0, now)), 1)

    def test_http(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = netwatch.History(Path(tmp) / 'history.sqlite3')
            first = (time.time()-30, 'muestra-antes-del-arranque', *OK)
            db.append(first)
            handler = netwatch.make_handler(db, 15, 'eth0', db.latest()['id'])
            server = netwatch.ThreadingHTTPServer(('127.0.0.1', 0), handler)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            base = f'http://127.0.0.1:{server.server_port}'
            req = build_opener(ProxyHandler({}))
            try:
                with self.assertRaises(HTTPError) as error:
                    req.open(base+'/healthz', timeout=3)
                self.assertEqual(error.exception.code, 503)
                db.append((time.time(), 'muestra-corte', *DOWN))
                with req.open(base+'/healthz', timeout=3) as reply:
                    self.assertEqual(json.load(reply)['monitor'], 'ok')
                with req.open(base+'/status', timeout=3) as reply:
                    self.assertEqual(json.load(reply)['ultima_muestra']['estado'], 'SALIDA_IPV4_FALLA')
                with req.open(base+'/export.csv?hours=1', timeout=3) as reply:
                    rows = list(csv.DictReader(io.StringIO(reply.read().decode())))
                    self.assertEqual([x['estado'] for x in rows], ['OK', 'SALIDA_IPV4_FALLA'])
                for path, code in [('/export.csv?hours=1000', 400), ('/bad', 404)]:
                    with self.assertRaises(HTTPError) as error:
                        req.open(base+path, timeout=3)
                    self.assertEqual(error.exception.code, code)
                with self.assertRaises(HTTPError) as error:
                    req.open(Request(base+'/status', headers={'Host':'ejemplo.com'}), timeout=3)
                self.assertEqual(error.exception.code, 403)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

if __name__ == '__main__':
    unittest.main()
