"""Cognitive Integrity CI-4 (ADR-0017): the World-Model policy tells the model that owner-corrected career facts are
unknown on purpose, and must not be revived from raw sources. The pinned legacy module stays byte-identical; the rule is
added at load time, before the raw-source fallback rule. TEST_ONLY; no network, no I/O beyond reading the source.
"""
import hashlib
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "deploy/prod"))
from lilith_router import world_context as W  # noqa: E402


class OwnerCorrectionPolicyTests(unittest.TestCase):
    def test_the_legacy_file_is_unchanged_and_loaded(self):
        data = (Path(W.__file__).resolve().with_name(W.LEGACY_FILE)).read_bytes()
        self.assertEqual(hashlib.sha256(data).hexdigest(), W.LEGACY_SHA256)
        self.assertTrue(W.status()["legacy_loaded"])

    def test_the_rule_comes_before_the_raw_source_fallback(self):
        policy = W._LEGACY.FALLBACK_POLICY
        self.assertEqual(policy.count("OWNER CORRECTIONS"), 1)
        self.assertLess(policy.index("OWNER CORRECTIONS"), policy.index(W._WORLD_FALLBACK_ANCHOR))
        self.assertIn("do not look it up in raw files", policy)
        self.assertIn("never present an interpretation as confirmed or verified", policy)

    def test_the_grounding_carries_the_rule(self):
        self.assertIn(W._OWNER_CORRECTION_RULE, W._LEGACY.FALLBACK_POLICY)
        self.assertIn("[LILITH cognitive policy - World-Model-first]", W._LEGACY.FALLBACK_POLICY)


if __name__ == "__main__":
    unittest.main()
