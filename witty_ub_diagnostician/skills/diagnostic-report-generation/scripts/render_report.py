#!/usr/bin/env python3
"""渲染诊断报告 HTML（diagnostic-report-generation Skill 的渲染器）。

用法：
    python3 scripts/render_report.py <data.json> [out.html] [--kb-id <id>] [--no-sidecar]
    python3 scripts/render_report.py <data.json> --validate-only
    python3 scripts/render_report.py --spec [section]

约定：
    - 输入是**一个** JSON 文件（即报告的全部模板变量），不要在命令行上传大段 JSON。
    - 默认输出 <WITTY_REPORT_DIR>/<kb_id>/report_<kb_id>_<时间戳>.html，同目录写
      同名侧车 .json（原样报告数据，供前端列表展示与复现渲染）。
      WITTY_REPORT_DIR 未设置时回落 /tmp/reports（本地调试用）。
    - 同秒发布自动追加序号。显式传 out.html 时若目标已占用，拒绝覆盖。
    - 若标签 JSON 旁存在同名 ``.matching`` 观测旁车目录（标签步骤产出），渲染会把
      它复制到报告同目录的 ``<stem>.matching/``，使 HTML / 侧车 / 观测旁车同目录，
      供自动训练与重渲染按原文复用；没有旁车时该步骤自动跳过。
    - ``--validate-only`` 只加载并校验 JSON，不加载模板、不写 HTML/侧车/观测旁车。
    - 成功时只回显 ≤15 行摘要；数据/校验失败 exit 2，模板缺失 exit 3，
      缺 jinja2 exit 4，写盘失败 exit 5。
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager, ExitStack
from decimal import Decimal, ROUND_HALF_UP
import fcntl
import html as html_lib
from html.parser import HTMLParser
import json
import math
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory

from error_features import validate_error
from fault_observations import add_explanation
from fault_classification import (
    CLASSIFICATION_FIELDS,
    classification_from_case_labels,
    complete_classification,
    fault_taxonomy,
    migrate_classification,
    primary_fault,
    taxonomy_error,
    update_incident_classification,
)
from latency_features import validate_features
from report_view import SOLUTION_FIELDS, build_report_view, prepare_legacy_view

SKILL_DIR = Path(__file__).resolve().parent.parent
DEFAULT_TEMPLATE = SKILL_DIR / "templates" / "report.html"
FALLBACK_OUT_DIR = Path("/tmp/reports")
KB_SLUG_FALLBACK = "unknown"

ROLE_ENUM = ("primary", "secondary", "independent")
STATUS_ENUM = ("confirmed", "suspected", "excluded")
SEVERITY_ENUM = ("P1", "P2", "P3")
CATEGORY_ENUM = ("error", "latency", "mixed")
STAGE_STATUS_ENUM = ("ok", "warn", "bottleneck")
SHARE_CLS_ENUM = ("s-ok", "s-warn", "s-bottleneck")
TRACE_KIND_ENUM = ("latency", "error")
EVIDENCE_TRACES_MAX = 5

# 报告数据层的置信度统一为 0~1 浮点数。以下映射只用于兼容存量报告中
# 没有数值的定性写法；新报告仍必须直接产出数值。
CONFIDENCE_LABELS = {
    "veryhigh": 0.95,
    "极高": 0.95,
    "high": 0.90,
    "高": 0.90,
    "mediumhigh": 0.80,
    "中高": 0.80,
    "medium": 0.60,
    "中": 0.60,
    "low": 0.30,
    "低": 0.30,
    "verylow": 0.10,
    "极低": 0.10,
}

REQUIRED_TOP = ("report", "basic_info", "statistics", "workflow")

# 仅用于识别「同一套 share_bar 里混进了另一种操作」的启发式名单
GET_ONLY_STAGES = (
    "SDK RPC（SDK→Master）",
    "Master 处理",
    "Master RPC（Master→Worker）",
    "Worker 查询元数据",
    "Local Worker 内部",
    "Remote Worker 内部",
)
SET_ONLY_STAGES = ("客户端 SDK 段", "Worker 写处理", "数据面未观测")


class Fatal(Exception):
    """数据/环境级错误：携带一句可直接定位的提示。"""

    def __init__(self, message: str, hint: str = "", code: int = 2):
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.code = code


# --------------------------------------------------------------------------- #
# 校验
# --------------------------------------------------------------------------- #
def _as_num(value):
    try:
        return float(str(value).strip().rstrip("%").replace(",", ""))
    except (TypeError, ValueError):
        return None


def _format_frontend_latency(value):
    """Match App.vue formatLatencyTooltipValue for a total_latency value in ms."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    if number == 0:
        return "0"

    def fixed(candidate):
        # JS Number.toFixed chooses the larger integer on an exact tie. Python's
        # native formatting uses ties-to-even, so round the exact IEEE float with
        # ROUND_HALF_UP to preserve App.vue behavior at boundary values too.
        rounded = Decimal.from_float(candidate).quantize(
            Decimal("0.001"), rounding=ROUND_HALF_UP
        )
        return f"{rounded:.3f}"

    value_us = number * 1000
    if float(fixed(number)) != 0:
        return f"{fixed(number)} ms"
    if float(fixed(value_us)) != 0:
        return f"{fixed(value_us)} us"
    return f"{fixed(value_us * 1000)} ns"


def _coerce_confidence(value):
    """把存量置信度写法转成 0~1 float；无法识别时返回原值供校验报错。"""
    if value is None or isinstance(value, bool):
        return value

    number = None
    has_percent = False
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return value
        has_percent = "%" in text or "％" in text
        numeric_text = text.replace(",", "")
        match = re.search(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)", numeric_text)
        if match:
            residual = numeric_text[:match.start()] + numeric_text[match.end():]
            residual = re.sub(r"[%％\s_:\-()（）\[\]]+", "", residual).lower()
            allowed_residuals = set(CONFIDENCE_LABELS) | {"confidence", "置信", "置信度"}
            if residual and residual not in allowed_residuals:
                return value
            number = float(match.group(0))
        else:
            label = re.sub(r"[\s_\-]+", "", text).lower()
            return CONFIDENCE_LABELS.get(label, value)
    else:
        return value

    if not math.isfinite(number):
        return value
    if has_percent or number > 1:
        number /= 100
    if 0 <= number <= 1:
        return round(number, 2)
    return value


def _normalize_confidences(value):
    """递归归一化所有 confidence / confidence_on_reference 字段。"""
    if isinstance(value, dict):
        for key, child in value.items():
            if key in ("confidence", "confidence_on_reference"):
                value[key] = _coerce_confidence(child)
            else:
                _normalize_confidences(child)
    elif isinstance(value, list):
        for child in value:
            _normalize_confidences(child)


def _check_confidences(value, path, errors):
    """报告内所有置信度字段必须在归一化后满足同一数值契约。"""
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}" if path else key
            if key in ("confidence", "confidence_on_reference"):
                if child is None:
                    continue
                if isinstance(child, bool) or not isinstance(child, (int, float)):
                    errors.append(
                        f"{child_path}: 必须是 0~1 数值（存量 high/高/高90% 会自动兼容转换）"
                    )
                elif not math.isfinite(float(child)) or not 0 <= float(child) <= 1:
                    errors.append(f"{child_path}: 必须在 0~1 范围内")
            else:
                _check_confidences(child, child_path, errors)
    elif isinstance(value, list):
        for i, child in enumerate(value):
            _check_confidences(child, f"{path}[{i}]", errors)


def _format_confidence(value) -> str:
    """HTML 展示统一为百分比；数据层仍保留 0~1 float。"""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return "—"
    pct = round(float(value) * 100)
    return f"{pct}%"


def _check_enum(path, value, enum, errors, required=True):
    if value is None or value == "":
        if required:
            errors.append(f"{path}: 缺少必填字段（{ '|'.join(enum) }）")
        return
    if value not in enum:
        errors.append(f"{path}: {value!r} 不是合法取值（{'|'.join(enum)}）")


def _summary_text(value):
    if not isinstance(value, str) or value.strip().lower() in ("", "null", "none"):
        return ""
    return value


def _action_text(item):
    def text(value):
        value = _summary_text(value).strip()
        return "" if value.lower() in ("-", "—", "n/a", "无", "暂无", "当前无建议的处置措施") else value

    if not isinstance(item, dict):
        return text(item)
    action = text(item.get("action"))
    if action:
        return action
    title, detail = text(item.get("title")), text(item.get("detail"))
    if title and detail and not detail.startswith(title):
        return f"{title}：{detail}"
    return detail or title


def _plan_actions(data, warnings=None):
    """兼容旧计划中的 title/detail，保留原始侧车数据。"""
    plan = data.get("action_plan")
    if plan is None:
        return []
    if not isinstance(plan, list):
        if warnings is not None:
            warnings.append("action_plan: 应为数组，已跳过该字段")
        return []
    actions = []
    for i, item in enumerate(plan):
        action = _action_text(item) if isinstance(item, dict) else ""
        if not action:
            if warnings is not None:
                warnings.append(f"action_plan[{i}].action: 缺少有效处置操作，已跳过该条")
            continue
        actions.append({**item, "action": action})
    return actions


def _visible_actions(data):
    """优先采用事件级计划，否则依次汇总短期、长期及未分类的逐故障措施。"""
    actions = _plan_actions(data)
    if actions:
        return actions

    faults = data.get("faults") or [{"id": "F01", "solution": data.get("solution")}]
    merged = {}
    for field, term in (("short_term", "短期"), ("long_term", "长期"), (None, "未分类")):
        for fault in faults:
            solution = fault.get("solution") if isinstance(fault, dict) else None
            if isinstance(solution, str) and field is None:
                items = [solution]
            elif isinstance(solution, dict):
                items = solution.get(field)
            else:
                continue
            if not isinstance(items, list):
                continue
            for item in items:
                action = _action_text(item)
                if not action:
                    continue
                row = merged.setdefault(action, {"solution_term": term, "action": action, "fault_ids": []})
                if fault.get("id") and fault["id"] not in row["fault_ids"]:
                    row["fault_ids"].append(fault["id"])
    return list(merged.values())


def _is_count(value):
    return type(value) is int and value >= 0


def _check_conclusion(path, conclusion, errors):
    if not isinstance(conclusion, dict):
        return
    if not _summary_text(conclusion.get("one_line_conclusion")):
        errors.append(f"{path}.one_line_conclusion: 必须填写非空的故障结论")
    # Older callers may validate a saved report directly, before normalization.
    if "domain" not in conclusion and "first_level_label" in conclusion:
        return
    for field in CLASSIFICATION_FIELDS:
        if field not in conclusion:
            errors.append(f"{path}.{field}: 必填（历史报告兼容 null）")
        elif conclusion[field] is not None and not isinstance(conclusion[field], str):
            errors.append(f"{path}.{field}: 必须是字符串或 null")
    values = tuple(conclusion.get(field) for field in CLASSIFICATION_FIELDS)
    if any(value is not None and not isinstance(value, str) for value in values):
        return
    try:
        invalid = taxonomy_error(*values)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise Fatal("无法读取 references/log_label.json", str(exc)) from exc
    if invalid:
        errors.append(f"{path}.{invalid}: 必须取自 references/log_label.json 中对应层级的同一条路径")


def _check_fixed_label(path, target, errors):
    matching = target.get("label_matching") or {}
    selection = matching.get("fault_type_decision")
    conclusion = target.get("conclusion")
    if not isinstance(conclusion, dict):
        return
    decision = matching.get("decision") or {}
    script_domain, script_component, _ = classification_from_case_labels(decision.get("label"), None)
    if script_component and (conclusion.get("domain"), conclusion.get("component")) != (script_domain, script_component):
        errors.append(f"{path}.conclusion: domain / component 必须与脚本定界结果一致")
    if not isinstance(selection, dict):
        return
    if "classification" in selection:
        actual = complete_classification(conclusion)
        if actual is None:
            errors.append(f"{path}.conclusion: 新报告必须有完整的 domain / component / type")
        elif (actual != complete_classification(selection["classification"])
              or actual[2] != selection.get("label")):
            errors.append(f"{path}.conclusion: 故障分类必须与标签选择策略及 fault_type_decision.label 一致")
        return
    if "domain" not in decision:
        return
    model_class = decision.get("label")
    fault_type = selection.get("label")
    expected = classification_from_case_labels(model_class, fault_type)
    actual = tuple(conclusion.get(field) for field in CLASSIFICATION_FIELDS)
    if expected != actual or expected[2] != fault_type:
        errors.append(f"{path}.conclusion: 故障分类必须与标签选择策略及 fault_type_decision.label 一致")


def _check_knowledge_case(path, entry, target, errors):
    if entry.get('source') != 'diag_case_library':
        return
    matching = target.get('label_matching') or {}
    case_ids = matching.get('knowledge_case_ids')
    if case_ids is None:
        return  # Existing reports can still be rendered from their saved sidecars.
    if not isinstance(case_ids, list) or entry.get('id') not in case_ids:
        errors.append(f'{path}.id: 必须来自所属故障的历史案例匹配结果')
    selection = matching.get('fault_type_decision')
    decision = matching.get('decision') or {}
    classification = complete_classification(selection.get('classification')) if isinstance(selection, dict) else None
    if classification or 'domain' in decision:
        component = classification[1] if classification else decision.get('label')
        expected = classification_from_case_labels(component, entry.get('type'))
        if tuple(entry.get(field) for field in CLASSIFICATION_FIELDS) != expected:
            errors.append(f'{path}: 历史案例的故障分类必须与所属故障的匹配结果一致')


def _check_evidence_traces(path, traces, errors, warnings):
    """证据锚点校验：可选键，缺省 / null / [] 一律视为零锚点（不产生任何提示）。"""
    if traces is None:
        return
    if not isinstance(traces, list):
        errors.append(f"{path}: 必须是数组（零锚点可省略该键）")
        return
    if len(traces) > EVIDENCE_TRACES_MAX:
        errors.append(f"{path}: 最多 {EVIDENCE_TRACES_MAX} 条，当前 {len(traces)} 条")
    seen_ids: set = set()
    for j, t in enumerate(traces):
        tp = f"{path}[{j}]"
        if not isinstance(t, dict):
            errors.append(f"{tp}: 必须是对象")
            continue
        for field in ("trace_id", "kind", "why"):
            if not t.get(field):
                errors.append(f"{tp}.{field}: 必填")
        _check_enum(f"{tp}.kind", t.get("kind"), TRACE_KIND_ENUM, errors)
        tid = t.get("trace_id")
        if tid:
            if tid in seen_ids:
                warnings.append(f"{tp}.trace_id: {tid!r} 在本故障内重复")
            else:
                seen_ids.add(tid)
        if t.get("kind") == "latency" and t.get("evidence_ms") is None:
            warnings.append(f"{tp}.evidence_ms: latency 锚点建议填证据耗时")
        if t.get("kind") == "error" and not t.get("status_code"):
            warnings.append(f"{tp}.status_code: error 锚点建议填状态码")


def _check_stage_breakdown(path, bd, errors, warnings):
    if not isinstance(bd, dict):
        errors.append(f"{path}: 必须是对象")
        return
    if not bd.get("operation"):
        warnings.append(f"{path}.operation: 建议填 GET 或 SET（阶段表口径标识）")

    stages = bd.get("stages")
    if not stages:
        warnings.append(f"{path}.stages: 为空，阶段表不会渲染")
    elif not isinstance(stages, list):
        errors.append(f"{path}.stages: 必须是数组")
    else:
        for i, st in enumerate(stages):
            if not isinstance(st, dict) or not st.get("name"):
                errors.append(f"{path}.stages[{i}]: 缺少 name")
                continue
            _check_enum(f"{path}.stages[{i}].status", st.get("status"), (*STAGE_STATUS_ENUM, "unassessed"), errors)

    bar = bd.get("share_bar")
    if bar:
        if not isinstance(bar, list):
            errors.append(f"{path}.share_bar: 必须是数组")
            return
        total = 0.0
        for i, seg in enumerate(bar):
            if not isinstance(seg, dict) or not seg.get("name"):
                errors.append(f"{path}.share_bar[{i}]: 缺少 name")
                continue
            _check_enum(f"{path}.share_bar[{i}].cls", seg.get("cls"), SHARE_CLS_ENUM, errors)
            pct = _as_num(seg.get("pct"))
            if pct is None:
                errors.append(f"{path}.share_bar[{i}].pct: 必须是百分比数值（不带 % 符号）")
            else:
                total += pct
        if total and abs(total - 100) > 2:
            warnings.append(f"{path}.share_bar: pct 合计 {total:g}（模板不自动补齐，建议为 100）")

        names = [str(s.get("name", "")) for s in bar if isinstance(s, dict)]
        has_get = any(n in GET_ONLY_STAGES for n in names)
        has_set = any(n in SET_ONLY_STAGES or n.startswith("SET") for n in names)
        if has_get and has_set:
            warnings.append(
                f"{path}.share_bar: 同时出现 GET 与 SET 阶段名，疑似混桶——GET/SET 应各出一套"
            )


def _check_latency(path, latency, errors):
    if latency is None:
        return
    if not isinstance(latency, dict):
        errors.append(f"{path}: 必须是对象")
        return
    metrics = latency.get("metrics") or []
    if not isinstance(metrics, list):
        errors.append(f"{path}.metrics: 必须是数组")
    else:
        overview_requests = {}
        for i, metric in enumerate(metrics):
            if not isinstance(metric, dict):
                continue
            label = str(metric.get("label") or "").lower()
            expected_mode = None
            if "p99.99" in label or "p9999" in label:
                expected_mode = "p9999"
            elif "平均时延" in label or "均值" in label:
                expected_mode = "avg"
            if expected_mode is None:
                continue
            source = metric.get("source")
            request = source.get("request") if isinstance(source, dict) else None
            p = f"{path}.metrics[{i}]"
            if not isinstance(source, dict) or source.get("endpoint") != "/log_parse_result/metrics/latency":
                errors.append(f"{p}.source: AVG/P99.99 必须记录 metrics/latency 同源请求")
                continue
            if not isinstance(request, dict):
                errors.append(f"{p}.source.request: 必须是对象")
                continue
            if request.get("sample_mode") != expected_mode:
                errors.append(f"{p}.source.request.sample_mode: 必须为 {expected_mode}")
            if request.get("bucket_seconds") != 3600:
                errors.append(f"{p}.source.request.bucket_seconds: 报告页头必须为 3600")
            for field in ("kb_id", "log_id", "operation", "start_time", "end_time"):
                if not request.get(field):
                    errors.append(f"{p}.source.request.{field}: AVG/P99.99 同源请求必填")
            if source.get("response_path") != "result.metrics[0].total_latency":
                errors.append(
                    f"{p}.source.response_path: 必须为 result.metrics[0].total_latency"
                )
            if source.get("returned_points") != 1:
                errors.append(f"{p}.source.returned_points: AVG/P99.99 必须恰好为 1")
            observed = source.get("observed_total_latency_ms")
            expected_value = _format_frontend_latency(observed)
            if expected_value is None:
                errors.append(
                    f"{p}.source.observed_total_latency_ms: 必须逐字保存接口返回的有限数值"
                )
            elif metric.get("value") != expected_value:
                errors.append(
                    f"{p}.value: 必须按前端格式显示为 {expected_value!r}"
                )
            overview_requests[expected_mode] = request
        if set(overview_requests) == {"avg", "p9999"}:
            normalized = []
            for mode in ("avg", "p9999"):
                request = dict(overview_requests[mode])
                request.pop("sample_mode", None)
                normalized.append(request)
            if normalized[0] != normalized[1]:
                errors.append(
                    f"{path}.metrics: AVG/P99.99 请求除 sample_mode 外必须完全一致"
                )
    stages = latency.get("stages")
    if stages is None:
        return
    if not isinstance(stages, list):
        errors.append(f"{path}.stages: 必须是数组")
        return
    for i, stage in enumerate(stages):
        p = f"{path}.stages[{i}]"
        if not isinstance(stage, dict) or not stage.get("name"):
            errors.append(f"{p}: 缺少 name")
            continue
        _check_enum(f"{p}.status", stage.get("status"), STAGE_STATUS_ENUM, errors)
        if stage.get("features") is not None:
            errors.extend(f"{p}.features: {error}" for error in validate_features(stage["features"]))


# --------------------------------------------------------------------------- #
# 兼容转换（旧字段结构 → 渲染契约结构）
#
# 目的：Agent/老流程产出的报告数据可能沿用旧字段结构（root_cause.primary/
# hypotheses、propagation.chain{step,component,action,result}、solution.steps、
# knowledge_matches{title,summary}、latency.stages{p50,p90,max}）。渲染前把它们
# 就地映射到模板契约字段（reasoning_chain / chain{label,detail} / short_term… /
# symptom,solution / p99），避免契约字段读不到导致关键区块留白。
# ---------------------------------------------------------------------------
def _compat_num(value):
    """数字兜底：None/空串保持 None，其余原样。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return value


def _compat_conclusion(c, matched_class=None):
    """conclusion 缺省字段兜底：渲染器需要 affected_scope_pct / confidence 等。"""
    if not isinstance(c, dict):
        return c
    try:
        migrate_classification(c, matched_class)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise Fatal("无法读取报告分类或案例标签参考", str(exc)) from exc
    for field in ("affected_scope_pct", "affected_scope_desc",
                  "fault_function_loc", "confidence"):
        c.setdefault(field, None)
    c.setdefault("key_findings", [])
    return c


def _legacy_rows(value):
    # 兼容转换先于正式校验，非法类型留给展示契约按路径报错。
    return value if isinstance(value, list) else []


def _compat_root_cause(rc):
    """旧结构 {primary, hypotheses[], reasoning} → 契约结构
    {reasoning_chain[], confirmed_root_cause, supporting_knowledge}。"""
    if not isinstance(rc, dict) or not rc:
        return rc
    if not (
        any(isinstance(s, dict) and s.get("step_label") and s.get("title")
            for s in _legacy_rows(rc.get("reasoning_chain")))
        or rc.get("confirmed_root_cause")
    ):
        hypotheses = _legacy_rows(rc.get("hypotheses"))
        steps = []
        for i, h in enumerate(hypotheses, 1):
            if not isinstance(h, dict):
                continue
            cause = h.get("cause")
            if not cause:
                continue
            steps.append({
                "step_label": f"H{i}",
                "title": str(cause),
                "description": str(h.get("evidence") or cause),
                "evidence": h.get("evidence"),
            })
        if steps:
            rc["reasoning_chain"] = steps
        if rc.get("primary") and not rc.get("confirmed_root_cause"):
            rc["confirmed_root_cause"] = rc["primary"]
        if rc.get("reasoning") and not rc.get("supporting_knowledge"):
            rc["supporting_knowledge"] = rc["reasoning"]
    return rc


def _compat_propagation(p):
    """旧结构 {chain[{step,component,action,result}], conclusion} →
    契约结构 {chain[{label,detail}], impact_scope[]}。"""
    if not isinstance(p, dict) or not p:
        return p
    chain = _legacy_rows(p.get("chain"))
    if not any(isinstance(n, dict) and n.get("label") for n in chain):
        nodes = []
        for n in chain:
            if not isinstance(n, dict):
                continue
            component = n.get("component") or n.get("label")
            action = n.get("action")
            result = n.get("result")
            if not component and not action:
                continue
            if component and action and str(action) != str(component):
                label = f"{component}：{action}"
            else:
                label = str(component) if component else str(action)
            nodes.append({"label": label, "detail": result})
        if nodes:
            p["chain"] = nodes
        if p.get("conclusion") and not p.get("impact_scope"):
            p["impact_scope"] = [p["conclusion"]]
    return p


def _compat_solution(s):
    """旧结构 {steps[{step,action,expected,risk}], conclusion} →
    契约结构 {short_term[], long_term[], verification[]}（每项为渲染文本）。"""
    if not isinstance(s, dict) or not s:
        return s
    # 单条措施可能是整段文本，保留内部标点和空格，避免模板逐字符遍历。
    for field in SOLUTION_FIELDS:
        value = s.get(field)
        if isinstance(value, str):
            text = value.strip()
            s[field] = [text] if text else []
    if not any(s.get(field) for field in SOLUTION_FIELDS):
        texts = []
        for st in _legacy_rows(s.get("steps")):
            if not isinstance(st, dict):
                continue
            action = st.get("action")
            if not action:
                continue
            expected = st.get("expected")
            texts.append(f"{action}（预期：{expected}）" if expected else str(action))
        if texts:
            s["short_term"] = texts
        if s.get("conclusion") and not s.get("verification"):
            s["verification"] = [s["conclusion"]]
    return s


def _compat_knowledge_matches(kms):
    """旧结构 {id,title,source,match_logic,applicability,summary,confidence} →
    契约补充 symptom(现象)/solution(方案)，避免现象/原因行空白。"""
    if not isinstance(kms, list):
        return kms
    for km in kms:
        if not isinstance(km, dict):
            continue
        migrate_classification(km)
        if not km.get("symptom") and km.get("title"):
            km["symptom"] = km["title"]
        if not km.get("solution") and km.get("summary"):
            km["solution"] = km["summary"]
        km.setdefault("stars", "")
    return kms


def _compat_latency(lat):
    """旧结构 stages{p50,p90,max,share_pct} → 契约补充 p99/baseline/ratio/share。"""
    if not isinstance(lat, dict) or not lat:
        return lat
    # AVG/P99.99 卡片不信任模型手写的展示文本：直接用保存的接口原值，按
    # App.vue formatLatencyTooltipValue 的规则生成，保证报告和趋势图 tooltip 一致。
    for metric in _legacy_rows(lat.get("metrics")):
        if not isinstance(metric, dict):
            continue
        source = metric.get("source")
        if not isinstance(source, dict):
            continue
        request = source.get("request")
        if (
            source.get("endpoint") == "/log_parse_result/metrics/latency"
            and isinstance(request, dict)
            and request.get("sample_mode") in ("avg", "p9999")
        ):
            display_value = _format_frontend_latency(
                source.get("observed_total_latency_ms")
            )
            if display_value is not None:
                metric["value"] = display_value
    for st in _legacy_rows(lat.get("stages")):
        if not isinstance(st, dict):
            continue
        if "p99" not in st:
            p99 = st.get("max")
            if p99 is None:
                p99 = st.get("p90")
            st["p99"] = _compat_num(p99)
        st.setdefault("baseline", None)
        st.setdefault("ratio", None)
        if "share" not in st and st.get("share_pct") is not None:
            share = st["share_pct"]
            st["share"] = f"{share}%" if isinstance(share, (int, float)) else share
    return lat


def normalize_compat(data):
    """渲染前兼容转换：把旧字段结构映射到渲染契约结构（就地修改）。

    同时覆盖顶层扁平单故障与 faults[] 多故障两种布局；转换在校验之前执行，
    保证校验与渲染对同一份数据口径一致。
    """
    if not isinstance(data, dict):
        raise Fatal("数据根节点必须是 JSON 对象")
    _normalize_confidences(data)
    targets = [data]
    faults = data.get("faults")
    if isinstance(faults, list):
        targets.extend(f for f in faults if isinstance(f, dict))
    for target in targets:
        if isinstance(target.get("conclusion"), dict):
            matching = target.get("label_matching")
            decision = matching.get("decision") if isinstance(matching, dict) else None
            label = decision.get("label") if isinstance(decision, dict) else None
            conclusion = _compat_conclusion(target["conclusion"], label)
            if target is not data or not faults:
                # 旧报告的逐故障指标仅在读取时迁移，保留结论中的零值。
                confidence = target.pop("confidence", None)
                scope = target.pop("affected_scope", None)
                if conclusion["confidence"] is None:
                    conclusion["confidence"] = confidence
                if conclusion["affected_scope_pct"] in (None, "") and not _summary_text(conclusion["affected_scope_desc"]):
                    conclusion["affected_scope_desc"] = _summary_text(scope) or None
        if isinstance(target.get("root_cause"), dict):
            _compat_root_cause(target["root_cause"])
        if isinstance(target.get("propagation"), dict):
            _compat_propagation(target["propagation"])
        if isinstance(target.get("solution"), dict):
            _compat_solution(target["solution"])
        if isinstance(target.get("latency"), dict):
            _compat_latency(target["latency"])
        if isinstance(target.get("knowledge_matches"), list):
            _compat_knowledge_matches(target["knowledge_matches"])
    update_incident_classification(data)
    return data


def _check_experience_refs(refs, errors):
    if not isinstance(refs, list):
        errors.append("experience_refs: 须为引用数组")
        return
    seen = set()
    for i, ref in enumerate(refs):
        path = f"experience_refs[{i}]"
        if not isinstance(ref, dict):
            errors.append(f"{path}: 须为对象")
            continue
        for field in ("experience_id", "name", "source_path", "search_query_used", "used_in_stage",
                      "content_quoted", "how_used_in_diagnosis", "confidence_reason"):
            if not isinstance(ref.get(field), str) or not ref[field].strip():
                errors.append(f"{path}.{field}: 须为非空字符串")
        identifier = ref.get("experience_id")
        if isinstance(identifier, str):
            if identifier in seen:
                errors.append(f"{path}.experience_id: 重复")
            seen.add(identifier)
        _check_enum(f"{path}.experience_type", ref.get("experience_type"), ("SKILL", "WIKI"), errors)
        _check_enum(f"{path}.adoption_status", ref.get("adoption_status"),
                    ("adopted_as_evidence", "adopted_as_suggestion", "considered_not_adopted"), errors)
        words = ref.get("keywords_matched")
        if not isinstance(words, list) or not words or not all(isinstance(w, str) and w.strip() for w in words):
            errors.append(f"{path}.keywords_matched: 须为非空关键词数组")
        if ref.get("confidence_on_reference") is None:
            errors.append(f"{path}.confidence_on_reference: 必填")
        if type(ref.get("conflict_with_curated_knowledge")) is not bool:
            errors.append(f"{path}.conflict_with_curated_knowledge: 须为布尔值")
        elif ref["conflict_with_curated_knowledge"] and not str(ref.get("conflict_detail") or "").strip():
            errors.append(f"{path}.conflict_detail: 冲突时须说明取舍")


def _check_fault_details(fault, path, errors, warnings):
    """扁平报告与 faults[] 使用相同的逐故障校验，嵌套字段类型已由展示契约检查。"""
    prefix = f"{path}." if path else ""
    _check_conclusion(prefix + "conclusion", fault.get("conclusion"), errors)
    _check_fixed_label(path or "report", fault, errors)
    _check_evidence_traces(prefix + "evidence_traces", fault.get("evidence_traces"), errors, warnings)
    _check_latency(prefix + "latency", fault.get("latency"), errors)
    errors.extend(f"{prefix}error: {message}" for message in validate_error(fault.get("error")))

    rc = fault.get("root_cause")
    if rc and not (rc.get("reasoning_chain") or rc.get("confirmed_root_cause")):
        errors.append(f"{prefix}root_cause: 需要 reasoning_chain[] 或 confirmed_root_cause")
    propagation = fault.get("propagation")
    if propagation and not propagation.get("chain"):
        errors.append(f"{prefix}propagation.chain: 需要至少一个含 label 的传播节点")
    for index, match in enumerate(fault.get("knowledge_matches") or []):
        location = f"{prefix}knowledge_matches[{index}]"
        if not match.get("id"):
            errors.append(f"{location}.id: 缺少知识库匹配 ID")
        _check_knowledge_case(location, match, fault, errors)
        if not any(match.get(k) for k in ("match_logic", "symptom", "root_cause")):
            errors.append(f"{location}: 需要 match_logic / symptom / root_cause 至少一项")


def validate(data) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(data, dict):
        raise Fatal("数据根节点必须是 JSON 对象", "检查 JSON 最外层是否为 { }")

    _check_confidences(data, "", errors)
    data = build_report_view(data, errors)
    _check_experience_refs(data.get("experience_refs", []), errors)
    _plan_actions(data, warnings)

    for key in REQUIRED_TOP:
        if not isinstance(data.get(key), dict):
            errors.append(f"{key}: 缺少必填顶层对象")

    report = data.get("report") or {}
    if isinstance(report, dict):
        for field in ("title", "report_id", "generated_at"):
            if not report.get(field):
                warnings.append(f"report.{field}: 为空，页头会留白")

    basic = data.get("basic_info") or {}
    if isinstance(basic, dict):
        for field in ("kb_name", "total_trace_cnt"):
            if basic.get(field) in (None, ""):
                warnings.append(f"basic_info.{field}: 为空")

    faults = data.get("faults")
    multi = isinstance(faults, list) and len(faults) > 1
    summary = data.get("incident_summary")
    if multi or "incident_summary" in data:
        if not isinstance(summary, dict):
            errors.append("incident_summary: 必须是对象（多故障必填）")
        elif multi or "one_line_conclusion" in summary:
            if not _summary_text(summary.get("one_line_conclusion")):
                errors.append("incident_summary.one_line_conclusion: 必须填写非空的事件摘要")

    if faults is None:
        if not isinstance(data.get("conclusion"), dict):
            errors.append("faults / conclusion: 二者必须至少提供一个（单故障可用扁平 conclusion）")
        _check_fault_details(data, "", errors, warnings)
    elif not isinstance(faults, list) or not faults:
        errors.append("faults: 必须是至少含 1 个故障的数组")
    else:
        seen: set = set()
        primary_cnt = 0
        for i, f in enumerate(faults):
            p = f"faults[{i}]"
            if not f.get("id"):
                errors.append(f"{p}.id: 缺少故障编号（如 F01）")
            elif f["id"] in seen:
                errors.append(f"{p}.id: 故障编号 {f['id']!r} 重复")
            else:
                seen.add(f["id"])
            if not f.get("title"):
                errors.append(f"{p}.title: 缺少故障名称")
            if not isinstance(f.get("conclusion"), dict):
                errors.append(f"{p}.conclusion: 必填对象（一句话结论/故障域/影响面）")
            _check_fault_details(f, p, errors, warnings)
            _check_enum(f"{p}.role", f.get("role"), ROLE_ENUM, errors)
            _check_enum(f"{p}.status", f.get("status"), STATUS_ENUM, errors)
            _check_enum(f"{p}.severity", f.get("severity"), SEVERITY_ENUM, errors)
            if f.get("category") is not None:
                _check_enum(f"{p}.category", f.get("category"), CATEGORY_ENUM, errors)
            elif len(faults) > 1:
                warnings.append(f"{p}.category: 多故障建议填 error|latency|mixed（档案头标签）")
            if f.get("role") == "primary":
                primary_cnt += 1
            if f.get("category") in ("error", "mixed") and not f.get("simplified") and not f.get("error"):
                warnings.append(f"{p}.error: 新报告建议填写错误码构成和时间分布；无证据时省略并说明")
        if primary_cnt != 1:
            warnings.append(f"faults[].role: primary 数量为 {primary_cnt}（多故障建议恰好 1 个）")
        if multi:
            if isinstance(summary, dict):
                pid = summary.get("primary_fault_id")
                if pid and pid not in seen:
                    warnings.append(f"incident_summary.primary_fault_id: {pid!r} 不在 faults[].id 中")
                if summary.get("fault_count") in (None, ""):
                    errors.append("incident_summary.fault_count: 多故障必填")
            if not data.get("fault_relations"):
                errors.append("fault_relations: 多故障必填（from/to/type/confidence/evidence）")
            else:
                rel_type = ("causes", "common_cause", "independent", "correlated")
                for i, rel in enumerate(data["fault_relations"]):
                    for field in ("from", "to", "type", "evidence"):
                        if not rel.get(field):
                            errors.append(f"fault_relations[{i}].{field}: 必填")
                    if rel.get("type") and rel["type"] not in rel_type:
                        errors.append(
                            f"fault_relations[{i}].type: {rel['type']!r} 不是合法取值（{'|'.join(rel_type)}）"
                        )

    stats = data.get("statistics")
    if isinstance(stats, dict):
        bds = stats.get("stage_breakdowns")
        if bds is not None:
            if not isinstance(bds, list):
                errors.append("statistics.stage_breakdowns: 必须是数组（GET/SET 各一套）")
            else:
                ops: list = []
                for i, bd in enumerate(bds):
                    _check_stage_breakdown(f"statistics.stage_breakdowns[{i}]", bd, errors, warnings)
                    if isinstance(bd, dict) and bd.get("operation"):
                        ops.append(str(bd["operation"]))
                dup = {o for o in ops if ops.count(o) > 1}
                if dup:
                    warnings.append(f"statistics.stage_breakdowns: operation 重复 {sorted(dup)}")
            if stats.get("stage_breakdown"):
                warnings.append(
                    "statistics.stage_breakdown: 与 stage_breakdowns 同时存在，只渲染 stage_breakdowns"
                )
        elif stats.get("stage_breakdown"):
            _check_stage_breakdown("statistics.stage_breakdown", stats["stage_breakdown"], errors, warnings)
        else:
            warnings.append("statistics: 没有阶段分解（stage_breakdown/stage_breakdowns），阶段表章节为空")

        heat = stats.get("time_heatmap")
        if heat not in (None, []):
            if not isinstance(heat, list):
                errors.append("statistics.time_heatmap: 必须是数组")
            else:
                for i, slot in enumerate(heat):
                    if not isinstance(slot, dict) or slot.get("time") in (None, ""):
                        errors.append(f"statistics.time_heatmap[{i}]: 缺少 time（window_start 或 HH:MM）")
                        continue
                    pct = _as_num(slot.get("pct"))
                    if pct is None or not math.isfinite(pct) or not 0 <= pct <= 100:
                        errors.append(
                            f"statistics.time_heatmap[{i}].pct: 必须是 0~100 的有限百分比数值"
                            "（按峰值归一化，不带 % 符号）"
                        )

    workflow = data.get("workflow")
    if isinstance(workflow, dict):
        for field in ("session_id", "duration"):
            if not _summary_text(workflow.get(field)):
                errors.append(f"workflow.{field}: 必须填写非空文本")
        for field in ("total_steps", "api_calls"):
            if not _is_count(workflow.get(field)):
                errors.append(f"workflow.{field}: 必须填写非负整数")
        if not workflow.get("steps"):
            warnings.append("workflow.steps: 为空，工作追踪只剩汇总数字")

    return errors, warnings


# --------------------------------------------------------------------------- #
# 章节回显
# --------------------------------------------------------------------------- #
def section_names(data) -> list[str]:
    names = ["日志基本信息", "事件诊断摘要"]
    if len(data.get("faults") or []) > 1:
        names.append("故障清单与关系")
    names += ["综合处置计划", "统计分析", "故障档案", "诊断工作追踪"]
    return [f"{i:02d} {n}" for i, n in enumerate(names, 1)]


def stats_line(data) -> str:
    stats = data.get("statistics") or {}
    bds = stats.get("stage_breakdowns") or ([stats["stage_breakdown"]] if stats.get("stage_breakdown") else [])
    parts = []
    if bds:
        parts.append(
            "阶段表 " + " / ".join(f"{b.get('operation', '?')} {len(b.get('stages') or [])} 行" for b in bds if isinstance(b, dict))
        )
    donuts = sum(1 for k in ("top_error_codes", "top_failure_domains", "top_pods", "top_hosts") if stats.get(k))
    if donuts:
        parts.append(f"饼图 {donuts}")
    if stats.get("time_heatmap"):
        parts.append(f"热点 {len(stats['time_heatmap'])} 槽")
    return " · ".join(parts) or "—"


def faults_line(data) -> str:
    faults = data.get("faults") or []
    if not faults:
        return "扁平单故障（conclusion 兼容路径）"
    items = []
    for f in faults:
        if not isinstance(f, dict):
            continue
        mark = "简化" if f.get("simplified") else "完整"
        items.append(
            f"{f.get('id')} {f.get('role')}/{f.get('status')}/{f.get('severity')} {mark}"
        )
    return f"{len(faults)} 个：" + " · ".join(items)


# --------------------------------------------------------------------------- #
# 字段清单（--spec）
# --------------------------------------------------------------------------- #
SPEC = {
    "observations": """{"faults":[{"id":"F01","role":"primary","title":"现场现象","status":"suspected","severity":"P2","category":"latency","stage_refs":[{"operation":"GET","bucket_key":"取自摘要","name":"阶段名","status":"warn"}],"evidence_traces":[]}]}
stage_refs.status=ok|warn|bottleneck，按证据选。可选 error_operation=GET|SET 引用该操作完整错误分布；范围更窄时传内联 error。可用内联 latency 代替 stage_refs。
证据 trace 取完整 ID、kind、why 和适用的 status_code/failure_mode_id。其他可选项为 type、classification_fallback。""",
    "explanation": """顶层 incident_summary、faults[{id,conclusion,root_cause,propagation,solution,error?,latency?}]、fault_relations、action_plan、experience_refs，可补 basic_info 和 statistics 的缺失字段。
每条故障必填 conclusion.one_line_conclusion，多故障另填 incident_summary.one_line_conclusion，均须为非空文本。
逐故障影响范围和置信度只写在 conclusion 中：affected_scope_pct（百分数，不带 %）、affected_scope_desc、confidence（0~1）。
key_findings、impact_scope、short_term、long_term、verification、fault_ids 即使单条也用文本数组；excluded、confirmed、simplified、need_independent_fix 用布尔值。
按 labelled.json 的 ID 写各故障一次。已生成的分类、案例、证据、统计自动保留；error/latency 只需补 conclusion 等缺失字段。""",
    "top": """顶层变量（全部为 JSON 键）
report{title,report_id,generated_at}
basic_info{kb_id,kb_name,log_file,operation,trace_scope,time_range_start,time_range_end,total_trace_cnt,fault_trace_cnt,fault_ratio,parse_ok,diagnosis_ok}
faults[]{id,title,role,status,severity,category,conclusion,error,latency,root_cause,propagation,evidence_traces,knowledge_matches,solution,source_code,simplified,upstream,need_independent_fix}
incident_summary{one_line_conclusion,fault_count,primary_fault_id,secondary_fault_count,independent_fault_count,overall_impact,confidence,domain,component,type}
fault_relations[]{from,to,type,confidence,evidence}
action_plan[]{priority,fault_ids,action,depends_on,expected_effect,verify}
statistics{stage_breakdown|stage_breakdowns,heatmap_metric,dist_total,top_error_codes,top_failure_domains,top_pods,top_hosts,time_heatmap}
experience_refs[]：经验引用，见 --spec experience_refs
workflow{session_id,total_steps,api_calls,duration,steps[]}
置信度：所有 confidence / confidence_on_reference 均为 0~1 JSON number（最多两位小数，如 0.9）；HTML 统一显示为百分比；禁止新产出 high/高/90/"90%"/"高90%"
枚举：role=primary|secondary|independent; status=confirmed|suspected|excluded; severity=P1|P2|P3
     category=error|latency|mixed; stage.status=ok|warn|bottleneck; share_bar.cls=s-ok|s-warn|s-bottleneck
     fault_relations.type=causes|common_cause|independent|correlated; evidence_traces[].kind=latency|error
单故障可用扁平 conclusion/error/latency/root_cause/propagation/evidence_traces/knowledge_matches/solution/source_code，模板自动包成 F01
新报告的每条 conclusion 必须包含 references/log_label.json 中的一条完整分类路径 domain / component / type。事件摘要沿用主故障分类。
示例与逐字段说明：references/REPORT_BLOCKS.md""",
    "basic_info": """kb_id,kb_name,log_file,operation,trace_scope,time_range_start,time_range_end,total_trace_cnt,fault_trace_cnt,fault_ratio,parse_ok,diagnosis_ok
KVCache trace_scope{source_log_ids[],operation?,start_time?,end_time?}：按用户限定的范围取数，全知识库为 {}。
trace_counts 由生成器在分类后从 /stats/report_trace_counts 附加。""",
    "conclusion": """one_line_conclusion,domain,component,type,fault_function,fault_function_loc,affected_scope_pct,affected_scope_desc,confidence,key_findings[]
one_line_conclusion 必须填写非空的故障结论。
domain / component / type：新报告必填非空字符串，取自 references/log_label.json 同一条记录。草稿中 domain、component 留空，最终值仅由脚本确定。type 限于该组件的字典类型。脚本未定界时报告观测缺口。""",
    "latency": """metrics[]{label,value,sub,tone,source?},stages[]{name,p99,baseline,ratio,share,status,detail,features?},conclusion
metrics 中平均时延/P99.99 卡片强制 source={endpoint:'/log_parse_result/metrics/latency',request{kb_id,log_id,operation,start_time,end_time,bucket_seconds:3600,sample_mode:avg|p9999},response_path:'result.metrics[0].total_latency',returned_points:1,observed_total_latency_ms:<接口原值>}；两次请求除 sample_mode 外相同且响应均为单桶；value 由渲染器按前端 tooltip 规则自动生成（ms/us/ns，固定 3 位）
features：从已有 /stats/stages 响应提取的互斥归因桶快照，不等同于物理阶段；旧字段保留
features{operation,bucket_key,metric_name,source{endpoint,request,response_path},sample_cnt,truncated,sample_note,
 trace_cnt,normal_cnt,anomalous_cnt,bucket_share_pct,anomalous_ratio_pct,
 distribution{p50_ms,p90_ms,max_ms,client_p50_ms,client_p90_ms},tail_ratio_p90_p50,note,action,
 top_traces[]{trace_id,evidence_ms,client_ms,is_anomalous?,host?,pod_ips?,src_ip?,dst_ip?,failure_codes?},
 trace_source?,trace_coverage?{requested_cnt,returned_cnt,missing_trace_ids},
 baseline?{同桶快照,delta_p90_ms,p90_amplification},windows?[]{同桶快照}}
来源/公式/缺失规则：references/LATENCY_FEATURES.md；提取：python3 scripts/latency_features.py snapshots.json features.json
不得把 P90 当 P99、桶内异常标记比例当超时率、桶请求占比当耗时占比；无响应就省略可选块""",
    "error": """metrics?[]{label,value,sub,tone},conclusion,breakdowns[]{
 operation(GET|SET),scope{kb_id,operation,start_time,end_time,cluster_name?,host?,pod_ip?,src_ip?,dst_ip?},
 code_filter?(string[]|null),unit(trace_code_occurrence),
 source{endpoint,pages[]{request,response_path,total_windows,returned_windows}},
 coverage{complete,returned_windows,total_windows},
 code_distribution{total_count,items[]{code,count,share_pct},other_count},
 timeline{interval_seconds,windows[]{start_time,end_time,complete,counts{错误码:整数|null},other_count}}}
从 /log_failure_event_result/list_time_aggregated_failure_events 的真实分页响应离线提取：
python3 scripts/error_features.py snapshots.json error.json [--top-n 5] [--max-windows 48]
同一时间聚合口径：逐码命中次数，不是去重失败请求数/失败率；分页不全比例为 null，未取窗口为未知
GET/SET 各一套；不关联时延阶段；旧报告可省略，扁平单故障支持顶层 error
来源/公式/缺失规则与输入示例：references/ERROR_FEATURES.md""",
    "root_cause": "reasoning_chain[]{step_label,title,description,evidence,excluded,confirmed},confirmed_root_cause,supporting_knowledge",
    "evidence_traces": "可选，0~5 条；trace_id(必填,逐字来自工具响应),kind(必填,latency|error),why(必填,含桶key或过滤条件),evidence_ms,client_ms,status_code,failure_mode_id,pod,host,timestamp；latency 类取 /stats/stages 归因桶 top_traces[]；缺省/[]/null 均不渲染",
    "propagation": "chain[]{label,detail,type,transition,branches[{label,nodes[]}]},impact_scope[]（文本数组）",
    "solution": "short_term[],long_term[],verification[]；每项为一条完整文本，单条也用数组",
    "knowledge": "knowledge_matches[]{rank,id,stars,match_logic,symptom,root_cause,solution,adoption_class,adoption_label,phenomenon_fit,log_fit,rc_consistency,env_diff,adaptation,applicability}",
    "experience_refs": "experience_id,experience_type=SKILL|WIKI,name,source_path,keywords_matched[],search_query_used,used_in_stage,adoption_status,conflict_with_curated_knowledge,conflict_detail?,content_quoted,how_used_in_diagnosis,confidence_on_reference,confidence_reason；字段说明见 experience-skill/references/CITATION_TEMPLATE.md",
    "statistics": """stage_breakdowns[]{operation,total_p99_ms,share_bar[]{name,pct,cls},stages[]{name,p99,anomaly_rate,fail_share,status,fault,detail},conclusion}
heatmap_metric=fault|latency, dist_total
top_error_codes[]{code,name,pct,fault}, top_failure_domains[]{domain,pct,fault}
top_pods[]{pod,host,pct,fault}, top_hosts[]{host,pct,fault}
time_heatmap[]{time,level,pct,spike,lat_ms,fault}
time_heatmap[].time: 按时间升序保留 window_start（YYYY-MM-DD HH:MM:SS），兼容 HH:MM
time_heatmap[].pct: 0~100 的有限百分比数值（不带 %），故障量/时延分别按故障数/P99 峰值归一化 ×100；峰值为 0 时填 0
share_bar.cls=s-ok|s-warn|s-bottleneck，pct 为数字，各段合计建议 100，每套仅含同一操作。
统计阶段缺少定界依据时 status=unassessed（待判定）。
GET/SET 阶段清单（报告阶段名 ↔ 字段 ↔ 阈值）：references/REPORT_BLOCKS.md""",
    "workflow": """session_id,total_steps,api_calls,duration,steps[]{title,api_calls[],result}
四项汇总均必填，session_id 和 duration 为非空文本，total_steps 和 api_calls 为非负整数（允许 0）""",
    "source_code": "component,failure_mode_id,call_chain[]{function,file,line,role,role_label,call_site,code[]{num,text,highlight,ellipsis},analysis},fix_suggestion",
    "incident": "incident_summary{one_line_conclusion,fault_count,primary_fault_id,secondary_fault_count,independent_fault_count,overall_impact,confidence}（confidence 为 0~1 JSON number，页面显示为百分比）。one_line_conclusion 须为非空文本，多故障必填，单故障省略时复用故障结论。",
    "action_plan": "priority,fault_ids[],action,depends_on,expected_effect,verify",
}


def print_spec(which: str) -> int:
    keys = list(SPEC) if which in ("all", "") else which.split(",")
    aliases = {"incident_summary": "incident", "knowledge_matches": "knowledge", "experience": "experience_refs",
               "report": "top", "faults": "top", "fault_relations": "top",
               "stage_breakdowns": "statistics", "share_bar": "statistics"}
    for k in dict.fromkeys(aliases.get(key.strip(), key.strip()) for key in keys):
        if k == "labels":
            for domain, components in fault_taxonomy().items():
                for component, types in components.items():
                    print(f"{domain} → {component}: " + "、".join(sorted(types)))
            continue
        if k not in SPEC:
            print(f"未知板块 {k!r}；可用：{'|'.join([*SPEC, *aliases, 'labels'])}", file=sys.stderr)
            return 2
        print(f"### {k}")
        print(SPEC[k])
    return 0


# --------------------------------------------------------------------------- #
def report_root() -> Path:
    """报告根目录：运行时读 WITTY_REPORT_DIR，未设置时回落 /tmp/reports。"""
    return Path(os.environ.get("WITTY_REPORT_DIR") or FALLBACK_OUT_DIR)


def kb_slug(kb_id) -> str:
    """把知识库 ID 清洗成可用作目录名/文件名的一段（同时挡住路径穿越）。"""
    slug = re.sub(r"[^A-Za-z0-9_-]", "_", str(kb_id or "").strip())
    return slug or KB_SLUG_FALLBACK


def sidecar_payload(data: dict, out_path: Path) -> dict:
    """侧车 JSON：渲染入参原样保留，仅补齐 report.report_id / report.generated_at。"""
    payload = dict(data)
    report = payload.get("report")
    if isinstance(report, dict):
        report = dict(report)
        if not report.get("report_id"):
            report["report_id"] = out_path.stem
        if not report.get("generated_at"):
            report["generated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        payload["report"] = report
    return payload


def load_report_json(data_path: Path) -> dict:
    """Load one report JSON without invoking the template engine."""
    if not data_path.is_file():
        raise Fatal(
            f"数据文件不存在: {data_path}",
            f"先把报告变量写入该 JSON，再执行 {Path(__file__).name} <data.json>",
        )
    try:
        return json.loads(data_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise Fatal(
            f"JSON 解析失败 {data_path}:{exc.lineno}:{exc.colno} — {exc.msg}"
        ) from exc
    except OSError as exc:
        raise Fatal(f"无法读取数据文件: {data_path}", str(exc)) from exc


_REPORT_HTML_TAGS = {
    "b", "blockquote", "br", "code", "em", "i", "li", "ol", "p", "pre",
    "s", "strong", "u", "ul",
}
_REPORT_HTML_VOID_TAGS = {"br"}
_REPORT_HTML_DROP_CONTENT = {
    "iframe", "math", "noscript", "object", "script", "style", "svg", "template",
}


class _ReportHTMLSanitizer(HTMLParser):
    """Render safe formatting, strip unsupported tags, and drop active content."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.open_tags: list[str] = []
        self.drop_depth = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if self.drop_depth:
            if tag in _REPORT_HTML_DROP_CONTENT:
                self.drop_depth += 1
            return
        if tag in _REPORT_HTML_DROP_CONTENT:
            self.drop_depth = 1
        elif tag in _REPORT_HTML_VOID_TAGS:
            self.parts.append(f"<{tag}>")
        elif tag in _REPORT_HTML_TAGS:
            self.parts.append(f"<{tag}>")
            self.open_tags.append(tag)

    def handle_startendtag(self, tag, attrs):
        if not self.drop_depth and tag.lower() in _REPORT_HTML_VOID_TAGS:
            self.parts.append(f"<{tag.lower()}>")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if self.drop_depth:
            if tag in _REPORT_HTML_DROP_CONTENT:
                self.drop_depth -= 1
            return
        if tag not in self.open_tags:
            return
        while self.open_tags:
            current = self.open_tags.pop()
            self.parts.append(f"</{current}>")
            if current == tag:
                break

    def handle_data(self, data):
        if not self.drop_depth:
            self.parts.append(html_lib.escape(data))

    def result(self) -> str:
        while self.open_tags:
            self.parts.append(f"</{self.open_tags.pop()}>")
        return "".join(self.parts)


def _safe_report_html(value) -> str:
    parser = _ReportHTMLSanitizer()
    parser.feed(str(value))
    parser.close()
    return parser.result()


def validate_report_json(data: dict, data_path: Path) -> list[str]:
    """Apply the canonical render contract and return non-blocking warnings."""
    errors, warnings = validate(data)
    if errors:
        details = "\n".join(f"  - {line}" for line in errors[:6])
        if len(errors) > 6:
            details += f"\n  ... 另有 {len(errors) - 6} 处"
        raise Fatal(
            f"数据校验未通过（{len(errors)} 处）：\n{details}",
            f"修正 {data_path} 中上述字段后重跑；字段清单见 --spec top",
        )
    return warnings


def _time_hotspot_chart(statistics: dict) -> dict:
    """Build a display-only broken scale without changing report evidence.

    Omit an empty interval only when adjacent positive values differ by at
    least 8x and their gap covers at least 30% of the chart's maximum value.
    The two visible ranges are linear, separated by a 12% visual break.
    """
    slots = statistics.get("time_heatmap") or []
    # Keep the original timestamp for the tooltip and the report sidecar.
    items = []
    for slot in slots:
        label = str(slot.get("time", ""))
        stamp = re.fullmatch(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})(?::(\d{2}))?", label)
        date = ""
        if stamp:
            date, label, seconds = stamp.groups()
            if seconds and seconds != "00":
                label += ":" + seconds
        items.append(dict(slot=slot, date=date, label=label, height=slot.get("pct"), broken=False))
    dates = {item["date"] for item in items}
    chart = {"slots": items, "axis": None, "date": items[0]["date"] if len(dates) == 1 else "",
             "show_dates": len(dates) > 1}
    key = "lat_ms" if statistics.get("heatmap_metric") == "latency" else "pct"
    values = [_as_num(slot.get(key)) for slot in slots]
    if not values or any(v is None or not math.isfinite(v) or v < 0 for v in values):
        return chart
    positive = sorted(set(v for v in values if v > 0))
    if len(positive) < 2:
        return chart
    peak = positive[-1]
    gaps = [(high - low, low, high) for low, high in zip(positive, positive[1:])
            if high / low >= 8 and high - low >= peak * 0.3]
    if not gaps:
        return chart

    _, low, high = max(gaps)
    lower, upper = low * 1.2, high * 0.8
    unit = " ms" if key == "lat_ms" else "%"

    def label(value):
        return f"{value:.4g}{unit}"

    chart["axis"] = {
        "ticks": [(0, label(0)), (40, label(lower)),
                  (52, label(upper)), (100, label(peak))],
        "omitted": f"{label(lower)}～{label(upper)}",
    }
    for item, value in zip(chart["slots"], values):
        item["broken"] = value >= upper
        item["height"] = (52 + (value - upper) / (peak - upper) * 48
                          if item["broken"] else value / lower * 40)
    return chart


def _checked_view(data, allow_incomplete=False):
    errors = []
    view = build_report_view(data, errors)
    if errors and not allow_incomplete:
        raise Fatal("报告字段格式错误：" + "、".join(errors[:6]))
    return view


def render_report_html(data: dict, template_path: Path, data_path: Path, *, allow_incomplete=False) -> str:
    """Render validated data in memory; this function performs no writes."""
    try:
        from jinja2 import Environment, FileSystemLoader, select_autoescape
        from markupsafe import Markup
    except ImportError as exc:
        raise Fatal(
            "缺少 jinja2 模块",
            "dnf install -y python3-jinja2（镜像已内置；本地调试可用 pip3 install jinja2）",
            code=4,
        ) from exc

    if not template_path.is_file():
        raise Fatal(f"模板不存在: {template_path}", "--template 指向 report.html", code=3)

    notes = {}
    if allow_incomplete:
        data, notes = prepare_legacy_view(data)
    data = _checked_view(data, allow_incomplete)
    env = Environment(
        loader=FileSystemLoader(str(template_path.parent)),
        autoescape=select_autoescape(["html"]),
        trim_blocks=False,
        lstrip_blocks=False,
    )
    env.filters["safe_report_html"] = lambda value: Markup(_safe_report_html(value))
    env.filters["confidence_pct"] = _format_confidence
    env.filters["summary_text"] = _summary_text
    env.tests["count"] = _is_count
    env.filters["time_hotspot_chart"] = _time_hotspot_chart
    try:
        return env.get_template(template_path.name).render({
            **data, "legacy_notes": notes, "primary_fault": primary_fault(data), "action_plan": _visible_actions(data),
        })
    except Exception as exc:  # 模板语法/结构问题：给出模板侧定位
        raise Fatal(
            f"渲染失败: {type(exc).__name__}: {exc}",
            f"模板 {template_path}；数据 {data_path}",
        ) from exc


class _RenderedSections(HTMLParser):
    def __init__(self):
        super().__init__()
        self.details = []
        self.markers = Counter()
        self.groups = []
        self.content = defaultdict(list)
        self.capture = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        fault = self.details[-1] if self.details else None
        if tag == "details":
            if "fault-archive" in classes:
                fault = attrs.get("id")
            self.details.append(fault)
        self.markers.update((fault, name) for name in classes)
        if tag == "div":
            group = next((key for key in ("key-findings", "solution-group", "src-analysis")
                          if key in classes), None)
            if group == "solution-group":
                group = next((key for key in ("short-term", "long-term", "verify") if key in classes), group)
            self.groups.append(group)
        # 仅核对直接输出纯文本的叶节点。HTMLParser 已将转义字符还原成原文。
        name = next((key for key in ("ap-action", "pnode-label", "chain-step-title",
                                     "node-func", "workflow-step-title", "impact-scope") if key in classes), None)
        if tag in ("li", "p") and self.groups:
            name = self.groups[-1]
        if name:
            self.capture = (tag, (fault, name), [])

    def handle_data(self, text):
        if self.capture:
            self.capture[2].append(text)

    def handle_endtag(self, tag):
        if self.capture and self.capture[0] == tag:
            _, key, chunks = self.capture
            value = "".join(chunks)
            if key[1] == "impact-scope":
                value = value.strip().removeprefix("影响范围：").strip()
            self.content[key].append(value)
            self.capture = None
        if tag == "div" and self.groups:
            self.groups.pop()
        if tag == "details" and self.details:
            self.details.pop()


def check_rendered_sections(data, html, *, allow_incomplete=False):
    if allow_incomplete:
        data, _ = prepare_legacy_view(data)
    data = _checked_view(data, allow_incomplete)
    parsed = _RenderedSections()
    parsed.feed(html)
    parsed.close()

    def compare(anchor, name, expected):
        if parsed.content[anchor, name] != list(expected):
            raise Fatal(f"HTML 自检发现 {anchor or 'report'}/{name} 内容或顺序不符",
                        "核对模板输出与标准化后的字段")

    actions = _visible_actions(data)
    count = len(actions)
    if parsed.markers[None, "ap-action"] != count or parsed.markers[None, "ap-empty"] != int(count == 0):
        raise Fatal("HTML 自检发现综合处置计划内容不符", "核对处置操作行数和无措施提示")
    compare(None, "ap-action", (row["action"] for row in actions))
    workflow_steps = (data.get("workflow") or {}).get("steps") or []
    compare(None, "workflow-step-title", (step["title"] for step in workflow_steps))
    expected = {(None, "experience-ref"): len(data.get("experience_refs") or [])}
    for fault in data.get("faults") or [data]:
        anchor = "fault-" + (str(fault["id"]) if data.get("faults") else "F01")
        expected[anchor, "fault-archive"] = 1
        expected[anchor, "lat-name"] = len((fault.get("latency") or {}).get("stages") or [])
        compare(anchor, "key-findings", (fault.get("conclusion") or {}).get("key_findings") or [])
        simplified = bool(data.get("faults") and fault.get("simplified"))
        if not simplified or fault.get("need_independent_fix"):
            solution = fault.get("solution") or {}
            if isinstance(solution, str):
                compare(anchor, "solution-group", [solution])
            else:
                for field, group in zip(SOLUTION_FIELDS, ("short-term", "long-term", "verify")):
                    compare(anchor, group, solution.get(field) or [])
        if simplified:
            continue
        steps = (fault.get("root_cause") or {}).get("reasoning_chain") or []
        compare(anchor, "chain-step-title", (f"{s['step_label']}: {s['title']}" for s in steps))
        labels = []
        propagation = fault.get("propagation") or {}
        scope = propagation.get("impact_scope")
        compare(anchor, "impact-scope", ["；".join(scope)] if scope else [])
        for node in propagation.get("chain") or []:
            labels.append(node["label"])
            for branch in node.get("branches") or []:
                labels.extend(child["label"] for child in branch["nodes"])
        compare(anchor, "pnode-label", labels)
        source = fault.get("source_code") or {}
        if source.get("call_chain"):
            compare(anchor, "node-func", (node["function"] for node in source["call_chain"]))
        else:
            compare(anchor, "src-analysis", source.get("analysis") or [])
        expected[anchor, "kb-match-id"] = len(fault.get("knowledge_matches") or [])
        expected[anchor, "ev-trace-id"] = len(fault.get("evidence_traces") or [])
        breakdowns = (fault.get("error") or {}).get("breakdowns") or []
        expected[anchor, "error-profile"] = len(breakdowns)
        expected[anchor, "error-dist"] = sum(1 for bd in breakdowns if bd["code_distribution"]["items"])
    missing = [f"{anchor or 'workflow'}/{name}" for (anchor, name), count in expected.items()
               if parsed.markers[anchor, name] < count]
    if missing:
        raise Fatal("HTML 自检发现缺少内容: " + "、".join(missing), "核对相应数据与模板字段")


def companion_directory(data_path: Path) -> Path | None:
    """定位观测旁车目录：与标签 JSON 同名的 ``.matching``（标签步骤写在其旁边）。"""
    if data_path.parent.name.endswith(".matching"):
        return data_path.parent
    candidate = data_path.with_name(data_path.stem + ".matching")
    return candidate if candidate.is_dir() else None


@contextmanager
def publication_lock(parent: Path):
    """锁住目录本身，所有写入者共用同一把锁，进程退出时自动释放。"""
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def commit_files(files: list[tuple[Path, Path]]) -> None:
    """调用者已持有发布锁。提交失败时只撤回本次已经移出的文件。"""
    with ExitStack() as rollback:
        for source, target in files:
            source.rename(target)
            rollback.callback(target.rename, source)
        rollback.pop_all()


def available_path(requested: Path, *, explicit: bool) -> Path:
    """在发布锁内选名。即使只有孤立侧车，也不能让另一份报告认领它。"""
    candidate = requested
    seq = 0
    while any(os.path.lexists(path) for path in {
        candidate, candidate.with_suffix(".html"), candidate.with_suffix(".json"), candidate.with_suffix(".matching")
    }):
        if explicit:
            raise Fatal(f"报告或同名侧车已存在: {requested}", "请指定新路径或省略输出路径", code=5)
        seq += 1
        candidate = requested.with_name(f"{requested.stem}_{seq}{requested.suffix}")
    return candidate


def publish_report(args, data: dict, html: str, data_path: Path) -> tuple[Path, Path | None, Path | None]:
    """独立暂存，按目录串行选名和发布。后端通过 HTML 枚举报告，因此最后发布 HTML。"""
    if args.out:
        requested = Path(args.out)
        if requested.suffix.lower() in {".json", ".matching"}:
            raise Fatal("HTML 输出路径不能使用侧车扩展名", code=5)
    else:
        slug = kb_slug(args.kb_id or (data.get("basic_info") or {}).get("kb_id"))
        requested = report_root() / slug / f"report_{slug}_{time.strftime('%Y%m%d_%H%M%S')}.html"
    parent = requested.parent
    source = None if args.no_sidecar else companion_directory(data_path)
    if source is not None and parent.resolve().is_relative_to(source.resolve()):
        raise Fatal("报告输出目录不能位于输入观测目录内", code=5)
    try:
        parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=parent, prefix=".publish-") as tmp:
            stage = Path(tmp)
            (stage / "report.html").write_text(html, encoding="utf-8")
            if source is not None:
                shutil.copytree(source, stage / "matching")

            # 同文件系统内重命名，锁只覆盖选名和提交，不阻塞其他任务的渲染和观测复制。
            with publication_lock(parent):
                out = available_path(requested, explicit=bool(args.out))
                sidecar = None if args.no_sidecar else out.with_suffix(".json")
                matching = out.with_suffix(".matching") if source is not None else None
                files = []
                if matching is not None:
                    files.append((stage / "matching", matching))
                if sidecar is not None:
                    payload = json.dumps(sidecar_payload(data, out), ensure_ascii=False, indent=2)
                    (stage / "report.json").write_text(payload + "\n", encoding="utf-8")
                    files.append((stage / "report.json", sidecar))
                files.append((stage / "report.html", out))
                commit_files(files)
                return out, sidecar, matching
    except OSError as exc:
        raise Fatal(f"写盘失败: {exc}", f"确认 {parent} 可写", code=5) from exc


def print_warnings(warnings: list[str]) -> None:
    shown = warnings[:3]
    for line in shown:
        print(f"  ⚠ {line}")
    if len(warnings) > len(shown):
        print(f"  ⚠ ... 另有 {len(warnings) - len(shown)} 条提示（不影响校验）")


def print_fatal(exc: Fatal) -> int:
    print(f"✘ {exc.message}", file=sys.stderr)
    if exc.hint:
        print(f"  提示：{exc.hint}", file=sys.stderr)
    return exc.code


# --------------------------------------------------------------------------- #
LOG_SEMANTIC_TIMEOUT = 30


def attach_log_semantic_profile(data: dict, kb_id=None) -> None:
    """把「日志语义错误码轮廓」写入 basic_info，使文档固定携带该字段。

    - ``basic_info`` 已带非空轮廓：跳过（尊重文档既有内容）。
    - 需要 WITTY_API_BASE 与 kb_id（参数优先，其次 ``basic_info.kb_id``）。
    尽力而为：任何网络/解析失败只在 stderr 提示，不影响报告生成。
    """
    basic = data.get("basic_info")
    if not isinstance(basic, dict) or basic.get("log_semantic_profile"):
        return
    resolved_kb = kb_id or basic.get("kb_id")
    base = (os.environ.get("WITTY_API_BASE") or "").strip().rstrip("/")
    if not resolved_kb or not base:
        return
    try:
        payload = json.dumps({"kb_id": resolved_kb}).encode("utf-8")
        request = urllib.request.Request(
            f"{base}/log_failure_event_result/log_semantic_profile",
            data=payload,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=LOG_SEMANTIC_TIMEOUT) as response:
            body = json.loads(response.read().decode("utf-8"))
        result = body.get("result") if isinstance(body, dict) else None
        profile = result.get("profile") if isinstance(result, dict) else None
        if isinstance(profile, dict) and profile:
            basic["log_semantic_profile"] = profile
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(f"  ⚠ 未附加日志语义码轮廓：{exc}", file=sys.stderr)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(add_help=True, description="渲染诊断报告 HTML")
    parser.add_argument("data", nargs="?", help="报告数据 JSON 文件")
    parser.add_argument("out", nargs="?",
                        help="输出 HTML 路径（默认 $WITTY_REPORT_DIR/<kb_id>/report_<kb_id>_<ts>.html）")
    parser.add_argument("--kb-id", default=None, metavar="ID",
                        help="知识库 ID（默认取 basic_info.kb_id），决定默认输出目录与文件名")
    parser.add_argument("--no-sidecar", action="store_true",
                        help="不写同名侧车 JSON（前端列表将缺少标题/故障数）")
    parser.add_argument("--check-sections", action="store_true", help="写盘前按故障核对 HTML 实际渲染的区块")
    parser.add_argument("--validate-only", action="store_true",
                        help="只校验 JSON 是否满足渲染契约，不加载模板或生成任何文件")
    parser.add_argument("--explanation", type=Path, help="按稳定故障 ID 将一次编写的解释合入分类结果，再校验或渲染")
    parser.add_argument("--spec", nargs="?", const="all", default=None, metavar="SECTION",
                        help="打印紧凑字段清单（逗号分隔的板块名、labels 分类字典或 all）后退出")
    parser.add_argument("--template", default=str(DEFAULT_TEMPLATE), help="模板路径")
    parser.add_argument("--allow-incomplete", action="store_true",
                        help="数据校验不通过时仍然渲染（用于字段缺失但来自一线的真实数据）；"
                             "校验问题改为提示输出，缺的区块按模板默认空白处理")
    args = parser.parse_args(argv)

    if args.spec is not None:
        return print_spec(args.spec)
    if not args.data:
        parser.error("需要提供数据 JSON 路径（或用 --spec 查字段清单）")
    if args.validate_only and args.out:
        print("✘ --validate-only 不接受输出 HTML 路径", file=sys.stderr)
        return 2
    if args.validate_only and args.allow_incomplete:
        print("✘ --validate-only 不接受 --allow-incomplete（校验口径必须严格）", file=sys.stderr)
        return 2

    data_path = Path(args.data)
    try:
        data = load_report_json(data_path)
        if args.explanation:
            if not isinstance(data, dict) or not isinstance(data.get("faults"), list):
                raise Fatal("解释文件需要已定界的 faults 数组")
            for i, fault in enumerate(data["faults"]):
                if not isinstance(fault, dict) or not isinstance(fault.get("id"), str):
                    raise Fatal(f"faults[{i}].id: 需要有效的故障编号")
            try:
                add_explanation(data, load_report_json(args.explanation))
            except ValueError as exc:
                raise Fatal(str(exc), "检查解释文件的故障 ID 和观测字段") from exc
        # 旧字段结构（primary/hypotheses、chain{step,component}、solution.steps、
        # knowledge_matches{title,summary}、stages{p50,p90,max}）→ 契约结构，
        # 转换后再校验与渲染，保证关键区块不因字段名不一致而留白。
        normalize_compat(data)
        attach_log_semantic_profile(data, args.kb_id)
        if args.allow_incomplete:
            # 一线数据允许字段不全：契约问题降级为提示，缺失区块按模板默认呈现。
            errors, warnings = validate(data)
            if errors:
                print(
                    f"⚠ 数据不完整（{len(errors)} 处），按 --allow-incomplete 降级渲染：",
                    file=sys.stderr,
                )
                for line in errors[:6]:
                    print(f"  - {line}", file=sys.stderr)
                if len(errors) > 6:
                    print(f"  ... 另有 {len(errors) - 6} 处", file=sys.stderr)
            warnings = warnings + [f"数据不完整: {line}" for line in errors]
        else:
            warnings = validate_report_json(data, data_path)
    except Fatal as exc:
        return print_fatal(exc)

    if args.validate_only:
        print(f"✔ JSON 校验通过（未生成 HTML）: {data_path}")
        print("  故障 " + faults_line(data))
        print("  统计 " + stats_line(data))
        print_warnings(warnings)
        return 0

    # 统一用实际渲染时间覆盖 report.generated_at：HTML 页头、侧车 JSON、
    # 报告库列表三处显示一致，避免数据里整点占位值被误当作真实生成时间。
    report_block = data.get("report")
    if isinstance(report_block, dict):
        report_block["generated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

    # 取证草稿跨进程计时到出报告，侧车只保存最终耗时，重渲染时不再累加。
    workflow = data.get("workflow")
    if isinstance(workflow, dict):
        started_at = workflow.pop("_started_at", None)
        now = time.time()
        if type(started_at) in (int, float) and 0 < started_at <= now:
            workflow["duration"] = f"{now - started_at:.3f}s"

    template_path = Path(args.template)
    try:
        html = render_report_html(data, template_path, data_path, allow_incomplete=args.allow_incomplete)
        # 正式导入同样走内置模板，自检不能依赖调用方额外传参。
        if args.check_sections or (template_path == DEFAULT_TEMPLATE and not args.allow_incomplete):
            check_rendered_sections(data, html, allow_incomplete=args.allow_incomplete)
        out_path, sidecar_path, companion_path = publish_report(args, data, html, data_path)
    except Fatal as exc:
        return print_fatal(exc)

    print(f"✔ {out_path}  ({len(html.encode('utf-8')):,} bytes)")
    if sidecar_path is not None:
        print(f"  侧车 {sidecar_path.name}  ({sidecar_path.stat().st_size:,} bytes)")
    if companion_path is not None:
        count = sum(1 for _ in companion_path.iterdir())
        print(f"  观测旁车 {companion_path.name}/  ({count} 个文件)")
    if args.check_sections:
        print("  HTML 区块自检通过")
    print("  章节 " + str(len(section_names(data))) + ": " + " · ".join(section_names(data)))
    print("  故障 " + faults_line(data))
    print("  统计 " + stats_line(data))
    print_warnings(warnings)

    return 0


if __name__ == "__main__":
    sys.exit(main())
