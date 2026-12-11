import csv
from datetime import datetime, timezone
import io
import unittest

from incidents import analyze, redacted_csv


START = 1796990000
DOWN = 'SALIDA_IPV4_FALLA'


def row(offset, state='OK', **values):
    t = START + offset
    return dict(ts=t, hora_local=datetime.fromtimestamp(t, timezone.utc).isoformat(),
                estado=state, router_ipv4='192.168.9.9', interfaz_1='eth0',
                interfaz_2='eth0', ping_router='OK', tcp_1_1_1_1_443='OK_19ms',
                tcp_8_8_8_8_443='TIMEOUT', resolucion_sistema='OK') | values


class IncidentTest(unittest.TestCase):
    def test_confirm_at_three_and_recover_at_first_of_two(self):
        rows = [row(0), row(15, DOWN), row(30, DOWN), row(45, DOWN),
                row(60), row(75, DOWN), row(90, 'RESOLUCION_FALLA'),
                row(105, 'PING_ROUTER_ANOMALO')]
        result = analyze(iter(rows))
        self.assertEqual(result['sample_count'], 8)
        self.assertEqual(result['gaps'], [])
        (incident,) = result['incidents']
        self.assertEqual(incident['start_ts'], START + 15)
        self.assertEqual(incident['previous_good_ts'], START)
        self.assertEqual(incident['confirmed_ts'], START + 45)
        self.assertEqual(incident['recovery_ts'], START + 90)
        self.assertEqual(incident['recovery_confirmed_ts'], START + 105)
        self.assertEqual(incident['duration_seconds'], 75)
        self.assertEqual(incident['failed_samples'], 4)
        self.assertEqual(incident['state'], 'recovered')

    def test_pending_failure_does_not_bridge_missing_data(self):
        rows = [row(0, DOWN), row(15, DOWN), row(90, DOWN), row(105)]
        result = analyze(rows)
        self.assertFalse(result['incidents'])
        self.assertEqual(result['gaps'][0]['reason'], 'missing_samples')
        self.assertEqual(result['gaps'][0]['seconds'], 75)

    def test_confirmed_does_not_bridge_missing_data(self):
        rows = [row(0, DOWN), row(15, DOWN), row(30, DOWN),
                row(180, DOWN), row(195, DOWN), row(210, DOWN), row(225)]
        result = analyze(rows)
        old, new = result['incidents']
        self.assertEqual(old['last_failed_ts'], START + 30)
        self.assertEqual(old['state'], 'unknown')
        self.assertIsNone(old['duration_seconds'])
        self.assertIsNone(old['recovery_ts'])
        self.assertEqual(new['start_ts'], START + 180)
        self.assertEqual(new['state'], 'open')
        self.assertIsNone(new['duration_seconds'])

    def test_reset_and_local_failure_are_not_recovery(self):
        for status in ('SIN_RUTA_IPV4', 'FALLO_LOCAL_O_SALIDA',
                       'SONDA_EXTERNA_PARCIAL', 'INTERFAZ_NO_ESPERADA'):
            with self.subTest(status=status):
                result = analyze([row(0, DOWN), row(15, DOWN), row(30, DOWN),
                                  row(45, status), row(60), row(75)])
                (incident,) = result['incidents']
                self.assertEqual(incident['state'], 'unknown')
        result = analyze([row(15, DOWN), row(30, DOWN), row(10, DOWN), row(25)])
        self.assertFalse(result['incidents'])
        self.assertEqual(result['gaps'][0]['reason'], 'clock_reset')

    def test_filter_keeps_start_and_end_context(self):
        rows = [row(0), row(15, DOWN), row(30, DOWN), row(45, DOWN),
                row(60), row(75)]
        result = analyze(rows, since=START + 31, until=START + 56)
        (incident,) = result['incidents']
        self.assertTrue(incident['clipped_start'])
        self.assertTrue(incident['clipped_end'])
        self.assertEqual(incident['start_ts'], START + 15)
        self.assertEqual(incident['recovery_ts'], START + 60)
        self.assertEqual(result['sample_count'], 1)

    def test_missing_coverage_never_counts_as_outage(self):
        result = analyze([row(120), row(135)], since=START, until=START + 240)
        self.assertEqual([x['reason'] for x in result['gaps']],
                         ['missing_start', 'missing_end'])
        self.assertFalse(result['incidents'])
        result = analyze(iter(()), since=START, until=START + 60)
        self.assertEqual(result['gaps'][0]['reason'], 'no_samples')
        self.assertFalse(result['incidents'])

    def test_stale_open_becomes_unknown(self):
        rows = [row(0, DOWN), row(15, DOWN), row(30, DOWN)]
        (live,) = analyze(rows, until=START + 35)['incidents']
        (stale,) = analyze(rows, until=START + 100)['incidents']
        self.assertEqual(live['state'], 'open')
        self.assertEqual(stale['state'], 'unknown')
        self.assertIsNone(stale['duration_seconds'])

    def test_results_are_bounded(self):
        result = analyze(row(i * 120) for i in range(600))
        self.assertEqual(len(result['gaps']), 500)
        self.assertEqual(result['gap_count'], 599)
        self.assertTrue(result['results_truncated'])

    def test_csv_redacts_identifiers_and_unknown_cells(self):
        rows = [row(0), row(15, interfaz_1='priv0', interfaz_2='priv0',
                            hora_local='=HYPERLINK("https://example.test")',
                            ping_router='192.168.9.9',
                            tcp_1_1_1_1_443='=SENSITIVE',
                            estado='=SECRET')]
        raw = redacted_csv(iter(rows)).decode()
        for value in ('eth0', '192.168.9.9', 'priv0', '=SECRET', '=SENSITIVE', '=HYPERLINK', 'router_ipv4'):
            self.assertNotIn(value, raw)
        first, second = csv.DictReader(io.StringIO(raw))
        self.assertEqual(first['medio_conexion'], 'Ethernet')
        self.assertEqual(first['tcp_1_1_1_1_443'], 'OK_19ms')
        self.assertEqual(second['medio_conexion'], 'RUTA_DISTINTA')
        self.assertEqual(second['ping_router'], 'DESCONOCIDO')
        self.assertEqual(second['hora_local'], '')
        self.assertEqual(len(list(csv.DictReader(io.StringIO(
            redacted_csv(rows, since=START + 1).decode())))), 1)


if __name__ == '__main__':
    unittest.main()

class RestartEvidenceTest(unittest.TestCase):
    def test_short_restart_does_not_join_failures(self):
        rows = [{"ts": 100+i*15, "hora_local": str(i), "estado": "SALIDA_IPV4_FALLA",
                 "run_id": "first" if i < 2 else "second", "sample_interval": 15}
                for i in range(4)]
        result = analyze(rows, 15, 100, 145)
        self.assertEqual(result["incidents"], [])
        self.assertEqual(result["gaps"][0]["reason"], "monitor_restart")
