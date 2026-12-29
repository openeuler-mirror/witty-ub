import contextlib
import copy
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import skill_runtime
from skill_runtime import SCRIPTS
sys.path.insert(0,str(SCRIPTS.parents[1]/'diagnostic-report-generation/scripts'))
import fixed_matching
import default_matching
import generate_report
import render_report
import report_trace_counts
from test_fixed_policy import inputs, k4_only_registry
from test_render_report_cli import report_data


MODE = 'kvcache_access_022'
WORKER_EXIT = 'Worker故障-进程退出'
WORKER_HANG = 'Worker故障-进程挂死'


def worker_cases():
    query, _, _, _ = inputs()
    return [{'id': case_id, 'source_id': case_id, 'status': 'confirmed',
             'label': 'Worker故障', 'second_level_label': WORKER_EXIT,
             'profile': {**query, 'failure_mode_ids': [MODE]}}
            for case_id in ('worker-a', 'worker-b')]


def worker_report():
    data = report_data()
    data['basic_info']['operation'] = 'GET'
    data['faults'][0]['evidence_traces'] = [{
        'trace_id': 'observed-trace', 'kind': 'error', 'why': '现场故障模式与错误码',
        'status_code': '1004', 'failure_mode_id': MODE,
    }]
    return data


class ReportConsistencyTests(unittest.TestCase):
    def test_report_trace_counts_after_classification(self):
        draft = worker_report()
        draft["faults"][0]["evidence_traces"][0]["status_code"] = "9"
        basic = draft["basic_info"]
        basic.update(operation="GET+SET", trace_scope={"source_log_ids": ["log-1"]})
        scope = {"kb_id": basic["kb_id"], **basic["trace_scope"]}
        response = {"code": 200, "result": {
            "scope": scope, "total_trace_cnt": 193, "fault_trace_cnt": 12,
            "latency_anomaly_trace_cnt": 7, "overlap_trace_cnt": 2,
            "time_range_start": "2026-11-12 10:12:00", "time_range_end": "2026-11-12 10:17:41",
        }}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cases = root / "cases.json"
            cases.write_text("[]")
            previous = generate_report.label_report(draft, [], work_dir=root / "baseline")
            render_report.normalize_compat(previous)
            expected = previous["faults"][0]
            for count in (12, 19):
                basic.update(fault_trace_cnt=count, total_trace_cnt=200, fault_ratio=count / 2,
                             time_range_start="2026-11-12 10:17:03")
                source = root / "draft.json"
                source.write_text(json.dumps(draft))
                output = root / f"report-{count}.html"
                with patch.object(report_trace_counts, "_http_json", return_value=response) as query:
                    rc = generate_report.main([str(source), str(output), "--cases", str(cases),
                                               "--api-base", "http://backend"])
                self.assertEqual(rc, 0)
                query.assert_called_once_with("http://backend/stats/report_trace_counts", scope, 30)
                result = json.loads(output.with_suffix(".json").read_text())
                fault = result["faults"][0]
                self.assertEqual(fault["label_matching"], expected["label_matching"])
                self.assertEqual(fault["conclusion"], expected["conclusion"])
                info = result["basic_info"]
                self.assertEqual((info["total_trace_cnt"], info["fault_trace_cnt"], info["fault_ratio"]),
                                 (193, 12, 6.22))
                self.assertEqual(info["time_range_start"], response["result"]["time_range_start"])
                text = output.read_text()
                self.assertEqual(text.count("两者重叠 2 条，异常去重合计 17 条"), 2)
                self.assertEqual(text.count("8.81%"), 3)  # header, summary, and fault archive

    def test_multifault_report_keeps_individual_impact_with_shared_counts(self):
        draft = worker_report()
        primary = draft["faults"][0]
        primary["conclusion"]["affected_scope_pct"] = 4
        secondary = copy.deepcopy(primary)
        secondary.update(id="F02", role="secondary")
        secondary["conclusion"]["affected_scope_pct"] = 3
        draft["faults"].append(secondary)
        draft["incident_summary"] = {"primary_fault_id": "F01", "overall_impact": "两个节点受影响"}
        scope = {"kb_id": draft["basic_info"]["kb_id"]}
        response = {"code": 200, "result": {"scope": scope, "total_trace_cnt": 10, "fault_trace_cnt": 2,
                    "latency_anomaly_trace_cnt": 1, "overlap_trace_cnt": 0,
                    "time_range_start": None, "time_range_end": None}}
        with patch.object(report_trace_counts, "_http_json", return_value=response):
            report_trace_counts.attach_trace_counts(draft, "http://backend")
        render_report.normalize_compat(draft)
        template = Path(render_report.__file__).resolve().parents[1] / "templates/report.html"
        html = render_report.render_report_html(draft, template, Path("draft.json"))
        self.assertEqual(html.count("两个节点受影响"), 1)
        self.assertIn('<div class="hero-metric-value">30.0%</div>', html)
        self.assertIn('<div class="card-value">30.0%</div>', html)
        self.assertIn('<div class="card-value">4%</div>', html)
        self.assertIn('<div class="card-value">3%</div>', html)
        self.assertEqual(html.count("两者重叠 0 条，异常去重合计 3 条"), 3)

    def test_trace_count_snapshot_rejects_scope_mismatch_and_invalid_overlap(self):
        scope = {"kb_id": "kb", "source_log_ids": ["one"]}
        stats = {"scope": scope, "total_trace_cnt": 0, "fault_trace_cnt": 0,
                 "latency_anomaly_trace_cnt": 0, "overlap_trace_cnt": 0,
                 "time_range_start": None, "time_range_end": None}
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / "counts.json"
            snapshot.write_text(json.dumps({"code": 200, "result": stats}))
            payload = {"basic_info": {"kb_id": "kb", "trace_scope": {"source_log_ids": ["one"]}}}
            report_trace_counts.attach_trace_counts(payload, None, snapshot)
            self.assertEqual(payload["basic_info"]["fault_trace_cnt"], 0)
            self.assertIsNone(payload["basic_info"]["fault_ratio"])
            with self.assertRaisesRegex(ValueError, "范围"):
                report_trace_counts.checked_counts({"code": 200, "result": stats}, {"kb_id": "other"})
            with self.assertRaisesRegex(ValueError, "交集"):
                report_trace_counts.checked_counts({"code": 200, "result": {**stats, "overlap_trace_cnt": 1}}, scope)
            report_trace_counts.attach_trace_counts(payload, None)
            self.assertIsNone(payload["basic_info"]["fault_trace_cnt"])
            brpc = {"fault_type": "brpc", "basic_info": {"batch_id": "batch", "fault_trace_cnt": 5}}
            report_trace_counts.attach_trace_counts(brpc, None)
            self.assertEqual(brpc["basic_info"]["fault_trace_cnt"], 5)

class ReportCaseVoteTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(k4_only_registry())

    def test_second_level_is_filled_with_traceable_case_consensus(self):
        data = worker_report()
        data['faults'][0]['conclusion'].update(domain='硬件', component='硬件故障', type=None)
        with tempfile.TemporaryDirectory() as tmp:
            result = generate_report.label_report(data, worker_cases(), work_dir=Path(tmp))
        fault = result['faults'][0]
        self.assertEqual(fault['label_matching']['decision']['label'], 'Worker故障')
        self.assertEqual(fault['conclusion']['type'], WORKER_EXIT)
        self.assertEqual(fault['conclusion']['domain'], '软件')
        self.assertEqual(fault['conclusion']['component'], 'Worker故障')
        self.assertNotIn('first_level_label', fault['conclusion'])
        self.assertNotIn('second_level_label', fault['conclusion'])
        self.assertEqual(fault['label_matching']['fault_type_decision'], {
            'method': 'case_feature_consensus', 'label': WORKER_EXIT,
            'failure_mode_id': MODE, 'supporting_case_ids': ['worker-a', 'worker-b'],
            'classification': {'domain': '软件', 'component': 'Worker故障', 'type': WORKER_EXIT},
        })
        errors, _ = render_report.validate(result)
        self.assertEqual(errors, [])
        fault['conclusion']['type'] = WORKER_HANG
        errors, _ = render_report.validate(result)
        self.assertTrue(any('fault_type_decision.label' in error for error in errors))
        # Altering the type-selection record too cannot change the classifier's component.
        fault['conclusion'].update(domain='硬件', component='硬件故障', type='网卡故障-时延高')
        selection = fault['label_matching']['fault_type_decision']
        selection['classification'] = {k: fault['conclusion'][k] for k in ('domain', 'component', 'type')}
        selection['label'] = fault['conclusion']['type']
        self.assertTrue(any('脚本定界结果' in e for e in render_report.validate(result)[0]))


    def test_post_api_evidence_without_historical_examples_respects_valid_draft(self):
        matched = dict(decision=dict(label='URMA故障', method='all_context_classifier',
                                     override_method='urma_post_api'), candidates=[])
        api = 'URMA故障-数据通信API返回值异常'
        for draft in [None, 'URMA故障-建链异常']:
            fault = worker_report()['faults'][0]
            fault['label_matching'] = {}
            fault['conclusion']['type'] = draft
            generate_report._apply_label(fault, matched, [], [])
            selection = fault['label_matching']['fault_type_decision']
            self.assertEqual(selection['method'], 'draft' if draft else 'trace_evidence')
            self.assertEqual(selection['label'], draft or api)
            self.assertEqual(fault['conclusion']['type'], draft or api)

    def test_valid_draft_keeps_its_subtype_and_records_case_suggestion(self):
        data = worker_report()
        data['faults'][0]['conclusion']['type'] = WORKER_HANG
        with tempfile.TemporaryDirectory() as tmp:
            result = generate_report.label_report(data, worker_cases(), work_dir=Path(tmp))
        fault = result['faults'][0]
        self.assertEqual(fault['conclusion']['domain'], '软件')
        self.assertEqual(fault['conclusion']['component'], 'Worker故障')
        self.assertEqual(fault['conclusion']['type'], WORKER_HANG)
        selection = fault['label_matching']['fault_type_decision']
        self.assertEqual(selection['method'], 'draft')
        self.assertEqual(selection['case_suggestion']['label'], WORKER_EXIT)

    def test_draft_for_another_component_uses_a_case_under_the_model_component(self):
        data = worker_report()
        conclusion = data['faults'][0]['conclusion']
        conclusion.update(
            domain='软件', component='SDK故障',
            type='SDK故障-进程异常退出',
        )
        del data['faults'][0]['evidence_traces'][0]['failure_mode_id']
        with tempfile.TemporaryDirectory() as tmp:
            result = generate_report.label_report(data, worker_cases(), work_dir=Path(tmp))

        fault = result['faults'][0]
        self.assertEqual(fault['label_matching']['decision']['label'], 'Worker故障')
        self.assertEqual(fault['conclusion']['domain'], '软件')
        self.assertEqual(fault['conclusion']['component'], 'Worker故障')
        self.assertEqual(fault['conclusion']['type'], WORKER_EXIT)
        self.assertEqual(fault['label_matching']['fault_type_decision']['method'], 'matched_case')
        self.assertEqual(render_report.validate(result)[0], [])

        fault['conclusion'].update(component='SDK故障', type='SDK故障-进程异常退出')
        errors, _ = render_report.validate(result)
        self.assertTrue(any('fault_type_decision.label' in error for error in errors))

    def test_abstention_cannot_be_overridden_by_a_draft_or_fallback(self):
        data = worker_report()
        data['faults'][0]['conclusion'].update(
            domain='软件', component='Worker故障', type=WORKER_EXIT,
        )
        data['faults'][0]['classification_fallback'] = dict(data['faults'][0]['conclusion'])
        with tempfile.TemporaryDirectory() as tmp:
            result = generate_report.label_report(data, [], work_dir=Path(tmp))

        fault = result['faults'][0]
        self.assertIsNone(fault['label_matching']['decision']['label'])
        self.assertEqual(fault['label_matching']['fault_type_decision']['method'], 'unresolved')
        self.assertEqual([fault['conclusion'][key] for key in ('domain', 'component', 'type')], [None] * 3)
        self.assertTrue(render_report.validate(result)[0])

    def test_ranked_confirmed_match_precedes_catalog_fallback_without_consensus(self):
        for variation, reason in (
            ('shared_source', 'insufficient_case_support'),
            ('shared_identity', 'insufficient_case_support'),
            ('contradictory_label', 'conflicting_case_labels'),
            ('unconfirmed', 'insufficient_case_support'),
            ('report_wide_mode_only', 'no_fault_failure_mode'),
        ):
            with self.subTest(variation=variation), tempfile.TemporaryDirectory() as tmp:
                data = worker_report()
                data['faults'][0]['classification_fallback'] = {
                    'domain': '软件', 'component': 'Worker故障', 'type': WORKER_HANG,
                }
                cases = worker_cases()
                if variation == 'shared_source':
                    cases[1]['source_id'] = cases[0]['source_id']
                elif variation == 'shared_identity':
                    for case in cases:
                        case['identity'] = ['kb_id:history']
                elif variation == 'contradictory_label':
                    cases.append({**cases[0], 'id': 'worker-c', 'source_id': 'worker-c',
                                  'second_level_label': WORKER_HANG})
                elif variation == 'unconfirmed':
                    cases[1]['status'] = 'draft'
                else:
                    trace = data['faults'][0]['evidence_traces'][0]
                    data['statistics']['evidence_traces'] = [dict(trace)]
                    del trace['failure_mode_id']
                result = generate_report.label_report(data, cases, work_dir=Path(tmp))
                fault = result['faults'][0]
                self.assertEqual(fault['label_matching']['decision']['label'], 'Worker故障')
                self.assertEqual(fault['conclusion']['type'], WORKER_EXIT)
                selection = fault['label_matching']['fault_type_decision']
                self.assertEqual(selection['method'], 'matched_case')
                self.assertEqual(selection['supporting_case_ids'], ['worker-a'])
                self.assertEqual(selection['reason'], reason)

    def test_fault_type_preserves_misoperation_rule_priority(self):
        data = worker_report()
        data['faults'][0]['conclusion'].update(
            domain='软件', component='Worker故障', type=WORKER_EXIT,
        )
        data['faults'][0]['evidence_traces'][0]['status_code'] = '9'
        with tempfile.TemporaryDirectory() as tmp:
            result = generate_report.label_report(data, worker_cases(), work_dir=Path(tmp))
        fault = result['faults'][0]
        self.assertEqual(fault['conclusion']['domain'], '用户')
        self.assertNotIn('draft_classification', fault['label_matching'])
        self.assertEqual(fault['conclusion']['component'], '业务故障')
        self.assertEqual(fault['conclusion']['type'], '误操作故障-KVCache使用问题')
        self.assertEqual(fault['label_matching']['fault_type_decision'], {
            'method': 'misoperation_rule', 'label': '误操作故障-KVCache使用问题', 'misoperation_codes': ['9'],
            'classification': {'domain': '用户', 'component': '业务故障', 'type': '误操作故障-KVCache使用问题'},
        })

    def test_usage_rule_recalls_only_the_corresponding_catalog_type(self):
        data = worker_report()
        data['faults'][0]['evidence_traces'][0]['status_code'] = '9'
        query, _, _, _ = inputs()
        case = {'label': '业务故障', 'status': 'confirmed',
                'profile': {**query, 'status_codes': ['9']}}
        cases = [
            {**case, 'id': 'usage-case', 'second_level_label': '误操作故障-KVCache使用问题'},
            {**case, 'id': 'legacy-usage-case', 'label': '用户相关故障', 'second_level_label': '使用问题'},
            {**case, 'id': 'other-case', 'second_level_label': '杰夫系统故障'},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            result = generate_report.label_report(data, cases, work_dir=Path(tmp))

        matches = result['faults'][0]['knowledge_matches']
        self.assertCountEqual([entry['id'] for entry in matches], ['usage-case', 'legacy-usage-case'])
        self.assertEqual({entry['type'] for entry in matches}, {'误操作故障-KVCache使用问题'})
        self.assertEqual(render_report.validate(result)[0], [])

    def test_second_level_uses_each_faults_own_mode(self):
        data = worker_report()
        secondary = copy.deepcopy(data['faults'][0])
        secondary.update(id='F02', role='secondary')
        del secondary['evidence_traces'][0]['failure_mode_id']
        data['faults'].append(secondary)
        with tempfile.TemporaryDirectory() as tmp:
            result = generate_report.label_report(data, worker_cases(), work_dir=Path(tmp))
        selections = [fault['label_matching']['fault_type_decision'] for fault in result['faults']]
        self.assertEqual([selection['method'] for selection in selections],
                         ['case_feature_consensus', 'matched_case'])
        self.assertEqual([selection['label'] for selection in selections], [WORKER_EXIT, WORKER_EXIT])

    def test_report_generates_knowledge_cases_per_fault(self):
        query, _, _, _ = inputs()
        data = report_data()
        data["basic_info"]["operation"] = "GET"
        primary = data["faults"][0]
        secondary = copy.deepcopy(primary)
        secondary.update(id="F02", role="secondary")
        data["faults"].append(secondary)
        cases = []
        for fault, case_id, label, code in (
            (primary, "worker-case", "Worker故障", "1004"),
            (secondary, "hardware-case", "硬件故障", "1001"),
        ):
            fault["evidence_traces"] = [{"status_code": code}]
            cases.append({"id": case_id, "label": label, "status": "confirmed",
                          "profile": {**query, "status_codes": [code]}})
        with tempfile.TemporaryDirectory() as tmp:
            result = generate_report.label_report(data, cases, work_dir=Path(tmp))
        for fault, case in zip(result["faults"], cases):
            self.assertEqual(fault["label_matching"]["decision"]["label"], case["label"])
            self.assertEqual([entry["id"] for entry in fault["knowledge_matches"]], [case["id"]])

    def test_report_omits_history_when_only_operation_matches(self):
        query, _, _, _ = inputs()
        data = report_data()
        data["basic_info"]["operation"] = "GET"
        data["faults"][0]["knowledge_matches"] = [{"id": "UB-CASE-000042", "symptom": "旧案例"}]
        cases = [{"id": "case", "label": "Worker故障", "status": "confirmed", "profile": query}]
        with tempfile.TemporaryDirectory() as tmp:
            result = generate_report.label_report(data, cases, work_dir=Path(tmp))
        self.assertEqual(result["faults"][0]["label_matching"]["decision"]["label"], "Worker故障")
        self.assertEqual(result["faults"][0]["knowledge_matches"], [])

    def test_report_labels_equal_shared_matching_and_ignore_answer_text(self):
        _, _, _, cases = inputs()
        payload = report_data()
        payload['basic_info'].update(operation='GET', kb_id=None)
        expected = default_matching.match_report(payload,cases)['decision']['label']
        payload['faults'][0]['conclusion'].update(first_level_label='OS故障', second_level_label=None,
                                               one_line_conclusion='SDK故障 root cause answer')
        with tempfile.TemporaryDirectory() as tmp:
            result = generate_report.label_report(payload, cases, work_dir=Path(tmp))
        self.assertNotIn('first_level_label', result['faults'][0]['conclusion'])
        self.assertEqual(result['faults'][0]['label_matching']['decision']['label'], expected)
        self.assertEqual(payload['faults'][0]['conclusion']['first_level_label'], 'OS故障')

    def test_report_validation_rejects_manual_change_after_matching(self):
        cases = worker_cases()
        payload = worker_report()
        with tempfile.TemporaryDirectory() as tmp:
            labelled = generate_report.label_report(payload, cases, work_dir=Path(tmp))
        errors, _ = render_report.validate(labelled)
        self.assertEqual(errors, [])
        fault = labelled['faults'][0]
        fault['conclusion'].update(domain='硬件', component='硬件故障', type='网卡故障-时延高')
        errors, _ = render_report.validate(labelled)
        self.assertTrue(any('标签选择策略' in error for error in errors))

class ReportCatalogTests(unittest.TestCase):
    def test_reports_require_a_valid_catalog_fallback_when_draft_and_cases_are_missing(self):
        self.enterContext(k4_only_registry())
        payload = worker_report()
        payload['incident_summary'] = {'primary_fault_id': 'F01', 'one_line_conclusion': '进程故障'}
        fault = payload['faults'][0]
        classification = {'domain': '软件', 'component': 'Worker故障', 'type': WORKER_EXIT}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            draft = root / 'draft.json'
            cases = root / 'cases.json'
            html_path = root / 'report.html'
            json_path = root / 'classified.json'
            cases.write_text('[]')
            draft.write_text(json.dumps(payload))
            argv = [str(draft), str(html_path), '--cases', str(cases)]
            with contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(generate_report.main([*argv, '--allow-incomplete']), 2)
                self.assertEqual(generate_report.main([str(draft), str(json_path), '--cases', str(cases), '--labels-only']), 2)
            self.assertIn('F01', stderr.getvalue())
            self.assertIn('脚本未定界', stderr.getvalue())
            self.assertNotIn('classification_fallback', stderr.getvalue())
            self.assertFalse(html_path.exists())
            self.assertFalse(html_path.with_suffix('.json').exists())
            self.assertFalse(json_path.exists())
            # A scripted component permits a type fallback within that component.
            cases.write_text(json.dumps([{**case, 'second_level_label': None} for case in worker_cases()]))
            with contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(generate_report.main(argv), 2)
            self.assertIn('classification_fallback.type', stderr.getvalue())
            fault['classification_fallback'] = {**classification, 'component': 'SDK故障'}
            draft.write_text(json.dumps(payload))
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                generate_report.main(argv)
            self.assertEqual(error.exception.code, 2)
            self.assertFalse(html_path.exists())
            fault['classification_fallback'] = {'type': WORKER_EXIT, 'reason': '取证显示 Worker 进程退出'}
            draft.write_text(json.dumps(payload))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(generate_report.main([str(draft), str(json_path), '--cases', str(cases), '--labels-only']), 0)
                self.assertEqual(generate_report.main(argv), 0)
            for path in (json_path, html_path.with_suffix('.json')):
                result = json.loads(path.read_text())
                report_fault = result['faults'][0]
                self.assertEqual({key: report_fault['conclusion'][key] for key in classification}, classification)
                self.assertEqual({key: result['incident_summary'][key] for key in classification}, classification)
                self.assertEqual(report_fault['label_matching']['fault_type_decision']['method'], 'catalog_fallback')
                self.assertNotIn('classification_fallback', report_fault)
            html = html_path.read_text()
            self.assertIn('故障域</div><div class="hero-metric-value">软件</div>', html)
            self.assertIn('故障组件</div><div class="hero-metric-value">Worker故障</div>', html)
            self.assertIn('故障类型依据：字典兜底（待核实）', html)
            self.assertNotIn(WORKER_EXIT, html)

    def test_label_collision_keeps_the_first_tasks_observations(self):
        payload = worker_report()
        payload["basic_info"]["kb_id"] = None
        payload["faults"][0]["evidence_traces"][0]["status_code"] = "9"
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            root = Path(tmp)
            draft = root / "draft.json"
            draft.write_text(json.dumps(payload))
            cases = root / "cases.json"
            cases.write_text(json.dumps(worker_cases()))
            output = root / "labelled.json"
            args = [str(draft), str(output), "--cases", str(cases), "--labels-only"]
            self.assertEqual(generate_report.main(args), 0)
            first = output.read_bytes()
            observation = root / "labelled.matching/report.json"
            self.assertTrue(observation.is_file())
            observation.write_text("first task")
            payload["report"]["title"] = "second task"
            draft.write_text(json.dumps(payload))
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(generate_report.main(args), 5)
            self.assertEqual(output.read_bytes(), first)
            self.assertEqual(observation.read_text(), "first task")
            self.assertFalse(list(root.glob("witty-report-*")))

    def test_agent_report_command_renders_the_rule_label(self):
        cases = worker_cases()
        payload = worker_report()
        payload['basic_info']['kb_id'] = None
        payload['faults'][0]['evidence_traces'][0]['status_code'] = '9'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'draft.json').write_text(json.dumps(payload))
            (root/'cases.json').write_text(json.dumps({'cases': cases}))
            with contextlib.redirect_stdout(io.StringIO()):
                code = generate_report.main([str(root/'draft.json'), str(root/'report.html'),
                                             '--cases', str(root/'cases.json')])
            self.assertEqual(code, 0)
            self.assertTrue((root/'report.html').is_file())
            source = json.loads((root/'report.json').read_text())
            fault = source['faults'][0]
            self.assertNotIn('first_level_label', fault['conclusion'])
            self.assertEqual(fault['conclusion']['domain'], '用户')
            self.assertEqual(fault['conclusion']['component'], '业务故障')
            self.assertEqual(fault['conclusion']['type'], '误操作故障-KVCache使用问题')
            self.assertEqual(fault['label_matching']['policy'], default_matching.POLICY)
