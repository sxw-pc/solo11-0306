import unittest

from support import Desk, FRAME
from wireroute.journal import audit
from wireroute.storage import InputError


class SurveyTest(Desk, unittest.TestCase):
    def cases(self):
        return [
            {"id": "full-atlas", "origin": "folio1", "frame": FRAME, "wires": ["folio1"]},
            {"id": "west-only", "origin": "folio1", "frame": FRAME, "wires": ["press3"]},
        ]

    def test_survey_reports_each_case_and_remains_available_after_reopen(self):
        strict = self.do("strict-survey", "release", "survey", agreement="strict", cases=self.cases())
        projected = self.do("projection-survey", "release", "survey", agreement="projected", cases=self.cases())
        self.assertEqual((strict["available"], strict["unavailable"]), (1, 1))
        self.assertEqual((projected["available"], projected["unavailable"]), (2, 0))
        self.assertEqual(projected["cases"]["west-only"]["route"]["dropped"], ["watermark"])
        self.reopen()
        self.assertEqual(self.do("read-survey", "release", "report", survey_id="strict-survey"), strict)
        self.assertEqual(self.do("missing-survey", "release", "report", survey_id="strict-grant")["status"], "survey_missing")
        self.assertTrue(audit(self.db)["verified"])

    def test_duplicate_cases_cannot_create_a_partial_survey(self):
        case, _ = self.cases()
        with self.assertRaises(InputError):
            self.do("bad-survey", "release", "survey", agreement="strict", cases=[case, case])
        self.assertEqual(self.do("read-bad", "release", "report", survey_id="bad-survey")["status"], "survey_missing")
