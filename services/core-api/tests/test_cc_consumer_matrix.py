# -*- coding: utf-8 -*-
"""ADR-0017 consumers: every correction action against every career consumer (CI2 remediation PR-1). TEST_ONLY;
synthetic data; throwaway DBs.

The rule each consumer follows: the current value of a field is the corrected one, labelled you_confirmed /
interpreted / disputed / retracted; what the received message said stays visible as history (`received`); an
owner-hidden application or message is absent; a confirmed value with no CRM entity is a label of the application,
never a new entity or relationship; the organisation the message named is linked as "at" only while it is the
application's company. Raw CRM rows are byte-identical and no consumer read writes anything.
"""
import json
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import app  # noqa: E402
from test_career_corrections import CRM, LEARN_TOKEN, Base  # noqa: E402
from test_career_intake import item  # noqa: E402

ORG_A, ORG_B, ORG_C = "Synthetic Org A", "Synthetic Test Org B", "Synthetic Org C"
CONFIRMED_ORG = "Synthetic Confirmed Employer"          # exists in no CRM row


class Matrix(Base):
    """Fixture: A (two messages), B (one), C (genuine + test message). Each test applies one correction kind."""

    def setUp(self):
        super().setUp()
        self.apps = self.fixture()
        self.crm_before = {t: self.rows("SELECT * FROM %s ORDER BY id" % t) for t in CRM}

    def tearDown(self):
        # no consumer read and no correction ever rewrites a raw CRM row (ADR-0007 / ADR-0017 D-8)
        self.assertEqual({t: self.rows("SELECT * FROM %s ORDER BY id" % t) for t in CRM}, self.crm_before)

    # ---- consumer reads ------------------------------------------------------------------------------------
    def consumers(self):
        """Every consumer, read once; returns plain data only."""
        before = self.dump()
        entities = app.memory_entities()
        out = {
            "applications": {a["id"]: a for a in app.career_applications()},
            "pipeline": app.career_pipeline(),
            "activity": app.career_activity(limit=200),
            "overview": app.os_overview(),
            "records": app.memory_records()["records"],
            "entities": {e["id"]: e for e in entities["entities"]},
            "relationships": {r["id"]: r for r in entities["relationships"]},
            "learning": app.learning_career_events(after=0, limit=10, x_lilith_os_learning_read=LEARN_TOKEN)["rows"],
        }
        self.assertEqual(self.dump(), before, "a consumer read wrote to the database")
        return out

    def records_for(self, c, app_id):
        return [r for r in c["records"] if any(e["id"] == "application_%s" % app_id for e in r["entities"])]

    def activity_for(self, c, app_id):
        return [a for a in c["activity"] if a["application_id"] == app_id]

    def search(self, q):
        return app.memory_search(q)["records"]

    # ---- the matrix ---------------------------------------------------------------------------------------
    def test_no_correction_everything_is_interpreted_and_linked_at(self):
        a = self.apps[ORG_A]
        c = self.consumers()
        for r in self.records_for(c, a):
            k = r["knowledge"]
            self.assertEqual((k["message"], k["activity_type"], k["application"]), ("received", "interpreted", None))
            self.assertEqual({f: v["label"] for f, v in k["fields"].items()},
                             {"stage": "interpreted", "role": "interpreted", "company": "interpreted"})
            self.assertTrue(all("received" not in v for v in k["fields"].values()))
            org = [e for e in r["entities"] if e["type"] == "company"][0]
            self.assertEqual((org["label"], org["relation"], org["knowledge"]), (ORG_A, "about", "interpreted"))
        self.assertEqual(c["relationships"]["rel_ac_%s" % a]["kind"], "at")
        self.assertEqual(c["entities"]["company_1"]["knowledge"], "received")

    def test_field_confirm_with_a_new_value(self):
        a = self.apps[ORG_A]
        self.correct("confirm", [{"kind": "field", "ref": a, "field": "company", "value": CONFIRMED_ORG}])
        c = self.consumers()
        # Career, activity: the current value, labelled; the message's organisation kept as history
        self.assertEqual(c["applications"][a]["company"], CONFIRMED_ORG)
        self.assertEqual(c["applications"][a]["correction"]["labels"]["company"], "you_confirmed")
        for act in self.activity_for(c, a):
            self.assertEqual(act["company"], CONFIRMED_ORG)
            self.assertEqual(act["knowledge"]["fields"]["company"],
                             {"current": CONFIRMED_ORG, "label": "you_confirmed", "received": ORG_A})
            self.assertEqual((act["knowledge"]["message"], act["knowledge"]["activity_type"]),
                             ("received", "interpreted"))
        # Archive: the record keeps the received organisation only as the one the message named
        recs = self.records_for(c, a)
        self.assertEqual(len(recs), 2)
        for r in recs:
            self.assertEqual(r["knowledge"]["fields"]["company"],
                             {"current": CONFIRMED_ORG, "label": "you_confirmed", "received": ORG_A})
            org = [e for e in r["entities"] if e["type"] == "company"][0]
            self.assertEqual((org["label"], org["relation"], org["knowledge"]), (ORG_A, "evidence", "received"))
            self.assertNotIn(CONFIRMED_ORG, [e["label"] for e in r["entities"]])
        # Atlas: no new organisation entity, no edge implying the message's organisation is the employer
        self.assertEqual([e for e in c["entities"].values() if e["label"] == CONFIRMED_ORG], [])
        self.assertEqual(len([e for e in c["entities"].values() if e["type"] == "company"]), 3)
        rel = c["relationships"]["rel_ac_%s" % a]
        self.assertEqual((rel["kind"], rel["knowledge"]), ("named in message", "received"))
        facts = c["entities"]["application_%s" % a]["facts"]["company"]
        self.assertEqual(facts, {"current": CONFIRMED_ORG, "label": "you_confirmed", "received": ORG_A})
        # other applications untouched
        b = self.apps[ORG_B]
        self.assertEqual(c["relationships"]["rel_ac_%s" % b]["kind"], "at")
        self.assertEqual(c["applications"][b]["company"], ORG_B)

    def test_search_finds_current_and_historical_values_each_labelled(self):
        a = self.apps[ORG_A]
        self.correct("confirm", [{"kind": "field", "ref": a, "field": "company", "value": CONFIRMED_ORG}])
        new = self.search("confirmed employer")
        self.assertEqual(len(new), 2)
        for r in new:
            self.assertEqual(r["match"], {"record": False, "fields": [
                {"field": "company", "label": "you_confirmed", "value": CONFIRMED_ORG}]})
        old = [r for r in self.search("synthetic org a") if r["id"] in {x["id"] for x in new}]
        self.assertEqual(len(old), 2)
        for r in old:
            self.assertEqual(r["match"], {"record": True, "fields": []})   # matched the received record only
            self.assertEqual(r["knowledge"]["fields"]["company"]["received"], ORG_A)

    def test_field_confirm_with_the_same_value_keeps_the_link(self):
        a = self.apps[ORG_A]
        self.correct("confirm", [{"kind": "field", "ref": a, "field": "company", "value": ORG_A}])
        c = self.consumers()
        rel = c["relationships"]["rel_ac_%s" % a]
        self.assertEqual((rel["kind"], rel["knowledge"]), ("at", "you_confirmed"))
        for r in self.records_for(c, a):
            self.assertEqual(r["knowledge"]["fields"]["company"], {"current": ORG_A, "label": "you_confirmed"})
            org = [e for e in r["entities"] if e["type"] == "company"][0]
            self.assertEqual((org["relation"], org["knowledge"]), ("about", "you_confirmed"))

    def test_application_confirm(self):
        a = self.apps[ORG_A]
        self.correct("confirm", [{"kind": "application", "ref": a}])
        c = self.consumers()
        self.assertEqual(c["applications"][a]["correction"]["state"], "CONFIRMED")
        self.assertEqual(c["entities"]["application_%s" % a]["state"], "CONFIRMED")
        for r in self.records_for(c, a):
            self.assertEqual(r["knowledge"]["application"], "CONFIRMED")
            self.assertEqual(r["knowledge"]["fields"]["company"]["label"], "interpreted")  # fields stay interpretations
        for act in self.activity_for(c, a):
            self.assertEqual(act["knowledge"]["application"], "CONFIRMED")
        self.assertEqual(c["relationships"]["rel_ac_%s" % a]["kind"], "at")

    def test_field_dispute(self):
        a = self.apps[ORG_A]
        self.correct("dispute", [{"kind": "field", "ref": a, "field": "role"}])
        c = self.consumers()
        for r in self.records_for(c, a):
            self.assertEqual(r["knowledge"]["fields"]["role"]["label"], "disputed")
            self.assertEqual(r["knowledge"]["fields"]["company"]["label"], "interpreted")
        self.assertEqual(c["entities"]["application_%s" % a]["facts"]["role"]["label"], "disputed")

    def test_application_dispute_marks_every_field_and_keeps_the_link_disputed(self):
        a = self.apps[ORG_A]
        self.correct("dispute", [{"kind": "application", "ref": a}])
        c = self.consumers()
        rel = c["relationships"]["rel_ac_%s" % a]
        self.assertEqual((rel["kind"], rel["knowledge"]), ("at", "disputed"))
        for r in self.records_for(c, a):
            self.assertEqual(r["knowledge"]["application"], "DISPUTED")
            self.assertEqual({v["label"] for v in r["knowledge"]["fields"].values()}, {"disputed"})

    def test_field_retract_removes_the_current_value_and_keeps_the_history(self):
        a = self.apps[ORG_A]
        self.correct("retract", [{"kind": "field", "ref": a, "field": "company"}])
        c = self.consumers()
        self.assertEqual(c["applications"][a]["company"], "Unknown")
        for act in self.activity_for(c, a):
            self.assertEqual(act["company"], "Unknown")
            self.assertEqual(act["knowledge"]["fields"]["company"],
                             {"current": None, "label": "retracted", "received": ORG_A})
        rel = c["relationships"]["rel_ac_%s" % a]
        self.assertEqual((rel["kind"], rel["knowledge"]), ("named in message", "received"))
        self.assertEqual([r["match"]["fields"] for r in self.search("synthetic org a")
                          if r["id"] in {x["id"] for x in self.records_for(c, a)}], [[], []])

    def test_application_retract_hides_it_everywhere(self):
        b = self.apps[ORG_B]
        self.correct("retract", [{"kind": "application", "ref": b}])
        c = self.consumers()
        self.assertNotIn(b, c["applications"])
        self.assertEqual(self.activity_for(c, b), [])
        self.assertEqual(self.records_for(c, b), [])
        self.assertNotIn("application_%s" % b, c["entities"])
        self.assertNotIn("rel_ac_%s" % b, c["relationships"])
        self.assertNotIn(b, [r["entity_id"] for r in c["learning"]])
        self.assertEqual(c["pipeline"], {"interview": 1, "offer": 1})
        self.assertEqual(c["overview"]["career"]["applications"], 2)
        self.assertEqual(self.search("synthetic test org b"), [])

    def test_message_retract_hides_that_record_and_recomputes_the_stage(self):
        cc = self.apps[ORG_C]
        self.correct("retract", [{"kind": "message", "ref": "m-c2"}])
        c = self.consumers()
        self.assertEqual(len(self.records_for(c, cc)), 1)
        self.assertEqual(len(self.activity_for(c, cc)), 1)
        rec = self.records_for(c, cc)[0]
        self.assertEqual(rec["knowledge"]["fields"]["stage"], {"current": "applied", "label": "interpreted",
                                                               "received": "offer"})
        self.assertEqual(c["entities"]["application_%s" % cc]["subtitle"], "applied")

    def test_revoke_restores_every_consumer(self):
        a = self.apps[ORG_A]
        before = self.consumers()
        r = self.correct("confirm", [{"kind": "field", "ref": a, "field": "company", "value": CONFIRMED_ORG}], n=1)
        self.correct("revoke", [{"kind": "correction", "ref": r["correction_id"]}], n=2)
        after = self.consumers()

        def stable(c):
            recs = [dict(x, knowledge=dict(x["knowledge"], revision=None)) for x in c["records"]]
            acts = [dict(x, knowledge=dict(x["knowledge"], revision=None)) for x in c["activity"]]
            apps = {k: dict(v, correction=dict(v["correction"], revision=None)) for k, v in c["applications"].items()}
            return recs, acts, apps, c["entities"], c["relationships"]
        self.assertEqual(stable(after), stable(before))

    def test_overview_rows_are_received_records(self):
        c = self.consumers()
        self.assertTrue(c["overview"]["recent_activity"])
        self.assertEqual({r["knowledge"] for r in c["overview"]["recent_activity"]}, {"received"})

    def test_entity_detail_follows_the_same_rule(self):
        a = self.apps[ORG_A]
        self.correct("confirm", [{"kind": "field", "ref": a, "field": "company", "value": CONFIRMED_ORG}])
        detail = app.memory_entity("company_1")
        self.assertEqual({r["kind"] for r in detail["relationships"]}, {"named in message", "works at"})
        self.assertNotIn("application_%s" % a,
                         [x["id"] for x in detail["related_entities"] if x["type"] == "application"
                          and any(r["kind"] == "at" for r in detail["relationships"])])

    def test_world_model_keeps_the_history_and_the_owner_assertion(self):
        a = self.apps[ORG_A]
        self.correct("confirm", [{"kind": "field", "ref": a, "field": "company", "value": CONFIRMED_ORG}])
        b = self.beliefs(a)["company"]
        self.assertEqual((b["epistemic_state"], json.loads(b["value_json"])), ("USER_ASSERTED", CONFIRMED_ORG))
        values = [json.loads(v) for (v,) in self.rows(
            "SELECT value_json FROM world_belief_evidence WHERE belief_key = ? ORDER BY id",
            "career.application:%s:company" % a)]
        self.assertIn(ORG_A, values)
        self.assertEqual(values[-1], CONFIRMED_ORG)


class Generalisation(Base):
    """The rule depends on labels, not on names: a second application confirmed to an organisation another application
    already uses still gets no edge to it (the CRM entity belongs to the other application's messages)."""

    def test_confirmed_value_equal_to_another_crm_organisation_draws_no_edge(self):
        apps = self.fixture()
        a, cc = apps[ORG_A], apps[ORG_C]
        self.correct("confirm", [{"kind": "field", "ref": a, "field": "company", "value": ORG_C}])
        ents = app.memory_entities()
        rels = {r["id"]: r for r in ents["relationships"]}
        self.assertEqual(rels["rel_ac_%s" % a]["kind"], "named in message")
        self.assertEqual(rels["rel_ac_%s" % cc]["kind"], "at")
        self.assertEqual(len([r for r in ents["relationships"] if r["kind"] == "at"]), 2)


if __name__ == "__main__":
    unittest.main()
