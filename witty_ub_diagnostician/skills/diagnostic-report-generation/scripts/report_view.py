"""报告正文的展示契约。只复制需要转换的分支，原始取证数据和侧车保持不变。

字段规则接收 (value, path, errors)。叶子规则抛出的 ValueError 在最近的字段或
数组元素处收集，保留完整 JSON 路径。降级预览也不会把错误类型交给 Jinja。
"""

from copy import deepcopy
import math
import re


def _apply(rule, value, path, errors):
    try:
        return rule(value, path, errors)
    except ValueError as exc:
        errors.append(f"{path}: {exc}")
        return None


def record(fields, required=()):
    def convert(value, path, errors):
        if not isinstance(value, dict):
            raise ValueError("必须是对象")
        result = value.copy()
        for key, rule in fields.items():
            if key in value and value[key] is not None:
                result[key] = _apply(rule, value[key], f"{path}.{key}" if path else key, errors)
        for key in required:
            item = result.get(key)
            if item is None or (isinstance(item, str) and not item.strip()):
                errors.append(f"{path}.{key}: 必须填写")
        return result
    return convert


def rows(rule):
    def convert(value, path, errors):
        if not isinstance(value, list):
            raise ValueError("必须是数组")
        result = []
        for i, item in enumerate(value):
            converted = _apply(rule, item, f"{path}[{i}]", errors)
            if converted is not None:
                result.append(converted)
        return result
    return convert


def text(value, path, errors):
    if not isinstance(value, str):
        raise ValueError("必须是文本")
    return value


def scalar(value, path, errors):
    if type(value) not in (str, float, int) or (isinstance(value, float) and not math.isfinite(value)):
        raise ValueError("必须是文本或数值")
    return value


def texts(value, path, errors):
    if isinstance(value, str):
        value = [value]
    return [s.strip() for s in rows(text)(value, path, errors) if s.strip()]


def joined(value, path, errors):
    return value if isinstance(value, str) else "；".join(texts(value, path, errors))


def flag(value, path, errors):
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    raise ValueError("必须是布尔值 true/false")


def percent(value, path, errors):
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
        if value.endswith(("%", "％")):
            value = value[:-1].strip()
    try:
        if type(value) in (int, float, str) and 0 <= float(value) <= 100:
            return value
    except (ValueError, OverflowError):
        pass
    raise ValueError("必须是 0~100 的有限百分比数值")


def _fallback(target, key, source, alias, path, errors):
    incoming = source.get(alias)
    if incoming in (None, "", []):
        return
    if target.get(key) in (None, "", []):
        target[key] = incoming
    elif target[key] != incoming:
        errors.append(f"{path}.{key}: 与 {alias} 冲突，请明确保留的内容")


def _description(value, labels, path, errors):
    if not isinstance(value, dict):
        raise ValueError("必须是文本或对象")
    parts = []
    for key, label in labels.items():
        if value.get(key) not in (None, ""):
            item = _apply(scalar, value[key], f"{path}.{key}", errors)
            if item is not None:
                parts.append(f"{label}：{item}" if label else str(item))
    if not parts:
        raise ValueError("缺少可展示的内容")
    return "；".join(parts)


def knowledge(value, path, errors):
    if isinstance(value, str):
        return value
    return _description(value,
                        {"case_no": "", "id": "", "title": "", "relevance": "依据",
                         "applicability": "适用性"}, path, errors)


def supporting(value, path, errors):
    if isinstance(value, list):
        return "；".join(rows(knowledge)(value, path, errors))
    return knowledge(value, path, errors)


def reasoning_step(value, path, errors):
    step = record({"step_label": scalar, "title": text, "description": joined,
                   "evidence": joined, "confirmed": flag}, ("step_label", "title"))(value, path, errors)
    excluded = step.get("excluded")
    if excluded is not None:
        # 老报告有时把“无法排除…”等说明填入布尔位。保留原文，不推断排除结论。
        if isinstance(excluded, str) and excluded.strip().lower() not in ("true", "false"):
            step["evidence"] = "；".join(filter(None, (step.get("evidence"), excluded.strip())))
            step["excluded"] = False
        else:
            step["excluded"] = _apply(flag, excluded, f"{path}.excluded", errors)
    return step


_NODE = {"label": text, "detail": joined, "tag": text, "type": text, "transition": text}
_NODES = rows(record(_NODE, ("label",)))


def branch(value, path, errors):
    if isinstance(value, list):
        value = {"nodes": value}
    result = record({"label": text, "nodes": _NODES})(value, path, errors)
    if not result.get("nodes"):
        errors.append(f"{path}.nodes: 必须包含传播节点")
    return result


SOLUTION_FIELDS = ("short_term", "long_term", "verification")
_MEASURE = {"action": "", "urgency": "紧急程度", "expected_effect": "预期效果",
            "expected": "预期", "risk": "风险", "risk_detail": "风险说明",
            "owner": "负责人", "timeframe": "时限"}


def measure(value, path, errors):
    if isinstance(value, str):
        return value.strip() or None
    if not isinstance(value, dict) or not isinstance(value.get("action"), str) or not value["action"].strip():
        raise ValueError("必须是文本或含非空 action 的措施对象")
    return _description(value, _MEASURE, path, errors)


def solution(value, path, errors):
    if isinstance(value, str):
        # 未标注措施类型的原文单独展示，不擅自划入短期或长期。
        return value.strip() or None
    if not isinstance(value, dict):
        raise ValueError("必须是解决方案对象或文本")
    previous_errors = len(errors)
    result = value.copy()
    for alias in ("verify", "verification_steps"):
        _fallback(result, "verification", value, alias, path, errors)
    for key in SOLUTION_FIELDS:
        items = result.get(key)
        if items is not None:
            if isinstance(items, str):
                items = [items]
            result[key] = _apply(rows(measure), items, f"{path}.{key}", errors)
    if not any(result.get(key) for key in SOLUTION_FIELDS):
        if value and len(errors) == previous_errors:
            errors.append(f"{path}: 缺少可展示的 short_term / long_term / verification")
        return None
    return result


def code_line(value, path, errors):
    if isinstance(value, str):
        return {"text": value}
    line = record({"num": scalar, "highlight": flag, "ellipsis": flag})(value, path, errors)
    if not isinstance(line.get("text"), str):
        errors.append(f"{path}.text: 必须是源码文本")
    return line


def code_lines(value, path, errors):
    if isinstance(value, str):
        value = value.splitlines()
    return rows(code_line)(value, path, errors)


_SOURCE = record({
    "component": text, "filename": text, "function_name": text, "line_range": scalar, "failure_mode_id": scalar,
    "analysis": texts, "code_snippet": code_lines, "root_cause": joined, "fix_suggestion": joined,
    "call_chain": rows(record({"function": text, "file": text, "call_site": text, "code": code_lines,
                               "analysis": joined, "line": scalar, "role": text, "role_label": text},
                              ("function",))),
})
_CONCLUSION = record({"key_findings": texts, "affected_scope_pct": percent, "affected_scope_desc": joined,
                      "fault_function": text, "fault_function_loc": text})
_MATCHING = record({"decision": record({"label": text, "method": text}),
                    "fault_type_decision": record({"method": text})})
_FAULT = record({
    "label_matching": _MATCHING,
    "evidence_traces": rows(record({"trace_id": text, "why": text, "status_code": scalar,
                                    "pod": text, "host": text, "timestamp": scalar})),
    "id": text, "title": text, "simplified": flag, "need_independent_fix": flag, "upstream": text,
    "solution": solution, "source_code": _SOURCE,
    "root_cause": record({"reasoning_chain": rows(reasoning_step), "confirmed_root_cause": text,
                          "supporting_knowledge": supporting}),
    "propagation": record({"impact_scope": texts, "chain": rows(record(
        {**_NODE, "branches": rows(branch)}, ("label",)))}),
    "knowledge_matches": rows(record({k: scalar for k in (
        "id", "rank", "stars", "case_no", "match_logic", "symptom", "root_cause", "solution",
        "phenomenon_fit", "log_fit", "rc_consistency", "env_diff", "adaptation", "adoption_label")})),
    "latency": record({"metrics": rows(record({"label": text, "value": scalar, "sub": scalar},
                                              ("label", "value"))),
                       "stages": rows(record({"name": text, "p99": scalar, "baseline": scalar,
                                              "ratio": scalar, "share": scalar, "detail": joined})),
                       "conclusion": joined}),
})


def fault(value, path, errors):
    result = _FAULT(value, path, errors)
    if isinstance(value.get("conclusion"), dict):
        conclusion = value["conclusion"].copy()
        location = f"{path}.conclusion" if path else "conclusion"
        for key in ("affected_scope_pct", "key_findings"):
            _fallback(conclusion, key, value, key, location, errors)
        # 旧版 affected_scope 迁入的范围与故障上的独立描述可互补，展示时保留两段。
        desc = value.get("affected_scope_desc")
        if desc and desc != conclusion.get("affected_scope_desc"):
            current = conclusion.get("affected_scope_desc")
            conclusion["affected_scope_desc"] = [current, desc] if current else desc
        result["conclusion"] = _CONCLUSION(conclusion, location, errors)
    return result


def action(value, path, errors):
    # 无效操作沿用 _plan_actions 的警告和回退策略。
    if not isinstance(value, dict):
        return value
    result = value.copy()
    _fallback(result, "depends_on", value, "dependency", path, errors)
    _fallback(result, "expected_effect", value, "expected_outcome", path, errors)
    return record({"fault_ids": texts, "depends_on": joined, "expected_effect": joined,
                   "verify": joined, "priority": scalar})(result, path, errors)


def chart_item(value, path, errors):
    item = record({"pct": percent, "name": text, "code": scalar, "host": text, "pod_ip": text,
                   "pod": text, "domain": text, "fault": text})(value, path, errors)
    if not item.get("pod") and item.get("pod_ip"):
        item["pod"] = item["pod_ip"]
    if not any(item.get(k) not in (None, "") for k in ("code", "domain", "pod", "host")):
        raise ValueError("缺少 code / domain / pod / host")
    return item


_BREAKDOWN = record({"stages": rows(record({"name": text, "detail": joined, "p99": scalar,
                                            "anomaly_rate": scalar, "fail_share": scalar})),
                     "share_bar": rows(record({"name": text, "pct": percent})), "conclusion": joined})
_STATISTICS = record({
    "stage_breakdown": _BREAKDOWN, "stage_breakdowns": rows(_BREAKDOWN),
    "time_heatmap": rows(record({"time": text, "pct": percent, "spike": flag, "level": scalar, "lat_ms": scalar})),
    **{key: rows(chart_item) for key in ("top_error_codes", "top_failure_domains", "top_pods", "top_hosts")},
})
_WORKFLOW = record({"steps": rows(record({"title": text, "api_calls": texts, "result": joined}, ("title",)))})
_BASIC = record({
    "parse_ok": flag, "diagnosis_ok": flag, "fault_ratio": percent,
    "kb_name": text, "log_file": text, "operation": text, "time_range_start": scalar, "time_range_end": scalar,
    "total_trace_cnt": scalar, "fault_trace_cnt": scalar,
    "trace_counts": record({"affected_ratio": percent, "scope": record({"source_log_ids": texts})}),
})
_REPORT = record({
    "report": record({"title": text, "report_id": scalar, "generated_at": scalar}),
    "workflow": _WORKFLOW, "statistics": _STATISTICS, "basic_info": _BASIC,
    "incident_summary": record({"overall_impact": joined, "primary_fault_id": text,
                                "fault_count": scalar, "secondary_fault_count": scalar,
                                "independent_fault_count": scalar}),
    "fault_relations": rows(record({"from": text, "to": text, "type": text, "evidence": joined})),
})


def build_report_view(data, errors):
    """仅规范模板消费的字段。脚本生成的嵌套证据仍使用各自的校验器。"""
    view = _REPORT(data, "", errors)
    if data.get("faults") is None:
        view = fault(view, "", errors)
    else:
        view["faults"] = _apply(rows(fault), data["faults"], "faults", errors) or []
    if isinstance(data.get("action_plan"), list):
        view["action_plan"] = [action(item, f"action_plan[{i}]", errors)
                               for i, item in enumerate(data["action_plan"])]
        identifiers = {f.get("id") for f in view.get("faults") or []} or {"F01"}
        for i, item in enumerate(view["action_plan"]):
            if isinstance(item, dict):
                for j, fid in enumerate(item.get("fault_ids") or []):
                    if fid not in identifiers:
                        errors.append(f"action_plan[{i}].fault_ids[{j}]: 未找到故障 {fid!r}")
    return view


# 以下适配仅用于 --allow-incomplete。保留历史报告原文，不把说明、分数或次数
# 当作图表数值。notes 只供模板使用，不进入原始报告、侧车或建案数据。
def _legacy_percent(item, key):
    raw = item.get(key)
    if not isinstance(raw, str):
        return None
    try:
        percent(raw, key, [])
        return None
    except ValueError:
        pass
    # 旧模板既有 "75%（说明）"，也有 "75（说明）"。不能匹配 "3/4" 或 "75 条"。
    match = re.match(r"^\s*(\d+(?:\.\d+)?)\s*(?:[%％](?![%％])|[（(])", raw)
    item[key] = match.group(1) if match and float(match.group(1)) <= 100 else None
    return raw.strip()


def _legacy_status(value):
    prefix = re.split(r"[；;，,。\s]", value.strip(), maxsplit=1)[0].lower()
    if prefix in ("是", "成功", "true", "1"):
        return True
    if prefix in ("否", "失败", "false", "0"):
        return False
    return None


def _legacy_chart_notes(stats):
    notes = []
    for field, label, key in (("top_error_codes", "错误码", "code"), ("top_failure_domains", "故障域", "domain"),
                              ("top_pods", "Pod", "pod"), ("top_hosts", "Host", "host")):
        for item in _legacy_objects(stats.get(field)):
            note = _legacy_percent(item, "pct")
            if note:
                notes.append((f"{label} {item.get(key) or item.get('pod_ip') or ''}", note))
            marker = item.get("fault")
            if isinstance(marker, bool):
                item["fault"] = "故障" if marker else None
            elif type(marker) in (int, float) and math.isfinite(marker):
                item["fault"] = str(marker)
    return notes


def _legacy_objects(value):
    if isinstance(value, list):
        yield from (item for item in value if isinstance(item, dict))


def _legacy_fault(fault):
    conclusion = fault.get("conclusion")
    if isinstance(conclusion, dict):
        note = _legacy_percent(conclusion, "affected_scope_pct")
        if note:
            desc = conclusion.get("affected_scope_desc")
            parts = [desc] if isinstance(desc, str) else (desc if isinstance(desc, list) else [])
            conclusion["affected_scope_desc"] = [note, *(s for s in parts if s and s != note)]
    propagation = fault.get("propagation")
    if not isinstance(propagation, dict):
        return
    for node in _legacy_objects(propagation.get("chain")):
        branches = node.get("branches")
        if not isinstance(branches, list):
            continue
        for group in branches:
            nodes = group.get("nodes") if isinstance(group, dict) else group
            if isinstance(nodes, list):
                for index, child in enumerate(nodes):
                    if isinstance(child, str) and child.strip():
                        nodes[index] = {"label": child}


def prepare_legacy_view(data):
    """宽松导入时在副本上恢复旧字段；严格校验仍处理原始输入并记录质量提示。"""
    data = deepcopy(data)
    notes = {"overview": [], "charts": [], "peaks": [], "calls": []}
    basic = data.get("basic_info")
    if isinstance(basic, dict):
        note = _legacy_percent(basic, "fault_ratio")
        if note:
            notes["overview"].append(("故障 Trace", note))
        for key, title in (("parse_ok", "解析状态"), ("diagnosis_ok", "诊断状态")):
            raw = basic.get(key)
            if isinstance(raw, str) and raw.strip().lower() not in ("true", "false"):
                basic[key] = _legacy_status(raw)
                notes["overview"].append((title, raw))
    stats = data.get("statistics")
    if isinstance(stats, dict):
        notes["charts"] = _legacy_chart_notes(stats)
        for slot in _legacy_objects(stats.get("time_heatmap")):
            spike = slot.get("spike")
            if isinstance(spike, str) and spike.strip().lower() in ("true", "false"):
                continue
            if type(spike) in (str, int, float):
                detail = str(spike).strip()
                slot["spike"] = detail not in ("", "0", "0.0", "否", "无", "—")
                if detail:
                    notes["peaks"].append((slot.get("time", ""), detail))
    workflow = data.get("workflow")
    if isinstance(workflow, dict):
        for step in _legacy_objects(workflow.get("steps")):
            if not step.get("title"):
                step["title"] = step.get("action") or step.get("name")
            if not step.get("result") and step.get("detail"):
                step["result"] = step["detail"]
        calls = workflow.get("api_calls")
        if isinstance(calls, list):
            notes["calls"] = [("API", call) for call in calls if isinstance(call, str) and call.strip()]
    for fault_data in _legacy_objects(data.get("faults") or [data]):
        _legacy_fault(fault_data)
    return data, notes
