"""Regression: changing the operator's policy invalidates cached legacy limits."""
from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

from opencode_pipeline import operational_limits as limits

OLD = '{"v3_direct.max_calls":3}'
NEW = '{"v2_ext_direct.max_calls":3}'
SAME = '{"v3_direct.max_calls":3,"v2_ext_direct.max_calls":3}'


class LegacyLimitsCacheTests(unittest.TestCase):
    def test_accept_reject_accept_same_json(self):
        with patch.dict(os.environ, {"V2_LEGACY_CONFIG": "accept"}):
            self.assertEqual(limits.parse(OLD), json.loads(NEW))
            os.environ["V2_LEGACY_CONFIG"] = "reject"
            with self.assertRaisesRegex(ValueError, "^legacy-setting-rejected$"):
                limits.parse(OLD)
            os.environ["V2_LEGACY_CONFIG"] = "accept"
            self.assertEqual(limits.parse(OLD), json.loads(NEW))

    def test_reject_then_accept_same_json(self):
        raw = '{"v3_direct.max_calls":4}'
        with patch.dict(os.environ, {"V2_LEGACY_CONFIG": "reject"}):
            with self.assertRaisesRegex(ValueError, "^legacy-setting-rejected$"):
                limits.parse(raw)
            os.environ["V2_LEGACY_CONFIG"] = "accept"
            self.assertEqual(limits.parse(raw), {"v2_ext_direct.max_calls": 4})

    def test_default_to_invalid_policy(self):
        with patch.dict(os.environ):
            os.environ.pop("V2_LEGACY_CONFIG", None)
            self.assertEqual(limits.parse(OLD), json.loads(NEW))
            os.environ["V2_LEGACY_CONFIG"] = "maybe"
            with self.assertRaisesRegex(ValueError, "^invalid-v2-legacy-config$"):
                limits.parse(OLD)
            os.environ["V2_LEGACY_CONFIG"] = ""
            self.assertEqual(limits.parse(OLD), json.loads(NEW))

    def test_overrides_and_setting_follow_current_policy(self):
        with patch.dict(os.environ, {
            "OPENCODE_LIMITS_JSON": OLD, "V2_LEGACY_CONFIG": "accept",
        }):
            self.assertEqual(limits.overrides(), json.loads(NEW))
            self.assertEqual(limits.setting("v2_ext_direct.max_calls", 12), 3)
            os.environ["V2_LEGACY_CONFIG"] = "reject"
            with self.assertRaisesRegex(ValueError, "^legacy-setting-rejected$"):
                limits.overrides()
            with self.assertRaisesRegex(ValueError, "^legacy-setting-rejected$"):
                limits.setting("v2_ext_direct.max_calls", 12)

    def test_current_key_and_identical_alias_remain_valid(self):
        with patch.dict(os.environ, {"V2_LEGACY_CONFIG": "accept"}):
            for mode in ("accept", "reject"):
                os.environ["V2_LEGACY_CONFIG"] = mode
                for raw in (NEW, SAME):
                    with self.subTest(mode=mode, raw=raw):
                        self.assertEqual(limits.parse(raw), json.loads(NEW))

    def test_conflict_remains_blocked(self):
        raw = '{"v3_direct.max_calls":3,"v2_ext_direct.max_calls":4}'
        with patch.dict(os.environ, {"V2_LEGACY_CONFIG": "accept"}):
            for mode in ("accept", "reject"):
                os.environ["V2_LEGACY_CONFIG"] = mode
                with self.assertRaisesRegex(ValueError, "^legacy-setting-conflict$"):
                    limits.parse(raw)
