from contextlib import closing
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, MagicMock

import alerts
from netwatch import History

FROM = 'monitor@example.com'
TO = 'owner@example.net'
SMTP = {'ALERT_PROVIDER':'smtp', 'ALERT_FROM':FROM, 'ALERT_TO':TO, 'SMTP_HOST':'smtp.example.com'}
RESEND = {'ALERT_PROVIDER':'resend', 'ALERT_FROM':FROM, 'ALERT_TO':TO, 'RESEND_API_KEY':'fake-test-key'}

class AlertTests(unittest.TestCase):
    def test_config(self):
        self.assertEqual(alerts.Config.from_env({}).provider, 'off')
        self.assertEqual(alerts.Config.from_env(SMTP).port, 587)
        self.assertEqual(alerts.Config.from_env(dict(SMTP, SMTP_SECURITY='ssl')).port, 465)
        with self.assertRaisesRegex(ValueError, 'ALERT_FROM'):
            alerts.Config.from_env(dict(RESEND, ALERT_FROM='bad@'))
        with self.assertRaisesRegex(ValueError, 'RESEND_API_KEY'):
            alerts.Config.from_env(dict(RESEND, RESEND_API_KEY=''))
        self.assertNotIn('fake-test-key', repr(alerts.Config.from_env(RESEND)))

    def test_gap_resets_failure_streak(self):
        s, _ = alerts.advance({}, alerts.DOWN, 10, 'first', 15)
        s, _ = alerts.advance(s, alerts.DOWN, 25, 'second', 15)
        s, event = alerts.advance(s, alerts.DOWN, 200, 'later', 15)
        self.assertIsNone(event)
        self.assertEqual(s['fail'], 1)

    def test_outage_and_recovery_persist_across_restart(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'data.sqlite3'
            db = History(path)
            def add(at, state):
                row=(at,str(at),'eth0','eth0','192.0.2.1','OK','NA','NA','NA',state)
                db.append(row, alert_interval=15)
            add(10, alerts.DOWN)
            add(25, alerts.DOWN)
            self.assertEqual(db.pending(), 0)
            db = History(path)
            add(40, alerts.DOWN)
            add(55, alerts.DOWN)
            self.assertEqual(db.pending(), 1)
            sent=[]
            clock=lambda: 60
            cfg=alerts.Config.from_env(RESEND)
            with self.assertLogs(level='WARNING'):
                self.assertTrue(alerts.attempt(db.connect, cfg, lambda *_: (_ for _ in ()).throw(TimeoutError()), clock))
            self.assertEqual(db.pending(), 1)
            self.assertFalse(alerts.attempt(db.connect, cfg, lambda *x: sent.append(x), clock))
            add(70, 'OK')
            add(85, 'RESOLUCION_FALLA')
            add(100, 'OK')
            self.assertEqual(db.pending(), 2)
            db=History(path)
            self.assertTrue(alerts.attempt(db.connect, cfg, lambda *x: sent.append(x), lambda:100))
            self.assertTrue(alerts.attempt(db.connect, cfg, lambda *x: sent.append(x), lambda:100))
            self.assertEqual(db.pending(), 0)
            self.assertEqual([x[1].rsplit('-',1)[1] for x in sent], ['down','up'])
            self.assertIn('Inicio observado: 10', sent[0][3])
            self.assertIn('Primera muestra recuperada: 70', sent[1][3])
            with closing(db.connect()) as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM samples').fetchone()[0], 7)

    def test_resend_request(self):
        cfg=alerts.Config.from_env(RESEND)
        with patch.object(alerts, 'build_opener') as opener:
            opener.return_value.open.return_value = io.BytesIO(b'{"id":"test"}')
            alerts.send(cfg,'evento','asunto','cuerpo')
            req=opener.return_value.open.call_args.args[0]
            self.assertEqual(req.full_url, 'https://api.resend.com/emails')
            self.assertEqual(req.get_header('Idempotency-key'),'netwatch/evento')
            self.assertEqual(json.loads(req.data),{'from':FROM,'to':[TO],'subject':'asunto','text':'cuerpo'})

    def test_smtp_uses_tls_before_auth(self):
        cfg=alerts.Config.from_env(dict(SMTP, SMTP_USER='test', SMTP_PASSWORD='fake-test-pass'))
        with patch.object(alerts.smtplib,'SMTP',return_value=MagicMock()) as smtp:
            alerts.send(cfg,'evento','asunto','cuerpo')
            calls=smtp.return_value.method_calls
            self.assertEqual([x[0] for x in calls],['starttls','login','send_message','close'])
            self.assertEqual(calls[2].args[0]['Message-ID'],'<evento@example.com>')

if __name__ == '__main__':
    unittest.main()
