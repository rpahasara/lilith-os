# -*- coding: utf-8 -*-
"""Which units the System and Automations views report (Phase A4). TEST_ONLY; systemctl is a stand-in, no host units.

Phase A4 moved the career watcher to lilith-career-watch and the Core API to lilith-core-api. Each monitored slot
reports the unit that is in service: the new unit once it is enabled or running, the legacy unit otherwise. Covers the
legacy configuration, the migrated one, a new unit that is only installed, stopped and failed new units (reported as
such, never as healthy), rollbacks, and a systemctl that cannot answer.
"""
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app  # noqa: E402

LEGACY = ["hermes-gateway.service", "lilith-gmail-watcher.timer", "lilith-meeting-prep.timer",
          "lilith-morning-brief.timer", "lilith-career-watcher.timer", "lilith-os-api.service"]
RUNNING = {"LoadState": "loaded", "UnitFileState": "enabled", "ActiveState": "active", "SubState": "running",
           "Result": "success"}
WAITING = {**RUNNING, "SubState": "waiting"}
STOPPED = {"LoadState": "loaded", "UnitFileState": "disabled", "ActiveState": "inactive", "SubState": "dead",
           "Result": "success"}
NOT_FOUND = {"LoadState": "not-found", "UnitFileState": "", "ActiveState": "inactive", "SubState": "dead"}


def host(**units):
    """The other monitored units are running; the named ones are as given. Anything else is not installed."""
    base = {"hermes-gateway.service": RUNNING, "lilith-gmail-watcher.timer": WAITING,
            "lilith-meeting-prep.timer": WAITING, "lilith-morning-brief.timer": WAITING}
    base.update({k.replace("__", ".").replace("_", "-"): v for k, v in units.items()})
    return base


def fake_show(units, fail=False):
    def show(unit, props):
        if fail:
            raise OSError("systemctl unavailable")
        v = units.get(unit, NOT_FOUND)
        return subprocess.CompletedProcess(["systemctl"], 0, "".join(f"{p}={v.get(p, '')}\n" for p in props), "")
    return show


def run(units, fail=False):
    with mock.patch.object(app, "_systemctl_show", fake_show(units, fail)):
        return app.monitored_units(), app.system_status()["services"]


class A4UnitMonitoring(unittest.TestCase):
    def by_unit(self, services):
        return {s["unit"]: s for s in services}

    def test_legacy_configuration_reports_the_legacy_units(self):
        units, services = run(host(lilith_career_watcher__timer=WAITING, lilith_os_api__service=RUNNING))
        self.assertEqual(units, LEGACY)
        self.assertEqual(self.by_unit(services)["lilith-os-api.service"]["active"], "active")

    def test_migrated_configuration_reports_the_new_units_with_their_own_state(self):
        units, services = run(host(lilith_career_watcher__timer=STOPPED, lilith_os_api__service=STOPPED,
                                   lilith_career_watch__timer=WAITING, lilith_core_api__service=RUNNING))
        self.assertEqual(units[:4], LEGACY[:4])
        self.assertEqual(units[4:], ["lilith-career-watch.timer", "lilith-core-api.service"])
        s = self.by_unit(services)
        self.assertEqual((s["lilith-core-api.service"]["active"], s["lilith-core-api.service"]["sub"]), ("active", "running"))
        self.assertEqual(s["lilith-career-watch.timer"]["type"], "timer")
        self.assertNotIn("lilith-os-api.service", s)
        self.assertNotIn("lilith-career-watcher.timer", s)

    def test_p2_only_reports_the_new_watcher_and_the_legacy_api(self):
        units, _ = run(host(lilith_career_watcher__timer=STOPPED, lilith_os_api__service=RUNNING,
                            lilith_career_watch__timer=WAITING))
        self.assertEqual(units[4:], ["lilith-career-watch.timer", "lilith-os-api.service"])

    def test_a_new_unit_that_is_only_installed_never_replaces_the_legacy_one(self):
        units, _ = run(host(lilith_os_api__service=RUNNING, lilith_core_api__service=STOPPED,
                            lilith_career_watcher__timer=WAITING, lilith_career_watch__timer=STOPPED))
        self.assertEqual(units, LEGACY)

    def test_a_stopped_or_failed_new_unit_is_reported_as_it_is_not_as_healthy(self):
        for state in ({**RUNNING, "ActiveState": "inactive", "SubState": "dead"},
                      {**RUNNING, "ActiveState": "failed", "SubState": "failed", "Result": "exit-code"}):
            with self.subTest(state=state["ActiveState"]):
                units, services = run(host(lilith_os_api__service={**STOPPED, "UnitFileState": "masked"},
                                           lilith_core_api__service=state))
                self.assertIn("lilith-core-api.service", units)
                api = self.by_unit(services)["lilith-core-api.service"]
                self.assertEqual(api["active"], state["ActiveState"])
                self.assertNotEqual(api["active"], "active")

    def test_a_running_new_unit_counts_even_before_it_is_enabled(self):
        units, _ = run(host(lilith_os_api__service=STOPPED,
                            lilith_core_api__service={**RUNNING, "UnitFileState": "disabled"}))
        self.assertIn("lilith-core-api.service", units)

    def test_rollback_returns_each_slot_to_the_legacy_unit(self):
        # P4 rollback: lilith-core-api disabled and stopped, lilith-os-api unmasked and running again.
        units, _ = run(host(lilith_core_api__service=STOPPED, lilith_os_api__service=RUNNING,
                            lilith_career_watch__timer=WAITING, lilith_career_watcher__timer=STOPPED))
        self.assertEqual(units[4:], ["lilith-career-watch.timer", "lilith-os-api.service"])
        # P2 rollback: the new career units are removed and the old timer enabled again.
        units, _ = run(host(lilith_career_watcher__timer=WAITING, lilith_os_api__service=RUNNING))
        self.assertEqual(units, LEGACY)

    def test_a_systemctl_that_cannot_answer_keeps_the_legacy_units(self):
        with mock.patch.object(app, "_systemctl_show", fake_show({}, fail=True)):
            self.assertEqual(app.monitored_units(), LEGACY)
        units, _ = run({"lilith-core-api.service": RUNNING} | host(), fail=False)
        self.assertIn("lilith-core-api.service", units)
        with mock.patch.object(app, "_systemctl_show",
                               lambda u, p: subprocess.CompletedProcess(["systemctl"], 1, "", "boom")):
            self.assertEqual(app.monitored_units(), LEGACY)

    def test_both_views_use_the_one_selection(self):
        source = (Path(app.__file__)).read_text(encoding="utf-8")
        self.assertEqual(source.count("units = monitored_units()"), 2)
        self.assertEqual(source.count('"lilith-os-api.service"'), 2)        # MONITORED_UNITS and A4_SUCCESSORS
        self.assertEqual(source.count('"lilith-career-watcher.timer"'), 2)


if __name__ == "__main__":
    unittest.main()
