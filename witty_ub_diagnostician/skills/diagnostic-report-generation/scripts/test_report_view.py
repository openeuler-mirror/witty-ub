"""模型正文、历史报告和 HTML 交付使用同一份展示契约。"""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import render_report as renderer
from test_render_report_cli import report_data


class ReportViewTest(unittest.TestCase):
    def render(self, data):
        renderer.normalize_compat(data)
        original = deepcopy(data)
        self.assertEqual(renderer.validate(data)[0], [])
        html = renderer.render_report_html(data, renderer.DEFAULT_TEMPLATE, Path("report.json"))
        renderer.check_rendered_sections(data, html)
        self.assertEqual(data, original)
        return html

    def test_text_lists_and_plain_solution_in_both_layouts(self):
        for flat in (True, False):
            with self.subTest(flat=flat):
                data = report_data()
                if flat:
                    data["conclusion"] = data.pop("faults")[0]["conclusion"]
                fault = data if flat else data["faults"][0]
                fault["conclusion"]["key_findings"] = "连接 <Worker> 失败"
                fault.update(propagation={"chain": [{"label": "网络"}], "impact_scope": "客户端 A"},
                             solution="恢复服务；检查路由", source_code={"analysis": "调用失败",
                                                             "code_snippet": "a < b\nreturn;"})
                data["workflow"]["steps"] = [{"title": "取证", "api_calls": "POST /stats"}]
                html = self.render(data)
                for text in ("<li>连接 &lt;Worker&gt; 失败</li>", "客户端 A", "<li>恢复服务；检查路由</li>",
                             '<td class="ap-action">恢复服务；检查路由</td>', "<p>调用失败</p>",
                             "→ POST /stats<br>", "a &lt; b"):
                    self.assertIn(text, html)
                self.assertNotIn("短期措施（立即执行）", html)

    def test_legacy_fields_keep_details_and_escape_text(self):
        data = report_data()
        data["faults"][0].update(
            key_findings=["观察到异常"], affected_scope_pct="80%", affected_scope_desc="写入请求",
            root_cause={"confirmed_root_cause": "链路中断", "reasoning_chain": None,
                        "supporting_knowledge": ["参考一", {"case_no": "C2", "title": "参考二"}]},
            solution={"short_term": [{"action": "重试 <GET>", "expected_effect": "恢复", "risk": "LOW"}],
                      "verify": "复测"})
        data["action_plan"] = [{"action": "恢复", "fault_ids": "F01", "dependency": ["P0", "P1"],
                                "expected_outcome": "链路正常"}]
        html = self.render(data)
        for text in ("<li>观察到异常</li>", ">80%</div>", "写入请求", "参考一；C2；参考二",
                     "<li>重试 &lt;GET&gt;；预期效果：恢复；风险：LOW</li>", "<li>复测</li>",
                     'href="#fault-F01">F01</a>', 'class="ap-dep">P0；P1</td>', "<td>链路正常</td>"):
            self.assertIn(text, html)
        self.assertNotIn('href="#fault-F"', html)

    def test_boolean_strings_and_exclusion_notes_do_not_hide_evidence(self):
        data = report_data()
        data["faults"][0].update(simplified="false", root_cause={"reasoning_chain": [
            {"step_label": "H1", "title": "调用失败", "confirmed": "false", "excluded": "false"},
            {"step_label": "H2", "title": "网络", "excluded": "无法排除拥塞", "evidence": "缺少遥测"},
            {"step_label": "H3", "title": "排除网卡", "excluded": "true"},
        ]})
        html = self.render(data)
        self.assertEqual(html.count('class="chain-step excluded"'), 1)
        self.assertNotIn('class="chain-dot confirmed"', html)
        self.assertIn("缺少遥测；无法排除拥塞", html)

    def test_numeric_zero_and_percentages(self):
        data = report_data()
        data["statistics"]["top_hosts"] = [{"host": "worker", "pct": "75％"}]
        data["faults"][0]["latency"] = {"stages": [
            {"name": "SDK", "status": "ok", "p99": 0, "ratio": 0, "baseline": 0, "share": 0}]}
        html = self.render(data)
        self.assertIn('class="lg-pct">75%</span>', html)
        self.assertIn("0.0% 75.0%", html)
        self.assertEqual(html.count('class="lat-num">0</span>'), 3)
        self.assertIn('class="lat-ratio">0</span>', html)

    def test_reject_invalid_nested_data_with_path(self):
        cases = [
            ({"root_cause": {"reasoning_chain": v, "confirmed_root_cause": "存在根因"}},
             "root_cause.reasoning_chain") for v in (123, "网络中断", {}, [None], [{"step_label": "H1"}])
        ] + [
            ({"propagation": {"chain": [{"label": "A", "branches": [{"nodes": "网络"}]}]}},
             "propagation.chain[0].branches[0].nodes"),
            ({"latency": {"metrics": ["P99"]}}, "latency.metrics[0]"),
            ({"solution": {"long_term": [{"risk": "LOW"}]}}, "solution.long_term[0]"),
            ({"solution": {"verify": "A", "verification": ["B"]}}, "solution.verification"),
            ({"simplified": "no"}, "simplified"),
            ({"knowledge_matches": "案例一"}, "knowledge_matches"),
            ({"source_code": {"call_chain": "A→B"}}, "source_code.call_chain"),
            ({"source_code": {"call_chain": [{"function": "f", "code": [{}]}]}},
             "source_code.call_chain[0].code[0].text"),
            ({"label_matching": {"decision": "invalid"}}, "label_matching.decision"),
            ({"affected_scope_pct": "200%"}, "conclusion.affected_scope_pct"),
        ]
        for fields, path in cases:
            with self.subTest(fields=fields):
                data = report_data()
                data["faults"][0].update(fields)
                renderer.normalize_compat(data)
                errors, _ = renderer.validate(data)
                self.assertTrue(any(e.startswith("faults[0]." + path) for e in errors), errors)

    def test_content_checks_detect_same_count_wrong_text(self):
        data = report_data()
        data["faults"][0].update(
            solution={"short_term": ["措施甲", "措施乙"]},
            propagation={"chain": [{"label": "主链", "branches": [[{"label": "支链"}]]}]},
            source_code={"call_chain": [{"function": "send", "code": ["call();"]}]})
        html = self.render(data)
        for label in ("<li>措施甲</li>", ">支链</span>", ">send</code>"):
            with self.subTest(label=label), self.assertRaises(renderer.Fatal):
                renderer.check_rendered_sections(data, html.replace(label, "内容错误", 1))

    def test_cli_explanation_preserves_sidecar_and_blocks_invalid_publish(self):
        data = report_data()
        data["label_matching"] = {"policy": "fixed"}
        fields = {"id": "F01", "solution": "恢复服务", "key_findings": "异常",
                  "simplified": "false", "root_cause": {"confirmed_root_cause": "链路",
                                                         "supporting_knowledge": ["案例一"]}}
        with TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            source, explanation, out = (Path(tmp, name) for name in ("labelled.json", "explanation.json", "out.html"))
            source.write_text(json.dumps(data))
            explanation.write_text(json.dumps({"faults": [fields]}))
            args = [str(source), str(out), "--explanation", str(explanation)]
            self.assertEqual(renderer.main(args), 0)
            sidecar = json.loads(out.with_suffix(".json").read_text())["faults"][0]
            self.assertEqual({key: sidecar[key] for key in fields}, fields)
            self.assertEqual(sidecar["conclusion"]["key_findings"], [])
            saved = out.read_bytes()
            fields["root_cause"]["reasoning_chain"] = "链路中断"
            explanation.write_text(json.dumps({"faults": [fields]}))
            for option in ("--validate-only", str(out)):
                with redirect_stderr(io.StringIO()) as stderr:
                    self.assertEqual(renderer.main([str(source), option, *args[2:]]), 2)
                    self.assertIn("faults[0].root_cause.reasoning_chain", stderr.getvalue())
            self.assertEqual(saved, out.read_bytes())

    def test_import_style_render_checks_html_before_publishing(self):
        with TemporaryDirectory() as tmp, redirect_stderr(io.StringIO()):
            src, out = Path(tmp, "src.json"), Path(tmp, "out.html")
            src.write_text(json.dumps(report_data()))
            with patch.object(renderer, "render_report_html", return_value="<html></html>"):
                self.assertEqual(renderer.main([str(src), str(out), "--no-sidecar"]), 2)
            self.assertFalse(out.exists())


class LegacyImportViewTest(unittest.TestCase):
    def render_legacy(self, data):
        renderer.normalize_compat(data)
        original = deepcopy(data)
        html = renderer.render_report_html(data, renderer.DEFAULT_TEMPLATE, Path("old.json"),
                                           allow_incomplete=True)
        renderer.check_rendered_sections(data, html, allow_incomplete=True)
        self.assertEqual(data, original)
        return html

    def test_annotated_percentages_retain_original_scope_and_draw_numeric_part_only(self):
        data = report_data()
        data["basic_info"]["fault_ratio"] = "75%（仅已解析 <Trace>）"
        data["faults"][0]["conclusion"].update(affected_scope_pct="50.0（4/8）",
                                                affected_scope_desc="写入请求")
        data["statistics"]["top_pods"] = [
            {"pod": "worker", "fault": 4, "pct": "60.5%（重复计数）"},
            {"pod": "reader", "fault": True, "pct": "39.5（其余）"}]
        html = self.render_legacy(data)
        for expected in ("75%（仅已解析 &lt;Trace&gt;）", "50.0（4/8）；写入请求", ">50.0%</div>",
                         'class="fault-tag-sm">4</span>', 'class="fault-tag-sm">故障</span>',
                         "60.5%（重复计数）", "39.5（其余）", "0.0% 60.5%", "60.5% 100.0%"):
            self.assertIn(expected, html)
        self.assertNotIn("%%", html)

    def test_non_numeric_notes_do_not_create_percentages_or_donut(self):
        data = report_data()
        data["basic_info"]["fault_ratio"] = "4/22（仅样本）"
        data["faults"][0]["conclusion"]["affected_scope_pct"] = "无法独立量化"
        data["statistics"]["top_hosts"] = [{"host": "A", "pct": "2/2 trace"}, {"host": "B", "pct": "—"}]
        html = self.render_legacy(data)
        for text in ("4/22（仅样本）", "无法独立量化", "2/2 trace"):
            self.assertIn(text, html)
        self.assertNotIn('class="donut"', html)
        self.assertNotIn("无法独立量化%", html)
        self.assertNotIn("—%", html)

    def test_legacy_status_workflow_and_branch_nodes(self):
        data = report_data()
        data["basic_info"].update(parse_ok="是；任务成功", diagnosis_ok="否；缺少遥测")
        data["workflow"].update(api_calls=["GET /logs"], steps=[
            {"action": "核对事件", "result": "成功"}, {"name": "取证", "detail": "共 4 条"}])
        data["statistics"]["time_heatmap"] = [{"time": "19:04", "pct": 100, "level": 3, "spike": "4 条故障"}]
        data["faults"][0]["propagation"] = {"chain": [
            {"label": "源头", "branches": [{"nodes": ["故障 A", "故障 B"]}]}]}
        html = self.render_legacy(data)
        for text in ("是；任务成功", "否；缺少遥测", "解析完成", "诊断未完成", "GET /logs",
                     "核对事件", "取证", "共 4 条", "19:04</strong> · 4 条故障",
                     'class="pnode-label">故障 A</span>', 'class="pnode-label">故障 B</span>'):
            self.assertIn(text, html)
        self.assertNotIn("诊断完成", html)
        errors, _ = renderer.validate(data)
        for key in ("basic_info.parse_ok", "basic_info.diagnosis_ok", "workflow.steps[0].title",
                    "statistics.time_heatmap[0].spike", "faults[0].propagation.chain[0].branches[0].nodes[0]"):
            self.assertTrue(any(e.startswith(key) for e in errors), errors)

    def test_cli_strict_rejects_and_import_preserves_original_fields(self):
        data = report_data()
        data["basic_info"]["fault_ratio"] = "100%（仅 1 条）"
        data["workflow"]["steps"] = [{"name": "复查", "detail": "成功"}]
        with TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            src, out = Path(tmp, "old.json"), Path(tmp, "new.html")
            src.write_text(json.dumps(data))
            for arg in ("--validate-only", str(out)):
                self.assertEqual(renderer.main([str(src), arg]), 2)
                self.assertFalse(out.exists())
            self.assertIn("basic_info.fault_ratio", err.getvalue())
            self.assertEqual(renderer.main([str(src), str(out), "--allow-incomplete", "--check-sections"]), 0)
            self.assertIn("100%（仅 1 条）", out.read_text())
            saved = json.loads(out.with_suffix(".json").read_text())
            for key in ("basic_info", "workflow"):
                self.assertEqual(saved[key], data[key])
            self.assertNotIn("legacy_notes", saved)
