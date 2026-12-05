"""Full-agent provider fallback (2026-11-08).

router.yaml `full_agent_fallback` becomes Hermes' native `fallback_model` chain on every routed turn, after the social
route's own fallback, and run.py applies it to a reused (cached) agent as well. Hermes itself decides when to switch
(auth / billing / rate-limit / overload / timeout / missing model) and retries only the failed model call.
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_owner_memory import ROOT, RUN_PY  # noqa: E402

sys.path.insert(0, str(ROOT / "deploy/prod"))
from lilith_router import config as cfgmod  # noqa: E402
from lilith_router import gateway_integration as gi  # noqa: E402

YAML = ROOT / "deploy/prod/lilith_router/router.yaml"
FALLBACK = {"provider": "example-provider", "model": "example-model"}  # synthetic fixture
CODEX = {"provider": "openai-codex", "model": "gpt-5.6-sol"}


def cfg_from(text):
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "router.yaml"
        p.write_text(text, encoding="utf-8")
        with mock.patch.object(cfgmod, "CONFIG_PATH", p):
            return cfgmod.load()


class ParseTests(unittest.TestCase):
    def test_deployed_config_has_no_full_agent_fallback(self):
        # PROD runs with no full-agent fallback since 2026-11-18 (Copilot removed; privacy policy names no Copilot).
        text = YAML.read_text(encoding="utf-8")
        cfg = cfg_from(text)
        self.assertEqual(cfg.full_agent_fallback, [])
        self.assertNotIn("provider: copilot", text.lower())
        self.assertEqual((cfg.hermes_provider, cfg.hermes_model), ("openai-codex", "gpt-5.6-sol"))  # primary unchanged
        self.assertEqual((cfg.groq_provider, cfg.groq_model), ("groq", "qwen/qwen3.8-27b"))  # social lane unchanged

    def test_malformed_entries_are_dropped_never_raise(self):
        self.assertEqual(cfgmod.parse_fallback_chain(None), [])
        self.assertEqual(cfgmod.parse_fallback_chain("example-provider"), [])
        self.assertEqual(cfgmod.parse_fallback_chain([{"provider": "example-provider"}, "x", {"model": "m"}, FALLBACK, FALLBACK]),
                         [FALLBACK])
        self.assertEqual(cfgmod.parse_fallback_chain([{"provider": "a", "model": str(i)} for i in range(9)])[-1],
                         {"provider": "a", "model": "2"})
        self.assertEqual(cfgmod.parse_fallback_chain([dict(FALLBACK, api_mode="bogus")]), [FALLBACK])

    def test_missing_key_means_no_fallback(self):
        self.assertEqual(cfg_from("enabled: true\n").full_agent_fallback, [])


class ChainTests(unittest.TestCase):
    def run_with(self, out, chain=(FALLBACK,), enabled=True):
        cfg = cfgmod.RouterConfig(enabled=enabled, full_agent_fallback=list(chain))
        with mock.patch.object(gi._config, "load", return_value=cfg):
            return gi._with_fallback_chain(dict(out))

    def test_native_turn_gets_the_chain(self):
        self.assertEqual(self.run_with({"owner_memory": True})["fallback_model"], [FALLBACK])

    def test_social_route_keeps_its_own_fallback_first(self):
        out = self.run_with({"fallback_model": [CODEX], "mode": "social"})
        self.assertEqual(out["fallback_model"], [CODEX, FALLBACK])
        out = self.run_with({"fallback_model": [FALLBACK]})
        self.assertEqual(out["fallback_model"], [FALLBACK])  # no duplicate entry

    def test_ready_reply_disabled_router_or_empty_chain_unchanged(self):
        self.assertNotIn("fallback_model", self.run_with({"final_response": "hi"}))
        self.assertNotIn("fallback_model", self.run_with({}, enabled=False))
        self.assertNotIn("fallback_model", self.run_with({}, chain=()))

    def test_deployed_config_is_fail_closed(self):
        # With the deployed (empty) chain, a primary-provider failure on a native turn has nowhere else to go:
        # no fallback_model is attached, so Hermes reports the error instead of switching providers.
        deployed = cfg_from(YAML.read_text(encoding="utf-8"))
        with mock.patch.object(gi._config, "load", return_value=deployed):
            native = gi._with_fallback_chain({"owner_memory": True})
            social = gi._with_fallback_chain({"fallback_model": [CODEX], "mode": "social"})
        self.assertNotIn("fallback_model", native)
        # The social lane keeps only its own fallback (back to the primary), nothing added.
        self.assertEqual(social["fallback_model"], [CODEX])

    def test_config_error_leaves_turn_as_is(self):
        with mock.patch.object(gi._config, "load", side_effect=RuntimeError):
            self.assertEqual(gi._with_fallback_chain({"owner_memory": False}), {"owner_memory": False})

    def test_every_route_turn_return_carries_it(self):
        text = (ROOT / "deploy/prod/lilith_router/gateway_integration.py").read_text(encoding="utf-8")
        self.assertIn("return _with_fallback_chain(_with_owner_memory(result, False))", text)
        self.assertIn("return _with_fallback_chain(_with_social_note(_with_owner_memory(merged, owner)))", text)


class RunPyTests(unittest.TestCase):
    def test_cached_agent_gets_the_router_chain_after_the_config_refresh(self):
        text = RUN_PY.read_text(encoding="utf-8")
        refresh = text.index("self._runner._apply_fallback_chain_to_agent(\n                agent, self._runner._refresh_fallback_model(),")
        router = text.index("self._runner._apply_fallback_chain_to_agent(agent, _lilith_fallback_override)")
        build = text.index("_lilith_fallback_override\n                    if _lilith_fallback_override is not None")
        self.assertLess(refresh, router)
        self.assertLess(router, build)


if __name__ == "__main__":
    unittest.main()
