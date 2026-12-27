import tempfile
import unittest
from pathlib import Path

from scripts import v2_ext_release_preflight as q


class ReleaseTests(unittest.TestCase):
    def fixture(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        for name in q.FILES:
            p = root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b'# fixture\n')
        return root

    def test_inventory_stable_and_byte_bound(self):
        root = self.fixture()
        a = q.inventory(root)
        self.assertEqual(a, q.inventory(root))
        (root / q.FILES[0]).write_bytes(b'changed')
        self.assertNotEqual(a['sha256'], q.inventory(root)['sha256'])

    def test_missing_file_refused(self):
        root = self.fixture()
        (root / q.FILES[0]).unlink()
        with self.assertRaises(ValueError):
            q.inventory(root)

    def test_symlink_refused(self):
        root = self.fixture()
        p = root / q.FILES[0]
        p.unlink()
        p.symlink_to(root / q.FILES[1])
        with self.assertRaises(ValueError):
            q.inventory(root)

    def test_extra_test_refused(self):
        root = self.fixture()
        (root / 'tests/test_surprise.py').write_text('')
        with self.assertRaises(ValueError):
            q.inventory(root)

    def test_root_symlink_refused(self):
        root = self.fixture()
        link = root / 'alias'
        link.symlink_to(root, target_is_directory=True)
        with self.assertRaises(ValueError):
            q.inventory(link)

    def test_pass_requires_exact_count_and_no_skips(self):
        for ran, skipped, failures, code in [(0, 0, 0, 0), (69, 0, 0, 0), (80, 1, 0, 0), (80, 0, 1, 0), (80, 0, 0, 1)]:
            self.assertFalse(q.test_pass(ran, skipped, failures, code))
        self.assertTrue(q.test_pass(q.EXPECTED_TESTS, 0, 0, 0))

    def test_unittest_output_parse(self):
        self.assertEqual(q.parse_summary('Ran 80 tests in 1.2s\n\nOK\n'), (80, 0, 0))
        self.assertEqual(q.parse_summary('Ran 80 tests in 1s\n\nOK (skipped=1)\n'), (80, 1, 0))
        self.assertEqual(q.parse_summary('Ran 80 tests in 1s\n\nFAILED (failures=2, errors=1)\n'), (80, 0, 3))
        self.assertIsNone(q.parse_summary('OK\n'))
        self.assertIsNone(q.parse_summary('Ran 80 tests in 1s\n\nOK\nRan 80 tests in 1s\n\nOK\n'))

    def test_report_never_promotes_local_pass(self):
        root = self.fixture()
        inv = q.inventory(root)
        report = q.report(inv, inv, True, True, (q.EXPECTED_TESTS, 0, 0), 0)
        self.assertTrue(report['local_preflight_passed'])
        self.assertFalse(report['production_ready'])
        self.assertFalse(report['publication_authorized'])
        self.assertEqual(report['release_status'], 'BLOCKED')
        self.assertIn('v2_14_full_source', report['unverified_release_requirements'])

    def test_mutation_and_missing_compiler_block(self):
        root = self.fixture()
        inv = q.inventory(root)
        (root / q.FILES[0]).write_text('different')
        self.assertFalse(q.report(inv, q.inventory(root), True, True, (q.EXPECTED_TESTS, 0, 0), 0)['local_preflight_passed'])
        self.assertFalse(q.report(inv, inv, True, False, (q.EXPECTED_TESTS, 0, 0), 0)['local_preflight_passed'])

    def test_missing_summary_blocks(self):
        inv = q.inventory(self.fixture())
        self.assertFalse(q.report(inv, inv, True, True, None, 0)['local_preflight_passed'])
