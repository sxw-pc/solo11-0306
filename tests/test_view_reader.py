import json
import unittest

from wireroute.journal import apply, audit

from support import Desk


class ReaderHandoverTest(Desk, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.fixture("02-placement.json")
        self.assertEqual(self.view()[0], 2)

    # -- helpers -----------------------------------------------------------

    def view(self):
        row = self.db.execute("SELECT revision FROM views WHERE binding='coast'").fetchone()
        return (row[0],) if row else (0,)

    def cancel_offer(self, uid="drop-offer"):
        return self.do(uid, "resolver", "cancel", binding="coast", shadow="offer-coast")

    def withdraw(self):
        self.cancel_offer()
        return self.do("withdraw-active", "resolver", "release", binding="coast",
                       expected_active="bind-coast")

    def handovers(self):
        return [dict(row) for row in self.db.execute(
            "SELECT * FROM handovers WHERE binding='coast' ORDER BY rowid")]

    def frames_for(self, reader, base, cut, approvals=None, uid=None):
        return self.frames(uid or f"frames-{reader}-{base}-{cut}", reader, base, cut,
                           approvals if approvals is not None else [reader])

    # -- the two authorizations -------------------------------------------

    def test_full_change_list_and_cut_snapshot_are_both_legal_but_prove_different_things(self):
        # A reader with its own per-frame承接 approval gets the complete before/after list.
        frames = self.frames_for("prover", 0, 2)
        self.assertEqual(frames["status"], "handover_issued")
        self.assertEqual(frames["responsibility"]["revisions"], [1, 2])

        # The duty seat and the incoming reader approve a snapshot at the same origin.
        relief = self.snapshot("relief", "relief", 2, ["relief", "duty"])
        self.assertEqual(relief["status"], "handover_issued")
        self.assertEqual(relief["proof"]["scope"], "cut_only")
        self.assertNotEqual(frames["responsibility"]["proof"], relief["proof"]["digest"])

        replay = self.reader_delta("prover-delta", "prover")
        self.assertEqual([change["revision"] for change in replay["changes"]], [1, 2])
        self.assertIsNotNone(replay["changes"][1]["before"])
        self.assertEqual(replay["responsibility"]["proof"], frames["responsibility"]["proof"])

        picture = self.reader_delta("relief-delta", "relief")
        self.assertEqual(picture["mode"], "snapshot")
        self.assertEqual(picture["changes"], [])
        self.assertEqual(picture["start"], 2)
        self.assertEqual(picture["proof"]["scope"], "cut_only")
        self.assertEqual(picture["proof"]["picture"]["status"], "assigned")
        self.assertEqual(picture["proof"]["picture"]["active"]["ticket"], "bind-coast")

        # Only the frame reader can produce the responsibility list; the snapshot reader
        # can only attest the picture it started from.
        self.assertNotIn("responsibility", picture)
        self.assertEqual([h["mode"] for h in picture["handovers"]], ["snapshot"])
        self.assertTrue(audit(self.db)["verified"])

    def test_snapshot_needs_independent_reader_and_duty_approval(self):
        self.assertEqual(self.snapshot("solo", "relief", 2, ["relief"])["status"], "handover_denied")
        self.assertEqual(self.snapshot("duty-only", "relief", 2, ["duty"])["status"], "handover_denied")
        self.assertEqual(self.handovers(), [])
        self.assertEqual(self.frames_for("prover", 0, 2)["status"], "handover_issued")
        self.assertEqual(self.snapshot("relief", "relief", 2)["status"], "handover_issued")
        self.assertEqual(self.frames("third", "third", 0, 2)["status"], "reader_limit")

    def test_snapshot_can_hand_over_a_withdrawn_picture_after_archive_loss(self):
        self.assertTrue(self.withdraw()["status"] == "released")
        current = self.view()[0]
        self.assertEqual(current, 4)
        self.assertEqual(self.db.execute(
            "SELECT after FROM view_changes WHERE binding='coast' AND revision=?",
            (current,)).fetchone()[0].count('"withdrawn"'), 1)
        snap = self.snapshot("last-picture", "relief", current, ["relief", "duty"])
        self.assertEqual(snap["status"], "handover_issued")
        self.assertEqual(snap["picture"]["status"], "withdrawn")
        self.assertIsNone(snap["picture"]["active"])
        self.assertIsNone(snap["picture"]["shadow"])
        self.assertTrue(audit(self.db)["verified"])

    # -- frame obligations and eviction -----------------------------------

    def test_unacknowledged_frames_survive_eviction_until_the_right_reader_signs(self):
        package = self.frames_for("prover", 0, 2)
        self.assertEqual(package["status"], "handover_issued")
        self.assertEqual(self.ack("prover-part", "prover", revisions=[1])["acknowledged"], [1])
        self.cancel_offer()
        self.assertEqual(self.view()[0], 3)

        # A mirror reader acknowledges the same revision, but that is not prover's signature.
        self.frames("mirror-package", "mirror", 0, 3)
        self.assertEqual(self.ack("mirror-signs", "mirror", revisions=[1, 2])["status"],
                         "frames_acknowledged")

        self.reopen()
        blocked = self.evict("evict-two", 2)
        self.assertEqual(blocked["status"], "obligations_outstanding")
        self.assertEqual(blocked["revisions"], [2])

        # The unsigned frame is still readable from its original before/after.
        replay = self.reader_delta("prover-read", "prover")
        self.assertEqual([change["revision"] for change in replay["changes"]], [2, 3])
        self.assertIsNotNone(replay["changes"][0]["before"])

        self.assertEqual(self.ack("prover-signs", "prover", revisions=[2])["status"], "frames_acknowledged")
        allowed = self.evict("evict-two-again", 2)
        self.assertEqual(allowed["status"], "evicted")
        self.assertEqual(allowed["removed"], [1, 2])
        self.assertEqual(self.revisions(), [3])

        # The reader continues from its cursor with the next frame.
        self.do("release", "resolver", "release", binding="coast", expected_active="bind-coast")
        self.assertEqual(self.view()[0], 4)
        following = self.reader_delta("prover-next", "prover")
        self.assertEqual([change["revision"] for change in following["changes"]], [3, 4])
        # Once those exact frames are signed the cursor moves, and a later package
        # starts from there rather than replaying what is already accepted.
        self.assertEqual(self.frames_for("prover", 2, 4)["status"], "handover_issued")
        self.assertEqual(self.ack("prover-exact", "prover", revisions=[3, 4])["cursor"], 4)
        reference = self.frames_for("prover", 4, 4)
        self.assertEqual(reference["status"], "handover_issued")
        self.assertEqual(reference["responsibility"]["revisions"], [])
        held = self.frames("prover-behind", "prover", 2, 4)
        self.assertEqual(held["status"], "predecessor_obligations")
        self.assertTrue(audit(self.db)["verified"])

    def test_issuing_a_handover_does_not_move_the_old_acceptance_range(self):
        self.frames_for("prover", 0, 2)
        self.ack("sign-1", "prover", revisions=[1])
        self.ack("sign-2", "prover", revisions=[2])
        self.cancel_offer()
        self.assertEqual(self.view()[0], 3)
        self.frames_for("prover", 2, 3, uid="pending")
        # No signature for revision 3 yet: the reader has still only accepted up to 2.
        self.assertEqual(self.reader_delta("read", "prover")["responsibility"]["revisions"], [3])

        self.frames("mirror", "mirror", 0, 3)
        self.ack("mirror-signs", "mirror", revisions=[1, 2, 3])
        still = self.evict("evict-three", 3)
        self.assertEqual(still["status"], "obligations_outstanding")
        self.assertEqual(still["revisions"], [3])
        self.assertEqual(self.ack("prover-signs", "prover", revisions=[3])["cursor"], 3)
        self.assertEqual(self.evict("evict-two-now", 2)["status"], "evicted")
        self.assertEqual(self.revisions(), [3])

    def test_forced_frames_over_evicted_history_report_the_gap(self):
        self.frames_for("prover", 0, 2)
        self.ack("sign", "prover", revisions=[1, 2])
        self.withdraw()
        package = self.frames_for("prover", 2, 4)
        self.assertEqual(package["status"], "handover_issued")
        self.ack("sign-rest", "prover", revisions=[3, 4])
        self.assertEqual(self.evict("evict-three", 3)["status"], "evicted")
        self.assertEqual(self.revisions(), [4])

        gap = self.frames_for("late", 0, 4)
        self.assertEqual(gap["status"], "history_gap")
        self.assertEqual(gap["first_available"], 4)
        # The withdrawn end can still be handed over as a snapshot, only the picture.
        snap = self.snapshot("late-picture", "late", 4, ["late", "duty"])
        self.assertEqual(snap["status"], "handover_issued")
        self.assertEqual(snap["picture"]["status"], "withdrawn")
        self.assertEqual(self.reader_delta("late-read", "late")["changes"], [])

    # -- durability, replay and regression --------------------------------

    def test_replaying_events_recovers_both_handovers_and_old_delta_is_unchanged(self):
        events = [
            {"id": "h-frames", "desk": "resolver", "action": "handover",
             "args": {"binding": "coast", "reader": "prover", "mode": "frames", "after": 0, "cut": 2,
                      "approvals": ["prover"]}},
            {"id": "h-snapshot", "desk": "resolver", "action": "handover",
             "args": {"binding": "coast", "reader": "relief", "mode": "snapshot", "cut": 2,
                      "approvals": ["relief", "duty"]}},
            {"id": "old-delta", "desk": "resolver", "action": "delta",
             "args": {"binding": "coast", "after": 1}},
        ]
        raw = json.dumps(events)
        first = apply(self.db, raw)
        self.assertEqual([r["status"] for r in first], ["handover_issued", "handover_issued", "delta"])
        self.assertEqual(apply(self.db, raw), first)

        classic = first[2]
        self.assertEqual(set(classic), {"status", "revision", "changes"})
        self.assertEqual([change["revision"] for change in classic["changes"]], [2])
        self.assertNotIn("reader", classic)

        self.reopen()
        stored = self.handovers()
        self.assertEqual([row["mode"] for row in stored], ["frames", "snapshot"])
        self.assertNotEqual(stored[0]["digest"], stored[1]["digest"])
        self.assertTrue(audit(self.db)["verified"])


if __name__ == "__main__":
    unittest.main()
