import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from catalog import HERE

sys.path.insert(0, str(HERE.parents[1]))
from scripts.ecc_v2_port.real_guidance import guidance  # noqa: E402


class GuidanceTests(unittest.TestCase):
    def setUp(self):
        self.source = os.environ.get('ECC_TEST_ZIP')
        if not self.source:
            self.skipTest('ECC_TEST_ZIP not supplied')

    def test_actual_ecc_recipes_and_limits(self):
        for command in ('plan', 'tdd', 'code-review', 'security', 'build-fix'):
            row = guidance(Path(self.source), command)
            self.assertEqual(row['command'], command)
            self.assertEqual(row['mode'], 'advisory_only_not_native_plugin')
            self.assertIn('$ARGUMENTS', row['template'])
            self.assertTrue(row['agent_guidance'])
            self.assertIn('read/edit', row['limits'])
        with self.assertRaises(ValueError):
            guidance(Path(self.source), '../secret')

    def test_rejects_modified_export(self):
        manifest = json.loads((HERE / 'catalog-sha256.json').read_text())
        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder) / 'modified.zip'
            with zipfile.ZipFile(self.source) as original, zipfile.ZipFile(dest, 'w') as z:
                for name in manifest:
                    raw = original.read(name)
                    z.writestr(name, raw + b'\n' if name.endswith('plan.md') else raw)
            with self.assertRaises(ValueError):
                guidance(dest, 'plan')


if __name__ == '__main__':
    unittest.main()
