"""CLI regression tests for validation-only and rendering separation."""
import io
import multiprocessing
from concurrent.futures import ProcessPoolExecutor
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import render_report


def report_data() -> dict:
    return {
        "report": {
            "title": "校验模式回归",
            "report_id": "validation-test",
            "generated_at": "2026-10-27 18:00:00",
        },
        "basic_info": {
            "kb_id": "validation-kb",
            "kb_name": "校验资产库",
            "total_trace_cnt": 1,
        },
        "statistics": {},
        "workflow": {"session_id": "test-session", "total_steps": 0, "api_calls": 0, "duration": "1s", "steps": []},
        "faults": [
            {
                "id": "F01",
                "title": "合成故障",
                "role": "primary",
                "status": "suspected",
                "severity": "P3",
                "category": "latency",
                "conclusion": {
                    "first_level_label": None,
                    "second_level_label": None,
                    "one_line_conclusion": "用于验证 JSON 契约",
                },
            }
        ],
    }


class RenderReportCliTest(unittest.TestCase):
    def test_workflow_summary_requires_text_and_counts(self):
        for field in ("session_id", "duration", "total_steps", "api_calls"):
            invalid = [None, "", " \t", "null", "None", False, [], {}]
            invalid += [-1, 1.5, "2"] if field in ("total_steps", "api_calls") else [1]
            for value in invalid:
                with self.subTest(field=field, value=value):
                    data = report_data()
                    data["workflow"][field] = value
                    errors, _ = render_report.validate(data)
                    self.assertTrue(any(e.startswith(f"workflow.{field}:") for e in errors))

    def test_missing_workflow_stats_block_publication_and_are_marked_in_preview(self):
        data = report_data()
        data["workflow"] = {"steps": []}
        with tempfile.TemporaryDirectory() as temp:
            source, output = Path(temp, "draft.json"), Path(temp, "report.html")
            source.write_text(json.dumps(data), encoding="utf-8")
            for option in ("--validate-only", str(output)):
                with redirect_stderr(io.StringIO()) as stderr:
                    self.assertEqual(render_report.main([str(source), option]), 2)
                for field in ("session_id", "total_steps", "api_calls", "duration"):
                    self.assertIn(f"workflow.{field}", stderr.getvalue())
                self.assertFalse(output.exists())
                self.assertFalse(output.with_suffix(".json").exists())
            for index, workflow in enumerate((None, {"session_id": " ", "total_steps": None, "api_calls": [], "duration": "null"})):
                output = Path(temp, f"preview-{index}.html")
                data["workflow"] = workflow
                source.write_text(json.dumps(data), encoding="utf-8")
                with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                    self.assertEqual(render_report.main([str(source), str(output), "--allow-incomplete"]), 0)
                self.assertEqual(output.read_text().count('<div class="stat-num">未记录</div>'), 4)

    def test_workflow_duration_is_finalized_once_and_zero_counts_are_visible(self):
        data = report_data()
        data["workflow"]["_started_at"] = 1000.0
        with tempfile.TemporaryDirectory() as temp, redirect_stdout(io.StringIO()):
            source = Path(temp, "draft.json")
            source.write_text(json.dumps(data), encoding="utf-8")
            for name, now in (("first", 1042.5), ("rerender", 2000.0)):
                output = Path(temp, name + ".html")
                with patch.object(render_report.time, "time", return_value=now):
                    self.assertEqual(render_report.main([str(source), str(output)]), 0)
                html = output.read_text().split('id="workflow"')[1]
                self.assertIn('<div class="stat-num">test-session</div>', html)
                self.assertIn('<div class="stat-num">42.500s</div>', html)
                self.assertEqual(html.count('<div class="stat-num">0</div>'), 2)
                source = output.with_suffix(".json")
                workflow = json.loads(source.read_text())["workflow"]
                self.assertNotIn("_started_at", workflow)
                self.assertEqual(workflow["duration"], "42.500s")

    def test_null_incident_summary_blocks_validation_and_publication(self):
        data = report_data()
        with tempfile.TemporaryDirectory() as temp:
            source, output = Path(temp, "draft.json"), Path(temp, "report.html")
            for summary in (None, {"one_line_conclusion": None}):
                data["incident_summary"] = summary
                source.write_text(json.dumps(data), encoding="utf-8")
                for option in ("--validate-only", str(output)):
                    with self.subTest(summary=summary, option=option), redirect_stderr(io.StringIO()) as stderr:
                        self.assertEqual(render_report.main([str(source), option]), 2)
                        self.assertIn("incident_summary", stderr.getvalue())
                        self.assertFalse(output.exists())
                        self.assertFalse(output.with_suffix(".json").exists())

    def test_one_line_conclusions_require_text(self):
        data = report_data()
        conclusion = data["faults"][0]["conclusion"]
        flat = {**data, "conclusion": conclusion}
        del flat["faults"]
        for value in (None, "", " \t", "null", "None", 1, []):
            with self.subTest(value=value):
                conclusion["one_line_conclusion"] = value
                data["incident_summary"] = {"one_line_conclusion": value}
                errors, _ = render_report.validate(data)
                self.assertTrue(any("incident_summary.one_line_conclusion" in e for e in errors))
                self.assertTrue(any("faults[0].conclusion.one_line_conclusion" in e for e in errors))
                self.assertTrue(any("conclusion.one_line_conclusion" in e for e in render_report.validate(flat)[0]))
        del conclusion["one_line_conclusion"]
        self.assertTrue(any("conclusion.one_line_conclusion" in e for e in render_report.validate(flat)[0]))

    def test_single_fault_summary_uses_conclusion_when_only_metadata_is_present(self):
        data = report_data()
        data["incident_summary"] = {"primary_fault_id": "F01", "fault_count": 1}
        render_report.normalize_compat(data)
        self.assertEqual(render_report.validate(data)[0], [])
        html = render_report.render_report_html(data, render_report.DEFAULT_TEMPLATE, Path("source.json"))
        self.assertIn('<div class="hero-summary-text">用于验证 JSON 契约</div>', html)
        self.assertEqual(html.count('<div class="conclusion-text">用于验证 JSON 契约</div>'), 2)

    def test_multi_fault_requires_its_own_summary_even_with_valid_fault_conclusions(self):
        data = report_data()
        data["faults"].append({**data["faults"][0], "id": "F02", "role": "independent"})
        data["fault_relations"] = [{"from": "F01", "to": "F02", "type": "independent", "evidence": "不同节点"}]
        data["incident_summary"] = {"fault_count": 2}
        self.assertTrue(any("incident_summary.one_line_conclusion" in e for e in render_report.validate(data)[0]))
        data["incident_summary"]["one_line_conclusion"] = "两个节点分别出现故障"
        self.assertEqual(render_report.validate(data)[0], [])
        html = render_report.render_report_html(data, render_report.DEFAULT_TEMPLATE, Path("source.json"))
        self.assertIn('<div class="hero-summary-text">两个节点分别出现故障</div>', html)
        self.assertIn('<div class="conclusion-text">两个节点分别出现故障</div>', html)
        self.assertRegex(html, r'影响范围</div>\s*<div class="hero-metric-value">—</div>')

    def test_incomplete_preview_marks_missing_summary_and_conclusion(self):
        data = report_data()
        data["incident_summary"] = {"one_line_conclusion": None}
        data["faults"][0]["conclusion"]["one_line_conclusion"] = None
        with tempfile.TemporaryDirectory() as temp:
            source, output = Path(temp, "draft.json"), Path(temp, "report.html")
            source.write_text(json.dumps(data), encoding="utf-8")
            with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                self.assertEqual(render_report.main([str(source), str(output), "--allow-incomplete"]), 0)
            html = output.read_text(encoding="utf-8")
            self.assertIn('<div class="hero-summary-text">事件摘要待补充</div>', html)
            self.assertIn('<div class="conclusion-text">事件摘要待补充</div>', html)
            self.assertIn('<div class="conclusion-text">故障结论待补充</div>', html)

    def test_spec_accepts_json_keys_and_deduplicates_aliases(self):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = render_report.main(["--spec", "incident_summary,incident,knowledge_matches,share_bar"])
        self.assertEqual(code, 0)
        self.assertEqual(stdout.getvalue().count("### incident"), 1)
        for field in ("incident_summary{", "knowledge_matches[]", "share_bar.cls"):
            self.assertIn(field, stdout.getvalue())

    def test_empty_action_plan_shows_message_and_keeps_navigation(self):
        data = report_data()
        data["faults"][0]["solution"] = {"short_term": [" ", "无"], "verification": ["复测"]}
        plans = [
            [], None, {"priority": "P0"},
            [{"priority": p} for p in ("P0", "P0", "P1")],
            [{"title": " ", "detail": None}, None, "P0"],
            [{"action": value} for value in (None, "  ", "null", "None", "—", [], 1)],
        ]
        for plan in plans:
            with self.subTest(plan=plan):
                data["action_plan"] = plan
                errors, warnings = render_report.validate(data)
                self.assertEqual(errors, [])
                self.assertEqual(any(w.startswith("action_plan") for w in warnings), bool(plan))
                html = render_report.render_report_html(data, render_report.DEFAULT_TEMPLATE, Path("source.json"))
                render_report.check_rendered_sections(data, html)
                self.assertIn('href="#actionplan"', html)
                self.assertIn('id="actionplan"', html)
                self.assertIn('<div class="ap-empty">当前无建议的处置措施</div>', html)
                self.assertNotIn('<table class="ap-table">', html)
                statistics = html.split('id="statistics"', 1)[1].split('class="section-body"', 1)[0]
                self.assertIn('<span class="section-num">04</span>', statistics)
                self.assertEqual(render_report.section_names(data)[2:4], ["03 综合处置计划", "04 统计分析"])
        with self.assertRaisesRegex(render_report.Fatal, "综合处置计划"):
            render_report.check_rendered_sections(data, html.replace('class="ap-empty"', ""))

    def test_action_plan_prefers_explicit_actions_and_recovers_legacy_fields(self):
        data = report_data()
        data["faults"][0]["solution"] = {"short_term": ["无需汇总"]}
        data["action_plan"] = [
            {"action": "检查端口", "detail": "旧描述", "fault_ids": ["F01"]},
            {"title": "检查日志", "detail": "查看 <Worker> 日志", "priority": "P1"},
            {"action": " ", "detail": "复测"},
            {"title": "观察恢复情况"},
        ]
        html = render_report.render_report_html(data, render_report.DEFAULT_TEMPLATE, Path("source.json"))
        render_report.check_rendered_sections(data, html)
        section = html.split('id="actionplan"', 1)[1].split('id="statistics"', 1)[0]
        self.assertEqual(section.count('class="ap-action"'), 4)
        for action in ("检查端口", "检查日志：查看 &lt;Worker&gt; 日志", "复测", "观察恢复情况"):
            self.assertIn(f'class="ap-action">{action}</td>', section)
        for text in ("无需汇总", "旧描述", "当前无建议的处置措施"):
            self.assertNotIn(text, section)
        self.assertNotIn("action", data["action_plan"][1])

    def test_invalid_plan_merges_solutions_by_action_across_faults(self):
        data = report_data()
        data["action_plan"] = [{"priority": "P0"}]
        data["faults"][0]["solution"] = {"short_term": [" 检查端口 ", "检查端口"], "long_term": ["增加监控"]}
        data["faults"].append({**data["faults"][0], "id": "F02", "role": "independent",
                               "solution": {"short_term": [{"action": "收集日志"}], "long_term": ["检查端口"]}})
        html = render_report.render_report_html(data, render_report.DEFAULT_TEMPLATE, Path("source.json"))
        render_report.check_rendered_sections(data, html)
        section = html.split('id="actionplan"', 1)[1].split('id="statistics"', 1)[0]
        self.assertEqual(section.count('class="ap-action"'), 3)
        self.assertLess(section.index("检查端口"), section.index("收集日志"))
        self.assertLess(section.index("收集日志"), section.index("增加监控"))
        first = section.split("<tbody>", 1)[1].split("</tr>", 1)[0]
        self.assertIn("短期", first)
        for fid in ("F01", "F02"):
            self.assertEqual(first.count(f'href="#fault-{fid}"'), 1)
        self.assertIn("长期", section)
        self.assertNotIn("当前无建议的处置措施", section)
        self.assertEqual(render_report.section_names(data)[3], "04 综合处置计划")

    def test_solution_strings_render_as_single_items_and_feed_action_plan(self):
        short = "恢复目标 Worker 并确认路由刷新；对 39 状态对象先查询发布结果。"
        long = "四个窗口（19:04/19:13/19:21/19:29，约 8 分钟间隔）呈近似周期分布。"
        for flat in (True, False):
            with self.subTest(flat=flat):
                data = report_data()
                if flat:
                    data["conclusion"] = data.pop("faults")[0]["conclusion"]
                    target = data
                else:
                    target = data["faults"][0]
                target["solution"] = {"short_term": f" {short} ", "long_term": long,
                                      "verification": "复测 Worker"}
                render_report.normalize_compat(data)
                self.assertEqual(render_report.validate(data)[0], [])
                html = render_report.render_report_html(data, render_report.DEFAULT_TEMPLATE, Path("source.json"))
                for group, text in (("short-term", short), ("long-term", long), ("verify", "复测 Worker")):
                    section = html.split(f'class="solution-group {group}"', 1)[1].split("</ul>", 1)[0]
                    self.assertEqual(section.count("<li>"), 1)
                    self.assertIn(f"<li>{text}</li>", section)
                for text in (short, long):
                    self.assertIn(f'class="ap-action">{text}</td>', html)

    def test_blank_solution_strings_allow_legacy_fallback(self):
        solution = {"short_term": "  ", "long_term": "", "verification": " ",
                    "steps": [{"action": "检查日志"}], "conclusion": "复测"}
        render_report._compat_solution(solution)
        self.assertEqual(solution["short_term"], ["检查日志"])
        self.assertEqual(solution["long_term"], [])
        self.assertEqual(solution["verification"], ["复测"])

    def test_invalid_solution_fields_report_paths(self):
        data = report_data()
        fault = data["faults"][0]
        fault["solution"] = {"short_term": 1, "long_term": {"action": "检查"}, "verification": True}
        for path in ("faults[0].solution", "solution"):
            render_report.normalize_compat(data)
            errors, _ = render_report.validate(data)
            for field in ("short_term", "long_term", "verification"):
                self.assertIn(f"{path}.{field}: 必须是数组", errors)
            if "faults" in data:
                data.update(data.pop("faults")[0])

    def test_flat_report_without_plan_uses_legacy_solution_steps(self):
        data = report_data()
        data["conclusion"] = data.pop("faults")[0]["conclusion"]
        data["solution"] = {"steps": [{"action": "排查网络"}]}
        render_report.normalize_compat(data)
        html = render_report.render_report_html(data, render_report.DEFAULT_TEMPLATE, Path("source.json"))
        section = html.split('id="actionplan"', 1)[1].split('id="statistics"', 1)[0]
        self.assertIn('href="#fault-F01"', section)
        self.assertIn('class="ap-action">排查网络</td>', section)
        self.assertNotIn("action_plan", data)

    def test_mixed_action_plan_only_displays_valid_rows_and_preserves_sidecar(self):
        data = report_data()
        data["action_plan"] = [
            {"priority": "P0", "fault_ids": ["F01"], "action": "检查端口"},
            {"priority": "P0"},
            {"priority": "P1", "action": "验证恢复"},
        ]
        with tempfile.TemporaryDirectory() as temp, redirect_stdout(io.StringIO()) as stdout:
            source, output = Path(temp, "draft.json"), Path(temp, "report.html")
            source.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(render_report.main([str(source), str(output), "--check-sections"]), 0)
            html = output.read_text(encoding="utf-8")
            sidecar = json.loads(output.with_suffix(".json").read_text(encoding="utf-8"))
        self.assertEqual(sidecar["action_plan"], data["action_plan"])
        self.assertIn("action_plan[1].action", stdout.getvalue())
        self.assertIn("03 综合处置计划 · 04 统计分析", stdout.getvalue())
        self.assertIn('href="#actionplan"', html)
        self.assertEqual(html.count('class="ap-action"'), 2)
        self.assertLess(html.index("检查端口"), html.index("验证恢复"))
        with self.assertRaisesRegex(render_report.Fatal, "综合处置计划"):
            render_report.check_rendered_sections(data, html.replace('class="ap-action"', "", 1))

    def test_experience_citation_and_rendered_section_check(self):
        data = report_data()
        ref = {"experience_id": "51667dc4-7ca6-40ec-89a9-00d72ff48417", "experience_type": "WIKI",
               "name": "RDMA <现场>", "source_path": "data/wiki_hub/test.md", "search_query_used": "RPC",
               "used_in_stage": "stage_5_knowledge", "keywords_matched": ["RPC"],
               "adoption_status": "adopted_as_suggestion", "conflict_with_curated_knowledge": False,
               "content_quoted": "示例", "how_used_in_diagnosis": "核对日志", "confidence_on_reference": 0.7,
               "confidence_reason": "部分吻合"}
        data["experience_refs"] = [ref]
        self.assertEqual(render_report.validate(data)[0], [])
        html = render_report.render_report_html(data, render_report.DEFAULT_TEMPLATE, Path("source.json"))
        self.assertIn("RDMA &lt;现场&gt;", html)
        render_report.check_rendered_sections(data, html)
        with self.assertRaises(render_report.Fatal):
            render_report.check_rendered_sections(data, html.replace("workflow-step experience-ref", "workflow-step"))
        ref["conflict_with_curated_knowledge"] = True
        self.assertTrue(any("conflict_detail" in e for e in render_report.validate(data)[0]))

    def test_time_hotspot_accepts_normalized_heights_in_both_modes(self):
        for mode in ("fault", "latency"):
            with self.subTest(mode=mode):
                data = report_data()
                data["statistics"] = {
                    "heatmap_metric": mode,
                    "time_heatmap": [
                        {"time": "11:01", "pct": 0, "level": 0},
                        {"time": "11:04", "pct": 18.5, "level": 1},
                        {"time": "11:06", "pct": 100, "level": 3, "spike": True},
                    ],
                }
                if mode == "latency":
                    for slot in data["statistics"]["time_heatmap"]:
                        slot["lat_ms"] = slot["pct"] * 20

                errors, _ = render_report.validate(data)
                self.assertEqual(errors, [])
                html = render_report.render_report_html(
                    data, render_report.DEFAULT_TEMPLATE, Path("hotspot-test.json")
                )
                self.assertIn('style="height: 100%;"', html)
                if mode == "latency":
                    self.assertIn('2000<span style="font-size:9px;">ms</span>', html)

    def test_time_hotspot_rejects_out_of_range_and_nonfinite_heights(self):
        for pct in (-1, 100.01, 3010.3, float("nan"), float("inf"),
                    float("-inf"), "NaN", "Infinity", None, "bad"):
            with self.subTest(pct=pct):
                data = report_data()
                data["statistics"]["time_heatmap"] = [{"time": "11:06", "pct": pct}]
                errors, _ = render_report.validate(data)
                self.assertTrue(any(
                    "statistics.time_heatmap[0].pct" in error and "0~100" in error
                    for error in errors
                ), errors)

    def test_invalid_hotspot_height_blocks_validation_and_render_without_writes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "report.json"
            data = report_data()
            data["statistics"]["time_heatmap"] = [{"time": "11:06", "pct": 3010.3}]
            source.write_text(json.dumps(data), encoding="utf-8")
            for options in (["--validate-only"], [str(root / "out.html")]):
                with self.subTest(options=options), \
                        patch("sys.stderr", new_callable=io.StringIO) as stderr, \
                        patch.object(render_report, "render_report_html") as render:
                    result = render_report.main([str(source), *options])
                self.assertEqual(result, 2)
                self.assertIn("statistics.time_heatmap[0].pct", stderr.getvalue())
                render.assert_not_called()
                self.assertEqual(list(root.iterdir()), [source])

    @staticmethod
    def _overview_metric(label: str, mode: str, observed: float = 12.34) -> dict:
        return {
            "label": label,
            "value": "12.340 ms",
            "sub": "1小时桶 / GET / log-1",
            "tone": "warn",
            "source": {
                "endpoint": "/log_parse_result/metrics/latency",
                "request": {
                    "kb_id": "validation-kb",
                    "log_id": "log-1",
                    "operation": "GET",
                    "start_time": "2026-11-08 14:00:00",
                    "end_time": "2026-11-08 15:00:00",
                    "bucket_seconds": 3600,
                    "sample_mode": mode,
                },
                "response_path": "result.metrics[0].total_latency",
                "returned_points": 1,
                "observed_total_latency_ms": observed,
            },
        }

    def test_avg_and_p9999_cards_require_matching_single_bucket_sources(self):
        data = report_data()
        data["faults"][0]["latency"] = {
            "metrics": [
                self._overview_metric("平均时延", "avg"),
                self._overview_metric("P99.99 时延", "p9999"),
            ]
        }

        errors, _ = render_report.validate(data)
        self.assertEqual(errors, [])

        data["faults"][0]["latency"]["metrics"][1]["source"]["request"]["end_time"] = (
            "2026-11-08 16:00:00"
        )
        errors, _ = render_report.validate(data)
        self.assertTrue(any("除 sample_mode 外必须完全一致" in error for error in errors))

    def test_avg_card_without_source_is_rejected(self):
        data = report_data()
        data["faults"][0]["latency"] = {
            "metrics": [{"label": "平均时延", "value": "12.34ms"}]
        }

        errors, _ = render_report.validate(data)
        self.assertTrue(any("metrics/latency 同源请求" in error for error in errors))

    def test_avg_card_value_must_match_frontend_formatter(self):
        data = report_data()
        metric = self._overview_metric("平均时延", "avg")
        metric["value"] = "12.34ms"
        data["faults"][0]["latency"] = {"metrics": [metric]}

        errors, _ = render_report.validate(data)
        self.assertTrue(any("必须按前端格式显示" in error for error in errors))

        render_report.normalize_compat(data)
        errors, _ = render_report.validate(data)
        self.assertEqual(errors, [])
        self.assertEqual(metric["value"], "12.340 ms")

    def test_latency_card_uses_frontend_small_value_units(self):
        data = report_data()
        metric = self._overview_metric("P99.99 时延", "p9999", 0.0004)
        data["faults"][0]["latency"] = {"metrics": [metric]}

        render_report.normalize_compat(data)

        self.assertEqual(metric["value"], "0.400 us")
        errors, _ = render_report.validate(data)
        self.assertEqual(errors, [])

    def test_latency_card_uses_javascript_tie_rounding(self):
        data = report_data()
        metric = self._overview_metric("平均时延", "avg", 1.0625)
        data["faults"][0]["latency"] = {"metrics": [metric]}

        render_report.normalize_compat(data)

        self.assertEqual(metric["value"], "1.063 ms")

    def test_confidence_values_are_normalized_to_zero_one_numbers(self):
        data = report_data()
        data["faults"][0]["confidence"] = "high"
        data["faults"][0]["conclusion"]["confidence"] = "高90%"
        data["incident_summary"] = {"confidence": 90}
        data["fault_relations"] = [{"confidence": "高"}]

        render_report.normalize_compat(data)

        self.assertNotIn("confidence", data["faults"][0])
        self.assertEqual(data["faults"][0]["conclusion"]["confidence"], 0.9)
        self.assertEqual(data["incident_summary"]["confidence"], 0.9)
        self.assertEqual(data["fault_relations"][0]["confidence"], 0.9)
        errors, _ = render_report.validate(data)
        self.assertFalse([error for error in errors if "confidence" in error])

    def test_unknown_confidence_text_is_rejected(self):
        data = report_data()
        data["faults"][0]["conclusion"]["confidence"] = "大概90%"

        render_report.normalize_compat(data)
        errors, _ = render_report.validate(data)

        self.assertTrue(any("confidence" in error and "0~1" in error for error in errors))

    def test_rendered_confidence_is_always_a_percentage(self):
        data = report_data()
        data["faults"][0]["conclusion"]["confidence"] = 0.9
        data["incident_summary"] = {"primary_fault_id": "F01", "fault_count": 1}
        render_report.normalize_compat(data)

        html = render_report.render_report_html(
            data,
            render_report.DEFAULT_TEMPLATE,
            Path("confidence-test.json"),
        )

        self.assertIn('置信度</div><div class="hero-metric-value">90%</div>', html)
        self.assertIn('<span class="chip chip-conf">置信 90%</span>', html)
        self.assertNotIn("置信 high", html)
        self.assertNotIn("高90%", html)

    def test_missing_classification_uses_field_specific_placeholders(self):
        data = report_data()
        data["faults"][0]["conclusion"].update(
            domain=None, component=None, type=None,
        )
        render_report.normalize_compat(data)

        errors, _ = render_report.validate(data)
        self.assertEqual(errors, [])

        html = render_report.render_report_html(
            data,
            render_report.DEFAULT_TEMPLATE,
            Path("missing-fault-location-test.json"),
        )

        for value_class, count in (("hero-metric-value", 1), ("card-value", 2)):
            for label, placeholder in (("故障域", "未知故障"), ("故障组件", "-")):
                with self.subTest(value_class=value_class, label=label):
                    self.assertEqual(
                        html.count(f'{label}</div><div class="{value_class}">{placeholder}</div>'),
                        count,
                    )

    def test_roster_and_archives_use_the_same_fault_metrics(self):
        data = report_data()
        primary = data["faults"][0]
        primary["conclusion"].update(affected_scope_pct=0.1, affected_scope_desc="1/1001", confidence=0.75)
        secondary = report_data()["faults"][0]
        secondary.update(id="F02", role="secondary", affected_scope="旧范围", confidence=0.6)
        secondary["conclusion"].update(affected_scope_pct=0, confidence=0)
        data["faults"].append(secondary)
        data["incident_summary"] = {"fault_count": 2, "one_line_conclusion": "两个故障", "confidence": 0.82}
        data["fault_relations"] = [{"from": "F01", "to": "F02", "type": "causes", "evidence": "同窗传播"}]
        data["basic_info"]["trace_counts"] = None
        render_report.normalize_compat(data)
        self.assertEqual(render_report.validate(data)[0], [])

        def check_metrics(expected):
            html = render_report.render_report_html(data, render_report.DEFAULT_TEMPLATE, Path("source.json"))
            roster = html.split('id="roster"', 1)[1].split('</table>', 1)[0]
            for fid, scope, confidence in expected:
                row = roster.split(f'href="#fault-{fid}"', 1)[1].split('</tr>', 1)[0]
                self.assertIn(f'<td class="roster-scope">{scope}</td>', row)
                self.assertIn(f'<td class="mono">{confidence}</td>', row)
                archive = html.split(f'id="fault-{fid}"', 1)[1].split('</details>', 1)[0]
                scope_card = archive.split('影响范围</div>', 1)[1].lstrip()
                self.assertTrue(scope_card.startswith(f'<div class="card-value">{scope}</div>'))
                self.assertIn(f'置信度</div><div class="card-value">{confidence}</div>', archive)
                if confidence != "—":
                    self.assertIn(f'置信 {confidence}</span>', archive)

        check_metrics([("F01", "0.1%", "75%"), ("F02", "0%", "0%")])
        self.assertNotIn("confidence", secondary)
        self.assertNotIn("affected_scope", secondary)
        primary["conclusion"].update(affected_scope_pct=None, affected_scope_desc=None, confidence=None)
        secondary.update(affected_scope="旧范围", confidence=0.6)
        secondary["conclusion"].update(affected_scope_pct="", confidence=None)
        render_report.normalize_compat(data)
        check_metrics([("F01", "—", "—"), ("F02", "旧范围", "60%")])
        primary["conclusion"]["affected_scope_desc"] = "仅 <worker-1>"
        check_metrics([("F01", "仅 &lt;worker-1&gt;", "—")])

    def test_multi_fault_sidecar_and_cards_use_primary_classification(self):
        data = report_data()
        primary = data["faults"][0]
        primary["conclusion"].update(
            domain="软件", component="Worker故障",
            type="Worker故障-进程申请不到CPU/内存/IO等资源",
            affected_scope_pct=0, affected_scope_desc="主故障范围",
        )
        primary.update(confidence=0.94, affected_scope="旧报告范围")
        secondary = {
            **primary, "id": "F02", "role": "secondary", "confidence": 0.61,
            "conclusion": {
                "first_level_label": "硬件故障", "second_level_label": "网卡故障-丢包",
                "one_line_conclusion": "次生故障出现网卡丢包",
                "affected_scope_pct": 18, "affected_scope_desc": "次生故障范围",
            },
        }
        data["faults"].insert(0, secondary)
        impact = "impact_scope_" * 30
        data["incident_summary"] = {
            "primary_fault_id": "F01", "one_line_conclusion": "两个故障",
            "fault_count": 2, "confidence": 0.82, "overall_impact": impact,
        }
        data["fault_relations"] = [{"from": "F01", "to": "F02", "type": "causes", "evidence": "同窗传播"}]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "draft.json"
            output = root / "report.html"
            source.write_text(json.dumps(data), encoding="utf-8")
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(render_report.main([str(source), str(output)]), 0)
            html = output.read_text(encoding="utf-8")
            sidecar = json.loads(output.with_suffix(".json").read_text(encoding="utf-8"))

        summary = sidecar["incident_summary"]
        self.assertEqual((summary["domain"], summary["component"], summary["type"]),
                         ("软件", "Worker故障", "Worker故障-进程申请不到CPU/内存/IO等资源"))
        self.assertEqual(summary["overall_impact"], impact)
        self.assertEqual(summary["confidence"], 0.82)
        self.assertEqual(sidecar["faults"][0]["conclusion"]["confidence"], 0.61)
        self.assertEqual(sidecar["faults"][1]["conclusion"]["confidence"], 0.94)
        self.assertEqual(sidecar["faults"][1]["conclusion"]["affected_scope_desc"], "主故障范围")
        self.assertEqual(sidecar["faults"][0]["conclusion"]["type"], "网卡故障-丢包")
        for fault in sidecar["faults"]:
            self.assertNotIn("confidence", fault)
            self.assertNotIn("affected_scope", fault)
            self.assertNotIn("first_level_label", fault["conclusion"])
            self.assertNotIn("second_level_label", fault["conclusion"])
        self.assertEqual(html.count(impact), 1)
        self.assertIn(f'<div class="card-sub">总体影响：{impact}</div>', html)
        self.assertIn('<div class="hero-metric-value">0%</div>', html)
        self.assertEqual(html.count('<div class="card-value">0%</div>'), 2)
        self.assertEqual(html.count('<div class="card-value">18%</div>'), 1)
        self.assertIn('置信度</div><div class="hero-metric-value">82%</div>', html)
        self.assertIn('置信度</div><div class="card-value">82%</div>', html)
        self.assertIn('置信度</div><div class="card-value">94%</div>', html)
        self.assertIn('置信度</div><div class="card-value">61%</div>', html)
        self.assertNotIn('>故障类型</div>', html)
        self.assertNotIn('Worker故障-进程申请不到CPU/内存/IO等资源', html)
        self.assertIn('<span class="chip chip-conf">置信 94%</span>', html)
        self.assertIn('<span class="chip chip-conf">置信 61%</span>', html)
        self.assertNotIn('>故障标签<', html)

    def test_classification_must_follow_one_taxonomy_branch(self):
        data = report_data()
        data["faults"][0]["conclusion"].update(
            domain="软件", component="URMA故障", type="网卡故障-丢包",
        )
        errors, _ = render_report.validate(data)
        self.assertTrue(any("conclusion.type" in error for error in errors))

    def test_validate_only_does_not_load_template_or_write_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "report.json"
            source.write_text(json.dumps(report_data()), encoding="utf-8")
            missing_template = root / "missing-template.html"
            stdout = io.StringIO()

            with patch.dict("os.environ", {"WITTY_REPORT_DIR": str(root / "reports")}), \
                    redirect_stdout(stdout):
                result = render_report.main([
                    str(source),
                    "--validate-only",
                    "--template",
                    str(missing_template),
                ])

            self.assertEqual(result, 0)
            self.assertIn("JSON 校验通过（未生成 HTML）", stdout.getvalue())
            self.assertEqual(list(root.rglob("*.html")), [])
            self.assertEqual(list((root / "reports").rglob("*.json")), [])

    def test_validate_only_and_render_use_the_same_rejection_contract(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "report.json"
            invalid = report_data()
            invalid["faults"][0]["severity"] = "critical"
            source.write_text(json.dumps(invalid), encoding="utf-8")

            with patch("sys.stderr", new_callable=io.StringIO) as validation_error:
                validation_result = render_report.main([str(source), "--validate-only"])
            with patch("sys.stderr", new_callable=io.StringIO) as render_error:
                render_result = render_report.main([str(source), str(root / "out.html")])

            self.assertEqual(validation_result, 2)
            self.assertEqual(render_result, 2)
            self.assertIn("severity", validation_error.getvalue())
            self.assertEqual(validation_error.getvalue(), render_error.getvalue())
            self.assertFalse((root / "out.html").exists())

    def test_validate_only_rejects_output_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "report.json"
            source.write_text(json.dumps(report_data()), encoding="utf-8")

            with patch("sys.stderr", new_callable=io.StringIO) as stderr:
                result = render_report.main([
                    str(source), str(root / "out.html"), "--validate-only"
                ])

            self.assertEqual(result, 2)
            self.assertIn("不接受输出 HTML 路径", stderr.getvalue())
            self.assertFalse((root / "out.html").exists())


class TimeHotspotChartTest(unittest.TestCase):
    def test_full_timestamps_share_one_date_and_keep_original_times(self):
        data = report_data()
        slots = [{"time": f"2026-12-14 22:{minute}:00", "level": 1, "pct": 50}
                 for minute in range(36, 49)]
        data["statistics"] = {"time_heatmap": slots}
        original = json.dumps(slots)
        html = render_report.render_report_html(
            data, render_report.DEFAULT_TEMPLATE, Path("hotspots.json")
        )

        self.assertIn('<span class="tchart-date">2026-12-14</span>', html)
        self.assertEqual(html.count('<span class="ttime">'), len(slots))
        for slot in slots:
            self.assertIn(f'title="{slot["time"]}"', html)
            self.assertIn(f'<span class="ttime">{slot["time"][11:16]}</span>', html)
        self.assertEqual(json.dumps(slots), original)

    def test_midnight_labels_keep_dates_seconds_and_input_order(self):
        data = report_data()
        data["statistics"] = {"time_heatmap": [
            {"time": "2026-12-31 23:59:00", "level": 1, "pct": 1},
            {"time": "2027-01-01 00:00:30", "level": 3, "pct": 100},
        ]}
        html = render_report.render_report_html(
            data, render_report.DEFAULT_TEMPLATE, Path("midnight.json")
        )
        self.assertNotIn('class="tchart-date"', html)
        self.assertLess(html.index('class="ttime">2026-12-31<br>23:59</span>'),
                        html.index('class="ttime">2027-01-01<br>00:00:30</span>'))

    def test_regular_and_zero_only_series_keep_the_linear_scale(self):
        for values in ([], [0, 0], [0, 100], [10, 20, 50, 100], [90, 100]):
            with self.subTest(values=values):
                stats = {"time_heatmap": [{"pct": v} for v in values]}
                chart = render_report._time_hotspot_chart(stats)
                self.assertIsNone(chart["axis"])
                self.assertEqual([s["height"] for s in chart["slots"]], list(values))
                self.assertFalse(any(s["broken"] for s in chart["slots"]))

    def test_broken_scale_skips_only_an_empty_interval_and_preserves_evidence(self):
        stats = {"time_heatmap": [{"pct": v} for v in [0, 2, 3, 80, 100]]}
        original = json.dumps(stats)
        chart = render_report._time_hotspot_chart(stats)

        self.assertEqual(chart["axis"]["ticks"],
                         [(0, "0%"), (40, "3.6%"), (52, "64%"), (100, "100%")])
        self.assertEqual([s["broken"] for s in chart["slots"]],
                         [False, False, False, True, True])
        heights = [s["height"] for s in chart["slots"]]
        self.assertEqual(heights, sorted(heights))
        self.assertEqual((heights[0], heights[-1]), (0, 100))
        self.assertTrue(all(0 <= h <= 40 or 52 <= h <= 100 for h in heights))
        self.assertAlmostEqual(heights[1] / heights[2], 2 / 3)
        self.assertAlmostEqual((heights[3] - 52) / (heights[4] - 52), 16 / 36)
        self.assertEqual(json.dumps(stats), original)

    def test_small_gap_and_gradual_growth_do_not_trigger_a_break(self):
        for values in ([0.001, 0.01, 1, 2, 5, 10, 20, 50, 100], [1, 4, 16, 64, 100]):
            with self.subTest(values=values):
                chart = render_report._time_hotspot_chart(
                    {"time_heatmap": [{"pct": v} for v in values]}
                )
                self.assertIsNone(chart["axis"])

    def test_latency_axis_uses_actual_milliseconds_and_shows_zero_as_ms(self):
        data = report_data()
        data["statistics"] = {
            "heatmap_metric": "latency",
            "time_heatmap": [
                {"time": f"11:{i:02d}", "pct": value / 10,
                 "lat_ms": value, "level": 3, "spike": i == 4}
                for i, value in enumerate([0, 1, 2, 900, 1000])
            ],
        }
        self.assertEqual(render_report.validate(data)[0], [])
        html = render_report.render_report_html(
            data, render_report.DEFAULT_TEMPLATE, Path("broken-latency.json")
        )
        self.assertIn('class="tchart has-break"', html)
        self.assertIn('<span class="ttime">11:00</span>', html)
        self.assertEqual(html.count('<svg class="tbreak"'), 3)  # axis + two tall bars
        self.assertIn("省略 2.4 ms～720 ms 区间", html)
        self.assertIn('>1000 ms</span>', html)
        self.assertIn('0<span style="font-size:9px;">ms</span>', html)
        self.assertIn('1000<span style="font-size:9px;">ms</span>', html)

    def test_missing_or_nonfinite_latency_cannot_create_a_broken_axis(self):
        for value in (None, "bad", -1, float("inf"), float("nan")):
            with self.subTest(value=value):
                chart = render_report._time_hotspot_chart({
                    "heatmap_metric": "latency",
                    "time_heatmap": [{"pct": 1, "lat_ms": value},
                                     {"pct": 100, "lat_ms": 1000}],
                })
                self.assertIsNone(chart["axis"])


def _render_concurrently(root, index):
    work = root / f"task-{index}"
    work.mkdir()
    marker = f"task-{index}-marker"
    data = report_data()
    data["report"]["title"] = marker
    source = work / "labelled.json"
    source.write_text(json.dumps(data))
    matching = source.with_suffix(".matching")
    matching.mkdir()
    (matching / "report.json").write_text(json.dumps(marker))
    with patch.dict("os.environ", {"WITTY_REPORT_DIR": str(root), "WITTY_API_BASE": ""}), \
            patch.object(render_report.time, "strftime", return_value="20261001_090000"), \
            redirect_stdout(io.StringIO()):
        return render_report.main([str(source)])


class PublishTest(unittest.TestCase):
    def test_concurrent_same_second_preserves_all_reports_and_companions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kb = root / "validation-kb"
            kb.mkdir()
            old = kb / "report_validation-kb_20260901_090000.html"
            old.write_text("old")
            old.with_suffix(".json").write_text("{}")
            base = "report_validation-kb_20261001_090000"
            (kb / (base + ".json")).write_text("orphan")
            (kb / (base + "_1.matching")).mkdir()
            count = 8
            with ProcessPoolExecutor(max_workers=4, mp_context=multiprocessing.get_context("spawn")) as pool:
                results = list(pool.map(_render_concurrently, [root] * count, range(count)))
            self.assertEqual(results, [0] * count)
            self.assertEqual(old.read_text(), "old")
            self.assertEqual(old.with_suffix(".json").read_text(), "{}")
            self.assertEqual((kb / (base + ".json")).read_text(), "orphan")
            self.assertEqual(list((kb / (base + "_1.matching")).iterdir()), [])
            markers = []
            for output in kb.glob(base + "*.html"):
                marker = json.loads(output.with_suffix(".json").read_text())["report"]["title"]
                self.assertIn(marker, output.read_text())
                self.assertEqual(json.loads((output.with_suffix(".matching") / "report.json").read_text()), marker)
                markers.append(marker)
            self.assertCountEqual(markers, [f"task-{i}-marker" for i in range(count)])
            self.assertFalse(list(kb.glob(".publish-*")))

    def test_explicit_output_refuses_overwrite_even_without_sidecar(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stderr(io.StringIO()):
            source = Path(tmp, "draft.json")
            source.write_text(json.dumps(report_data()))
            output = Path(tmp, "report.html")
            output.write_text("old")
            self.assertEqual(render_report.main([str(source), str(output), "--no-sidecar"]), 5)
            self.assertEqual(output.read_text(), "old")

    def test_html_commit_failure_rolls_back_both_companions(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stderr(io.StringIO()):
            source = Path(tmp, "draft.json")
            source.write_text(json.dumps(report_data()))
            source.with_suffix(".matching").mkdir()
            output = Path(tmp, "report.html")
            rename = Path.rename

            def fail_on_html(path, target):
                if target == output:
                    self.assertTrue(target.with_suffix(".json").is_file())
                    self.assertTrue(target.with_suffix(".matching").is_dir())
                    raise OSError("commit failed")
                return rename(path, target)

            with patch.object(Path, "rename", fail_on_html):
                self.assertEqual(render_report.main([str(source), str(output)]), 5)
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), ["draft.json", "draft.matching"])

    def test_companion_copy_failure_does_not_publish_partial_files(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stderr(io.StringIO()):
            source = Path(tmp, "draft.json")
            source.write_text(json.dumps(report_data()))
            source.with_suffix(".matching").mkdir()
            with patch.object(render_report.shutil, "copytree", side_effect=OSError("copy failed")):
                self.assertEqual(render_report.main([str(source), str(Path(tmp, "report.html"))]), 5)
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), ["draft.json", "draft.matching"])


if __name__ == "__main__":
    unittest.main()
