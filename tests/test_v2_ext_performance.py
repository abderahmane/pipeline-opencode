import json
import tempfile
import unittest
from pathlib import Path

from scripts import v2_ext_performance as p

NOW = 1_800_000_000
DAY = 86400
MODEL = 'groq/openai/gpt-oss-20b'


def event(i=1, **overrides):
    row = dict(event_sha256=f'{i:064x}', evidence_sha256='a'*64,
               model=MODEL, source='local_observed', observed_at=NOW-1,
               outcome='success', duration_ms=100, cost_usd_micros=0)
    return row | overrides


def report(rows, days=7):
    return p.summarize({'schema': 'v3-performance-events/1', 'events': rows},
                       now=NOW, days=days)


class PerformanceTests(unittest.TestCase):
    def test_separate_sources_and_models(self):
        r = report([event(), event(2, source='operator_declared'),
                    event(3, source='synthetic'),
                    event(4, model='opencode/big-pickle')])
        self.assertEqual(len(r['groups']), 4)
        self.assertTrue(all(g['current']['attempts'] == 1 for g in r['groups']))
        self.assertFalse(r['provider_independently_verified'])
        self.assertFalse(r['launch_authorized'])

    def test_quantiles_and_outcomes(self):
        g = report([event(1, duration_ms=10), event(2, duration_ms=20),
                    event(3, duration_ms=30), event(4, outcome='failure'),
                    event(5, outcome='timeout'), event(6, outcome='cancelled')])['groups'][0]['current']
        self.assertEqual(g['attempts'], 6)
        self.assertEqual(g['success_rate_bps'], 6000)
        self.assertEqual(g['successful_latency_p50_ms'], 20)
        self.assertEqual(g['successful_latency_p95_ms'], 30)
        self.assertEqual(g['cancelled'], 1)
        self.assertTrue(g['low_sample'])

    def test_missing_cost_not_zero(self):
        g = report([event(), event(2, cost_usd_micros=None)])['groups'][0]['current']
        self.assertEqual(g['known_cost_usd_micros'], 0)
        self.assertIsNone(g['total_cost_usd_micros'])
        self.assertEqual(g['cost_missing'], 1)

    def test_empty_and_no_success(self):
        self.assertEqual(report([])['groups'], [])
        g = report([event(outcome='cancelled', duration_ms=None)])['groups'][0]['current']
        self.assertIsNone(g['success_rate_bps'])
        self.assertIsNone(g['successful_latency_p95_ms'])
        self.assertIsNone(report([event(observed_at=NOW-DAY-1)], 1)['groups'][0]['current']['total_cost_usd_micros'])

    def test_window_boundaries(self):
        r = report([event(1, observed_at=NOW), event(2, observed_at=NOW-DAY+1),
                    event(3, observed_at=NOW-DAY), event(4, observed_at=NOW-2*DAY+1),
                    event(5, observed_at=NOW-2*DAY)], 1)
        g = r['groups'][0]
        self.assertEqual(g['current']['attempts'], 2)
        self.assertEqual(g['previous']['attempts'], 2)
        self.assertEqual(r['outside_window'], 1)

    def test_trends_only_with_enough_data(self):
        rows = [event(i, duration_ms=100) for i in range(1, 21)]
        rows += [event(i, observed_at=NOW-DAY-1, duration_ms=200) for i in range(21, 41)]
        g = report(rows, 1)['groups'][0]
        self.assertEqual(g['delta']['success_rate_bps'], 0)
        self.assertEqual(g['delta']['successful_latency_p50_ms'], -100)
        self.assertIsNone(report([event()])['groups'][0]['delta']['success_rate_bps'])

    def test_reject_duplicates(self):
        with self.assertRaises(ValueError):
            report([event(), event(source='synthetic')])

    def test_reject_bad_fields(self):
        for change in [dict(model='<script>'), dict(source='provider_verified'),
                       dict(outcome='maybe'), dict(duration_ms=True),
                       dict(duration_ms=-1), dict(duration_ms=None),
                       dict(cost_usd_micros=-1), dict(cost_usd_micros=True),
                       dict(observed_at=NOW+1), dict(observed_at=True),
                       dict(event_sha256='secret'), dict(extra='secret')]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                report([event(**change)])

    def test_bad_window_and_schema(self):
        for days in (0, 91, True, 1.5):
            with self.assertRaises(ValueError):
                report([], days)
        with self.assertRaises(ValueError):
            p.summarize({'schema': 'wrong', 'events': []}, now=NOW, days=1)

    def test_html_no_identifiers_or_scripts(self):
        r = report([event(), event(2, source='synthetic')])
        html = p.render_html(r)
        self.assertIn('Content-Security-Policy', html)
        self.assertIn('Synthétique', html)
        self.assertIn('Observé localement', html)
        self.assertNotIn('a'*64, html)
        self.assertNotIn('<script', html)
        self.assertIn('Non vérifié', html)
        self.assertIn('P95', html)

    def test_cli_private_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as root:
            src, dst = Path(root)/'input.json', Path(root)/'out.html'
            src.write_text(json.dumps({'schema': 'v3-performance-events/1', 'events': [event(observed_at=1)]}))
            args = ['--input', str(src), '--output', str(dst), '--format', 'html']
            self.assertEqual(p.main(args), 0)
            self.assertEqual(dst.stat().st_mode & 0o777, 0o600)
            before = dst.read_bytes()
            self.assertNotEqual(p.main(args), 0)
            self.assertEqual(dst.read_bytes(), before)

    def test_reject_duplicate_json_keys_and_nonfinite(self):
        for raw in (b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":Infinity}', b'{"a":1e999}'):
            with self.assertRaises(ValueError):
                p.parse_input(raw)

    def test_output_deterministic_order(self):
        a, b = event(), event(2, source='synthetic')
        self.assertEqual(report([a,b]), report([b,a]))

    def test_reject_excessive_input(self):
        with self.assertRaises(ValueError):
            p.parse_input(b' '* (p.MAX_BYTES+1))

    def test_outside_window_not_hidden(self):
        r = report([event(observed_at=1)])
        self.assertEqual(r['outside_window'], 1)
        self.assertEqual(r['groups'], [])


if __name__ == '__main__':
    unittest.main()
