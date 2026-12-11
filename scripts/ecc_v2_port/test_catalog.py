"""Tests for the exact exported ECC sources and isolated Docker build context."""
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from catalog import catalog, checked

PORT = Path(__file__).resolve().parent
sys.path.insert(0, str(PORT.parent))
from v2_ecc_image_mac import build_context  # noqa: E402


class CatalogTests(unittest.TestCase):
    def test_checked_rejects_tamper_and_symlink(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            a = root/'a'
            a.write_text('trusted')
            manifest = {'a': hashlib.sha256(a.read_bytes()).hexdigest()}
            self.assertEqual(checked(root,'a',manifest),'trusted')
            a.write_text('changed')
            with self.assertRaises(ValueError):
                checked(root,'a',manifest)
            a.unlink()
            target = root/'target'
            target.write_text('trusted')
            a.symlink_to(target)
            with self.assertRaises(ValueError):
                checked(root,'a',manifest)

    def test_full_export(self):
        # Supply the actual exported installed ECC package, not generated prompts.
        root = os.environ.get('ECC_TEST_EXPORT')
        if not root:
            self.skipTest('ECC_TEST_EXPORT not supplied')
        manifest = json.loads((PORT/'catalog-sha256.json').read_text())
        output = catalog(Path(root),manifest)
        self.assertEqual(len(manifest),53)
        self.assertEqual(len(output['commands']),26)
        self.assertEqual(len(output['agents']),25)
        self.assertNotIn('build',output['agents'])
        self.assertEqual(set(output),{'commands','agents'})
        for agent in output['agents'].values():
            self.assertEqual(agent['mode'],'subagent')
            self.assertEqual({r['action'] for r in agent['permissions'] if r['effect']=='allow'}, {'read','glob','grep'})
            self.assertNotIn('model',agent)
        for name in ('plan','tdd','code-review','security','build-fix'):
            self.assertTrue(output['commands'][name]['subagent'])
            self.assertIn(output['commands'][name]['agent'],output['agents'])
        for name in ('learn','checkpoint','instinct-status','projects'):
            self.assertNotIn('subagent',output['commands'][name])
        with self.assertRaises(ValueError):
            catalog(Path(root),{**manifest,'.opencode/commands/plan.md':'0'*64})

    def test_context_contains_only_explicit_inputs(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            build_context(root)
            files = {f.relative_to(root).as_posix() for f in root.rglob('*') if f.is_file()}
            self.assertEqual(len(files),21)
            self.assertIn('Dockerfile',files)
            self.assertIn('port/boot-r105.sh',files)
            self.assertIn('port/tools/git-summary.mjs',files)
            self.assertFalse(any('/test_' in f or '.env' in f or '__pycache__' in f for f in files))
            dockerfile = (root/'Dockerfile').read_text()
            self.assertIn('PILOT_ONLY',dockerfile)
            self.assertIn('USER 1000:1000',dockerfile)
            self.assertIn('COPY opencode',dockerfile)
            self.assertNotIn('npm ci',dockerfile)


if __name__ == '__main__':
    unittest.main()
