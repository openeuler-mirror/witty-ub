"""Regression tests for scope, resumable evidence and preservation of edited drafts."""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import prepare_report
from fault_observations import assemble_observations


class PrepareReportTests(unittest.TestCase):
    def test_new_tasks_with_same_scope_get_private_workspaces(self):
        def collect(evidence, args):
            (evidence.directory / "draft.json").write_text(args.kb_id)

        with tempfile.TemporaryDirectory() as tmp, patch.object(tempfile, "tempdir", tmp), \
                patch.object(prepare_report, "collect", collect), ThreadPoolExecutor(4) as pool:
            results = list(pool.map(prepare_report.main, [["same-kb"]] * 8))
            self.assertEqual(results, [0] * 8)
            directories = list(Path(tmp).glob("witty-report-*"))
            self.assertEqual(len(directories), 8)
            for directory in directories:
                self.assertEqual(directory.stat().st_mode & 0o077, 0)
                self.assertEqual((directory / "draft.json").read_text(), "same-kb")
                self.assertEqual(json.loads((directory / "scope.json").read_text())["kb_id"], "same-kb")

    def test_request_scope_is_checked_before_http(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(prepare_report, "_http_json") as http:
            for args in (["库名称", folder],
                         ["kb", folder, "--start-time", "2026-07-17T03:12:00.123"],
                         ["kb", folder, "--start-time", "2026-07-17T03:12:00+08:00"],
                         ["kb", folder, "--start-time", "2026-07-17T03:12:00",
                          "--end-time", "2026-07-17 03:12:00"]):
                with self.subTest(args=args), self.assertRaises(SystemExit) as exc:
                    prepare_report.main(args)
                self.assertEqual(exc.exception.code, 2)
            http.assert_not_called()

    def test_file_scope_and_resume(self):
        requests = []

        def api(url, body, timeout):
            requests.append((url, body))
            if url.endswith("/log_kb/k"):
                result = {"kb": {"name": "kb"}}
            elif "/log_file/list/" in url:
                result = {"total": 2, "log_files": [
                    {"id": id_, "name": id_, "log_type": "KVCache", "overall_status": "successful"}
                    for id_ in ("a", "b")]}
            elif url.endswith("/log_parse_result/list"):
                self.assertTrue(body["is_anomalous"])
                result = {"total": 0, "log_parse_results": []}
            elif url.endswith("/heatmap"):
                result = {"items": [{"window_start": "2026-07-17 03:12:00", "fault_trace_cnt": 5}]}
            elif url.endswith("/stages"):
                result = {"operation": "SET", "items": [], "sample_cnt": 0, "truncated": False}
            else:
                result = {"items": []}
            return {"code": 200, "result": result}

        with tempfile.TemporaryDirectory() as folder, patch.object(prepare_report, "_http_json", side_effect=api):
            args = ["k", folder, "--log-id", "a", "--operation", "SET", "--start-time", "2026-07-17T03:12:00"]
            with patch.dict("os.environ", {"OPENCODE_SESSION_ID": "  "}):
                self.assertEqual(prepare_report.main(args), 0)
            self.assertTrue(all(body["log_id"] == "a" and body["operation"] == "SET"
                                and body["start_time"] == "2026-07-17 03:12:00"
                                for url, body in requests if "/stats/" in url))
            self.assertFalse(any("time_aggregated" in url for url, _ in requests))
            summary = json.loads(Path(folder, "evidence-summary.json").read_text())
            self.assertEqual(list(summary["operations"]), ["SET"])
            operation = summary["operations"]["SET"]
            self.assertEqual(operation["attribution_sample"]["sample_cnt"], 0)
            self.assertEqual(operation["sources"]["hot_windows"], "heatmap-report.json")
            self.assertEqual(operation["hot_windows"][0]["fault_trace_cnt"], 5)
            path = Path(folder, "draft.json")
            draft = json.loads(path.read_text())
            workflow = draft["workflow"]
            self.assertRegex(workflow["session_id"], r"^diag-[0-9a-f-]+$")
            self.assertRegex(workflow["duration"], r"^\d+\.\d{3}s$")
            self.assertEqual(workflow["total_steps"], len(workflow["steps"]))
            self.assertEqual(workflow["api_calls"], len(requests))
            self.assertEqual(draft["basic_info"]["trace_scope"],
                             {"source_log_ids": ["a"], "operation": "SET", "start_time": "2026-07-17 03:12:00"})
            self.assertEqual(draft["statistics"]["time_heatmap"][0]["pct"], 100)
            draft["report"]["title"] = "Edited"
            path.write_text(json.dumps(draft))
            requests.clear()
            with patch.dict("os.environ", {"OPENCODE_SESSION_ID": "new-session"}):
                self.assertEqual(prepare_report.main(args), 0)
                resumed = json.loads(Path(folder, "collected-draft.json").read_text())["workflow"]
                for field in ("session_id", "_started_at"):
                    self.assertEqual(resumed[field], workflow[field])
            self.assertEqual(requests, [])
            self.assertEqual(json.loads(path.read_text()), draft)
            self.assertNotEqual(prepare_report.main(["k", folder]), 0)
            self.assertEqual(requests, [])
            with tempfile.TemporaryDirectory() as fresh, patch.dict("os.environ", {"OPENCODE_SESSION_ID": "new-session"}):
                self.assertEqual(prepare_report.main(["k", fresh, *args[2:]]), 0)
                created = json.loads(Path(fresh, "draft.json").read_text())["workflow"]
                self.assertEqual(created["session_id"], "new-session")

    def test_empty_bounded_error_snapshot_can_be_referenced(self):
        scope = {"kb_id": "k", "start_time": "2026-07-17 03:12:00", "end_time": "2026-07-17 03:14:00"}
        response = {"code": 200, "result": {"total": 0, "events": [], "err_codes": ["all"]}}
        with tempfile.TemporaryDirectory() as folder, patch.object(prepare_report, "_http_json", return_value=response):
            directory = Path(folder)
            evidence = prepare_report.Evidence(directory, "http://backend")
            prepare_report.error_snapshot(evidence, scope, "GET")
            self.assertEqual(evidence.missing, [])
            snapshot = json.loads((directory / "error-series-GET.json").read_text())
            self.assertEqual(snapshot["series"][0]["pages"][0]["response"], response)
            observations = {"faults": [{"id": "F01", "role": "primary", "error_operation": "GET"}]}
            draft = assemble_observations({}, observations, directory)
            breakdown = draft["faults"][0]["error"]["breakdowns"][0]
            self.assertEqual(breakdown["scope"], {**scope, "operation": "GET"})
            self.assertTrue(breakdown["coverage"]["complete"])
            self.assertEqual(breakdown["code_distribution"]["total_count"], 0)

    def test_empty_error_survey_records_missing_time_bounds(self):
        response = {"code": 200, "result": {"total": 0, "events": [], "err_codes": ["all"]}}
        with tempfile.TemporaryDirectory() as folder, patch.object(prepare_report, "_http_json", return_value=response):
            evidence = prepare_report.Evidence(Path(folder), "http://backend")
            with evidence.optional():
                prepare_report.error_snapshot(evidence, {"kb_id": "k"}, "SET")
            self.assertEqual(len(evidence.missing), 1)
            self.assertIn("SET", evidence.missing[0])
            self.assertFalse(Path(folder, "error-features-SET.json").exists())

    def test_failed_query_is_retried_without_repeating_successful_queries(self):
        with tempfile.TemporaryDirectory() as folder:
            evidence = prepare_report.Evidence(Path(folder), "http://backend")
            success = {"code": 200, "result": {}}
            with patch.object(prepare_report, "_http_json", side_effect=[success, {"code": 500}, success]) as call:
                evidence.query("one", "/one")
                with evidence.optional():
                    evidence.query("two", "/two")
                self.assertEqual(len(evidence.missing), 1)
                self.assertFalse(Path(folder, "two.json").exists())
                resumed = prepare_report.Evidence(Path(folder), "http://backend")
                resumed.query("one", "/one")
                resumed.query("two", "/two")
                self.assertEqual(call.call_count, 3)
