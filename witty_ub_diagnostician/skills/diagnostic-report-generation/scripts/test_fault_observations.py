import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fault_observations import add_explanation, assemble_observations


class FaultObservationTests(unittest.TestCase):
    def test_scoped_references_and_primary(self):
        with TemporaryDirectory() as work:
            directory = Path(work)
            for op in ("GET", "SET"):
                data = {"features_by_bucket": {"query_meta": {"operation": op, "sample_cnt": 10}}}
                (directory / f"latency-features-{op}.json").write_text(json.dumps(data))
            errors = {"breakdowns": [{"operation": "GET"}]}
            (directory / "error-features-GET.json").write_text(json.dumps(errors))
            draft = {"faults": [], "basic_info": {"kb_id": "kb"}}
            faults = [{"id": "B", "role": "independent", "stage_refs": [
                {"operation": "SET", "bucket_key": "query_meta", "status": "warn"}]},
                {"id": "A", "role": "primary", "error_operation": "GET"}]
            report = assemble_observations(draft, {"faults": faults}, directory)
            self.assertEqual(report["faults"][0]["latency"]["stages"][0]["features"]["operation"], "SET")
            self.assertEqual(report["faults"][1]["error"], errors)
            self.assertEqual(report["incident_summary"]["primary_fault_id"], "A")
            self.assertEqual(draft["faults"], [])
            self.assertIn("stage_refs", faults[0])
            faults[0]["stage_refs"][0]["bucket_key"] = "unknown"
            with self.assertRaisesRegex(ValueError, "未采集"):
                assemble_observations(draft, {"faults": faults}, directory)

    def test_explanation_by_id_and_protected_evidence(self):
        report = {"label_matching": {"policy": "fixed"}, "basic_info": {"trace_scope": {}},
                  "faults": [{"id": "B", "conclusion": {"type": "x"}}, {"id": "A"}]}
        add_explanation(report, {"faults": [{"id": "A", "solution": {"short_term": ["check"]}},
                                            {"id": "B", "conclusion": {"key_findings": ["slow"]}}]})
        self.assertEqual(report["faults"][1]["solution"]["short_term"], ["check"])
        self.assertEqual(report["faults"][0]["conclusion"], {"type": "x", "key_findings": ["slow"]})
        for patch in ({"faults": [{"id": "B"}, {"id": "B"}]}, {"faults": [{"id": "B"}]},
                      {"faults": [{"id": "A"}, {"id": "B", "conclusion": {"type": "other"}}]},
                      {"faults": [{"id": "A"}, {"id": "B"}], "basic_info": {"trace_scope": {"operation": "SET"}}}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                add_explanation(report, patch)
