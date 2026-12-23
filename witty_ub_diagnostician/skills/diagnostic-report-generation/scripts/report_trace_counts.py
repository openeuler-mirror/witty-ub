"""Attach scoped KVCache counts to a finished diagnosis, for display only."""
import json
import re
import sys

from match_cases import _http_json


ENDPOINT = "/stats/report_trace_counts"
COUNT_FIELDS = ("total_trace_cnt", "fault_trace_cnt", "latency_anomaly_trace_cnt", "overlap_trace_cnt")


def is_brpc(data):
    basic = data.get("basic_info") or {}
    report = data.get("report") or {}
    return any(str(part.get("fault_type")).lower() == "brpc" or part.get("batch_id")
               for part in (data, report, basic))


def report_scope(data):
    basic = data.get("basic_info") or {}
    if is_brpc(data):
        return None
    if "trace_scope" in basic:
        # An empty explicit scope means the entire KB. Only the user's requested
        # window belongs here; a draft's narrative time_range may be a fault peak.
        filters = basic["trace_scope"]
        if not isinstance(filters, dict) or set(filters) - {"source_log_ids", "operation", "start_time", "end_time"}:
            raise ValueError("basic_info.trace_scope 包含无效的统计范围")
        scope = {"kb_id": basic.get("kb_id"), **filters}
        if basic.get("log_id") and "source_log_ids" not in scope:
            scope["source_log_ids"] = [basic["log_id"]]
        return scope
    operation = str(basic.get("operation") or "")
    if not basic.get("log_id") and not re.search(r"(?<![A-Za-z])(GET|SET)(?![A-Za-z])", operation, re.I):
        return None
    scope = {"kb_id": basic.get("kb_id")}
    if basic.get("log_id"):
        scope["source_log_ids"] = [basic["log_id"]]
    elif basic.get("log_file"):
        scope["log_file"] = basic["log_file"]
    return scope


def checked_counts(response, scope):
    if not isinstance(response, dict) or response.get("code") != 200:
        raise ValueError("Trace 统计接口未成功返回")
    counts = response.get("result")
    if not isinstance(counts, dict) or not isinstance(counts.get("scope"), dict):
        raise ValueError("Trace 统计缺少查询范围")
    observed_scope = {k: v for k, v in counts["scope"].items() if v is not None}
    if not observed_scope.get("kb_id") or observed_scope != scope:
        raise ValueError("Trace 统计与本报告的查询范围不符")
    values = [counts.get(key) for key in COUNT_FIELDS]
    if any(type(v) is not int or v < 0 for v in values):
        raise ValueError("Trace 统计必须为非负整数")
    total, fault, slow, overlap = values
    affected = fault + slow - overlap
    if overlap > min(fault, slow) or affected > total:
        raise ValueError("Trace 统计的交集或总数不一致")
    return {**counts, "affected_trace_cnt": affected,
            "affected_ratio": round(100 * affected / total, 2) if total else None}


def attach_trace_counts(data, api_base, snapshot=None):
    scope = report_scope(data)
    if scope is None:
        if snapshot:
            raise ValueError("请在 KVCache 报告的 basic_info 中指定 trace_scope")
        return
    basic = data["basic_info"]
    counts = None
    if snapshot:
        counts = checked_counts(json.loads(snapshot.read_text(encoding="utf-8")), scope)
    elif api_base and scope.get("kb_id"):
        try:
            counts = checked_counts(_http_json(api_base.rstrip("/") + ENDPOINT, scope, 30), scope)
        except (ValueError, OSError) as error:
            print(f"报告 Trace 统计不可用（{ENDPOINT}）: {error}", file=sys.stderr)
    # An offline report can still deliver its diagnosis; don't substitute a
    # draft or a sample for measurements of the entire scope.
    basic["trace_counts"] = counts
    for key in ("total_trace_cnt", "fault_trace_cnt", "time_range_start", "time_range_end"):
        basic[key] = counts.get(key) if counts else None
    total = basic["total_trace_cnt"]
    basic["fault_ratio"] = round(100 * basic["fault_trace_cnt"] / total, 2) if total else None
