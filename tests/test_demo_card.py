import copy
import unittest
from pathlib import Path

from evaluation.demo_card import render
from evaluation.protocol import read


class DemoCardTests(unittest.TestCase):
    def setUp(self):
        self.report = read(Path(__file__).parent.parent / "evaluation/fixtures/clear/expected.json")

    def test_fixture_marking_and_counts(self):
        html = render(self.report)
        self.assertIn("Synthetic rehearsal", html)
        self.assertIn("<td>3/4</td>", html)
        self.assertIn("<td>4/4</td>", html)
        self.assertIn("N/A (zero denominator)", html)
        self.assertIn("Pending / unavailable", html)
        self.assertIn("3 added model calls", html)
        self.assertNotIn(self.report["source_sha256"], html)

    def test_unreviewed_report_escapes_metadata_and_omits_missing_arm(self):
        report = copy.deepcopy(self.report)
        report["origin"] = "recording"
        report["split"] = "<script>alert(1)</script>"
        report["arms"] = {"no_agent": report["arms"]["no_agent"]}
        report.pop("relook_gain")
        report["arms"]["no_agent"].pop("human")
        html = render(report)
        self.assertIn("Recorded-source evaluation", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("<script>", html)
        self.assertNotIn("Single prompt", html)
        self.assertIn("Pending / unavailable", html)


    def test_pooled_report_uses_recording_count_and_added_work(self):
        report = {"origin": "fixture", "split": "development", "recordings": 2,
                  "pooled": self.report["arms"], "relook_gain": {
                      "outcomes": {"reviewed": 2, "resolved": 1, "abstained": 1},
                      "count_delta": {"correct_links": 1, "wrong_or_duplicate_links": 0},
                      "added_model_calls": 6, "added_elapsed_ms": 90,
                  }}
        html = render(report)
        self.assertIn("Fixture cases: 2", html)
        self.assertIn("6 added model calls", html)
        self.assertIn("90 ms added time", html)
