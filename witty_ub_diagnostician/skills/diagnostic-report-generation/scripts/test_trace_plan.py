import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import prepare_report
import report_logs
import trace_plan
from fault_observations import assemble_observations


def event(i, code="1004", stamp="2026-01-01 00:00:00", cluster="c", log="a"):
    return dict(id=str(i), trace_id=f"trace-{i}", timestamp=stamp, cluster_names=[cluster],
                status_code=[code], operation="GET", log_id=log, failure_mode=["kvcache_access_022"])


class PlanTest(unittest.TestCase):
    def test_collect_all_slow_traces_and_deduplicate_across_channels(self):
        rows = [dict(id=str(i), log_id="a", trace_id=f"trace-{i}", is_anomalous=True)
                for i in (1, 2, 3)]
        request = dict(kb_id="kb", log_id="a", operation="GET")

        def query(url, params, timeout):
            self.assertTrue(url.endswith("/log_parse_result/list"))
            self.assertTrue(params["is_anomalous"])
            self.assertEqual({key: params[key] for key in request}, request)
            offset = (params["page_num"] - 1) * params["page_cnt"]
            return {"code": 200, "result": {"total": 3, "log_parse_results": rows[offset:offset + 2]}}

        with TemporaryDirectory() as folder, patch.object(trace_plan, "PAGE_SIZE", 2), \
                patch.object(prepare_report, "_http_json", side_effect=query) as http:
            evidence = prepare_report.Evidence(Path(folder), "http://backend")
            slow = set(trace_plan.collect_latency_traces(evidence, request, {"a"}))
            self.assertEqual(http.call_count, 2)
        bucket = dict(key="query_meta", name="查询", fail_cnt=3,
                      top_traces=[dict(trace_id=t, evidence_ms=9) for t in ("trace-1", "normal")])
        plan = trace_plan.build_plan([event(1), event(4)], {"GET": {"items": [bucket]}},
                                     request, slow_traces={"GET": slow})
        self.assertEqual(plan["anomaly_traces"], {"a": ["trace-1", "trace-2", "trace-3", "trace-4"]})
        self.assertEqual(plan["groups"]["F01"]["trace_ids"], ["trace-1", "trace-4"])

    def test_reject_incomplete_or_unscoped_slow_pages(self):
        row = dict(id="1", log_id="a", trace_id="slow", is_anomalous=True)
        for batch in ([row], [row, row], [row, dict(row, id="2", is_anomalous=False)],
                      [row, dict(row, id="2", log_id="other")]):
            result = {"total": 2, "log_parse_results": batch}
            with TemporaryDirectory() as folder, patch.object(prepare_report, "_http_json",
                    return_value={"code": 200, "result": result}), self.assertRaises(ValueError):
                list(trace_plan.collect_latency_traces(prepare_report.Evidence(Path(folder), "http://backend"),
                                                       {"operation": "SET"}, {"a"}))

    def test_pagination_and_stable_grouping(self):
        events = [event(i) for i in range(8)] + [event(9, "1006")]
        scope = dict(kb_id="kb", log_id="a", operation="GET")

        def query(url, req, timeout):
            self.assertEqual({k: req[k] for k in scope}, scope)
            self.assertNotIn("status_codes", req)
            offset = (req["page_num"] - 1) * req["page_cnt"]
            return {"code": 200, "result": {"total": 9, "trace_failure_event_results": events[offset:offset + 4]}}

        with TemporaryDirectory() as folder, patch.object(trace_plan, "PAGE_SIZE", 4), \
                patch.object(prepare_report, "_http_json", side_effect=query) as http:
            evidence = prepare_report.Evidence(Path(folder), "http://backend")
            rows = trace_plan.collect_events(evidence, scope)
            self.assertEqual(trace_plan.collect_events(evidence, scope), rows)
            self.assertEqual(http.call_count, 3)
        plan = trace_plan.build_plan(rows, {}, scope)
        self.assertEqual(plan, trace_plan.build_plan(rows[::-1], {}, scope))
        self.assertEqual(len(plan["faults"]), 2)
        self.assertEqual(plan["faults"][0]["role"], "primary")
        self.assertEqual(len(plan["faults"][0]["evidence_traces"]), 5)
        self.assertEqual(len(plan["groups"]["F01"]["trace_ids"]), 8)
        self.assertEqual(plan["groups"]["F02"]["trace_ids"], ["trace-9"])

    def test_gaps_clusters_and_log_sources_are_isolated(self):
        rows = [event(1), event(2, stamp="2026-01-01 00:03:01"), event(3, cluster="b"), event(4, log="b")]
        plan = trace_plan.build_plan(rows, {}, {})
        self.assertEqual(len(plan["groups"]), 4)
        self.assertEqual(plan, trace_plan.build_plan(list(reversed(rows)), {}, {}))
        self.assertEqual([f["role"] for f in plan["faults"]].count("primary"), 1)

    def test_trace_collision_across_uploads_rejected(self):
        with self.assertRaisesRegex(ValueError, "log-id"):
            trace_plan.build_plan([event(1), event(1, log="b")], {}, {})

    def test_classifier_identifiers_are_independent_of_display_selection(self):
        from baseline_matching import extract_report
        rows = [dict(event(i, "1001"), dst_ip=str(i)) for i in range(7)]
        rows.append(dict(event(7), status_code=["39", "1002"], failure_mode=["kvcache_access_036"]))
        plan = trace_plan.build_plan(rows, {}, {})
        fault = plan["faults"][0]
        self.assertIn("trace-7", [e["trace_id"] for e in fault["evidence_traces"]])
        group = plan["groups"]["F01"]
        observed = trace_plan.classification_fault(fault, group)
        self.assertEqual(observed, trace_plan.classification_fault({**fault, "evidence_traces": []}, group))
        profile = extract_report({"faults": [observed]})
        self.assertEqual(set(profile["status_codes"]), {"1001", "1002", "39"})
        self.assertEqual(set(profile["failure_mode_ids"]), {"kvcache_access_022", "kvcache_access_036"})
        self.assertEqual(len(fault["evidence_traces"]), 5)

    def test_saved_plan_checks_trace_ids_and_role(self):
        payload = {"basic_info": {"kb_id": "kb", "trace_scope": {}}}
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            path = directory / "trace-plan.json"
            plan = trace_plan.build_plan([event(1)], {}, {"kb_id": "kb"})
            path.write_text(json.dumps(plan))
            self.assertEqual(trace_plan.read_plan(directory, payload), plan)
            for role, ids in (("independent", ["trace-1"]), ("primary", ["wrong"])):
                plan["faults"][0]["role"] = role
                plan["groups"]["F01"]["trace_ids"] = ids
                path.write_text(json.dumps(plan))
                with self.assertRaisesRegex(ValueError, "不一致"):
                    trace_plan.read_plan(directory, payload)

    def test_single_setup_timeout_does_not_outrank_larger_rpc_failure(self):
        rows = [event(1, "1009"), event(2, "1001"), event(3, "1002"), event(4, "37")]
        plan = trace_plan.build_plan(rows, {}, {})
        self.assertEqual(plan["groups"]["F01"]["trace_ids"], ["trace-2", "trace-3"])
        self.assertEqual(len(plan["groups"]), 3)

    def test_partial_or_wrong_pages_are_rejected(self):
        for batch in [[event(1), event(1)], [event(1), event(2, log="b")], [event(1)]]:
            with self.subTest(batch=batch), TemporaryDirectory() as folder, patch.object(
                prepare_report, "_http_json", return_value={"code": 200, "result": {
                    "total": 2, "trace_failure_event_results": batch}}):
                with self.assertRaises(ValueError):
                    trace_plan.collect_events(prepare_report.Evidence(Path(folder), "http://backend"),
                                              dict(operation="GET", log_id="a"))

    def test_latency_only_and_no_faults(self):
        bucket = dict(key="query_meta", name="查询元数据", fail_cnt=2,
                      top_traces=[dict(trace_id="slow", evidence_ms=12)])
        plan = trace_plan.build_plan([], {"GET": {"items": [bucket]}}, {"kb_id": "one"})
        self.assertEqual(plan["faults"][0]["category"], "latency")
        self.assertEqual(plan["groups"]["F01"]["trace_ids"], ["slow"])
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            (directory / "trace-plan.json").write_text(json.dumps(plan))
            with self.assertRaisesRegex(ValueError, "范围"):
                trace_plan.read_plan(directory, {"basic_info": {"kb_id": "two", "trace_scope": {}}})
        bucket["fail_cnt"] = 0
        self.assertFalse(trace_plan.build_plan([], {"GET": {"items": [bucket]}}, {})["faults"])

    def test_primary_stable_against_more_background_events(self):
        events = [event(i, "1006") for i in range(10)] + [event(55)]
        plan = trace_plan.build_plan(events, {}, {})
        draft = assemble_observations({}, plan, None)
        self.assertEqual(draft["incident_summary"]["primary_fault_id"], "F01")
        self.assertEqual(plan["groups"]["F01"]["trace_ids"], ["trace-55"])


class LogSourceTest(unittest.TestCase):
    def test_lookup_only_selected_upload_and_reject_changed_binding(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            data = {"basic_info": {"kb_id": "kb", "trace_scope": {"source_log_ids": ["a"]}}}
            files = [dict(id=i, kb_id="kb", log_type="KVCache", file_path=str(root / i)) for i in ("a", "b")]
            (root / "a").mkdir()
            text = "2026-01-01T00:00:00 | E | src | ip | pid | t | cluster | ok\n"
            (root / "a/access.log").write_text(text)
            response = {"code": 200, "result": {"total": 2, "log_files": files}}
            with patch.object(prepare_report, "_http_json", return_value=response) as query:
                prepare_report.list_files(prepare_report.Evidence(root, "http://backend"), "kb")
                (root / "scope.json").write_text("{}")
                with report_logs.resolve_logs(data, root, None, "http://backend", {"t"}) as (logs, audit):
                    self.assertEqual((logs / "access.log").read_text(), text)
                    self.assertEqual(audit["log_ids"], ["a"])
                self.assertTrue(query.call_args.args[0].endswith("/log_file/list/kb"))
                files[0]["file_path"] = "/changed"
                with self.assertRaisesRegex(ValueError, "变化"):
                    with report_logs.resolve_logs(data, root, None, "http://backend", {"t"}):
                        pass

    def test_multiple_sources_do_not_include_other_files(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ["a.log", "b.log", "other.log"]:
                (root / name).write_text("".join(
                    f"2026-01-01T00:00:00 | E | src | ip | pid | {tid} | cluster | {name}\n"
                    for tid in ["t", "other"]))
            rows = [dict(id=x, file_path=str(root / (x + ".log"))) for x in ("a", "b")]
            data = {"basic_info": {"kb_id": "kb", "trace_scope": {}}}
            with patch.object(report_logs, "_lookup", return_value=rows):
                with report_logs.resolve_logs(data, root, None, "http://backend", {"t", "other"},
                                              by_log={"a": ["t"], "b": ["other"]}) as (logs, audit):
                    self.assertEqual(audit["trace_filter"], {"requested": 2, "matched": 2})
                    self.assertEqual({f.name: f.read_text().split("|")[5].strip()
                                      for f in logs.rglob("*.log")}, {"a.log": "t", "b.log": "other"})
                    self.assertTrue(all(len(f.read_text().splitlines()) == 1 for f in logs.rglob("*.log")))
                self.assertFalse(logs.exists())

    def test_explicit_logs_restrict_all_scans_and_keep_continuations(self):
        import generate_report
        with TemporaryDirectory() as folder:
            root = Path(folder)
            data = {"basic_info": {"kb_id": "kb", "trace_scope": {}},
                    "faults": [{"id": "F01", "evidence_traces": [{"trace_id": "err"}]}]}
            def row(tid, text):
                return f"2026-01-01T00:00:00 | E | src | ip | pid | {tid} | cluster | {text}\n"
            kept = row("err", "failure") + "continued\n" + row("slow", "slow only")
            content = kept + row("normal", "mentions err and slow") + row("-", "unbound")
            path = root / "access.log.gz"
            path.write_bytes(gzip.compress(content.encode()))
            def capture(payload, cases, logs, *args, **kwargs):
                self.assertEqual(gzip.decompress((logs / path.name).read_bytes()).decode(), kept)
                return {"label_matching": {}}
            with patch.object(generate_report, "_label_report", side_effect=capture):
                result = generate_report.label_report(data, log_dir=root, anomaly_traces={"a": ["slow", "err"]})
                audit = result["label_matching"]["log_source"]
                self.assertEqual(audit["trace_filter"], {"requested": 2, "matched": 2})
                for ids in ([], ["missing"]):
                    with self.assertRaisesRegex(ValueError, "异常 Trace"):
                        generate_report.label_report(data, log_dir=root, anomaly_traces={"a": ids})
            self.assertEqual(gzip.decompress(path.read_bytes()).decode(), content)

    def test_operation_and_half_open_window(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "a.log").write_text("".join(
                f"2026-01-01T00:00:0{i} | E | src | ip | pid | {tid} | cluster | {i}\n"
                for i, tid in enumerate(["t", "t", "other", "t"])))
            data = {"basic_info": {"kb_id": "kb", "trace_scope": {"operation": "GET",
                    "start_time": "2026-01-01 00:00:01", "end_time": "2026-01-01 00:00:03"}}}
            with patch.object(report_logs, "_lookup", return_value=[dict(id="a", file_path=folder)]):
                with report_logs.resolve_logs(data, root, None, "http://backend", {"t"}) as (logs, _):
                    self.assertEqual(next(logs.rglob("*.log")).read_text().splitlines(),
                                     ["2026-01-01T00:00:01 | E | src | ip | pid | t | cluster | 1"])

    def test_no_cross_asset_or_brpc_fallback(self):
        with self.assertRaises(ValueError):
            report_logs.select_sources([dict(id="x", kb_id="other", log_type="KVCache")], {"kb_id": "kb"})
        with patch.object(report_logs, "_lookup") as lookup:
            with report_logs.resolve_logs({"fault_type": "brpc"}, None, None, "http://backend", set()) as item:
                self.assertEqual(item, (None, None))
            lookup.assert_not_called()
