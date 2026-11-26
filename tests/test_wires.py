import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

from wireroute import wire
from wireroute.journal import apply, audit
from wireroute.storage import InputError, open_store

from support import FRAME, Desk, event, single


class WireAndPlacementTest(Desk, unittest.TestCase):
    def test_direct_intersection_and_typed_wire_frames(self):
        result = self.preview("direct", wires=["folio1", "relay2"])["route"]
        self.assertEqual(result["wire"], "folio1")
        self.assertEqual(result["request"]["edges"], [])
        self.assertEqual(result["outbound"], FRAME)
        relay = self.preview("relay", wires=["relay2"])["route"]
        self.assertEqual(relay["outbound"], {"j": "coast", "l": "winter", "m": 1, "r": "7"})
        with self.assertRaisesRegex(InputError, "revision"):
            self.preview("bad-int", frame=dict(FRAME, rev=True))
        with self.assertRaisesRegex(InputError, "unknown wire"):
            self.preview("bad-field", frame=dict(FRAME, debug=True))

    def test_codec_and_transform_definitions_are_immutable(self):
        codec = {"job": ["job", "text"]}
        self.assertEqual(self.do("replace", "wire", "codec", codec="folio1", request=codec,
                                 reply=codec)["status"], "codec_immutable")
        args = {"transform": "folio-relay", "origin": "folio1", "target": "relay2", "direction": "request",
                "cost": 1, "keeps": ["job"], "scopes": ["museum"]}
        self.assertEqual(self.do("replace-edge", "wire", "transform", **args)["status"], "transform_immutable")
        with self.assertRaisesRegex(InputError, "both codecs"):
            self.do("invent", "wire", "transform", **(args | {"keeps": ["receipt"]}))
        self.assertEqual(self.preview("stable", wires=["relay2"])["route"]["request"]["cost"], 2)

    def test_lossless_path_precedes_cheaper_projection(self):
        self.do("cheap", "wire", "transform", transform="cheap-loss", origin="folio1", target="relay2",
                direction="request", cost=1, keeps=["job", "layer", "revision"], scopes=["museum"])
        result = self.preview("plan", "projected", ["relay2"])["route"]
        self.assertEqual(result["request"]["edges"], ["folio-relay"])
        self.assertEqual(result["dropped"], [])
        self.assertEqual(self.preview("press", "projected")["route"]["dropped"], ["watermark"])

    def test_scope_applies_to_each_transform_direction(self):
        self.grant("oth-scope", "restricted", scope="internal")
        self.assertEqual(self.preview("wrong-scope", "restricted", ["relay2"])["status"], "empty_intersection")
        self.assertEqual(self.preview("direct", "restricted", ["folio1"])["status"], "intersection")
        self.assertEqual(self.preview("allowed", "strict", ["relay2"])["status"], "intersection")

    def test_reply_must_satisfy_its_independent_obligations(self):
        self.grant("need-tiling", "tiling", need_reply=["job", "receipt", "revision", "tiled"])
        frame = dict(FRAME)
        frame.pop("watermark")
        self.assertEqual(self.preview("bad-return", "tiling", frame=frame)["status"], "empty_intersection")
        valid = self.preview("good-return", "tiling", ["relay2"], frame=frame)["route"]
        self.assertIn("tiled", valid["reply"]["fields"])

    def test_projection_requires_independent_approvals(self):
        self.assertEqual(self.grant("bad-caller", "bad-caller", caller_approval="steward")["status"], "agreement_denied")
        self.assertEqual(self.grant("bad-curator", "bad-curator", omit=["watermark"], curator="reader",
                                    curator_approval="reader")["status"], "projection_denied")
        self.assertEqual(self.grant("missing-curator", "missing", omit=["watermark"])["status"], "projection_denied")
        with self.assertRaisesRegex(InputError, "cannot waive"):
            self.grant("bad-core", "bad-core", omit=["job"], curator="archivist", curator_approval="archivist")

    def test_same_message_authorized_projection_can_route_when_lossless_cannot(self):
        self.bind()
        strict = self.bind("second", "second", "strict")
        self.assertEqual(strict["rejected"], {"east-folio": "no_capacity", "secret-folio": "outside_scope_or_locality",
                                             "west-press": "empty_intersection"})
        alternate = self.bind("projected-b", "second", "projected")
        self.assertEqual(alternate["route"]["endpoint"], "west-press")
        plan = alternate["route"]["plan"]
        self.assertEqual(plan["request"]["edges"], ["folio-relay", "relay-press"])
        self.assertEqual(plan["reply"]["edges"], ["press-relay", "relay-folio"])
        self.assertEqual(plan["outbound"], {"key": "coast", "sheet": "winter", "number": 7})
        self.reopen()
        reply = self.do("reply", "resolver", "confirm", binding="second", current_ticket="projected-b",
                        challenge=alternate["route"]["challenge"], frame={"key": "coast", "number": 7, "mark": "west-ok"})
        self.assertEqual(reply, {"status": "confirmed", "reply": {"job": "coast", "rev": 7, "receipt": "west-ok"}})
        view = self.delta("view", 1, "second")["changes"][0]["after"]
        self.assertEqual(view["active"]["dropped"], ["watermark"])
        self.assertTrue(audit(self.db)["verified"])

    def test_placement_prefers_local_but_capacity_and_scope_are_hard_constraints(self):
        self.endpoint(zone="west", capacity=7)
        result = self.do("placement", "placement", "check", agreement="strict", origin="folio1",
                         frame=FRAME, zone="east", units=1)
        self.assertEqual(result["candidate"]["endpoint"], "east-folio")
        self.assertEqual(result["rejected"]["secret-folio"], "outside_scope_or_locality")
        larger = self.bind(units=2)
        self.assertEqual(larger["route"]["endpoint"], "east-relay")
        self.grant("local-grant", "local", local_only=True)
        self.assertEqual(self.bind("local", "local", "local", units=2)["status"], "no_route")

    def test_endpoint_generation_does_not_evade_occupied_capacity(self):
        self.bind()
        self.assertEqual(self.endpoint("stale", "east-folio", generation=3)["expected"], 2)
        self.assertEqual(self.endpoint("wrong-service", "east-folio", generation=2, service="engrave")["status"],
                         "endpoint_identity_conflict")
        self.assertEqual(self.endpoint("current", "east-folio", generation=2, capacity=1)["occupied"], 1)
        self.assertEqual(self.bind("new", "new")["rejected"]["east-folio"], "no_capacity")
        self.assertEqual(self.delta("view", 1)["changes"][0]["after"]["active"]["compatibility"], "generation_changed")

    def test_parallel_claims_cannot_overbook_the_same_endpoint(self):
        start = Barrier(3)

        def attempt(i):
            with closing(open_store(self.path)) as db:
                start.wait(timeout=8)
                return single(db, f"sim-{i}", "resolver", "bind", agreement="strict", binding=f"sim-{i}",
                              origin="folio1", frame=FRAME, zone="east", units=1)

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(attempt, range(3)))
        self.assertEqual(sum(r["status"] == "bound" for r in results), 1)
        self.assertEqual(self.occupancy("east-folio"), 1)
        self.assertTrue(audit(self.db)["verified"])

    def test_batch_validation_is_atomic(self):
        first = event("accepted-earlier", "placement", "endpoint", endpoint="separate", generation=1,
                      service="render", zone="east", wires=["folio1"], scopes=["museum"], capacity=1)
        bad = event("invalid-next", "resolver", "bind", binding="partial")
        with self.assertRaises(InputError):
            apply(self.db, json.dumps([first, bad]))
        self.assertIsNone(self.db.execute("SELECT * FROM endpoints WHERE endpoint='separate'").fetchone())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM batches").fetchone()[0], 1)
        with self.assertRaisesRegex(InputError, "cannot be rewritten"):
            self.do("east", "wire", "preview", agreement="strict", origin="folio1", frame=FRAME, wires=["folio1"])
        with self.assertRaisesRegex(InputError, "duplicate JSON"):
            apply(self.db, '[{"id":"x","id":"y"}]')

    def test_bounded_path_can_use_a_more_expensive_shorter_prefix(self):
        def edge(uid, target, cost):
            return {"id": uid, "target": target, "cost": cost, "keeps": '["job"]'}
        graph = {"a": [edge("direct", "b", 4), edge("detour", "x", 1)],
                 "x": [edge("x-b", "b", 1)], "b": [edge("end", "c", 1)]}
        self.assertEqual(wire.shortest(graph, "a", "c", {"job"}, {"job"}, 2)["edges"], ["direct", "end"])
        self.assertEqual(wire.shortest(graph, "a", "c", {"job"}, {"job"}, 3)["edges"], ["detour", "x-b", "end"])


class ResolverTest(Desk, unittest.TestCase):
    def test_handover_bad_reply_then_durable_atomic_promotion(self):
        offer = self.two_tickets()
        self.assertEqual(offer["route"]["plan"]["outbound"]["r"], "7")
        self.assertEqual(self.occupancy("east-folio"), 1)
        self.assertEqual(self.occupancy("east-relay"), 1)
        self.reopen()
        self.assertEqual(self.promote("wrong-key", offer, challenge="wrong")["status"], "challenge_mismatch")
        self.assertEqual(self.promote("missing", offer, {"j": "coast", "r": "7"})["status"], "wire_reply_incomplete")
        self.assertEqual(self.promote("invalid", offer, {"j": "coast", "r": 7, "s": "receipt"})["status"], "wire_reply_invalid")
        self.assertEqual(self.promote("wrong", offer, {"j": "bay", "r": "7", "s": "receipt"})["status"], "misbound_reply")
        self.assertEqual(self.delta("still-offered", 2)["changes"], [])
        self.assertEqual(self.bind("blocked", "blocked")["status"], "no_route")
        result = self.promote("good-reply", offer, {"j": "coast", "r": "7", "s": "plate-ok", "t": 1})
        self.assertEqual(result["reply"], {"job": "coast", "rev": 7, "receipt": "plate-ok", "tiles": True})
        self.assertEqual(result["status"], "handover_committed")
        self.assertEqual(self.occupancy("east-folio"), 0)
        self.assertEqual(self.occupancy("east-relay"), 1)
        changes = self.delta("since-offer", 2)["changes"]
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["before"]["active"]["ticket"], "bound")
        self.assertEqual(changes[0]["after"]["active"]["ticket"], "offer")
        self.assertIsNone(changes[0]["after"]["shadow"])
        self.assertEqual(self.bind("new", "second")["route"]["endpoint"], "east-folio")
        self.assertTrue(audit(self.db)["verified"])

    def test_endpoint_change_stales_shadow_then_cancel_and_reoffer(self):
        original = self.two_tickets()
        self.endpoint("new-generation", generation=2)
        self.reopen()
        self.assertEqual(self.promote("stale", original)["status"], "endpoint_generation_changed")
        changed = self.delta("changed", 2)["changes"][0]
        self.assertEqual(changed["after"]["shadow"]["compatibility"], "generation_changed")
        self.assertEqual(changed["after"]["active"]["ticket"], "bound")
        self.assertEqual(self.offer("same")["status"], "already_offered")
        released = self.do("try-release", "resolver", "release", binding="coast", expected_active="bound")
        self.assertEqual(released["status"], "cancel_shadow_first")
        self.assertEqual(self.do("stale-cancel", "resolver", "cancel", binding="coast", shadow="fake")["status"],
                         "stale_handover")
        self.assertEqual(self.occupancy("east-relay"), 1)
        cancelled = self.do("withdraw", "resolver", "cancel", binding="coast", shadow="offer")
        self.assertEqual(cancelled["active"], "bound")
        self.assertEqual(self.occupancy("east-relay"), 0)
        new = self.offer("reoffer")
        self.assertEqual(new["route"]["generation"], 2)
        self.assertEqual(self.promote("replayed-ack", original)["status"], "stale_handover")
        self.assertEqual(self.promote("finish", new)["active"], "reoffer")
        self.assertTrue(audit(self.db)["verified"])

    def test_unavailable_handover_keeps_assignment_and_does_not_emit_delta(self):
        self.bind()
        outcome = self.offer()
        self.assertEqual(outcome["status"], "handover_blocked")
        self.assertEqual(outcome["rejected"]["east-folio"], "already_active")
        self.assertEqual(self.delta("view", 1)["changes"], [])
        self.assertEqual(self.occupancy("east-folio"), 1)

    def test_receipt_is_stable_and_contradictory_reply_is_refused(self):
        result = self.bind()
        kwargs = {"binding": "coast", "current_ticket": "bound", "challenge": result["route"]["challenge"]}
        frame = {"job": "coast", "rev": 7, "receipt": "first"}
        first = self.do("good", "resolver", "confirm", frame=frame, **kwargs)
        self.assertEqual(first["status"], "confirmed")
        self.assertEqual(self.do("same", "resolver", "confirm", frame=frame, **kwargs), first)
        self.assertEqual(self.do("contradiction", "resolver", "confirm", frame=dict(frame, receipt="second"),
                                 **kwargs)["status"], "contradictory_reply")
        self.assertEqual(len(self.delta("stable")["changes"]), 2)

    def test_incremental_view_ignores_unrelated_change_and_keeps_withdrawal(self):
        self.bind()
        self.endpoint("unrelated", endpoint="north-relay", zone="north")
        self.assertEqual(self.delta("unchanged", 1)["changes"], [])
        self.assertEqual(self.delta("future", 3)["status"], "unknown_revision")
        self.assertEqual(self.do("release", "resolver", "release", binding="coast", expected_active="bound")["status"],
                         "released")
        final = self.delta("removed", 1)["changes"]
        self.assertEqual([x["revision"] for x in final], [2])
        self.assertEqual(final[0]["after"], {"active": None, "shadow": None, "status": "withdrawn"})
        self.assertEqual(self.bind("consume-freed", "new")["route"]["endpoint"], "east-folio")
        self.assertTrue(audit(self.db)["verified"])

    def test_demo_raw_replay_and_tampered_projection(self):
        self.fixture("02-placement.json")
        result = self.fixture("03-handover-reply.json")
        self.assertEqual([r["status"] for r in result], ["misbound_reply", "handover_committed", "delta", "released"])
        self.assertEqual(audit(self.db), {"verified": True, "events": 24, "batches": 3, "mismatches": []})
        self.assertEqual(self.fixture("03-handover-reply.json"), result)
        self.assertTrue(audit(self.db)["verified"])
        self.db.execute("DELETE FROM view_changes WHERE binding='coast' AND revision=2")
        self.assertEqual(audit(self.db)["mismatches"], ["view_changes"])

    def test_historical_decision_tampering_is_detected_before_projection_comparison(self):
        self.fixture("02-placement.json")
        self.db.execute("UPDATE batches SET outputs='[]' WHERE sequence=2")
        self.assertEqual(audit(self.db), {"verified": False, "decision_drift_in_batch": 2})


if __name__ == "__main__":
    unittest.main()
