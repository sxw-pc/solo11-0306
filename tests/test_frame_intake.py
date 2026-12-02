"""Offline frame intake: codec-less recovered plate requests.

The recovered folio frame uses two text keys ``x``/``y`` plus a legal ``rev``:
one registered folio version reads ``x`` as job and ``y`` as layer, the other
swaps them.  Without independent confirmation the intake must stay pending and
never pick the first candidate in id order.  Sender-bound evidence admits the
original semantics; independent archive-administrator plus content-owner
approvals admit a explicitly-distinct derived request.  Both imported requests
must be consumable by ``placement check`` with different actual job/layer
identities in the real outbound frame, remain pinned after later schemas or
evidence appear, and replay through the journal.
"""

import json
import unittest

from wireroute import intake, wire
from wireroute.journal import apply, audit
from wireroute.storage import InputError

from support import Desk, event


RAW = {"x": "coast", "y": "winter", "rev": 7}
RAW_NEW = {"x": "delta", "y": "echo", "rev": 9}
RAW_DRAFT = {"x": "maple", "y": "cedar", "rev": 3}

FX_JOB = "folio-x-job"          # x -> job,    y -> layer
FX_LAYER = "folio-x-layer"      # x -> layer,  y -> job
FX_JOB_V2 = "folio-x-job-v2"    # legal same-shape re-registration of FX_JOB
FX_DECIMAL = "folio-x-decimal"  # rev declared as canonical decimal string
DOCK = "plate-dock"             # downstream endpoint wire vocabulary
AGREEMENT = "intake-dual"
ENDPOINT = "dock-plate"

JOB_SCHEMA = {
    "job": ["x", "text"], "layer": ["y", "text"], "revision": ["rev", "int"],
}
JOB_REPLY = {
    "job": ["rj", "text"], "revision": ["rrev", "int"], "receipt": ["rrc", "text"],
}
LAYER_SCHEMA = {
    "job": ["y", "text"], "layer": ["x", "text"], "revision": ["rev", "int"],
}
LAYER_REPLY = {
    "job": ["yj", "text"], "revision": ["yrev", "int"], "receipt": ["yrc", "text"],
}
DOCK_REQUEST = {
    "job": ["pjob", "text"], "layer": ["player", "text"], "revision": ["prev", "int"],
}
DOCK_REPLY = {
    "job": ["pjob", "text"], "revision": ["prev", "int"], "receipt": ["prec", "text"],
}
DECIMAL_SCHEMA = {
    "job": ["x", "text"], "layer": ["y", "text"], "revision": ["rev", "decimal"],
}
DECIMAL_REPLY = {
    "job": ["dj", "text"], "revision": ["drev", "decimal"], "receipt": ["drc", "text"],
}
V2_SCHEMA = {
    "job": ["x", "text"], "layer": ["y", "text"], "revision": ["rev", "int"],
}
V2_REPLY = {
    "job": ["qjob", "text"], "revision": ["qrev", "int"], "receipt": ["qrc", "text"],
}


class FrameIntakeTest(Desk, unittest.TestCase):
    def register_pair(self):
        self.assertEqual(self.do("codec-x-job", "wire", "codec", codec=FX_JOB,
                                 request=JOB_SCHEMA, reply=JOB_REPLY)["status"],
                         "codec_registered")
        self.assertEqual(self.do("codec-x-layer", "wire", "codec", codec=FX_LAYER,
                                 request=LAYER_SCHEMA, reply=LAYER_REPLY)["status"],
                         "codec_registered")

    def register_decimal_codec(self):
        self.assertEqual(self.do("codec-x-decimal", "wire", "codec", codec=FX_DECIMAL,
                                request=DECIMAL_SCHEMA, reply=DECIMAL_REPLY)["status"],
                         "codec_registered")

    def register_dock_world(self):
        """Pair codecs, a translated downstream codec, paths, agreement, endpoint."""
        self.register_pair()
        self.assertEqual(self.do("codec-dock", "wire", "codec", codec=DOCK,
                                request=DOCK_REQUEST, reply=DOCK_REPLY)["status"],
                         "codec_registered")
        for uid, transform, origin in (
                ("edge-xj-dock", "xj-to-dock", FX_JOB),
                ("edge-xl-dock", "xl-to-dock", FX_LAYER)):
            self.assertEqual(self.do(uid, "wire", "transform", transform=transform,
                                     origin=origin, target=DOCK, direction="request",
                                     cost=1, keeps=["job", "layer", "revision"],
                                     scopes=["museum"])["status"], "transform_registered")
        for uid, transform, target in (
                ("edge-dock-xj", "dock-to-xj", FX_JOB),
                ("edge-dock-xl", "dock-to-xl", FX_LAYER)):
            self.assertEqual(self.do(uid, "wire", "transform", transform=transform,
                                     origin=DOCK, target=target, direction="reply", cost=1,
                                     keeps=["job", "revision", "receipt"],
                                     scopes=["museum"])["status"], "transform_registered")
        granted = self.do("grant-intake-dual", "wire", "grant", agreement=AGREEMENT,
                          client="editor-coast", service="render", steward="press-steward",
                          scope="museum", origins=[FX_JOB, FX_LAYER],
                          need_reply=["job", "revision", "receipt"], local_only=False,
                          endpoint_approval="press-steward", caller_approval="editor-coast")
        self.assertEqual(granted["status"], "agreement_granted")
        published = self.do("endpoint-dock", "placement", "endpoint", endpoint=ENDPOINT,
                           generation=1, service="render", zone="east", wires=[DOCK],
                           scopes=["museum"], capacity=4)
        self.assertEqual(published["status"], "endpoint_published")

    def place_imported(self, uid, request):
        return self.do(uid, "placement", "check", agreement=AGREEMENT,
                        origin=request["origin"], frame=request["frame"],
                        zone="east", units=1)

    def assert_outbound_identities(self, check, job, layer, revision=7):
        self.assertEqual(check["status"], "placement_available", check)
        candidate = check["candidate"]
        self.assertEqual(candidate["endpoint"], ENDPOINT)
        # The semantic identity seen by the origin codec's own decode.
        self.assertEqual(candidate["decoded"]["job"], job)
        self.assertEqual(candidate["decoded"]["layer"], layer)
        # The actual wire frame on the outbound journey, read with the selected
        # endpoint codec's vocabulary (not just the planned semantic message).
        outbound = candidate["plan"]["outbound"]
        self.assertEqual(outbound, {"pjob": job, "player": layer, "prev": revision})
        decoded_at_endpoint = wire.decode(wire.schemas(self.db)["request"][DOCK], outbound)
        self.assertEqual((decoded_at_endpoint["job"], decoded_at_endpoint["layer"]),
                         (job, layer))
        return candidate

    # ------------------------------------------------------------------ #
    def test_ambiguous_frame_without_confirmation_stays_pending(self):
        self.register_pair()

        schemas = wire.schemas(self.db)["request"]
        # Both legal folio versions decode the raw recovered frame, but assign
        # opposite identities to the two text keys.
        self.assertEqual(wire.decode(schemas[FX_JOB], RAW),
                         {"job": "coast", "layer": "winter", "revision": 7})
        self.assertEqual(wire.decode(schemas[FX_LAYER], RAW),
                         {"job": "winter", "layer": "coast", "revision": 7})

        received = self.do("recv-ambiguous", "intake", "receive",
                           file="cabinet-f1", frame=RAW)
        self.assertEqual(received["status"], "ambiguous")
        self.assertEqual(received["interpretations"], 2)
        self.assertEqual(received["max_interpretations"], 2)
        self.assertEqual({c["codec"] for c in received["candidates"]}, {FX_JOB, FX_LAYER})
        # Stable id ordering places FX_JOB first; the entry must not promote it.
        self.assertEqual(received["candidates"][0]["codec"], FX_JOB)
        self.assertEqual(received["hash"], intake.content_hash(RAW))

        # No confirmed interpretation -> no usable request is issued.
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM frame_requests").fetchone()[0], 0)
        naked_original = self.do("admit-original-naked", "intake", "admit",
                                 request="req-original", file="cabinet-f1", lane="original")
        self.assertEqual(naked_original["status"], "pending_review")
        self.assertIn("missing_sender_evidence", naked_original["blockers"])
        naked_derived = self.do("admit-derived-naked", "intake", "admit",
                                request="req-derived", file="cabinet-f1", lane="derived")
        self.assertEqual(naked_derived["status"], "pending_review")
        self.assertIn("missing_archivist_approval", naked_derived["blockers"])
        self.assertIn("missing_content_owner_approval", naked_derived["blockers"])

        with self.assertRaisesRegex(InputError, "frame_request"):
            self.do("fetch-missing", "intake", "fetch", request="req-original")

        record = self.do("inspect-f1", "intake", "inspect", file="cabinet-f1")
        self.assertEqual(record["file"]["state"], "pending_review")
        self.assertEqual(record["file"]["requests"], [])
        self.assertTrue(audit(self.db)["verified"])

    def test_two_evidenced_interpretations_become_distinct_placeable_requests(self):
        self.register_dock_world()
        received = self.do("recv-main", "intake", "receive",
                           file="cabinet-f1", frame=RAW, draft="cabinet-7")
        self.assertEqual(received["status"], "ambiguous")

        # Independent sender evidence bound to the exact original file certifies
        # the original cabinet semantics: x is job (coast), y is layer (winter).
        sender = self.do("ev-sender-main", "intake", "evidence",
                         evidence="ev-sender-f1", file="cabinet-f1", codec=FX_JOB,
                         role="sender", approver="sender-cabinet-7",
                         approval="sender-cabinet-7", content_hash=intake.content_hash(RAW))
        self.assertEqual(sender["status"], "evidence_recorded")
        self.assertTrue(sender["authority_ok"])

        # The archive administrator independently approves the target-directory
        # semantics (x is layer) ...
        self.do("ev-archivist-main", "intake", "evidence",
                evidence="ev-archivist-f1", file="cabinet-f1", codec=FX_LAYER,
                role="archivist", approver="archivist-ada", approval="archivist-ada")
        # ... before the content owner also approves, the derived lane waits.
        early = self.do("admit-derived-early", "intake", "admit",
                        request="coast-winter-derived", file="cabinet-f1",
                        lane="derived", derived_from="coast-winter-original")
        self.assertEqual(early["status"], "pending_review")
        self.assertIn("missing_content_owner_approval", early["blockers"])

        # The content owner's separate approval completes the dual evidence.
        self.do("ev-owner-main", "intake", "evidence",
                evidence="ev-owner-f1", file="cabinet-f1", codec=FX_LAYER,
                role="content_owner", approver="owner-bob", approval="owner-bob")

        original = self.do("admit-original-main", "intake", "admit",
                           request="coast-winter-original", file="cabinet-f1",
                           lane="original")["request"]
        derived = self.do("admit-derived-main", "intake", "admit",
                           request="coast-winter-derived", file="cabinet-f1",
                           lane="derived", derived_from="coast-winter-original")["request"]

        self.assertEqual(original["lane"], "original")
        self.assertEqual(original["origin"], FX_JOB)
        self.assertEqual(original["frame"], RAW)
        self.assertEqual(original["message"],
                         {"job": "coast", "layer": "winter", "revision": 7})
        self.assertEqual(original["business_key"], {"job": "coast", "revision": 7})
        self.assertIsNone(original["derived_from"])
        self.assertEqual(original["evidence"], ["ev-sender-f1"])

        self.assertEqual(derived["lane"], "derived")
        self.assertEqual(derived["origin"], FX_LAYER)
        self.assertEqual(derived["frame"], RAW)
        self.assertEqual(derived["message"],
                         {"job": "winter", "layer": "coast", "revision": 7})
        self.assertEqual(derived["business_key"], {"job": "winter", "revision": 7})
        # The derived request carries an explicit lineage/identity, not a
        # second row merged under the original business key.
        self.assertEqual(derived["derived_from"], "coast-winter-original")
        self.assertEqual(derived["evidence"], ["ev-archivist-f1", "ev-owner-f1"])
        self.assertNotEqual(original["request_id"], derived["request_id"])

        rows = self.db.execute(
            "SELECT request_id,lane,origin,business_key,derived_from "
            "FROM frame_requests ORDER BY request_id").fetchall()
        self.assertEqual([r["request_id"] for r in rows],
                         ["coast-winter-derived", "coast-winter-original"])
        self.assertEqual(len({r["business_key"] for r in rows}), 2)

        # The requests are fetched back through the journal and handed to the
        # existing placement check, which selects with their actual identity.
        fetched_o = self.do("fetch-original", "intake", "fetch",
                            request="coast-winter-original")["request"]
        fetched_d = self.do("fetch-derived", "intake", "fetch",
                            request="coast-winter-derived")["request"]
        check_o = self.place_imported("check-original", fetched_o)
        check_d = self.place_imported("check-derived", fetched_d)

        candidate_o = self.assert_outbound_identities(check_o, "coast", "winter")
        candidate_d = self.assert_outbound_identities(check_d, "winter", "coast")
        self.assertEqual(candidate_o["plan"]["request"]["edges"], ["xj-to-dock"])
        self.assertEqual(candidate_d["plan"]["request"]["edges"], ["xl-to-dock"])
        # Other published endpoints cannot interpret either origin codec.
        self.assertEqual(check_o["rejected"]["east-folio"], "empty_intersection")
        self.assertEqual(check_o["rejected"]["west-press"], "empty_intersection")
        self.assertEqual(check_o["rejected"]["secret-folio"],
                         "outside_scope_or_locality")

        # Durable across reopening and replayable through the journal.
        self.reopen()
        again = self.do("fetch-after-reopen", "intake", "fetch",
                        request="coast-winter-derived")["request"]
        self.assertEqual(again["origin"], FX_LAYER)
        self.assertEqual(again["message"]["job"], "winter")
        self.assertEqual(again["derived_from"], "coast-winter-original")
        check_after = self.place_imported("check-after-reopen", again)
        self.assert_outbound_identities(check_after, "winter", "coast")
        self.assertTrue(audit(self.db)["verified"])

    def test_original_request_is_pinned_after_candidate_and_evidence_growth(self):
        self.register_dock_world()
        self.do("recv-grow-f1", "intake", "receive", file="cabinet-f1", frame=RAW)
        self.do("ev-grow-s1", "intake", "evidence", evidence="ev-s1",
                file="cabinet-f1", codec=FX_JOB, role="sender",
                approver="sender-cabinet-7", approval="sender-cabinet-7",
                content_hash=intake.content_hash(RAW))
        admitted = self.do("admit-grow-original", "intake", "admit",
                           request="grow-original", file="cabinet-f1",
                           lane="original")
        self.assertEqual(admitted["status"], "request_imported")
        before = self.db.execute(
            "SELECT origin,message,evidence,business_key FROM frame_requests "
            "WHERE request_id='grow-original'").fetchone()
        pinned = (before["origin"], before["message"], before["evidence"],
                  before["business_key"])

        # Legally add a same-shaped schema (new immutable codec id, identical
        # x/y/rev semantics) after the original request was imported.
        self.assertEqual(self.do("codec-x-job-v2", "wire", "codec", codec=FX_JOB_V2,
                                 request=V2_SCHEMA, reply=V2_REPLY)["status"],
                         "codec_registered")

        # Register evidence for a DIFFERENT original file and import it too.
        new_file = self.do("recv-grow-f2", "intake", "receive",
                           file="cabinet-f2", draft="cabinet-draft-07", frame=RAW_NEW)
        self.assertEqual(new_file["status"], "ambiguous")
        self.assertEqual({c["codec"] for c in new_file["candidates"]},
                         {FX_JOB, FX_LAYER, FX_JOB_V2})
        self.assertEqual(new_file["interpretations"], 2)  # V2 repeats FX_JOB meaning
        self.do("ev-grow-s2", "intake", "evidence", evidence="ev-s2",
                file="cabinet-f2", codec=FX_JOB, role="sender",
                approver="sender-cabinet-8", approval="sender-cabinet-8",
                content_hash=intake.content_hash(RAW_NEW))
        f2 = self.do("admit-grow-f2", "intake", "admit",
                     request="grow-f2-original", file="cabinet-f2", lane="original")
        self.assertEqual(f2["status"], "request_imported")
        self.assertEqual(f2["request"]["message"],
                         {"job": "delta", "layer": "echo", "revision": 9})
        check_f2 = self.place_imported("check-f2", f2["request"])
        self.assert_outbound_identities(check_f2, "delta", "echo", revision=9)

        # Late target-directory approvals for the FIRST file create the separate
        # derived request; they must not rewrite the pinned original.
        self.do("ev-grow-arch", "intake", "evidence", evidence="ev-late-arch",
                file="cabinet-f1", codec=FX_LAYER, role="archivist",
                approver="archivist-ada", approval="archivist-ada")
        self.do("ev-grow-owner", "intake", "evidence", evidence="ev-late-owner",
                file="cabinet-f1", codec=FX_LAYER, role="content_owner",
                approver="owner-bob", approval="owner-bob")
        derived = self.do("admit-grow-derived", "intake", "admit",
                          request="grow-derived", file="cabinet-f1", lane="derived",
                          derived_from="grow-original")
        self.assertEqual(derived["status"], "request_imported")
        self.assertEqual(derived["request"]["origin"], FX_LAYER)

        # A new proof citing the new same-shape codec for f1 is recorded but
        # never appended to the already-pinned original approval.
        self.do("ev-grow-s1-v2", "intake", "evidence", evidence="ev-s1-v2",
                file="cabinet-f1", codec=FX_JOB_V2, role="sender",
                approver="sender-cabinet-7", approval="sender-cabinet-7")
        self.assertEqual([c["codec"] for c in intake.discover(self.db, RAW)],
                         [FX_JOB, FX_JOB_V2, FX_LAYER])

        # Reopen the store and retry the old business identity: it is retrieved
        # by the old approval, not re-adjudicated over the grown candidates.
        self.reopen()
        retry = self.do("retry-grow-original", "intake", "admit",
                        request="grow-original", file="cabinet-f1", lane="original")
        self.assertEqual(retry["status"], "request_imported")
        self.assertTrue(retry["retry"])
        self.assertEqual(retry["request"]["origin"], FX_JOB)
        self.assertEqual(retry["request"]["evidence"], ["ev-s1"])
        self.assertEqual(retry["request"]["message"],
                         {"job": "coast", "layer": "winter", "revision": 7})
        fetched = self.do("fetch-grow-original", "intake", "fetch",
                          request="grow-original")["request"]
        self.assertEqual(fetched["origin"], FX_JOB)

        after = self.db.execute(
            "SELECT origin,message,evidence,business_key FROM frame_requests "
            "WHERE request_id='grow-original'").fetchone()
        self.assertEqual((after["origin"], after["message"], after["evidence"],
                          after["business_key"]), pinned)
        # One original + one derived for f1; the extra evidence rows did not
        # create or merge any request.
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM frame_requests WHERE file_id='cabinet-f1'").fetchone()[0], 2)
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM frame_evidence WHERE file_id='cabinet-f1'").fetchone()[0], 4)
        f1_record = self.do("inspect-grow-f1", "intake", "inspect", file="cabinet-f1")
        self.assertEqual({e["evidence_id"] for e in f1_record["file"]["evidence"]},
                         {"ev-s1", "ev-late-arch", "ev-late-owner", "ev-s1-v2"})
        # The other file's proof never touches f1's record.
        self.assertEqual(f2["request"]["evidence"], ["ev-s2"])
        self.assertTrue(audit(self.db)["verified"])

    def test_partial_wrong_approval_stays_pending_and_unreadable_semantics_withheld(self):
        self.register_pair()
        self.register_decimal_codec()

        # --- Selected codec cannot read the actual frame despite convertible
        #     field types (integer 7 vs canonical decimal string "7"). -------
        self.do("recv-withhold", "intake", "receive", file="withhold-f1", frame=RAW)
        dec_schema = wire.schemas(self.db)["request"][FX_DECIMAL]
        with self.assertRaisesRegex(InputError, "decimal"):
            wire.decode(dec_schema, RAW)
        received = self.do("inspect-withhold-recv", "intake", "inspect",
                           file="withhold-f1")
        self.assertEqual({c["codec"] for c in received["file"]["candidates"]},
                         {FX_JOB, FX_LAYER})

        self.do("ev-withhold-sender", "intake", "evidence", evidence="ev-wh-s",
                file="withhold-f1", codec=FX_JOB, role="sender",
                approver="sender-cabinet-7", approval="sender-cabinet-7",
                content_hash=intake.content_hash(RAW))
        self.assertEqual(self.do("admit-withhold-original", "intake", "admit",
                                 request="withhold-orig", file="withhold-f1",
                                 lane="original")["status"], "request_imported")
        # Both offices approve the decimal target interpretation ...
        self.do("ev-withhold-arch", "intake", "evidence", evidence="ev-wh-a",
                file="withhold-f1", codec=FX_DECIMAL, role="archivist",
                approver="archivist-ada", approval="archivist-ada")
        self.do("ev-withhold-owner", "intake", "evidence", evidence="ev-wh-o",
                file="withhold-f1", codec=FX_DECIMAL, role="content_owner",
                approver="owner-bob", approval="owner-bob")
        withheld = self.do("admit-withhold-derived", "intake", "admit",
                           request="withhold-derived", file="withhold-f1",
                           lane="derived", derived_from="withhold-orig")
        self.assertEqual(withheld["status"], "request_withheld")
        self.assertEqual(withheld["reason"], "interpretation_unreadable")
        self.assertEqual(withheld["codec"], FX_DECIMAL)
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM frame_requests WHERE request_id='withhold-derived'").fetchone())
        with self.assertRaisesRegex(InputError, "frame_request"):
            self.do("fetch-withheld", "intake", "fetch", request="withhold-derived")

        # --- Same draft: a correct original plus only one valid target approval
        #     and one wrongly-declared owner approval must keep the derived
        #     request pending, including after reopening and retrying. --------
        self.do("recv-draft", "intake", "receive", file="draft-partial",
                draft="cabinet-draft-9", frame=RAW_DRAFT)
        self.do("ev-draft-sender", "intake", "evidence", evidence="ev-dp-s",
                file="draft-partial", codec=FX_JOB, role="sender",
                approver="sender-draft-9", approval="sender-draft-9")
        original = self.do("admit-draft-original", "intake", "admit",
                          request="partial-orig", file="draft-partial", lane="original")
        self.assertEqual(original["request"]["message"],
                         {"job": "maple", "layer": "cedar", "revision": 3})
        self.do("ev-draft-arch", "intake", "evidence", evidence="ev-dp-a",
                file="draft-partial", codec=FX_LAYER, role="archivist",
                approver="archivist-ada", approval="archivist-ada")
        first_try = self.do("admit-draft-derived-1", "intake", "admit",
                            request="partial-derived", file="draft-partial",
                            lane="derived")
        self.assertEqual(first_try["status"], "pending_review")
        self.assertIn("missing_content_owner_approval", first_try["blockers"])

        bad_owner = self.do("ev-draft-owner-bad", "intake", "evidence",
                            evidence="ev-dp-o-bad", file="draft-partial",
                            codec=FX_LAYER, role="content_owner",
                            approver="owner-bob", approval="owner-mismatch")
        self.assertFalse(bad_owner["authority_ok"])
        second_try = self.do("admit-draft-derived-2", "intake", "admit",
                             request="partial-derived", file="draft-partial",
                             lane="derived")
        self.assertEqual(second_try["status"], "pending_review")
        self.assertIn("missing_content_owner_approval", second_try["blockers"])
        self.assertIn("unauthorized_content_owner_approval", second_try["blockers"])

        self.reopen()
        third_try = self.do("admit-draft-derived-3", "intake", "admit",
                            request="partial-derived", file="draft-partial",
                            lane="derived")
        self.assertEqual(third_try["status"], "pending_review")
        self.assertEqual(set(third_try["blockers"]),
                         {"missing_content_owner_approval",
                          "unauthorized_content_owner_approval"})
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM frame_requests WHERE file_id='draft-partial'").fetchone()[0], 1)
        bad_row = self.db.execute(
            "SELECT authority FROM frame_evidence WHERE evidence_id='ev-dp-o-bad'").fetchone()
        self.assertEqual(bad_row["authority"], 0)
        with self.assertRaisesRegex(InputError, "frame_request"):
            self.do("fetch-partial-derived", "intake", "fetch", request="partial-derived")
        self.assertTrue(audit(self.db)["verified"])

    def test_intake_events_replay_as_one_journal_batch(self):
        batch = [
            event("batch-codec-j", "wire", "codec", codec=FX_JOB,
                  request=JOB_SCHEMA, reply=JOB_REPLY),
            event("batch-codec-l", "wire", "codec", codec=FX_LAYER,
                  request=LAYER_SCHEMA, reply=LAYER_REPLY),
            event("batch-recv", "intake", "receive", file="batch-f1", frame=RAW),
            event("batch-ev", "intake", "evidence", evidence="batch-ev-s",
                  file="batch-f1", codec=FX_JOB, role="sender",
                  approver="sender-batch", approval="sender-batch"),
            event("batch-admit", "intake", "admit", request="batch-req",
                  file="batch-f1", lane="original"),
        ]
        raw = json.dumps(batch)
        answers = apply(self.db, raw)
        self.assertEqual([a["status"] for a in answers],
                         ["codec_registered", "codec_registered", "ambiguous",
                          "evidence_recorded", "request_imported"])
        # Re-applying the identical batch replays the stored event results.
        self.assertEqual(apply(self.db, raw), answers)
        replayed = self.do("batch-fetch", "intake", "fetch", request="batch-req")
        self.assertEqual(replayed["request"]["origin"], FX_JOB)
        self.assertTrue(audit(self.db)["verified"])


if __name__ == "__main__":
    unittest.main()
