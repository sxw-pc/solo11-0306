import json
import unittest

from wireroute import wire
from wireroute.journal import apply, audit
from wireroute.storage import InputError, get

from support import FRAME, Desk, event


EDITOR = "atlas-editor"
STEWARD = "press-owner"
DESK_POST = "desk-relay"
CURATOR = "collections"
PROOF_SCOPE = "proofread"


def delegate_event(db, uid, action, **args):
    return apply(db, json.dumps([event(uid, "delegate", action, **args)]))[0]


class ReplyDelegateTest(Desk, unittest.TestCase):
    def setUp(self):
        super().setUp()
        # The issuer's own codec: the machine answer still carries the separate
        # proofreading field "tiled", while the fixed return to folio1 drops it.
        self.do("stamp-codec", "wire", "codec", codec="stamp1",
                request={"job": ["task", "text"], "layer": ["sheet", "text"],
                         "revision": ["ver", "int"], "watermark": ["wm", "bool"]},
                reply={"job": ["task", "text"], "revision": ["ver", "int"],
                       "receipt": ["ack", "text"], "tiled": ["tiles", "bool"]})
        self.do("edge-folio-stamp", "wire", "transform", transform="folio-stamp", origin="folio1",
                target="stamp1", direction="request", cost=1,
                keeps=["job", "layer", "revision", "watermark"], scopes=["museum"])
        # Fixed first return edge: only the three correlation fields survive.
        self.do("edge-stamp-folio", "wire", "transform", transform="stamp-folio", origin="stamp1",
                target="folio1", direction="reply", cost=2,
                keeps=["job", "revision", "receipt"], scopes=["museum"])
        # New-version receiving desk edge preserves the raw machine semantics.
        # It lives in a separate proofreading scope so editor-return edges can
        # never reach the desk's extra fields.
        self.do("edge-stamp-relay", "wire", "transform", transform="stamp-relay", origin="stamp1",
                target="relay2", direction="reply", cost=1,
                keeps=["job", "revision", "receipt", "tiled"], scopes=[PROOF_SCOPE])
        self.do("stamp-endpoint", "placement", "endpoint", endpoint="east-stamp", generation=1,
                service="render", zone="east", wires=["stamp1"],
                scopes=["museum", PROOF_SCOPE], capacity=3)
        # Occupy the folio-only endpoint so the test plates bind to the issuer codec.
        filler = self.do("fill-east-folio", "resolver", "bind", binding="filler", agreement="strict",
                         origin="folio1", frame=FRAME, zone="east", units=1)
        self.assertEqual(filler["route"]["endpoint"], "east-folio")

    def issue(self, uid, binding, job, tiled=None, receipt=None, agreement="strict"):
        frame = {"job": job, "layer": "winter", "rev": 7, "watermark": True}
        bound = self.do(f"{uid}-bind", "resolver", "bind", binding=binding, agreement=agreement,
                        origin="folio1", frame=frame, zone="east", units=1)
        self.assertEqual(bound["status"], "bound")
        self.assertEqual(bound["route"]["endpoint"], "east-stamp")
        self.assertEqual(bound["route"]["plan"]["wire"], "stamp1")
        raw = {"task": job, "ver": 7, "ack": receipt or f"{job}-receipt"}
        if tiled is not None:
            raw["tiles"] = tiled
        confirmed = self.do(f"{uid}-confirm", "resolver", "confirm", binding=binding,
                            current_ticket=bound["route"]["ticket"],
                            challenge=bound["route"]["challenge"], frame=raw)
        self.assertEqual(confirmed["status"], "confirmed")
        return bound, confirmed, raw

    def delegate(self, uid, action, **args):
        return delegate_event(self.db, uid, action, **args)

    def entrust_receipt(self, uid, delegation, binding, wire_desk="relay2", **overrides):
        args = {"delegation": delegation, "binding": binding, "desk_codec": wire_desk,
                "scope": PROOF_SCOPE, "editor_approval": EDITOR, "desk_approval": DESK_POST}
        args.update(overrides)
        return delegate_event(self.db, uid, "receipt", **args)

    def entrust_proof(self, uid, delegation, binding, wire_desk="relay2", **overrides):
        args = {"delegation": delegation, "binding": binding, "desk_codec": wire_desk,
                "scope": PROOF_SCOPE, "fields": ["tiled"],
                "steward_approval": STEWARD, "curator_approval": CURATOR}
        args.update(overrides)
        return delegate_event(self.db, uid, "proof", **args)

    def stored_confirmation(self, ticket):
        row = get(self.db, "SELECT raw,reply FROM confirmations WHERE ticket=?", ticket)
        return json.loads(row["raw"]), json.loads(row["reply"])

    def test_two_delegation_documents_respect_their_authorization_chains(self):
        bound, confirmed, raw = self.issue("coast", "plate-coast", "coast", tiled=True, receipt="coast-ack")
        ticket = bound["route"]["ticket"]
        # Fixed return to the old editor carries exactly job, revision, receipt.
        self.assertEqual(confirmed["reply"], {"job": "coast", "rev": 7, "receipt": "coast-ack"})
        stored_raw, stored_reply = self.stored_confirmation(ticket)
        self.assertEqual(stored_raw, raw)
        reservations_before = self.db.execute("SELECT COUNT(*) FROM reservations").fetchone()[0]

        # Editor + receiving post approve the read-only receipt pickup.
        receipt_reg = self.entrust_receipt("recv-entrust", "recv-coast", "plate-coast")
        self.assertEqual(receipt_reg, {"status": "receipt_delegation_registered", "delegation": "recv-coast",
                                       "fields": ["job", "receipt", "revision"]})
        receipt_doc = self.delegate("recv-collect", "collect", delegation="recv-coast")
        self.assertEqual(receipt_doc["frame"], {"j": "coast", "r": "7", "s": "coast-ack"})
        self.assertEqual(receipt_doc["fields"], ["job", "receipt", "revision"])
        # The receiving desk can actually decode the document under its own codec,
        # and it sees only the semantics already handed to the editor.
        decoded_receipt = wire.decode(wire.schemas(self.db)["reply"]["relay2"], receipt_doc["frame"])
        self.assertEqual(set(decoded_receipt), {"job", "revision", "receipt"})
        self.assertNotIn("t", receipt_doc["frame"])
        self.assertNotIn("tiled", decoded_receipt)

        # Steward + curator independently approve the separate proofreading field.
        proof_reg = self.entrust_proof("proof-entrust", "proof-coast", "plate-coast")
        self.assertEqual(proof_reg, {"status": "proof_delegation_registered", "delegation": "proof-coast",
                                     "fields": ["tiled"]})
        proof_doc = self.delegate("proof-collect", "collect", delegation="proof-coast")
        # Exact tiled value from the original machine answer, plus correlation fields.
        self.assertEqual(proof_doc["frame"], {"j": "coast", "r": "7", "t": 1})
        self.assertEqual(proof_doc["fields"], ["job", "revision", "tiled"])
        decoded_proof = wire.decode(wire.schemas(self.db)["reply"]["relay2"], proof_doc["frame"])
        self.assertEqual(decoded_proof["tiled"], True)
        # Correlation lets the second document splice onto the first one.
        self.assertEqual(decoded_receipt["job"], decoded_proof["job"])
        self.assertEqual(decoded_receipt["revision"], decoded_proof["revision"])

        # Delegation reopens nothing: original confirmation, placement and tickets are untouched.
        self.assertEqual(self.stored_confirmation(ticket), (raw, confirmed["reply"]))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM reservations").fetchone()[0],
                         reservations_before)
        self.assertEqual(self.occupancy("east-stamp"), 1)
        self.assertEqual(get(self.db, "SELECT active,released FROM bindings WHERE id='plate-coast'")["active"],
                         ticket)

    def test_shorter_return_edge_added_later_cannot_rewrite_issued_documents(self):
        bound, _, _ = self.issue("coast", "plate-coast", "coast", tiled=True)
        self.entrust_proof("proof-entrust", "proof-coast", "plate-coast")
        first = self.delegate("proof-collect", "collect", delegation="proof-coast")
        self.assertEqual(first["frame"], {"j": "coast", "r": "7", "t": 1})
        # A legal but shorter-field return edge is added after the proof document exists.
        self.do("edge-short", "wire", "transform", transform="stamp-relay-short", origin="stamp1",
                target="relay2", direction="reply", cost=1,
                keeps=["job", "revision", "receipt"], scopes=[PROOF_SCOPE])
        # A fresh search that demands the proof field still resolves (the short edge
        # cannot carry tiled), and deterministic tie-breaking keeps the original edge
        # for the three-field route. The stored document is what actually pins the output.
        graph = wire.edges(self.db, PROOF_SCOPE)["reply"]
        still_tiled = wire.shortest(graph, "stamp1", "relay2",
                                    wire.schemas(self.db)["reply"]["stamp1"].keys(),
                                    {"job", "revision", "receipt", "tiled"})
        self.assertEqual(still_tiled["edges"], ["stamp-relay"])
        self.reopen()
        # Replay by the original event id: the original issuance fields and reader are pinned.
        replay = self.delegate("proof-collect", "collect", delegation="proof-coast")
        self.assertEqual(replay, first)
        # Even a brand-new collection event returns the stored original document.
        again = self.delegate("proof-collect-again", "collect", delegation="proof-coast")
        self.assertEqual(again["frame"], {"j": "coast", "r": "7", "t": 1})
        self.assertEqual(again["fields"], ["job", "revision", "tiled"])
        self.assertTrue(audit(self.db)["verified"])

    def test_machine_frame_without_tiled_allows_receipt_but_blocks_proof(self):
        bound, confirmed, raw = self.issue("cove", "plate-cove", "cove")
        self.assertNotIn("tiles", raw)
        receipt_reg = self.entrust_receipt("recv-entrust", "recv-cove", "plate-cove")
        self.assertEqual(receipt_reg["status"], "receipt_delegation_registered")
        receipt_doc = self.delegate("recv-collect", "collect", delegation="recv-cove")
        self.assertEqual(receipt_doc["frame"], {"j": "cove", "r": "7", "s": "cove-receipt"})
        # Registration alone does not inspect the frame; collection must fail on missing evidence.
        self.assertEqual(self.entrust_proof("proof-entrust", "proof-cove", "plate-cove")["status"],
                         "proof_delegation_registered")
        blocked = self.delegate("proof-collect", "collect", delegation="proof-cove")
        self.assertEqual(blocked, {"status": "proof_evidence_absent", "missing": ["tiled"]})
        # A refused proof leaves no durable document behind.
        self.assertIsNone(get(self.db, "SELECT 1 FROM delegation_receipts WHERE delegation='proof-cove'"))
        # The short editor reply cannot be used to guess the absent field back.
        self.assertEqual(set(confirmed["reply"]), {"job", "rev", "receipt"})

    def test_same_revision_different_jobs_cannot_cross_collect(self):
        self.issue("coast", "plate-coast", "coast", tiled=True, receipt="coast-ack")
        self.issue("bay", "plate-bay", "bay", tiled=False, receipt="bay-ack")
        for binding, delegation, prefix in (
                ("plate-coast", "recv-coast", "a-recv"), ("plate-bay", "recv-bay", "b-recv")):
            self.entrust_receipt(prefix, delegation, binding)
        for binding, delegation, prefix in (
                ("plate-coast", "proof-coast", "a-proof"), ("plate-bay", "proof-bay", "b-proof")):
            self.entrust_proof(prefix, delegation, binding)

        coast_receipt = self.delegate("collect-a-recv", "collect", delegation="recv-coast")
        bay_receipt = self.delegate("collect-b-recv", "collect", delegation="recv-bay")
        coast_proof = self.delegate("collect-a-proof", "collect", delegation="proof-coast")
        bay_proof = self.delegate("collect-b-proof", "collect", delegation="proof-bay")
        self.assertEqual(coast_receipt["frame"], {"j": "coast", "r": "7", "s": "coast-ack"})
        self.assertEqual(bay_receipt["frame"], {"j": "bay", "r": "7", "s": "bay-ack"})
        self.assertEqual(coast_proof["frame"], {"j": "coast", "r": "7", "t": 1})
        self.assertEqual(bay_proof["frame"], {"j": "bay", "r": "7", "t": 0})
        # Same revision number, but every document stays pinned to its own plate evidence.
        self.assertNotEqual(coast_proof["frame"], bay_proof["frame"])
        self.assertNotEqual(coast_receipt["frame"], bay_receipt["frame"])

    def test_authorization_and_validity_rules(self):
        # No delegation may be registered against a plate without a confirmation.
        unconfirmed = self.do("bind-open", "resolver", "bind", binding="open-plate", agreement="strict",
                              origin="folio1", frame=FRAME, zone="east", units=1)
        self.assertEqual(unconfirmed["route"]["endpoint"], "east-stamp")
        self.assertEqual(self.entrust_receipt("early", "recv-open", "open-plate")["status"],
                         "plate_unconfirmed")
        self.assertEqual(self.entrust_proof("early-proof", "proof-open", "open-plate")["status"],
                         "plate_unconfirmed")

        self.issue("coast", "plate-coast", "coast", tiled=True)
        # Receipt chain requires the editor's own approval.
        self.assertEqual(self.entrust_receipt(
            "bad-editor", "recv-bad-1", "plate-coast", editor_approval=STEWARD)["status"],
            "delegation_denied")
        # The receiving post must be a role distinct from both existing parties.
        self.assertEqual(self.entrust_receipt(
            "bad-desk", "recv-bad-2", "plate-coast", desk_approval=EDITOR)["status"],
            "delegation_denied")
        self.assertEqual(self.entrust_receipt(
            "desk-as-steward", "recv-bad-3", "plate-coast", desk_approval=STEWARD)["status"],
            "delegation_denied")
        # Proof chain requires the steward and an independent curator.
        self.assertEqual(self.entrust_proof(
            "bad-steward", "proof-bad-1", "plate-coast", steward_approval=EDITOR)["status"],
            "delegation_denied")
        self.assertEqual(self.entrust_proof(
            "bad-curator", "proof-bad-2", "plate-coast", curator_approval=STEWARD)["status"],
            "delegation_denied")
        # A proof field must live on both codecs and stay outside the editor's reply.
        with self.assertRaisesRegex(InputError, "both the machine and the desk codec"):
            self.entrust_proof("unknown-field", "proof-bad-3", "plate-coast", fields=["watermark"])
        with self.assertRaisesRegex(InputError, "separate from the editor reply"):
            self.entrust_proof("shared-field", "proof-bad-4", "plate-coast", fields=["job"])
        # A delegation scope must stay independent from the agreement scope.
        self.assertEqual(self.entrust_receipt(
            "same-scope", "recv-bad-5", "plate-coast", scope="museum")["status"],
            "delegation_scope_conflict")
        # An agreement that names a curator enforces that exact independent party.
        self.grant("curated-grant", "curated", omit=["watermark"], curator=CURATOR,
                   curator_approval=CURATOR, steward=STEWARD, endpoint_approval=STEWARD)
        self.issue("curated", "plate-curated", "curated-job", tiled=True, agreement="curated")
        self.assertEqual(self.entrust_proof(
            "wrong-curator", "proof-bad-6", "plate-curated", curator_approval="someone-else")["status"],
            "delegation_denied")
        self.assertEqual(self.entrust_proof(
            "right-curator", "proof-ok-curated", "plate-curated")["status"],
            "proof_delegation_registered")
        # Unknown delegation and duplicate registration rules.
        with self.assertRaisesRegex(InputError, "delegations: unknown"):
            self.delegate("ghost", "collect", delegation="ghost")
        self.entrust_receipt("once", "recv-once", "plate-coast")
        self.assertEqual(self.entrust_receipt("twice", "recv-once", "plate-coast")["status"],
                         "delegation_immutable")

    def test_delegation_without_a_scoped_return_edge_is_unroutable(self):
        self.issue("coast", "plate-coast", "coast", tiled=True)
        # folio1 has an edge from stamp1 only in the museum scope; the proofread
        # scope has no path to it, so the desk document cannot be produced.
        reg = self.entrust_receipt("recv-entrust", "recv-island", "plate-coast", wire_desk="folio1")
        self.assertEqual(reg["status"], "receipt_delegation_registered")
        self.assertEqual(self.delegate("recv-collect", "collect", delegation="recv-island"),
                         {"status": "delegation_unroutable"})
        # A refused delivery leaves no durable document, and a later registered
        # edge makes the same delegation deliverable.
        self.assertIsNone(get(self.db, "SELECT 1 FROM delegation_receipts WHERE delegation='recv-island'"))
        self.do("edge-island", "wire", "transform", transform="stamp-folio-proof", origin="stamp1",
                target="folio1", direction="reply", cost=1,
                keeps=["job", "revision", "receipt"], scopes=[PROOF_SCOPE])
        delivered = self.delegate("recv-collect-2", "collect", delegation="recv-island")
        self.assertEqual(delivered["status"], "receipt_delivered")
        self.assertEqual(set(delivered["frame"]), {"job", "rev", "receipt"})

    def test_independent_audit_replays_all_three_return_products(self):
        bound, confirmed, raw = self.issue("coast", "plate-coast", "coast", tiled=True, receipt="coast-ack")
        ticket = bound["route"]["ticket"]
        self.entrust_receipt("recv-entrust", "recv-coast", "plate-coast")
        self.entrust_proof("proof-entrust", "proof-coast", "plate-coast")
        self.delegate("recv-collect", "collect", delegation="recv-coast")
        self.delegate("proof-collect", "collect", delegation="proof-coast")

        result = audit(self.db)
        self.assertTrue(result["verified"], result)

        # Product 1: the original editor confirmation, decodable under folio1.
        stored_raw, stored_reply = self.stored_confirmation(ticket)
        editor_view = wire.decode(wire.schemas(self.db)["reply"]["folio1"], stored_reply)
        self.assertEqual(stored_raw, raw)
        self.assertEqual(set(editor_view), {"job", "revision", "receipt"})
        self.assertEqual(editor_view["receipt"], "coast-ack")

        # Product 2: the read-only receipt document for the relay2 desk.
        receipt_document = json.loads(
            get(self.db, "SELECT document FROM delegation_receipts WHERE delegation='recv-coast'")["document"])
        receipt_view = wire.decode(wire.schemas(self.db)["reply"]["relay2"], receipt_document)
        self.assertEqual(set(receipt_view), {"job", "revision", "receipt"})

        # Product 3: the proof document with the exact machine-side tiled evidence.
        proof_document = json.loads(
            get(self.db, "SELECT document FROM delegation_receipts WHERE delegation='proof-coast'")["document"])
        proof_view = wire.decode(wire.schemas(self.db)["reply"]["relay2"], proof_document)
        self.assertEqual(proof_view["tiled"], raw["tiles"])
        self.assertEqual(set(proof_view), {"job", "revision", "tiled"})


if __name__ == "__main__":
    unittest.main()
