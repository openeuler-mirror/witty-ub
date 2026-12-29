#!/usr/bin/env python3
"""采集同一范围的 KVCache 报告证据并创建可编辑草稿。工作目录内可续跑。"""
import argparse
from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import sys
from tempfile import mkdtemp
import time
from urllib.parse import quote
from uuid import uuid4

from evidence_summary import build_summary
import error_features
import latency_features
import trace_plan

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "case-matching/scripts"))
from match_cases import _http_json


def save(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


class QueryUnavailable(ValueError):
    """仅表示后端未返回这项观测。"""


class Evidence:
    def __init__(self, directory, api):
        self.directory = directory
        self.api = api.rstrip("/")
        self.calls = []
        self.missing = []

    @contextmanager
    def optional(self):
        try:
            yield
        except QueryUnavailable as exc:
            self.record_missing(str(exc))

    def record_missing(self, reason):
        self.missing.append(reason)
        print(f"该项证据暂缺: {reason}", file=sys.stderr)

    def query(self, name, endpoint, request=None):
        path = self.directory / (name + ".json")
        if path.exists():
            snapshot = json.loads(path.read_text(encoding="utf-8"))
            if snapshot["endpoint"] != endpoint or snapshot["request"] != request:
                raise ValueError(f"{path} 的查询范围已变化，请使用新的工作目录")
        else:
            try:
                response = _http_json(self.api + endpoint, request, 60)
                if not isinstance(response, dict):
                    raise ValueError("响应顶层须为对象")
                if response.get("code") != 200 or not isinstance(response.get("result"), dict):
                    raise ValueError(str(response.get("message", "缺少 result"))[:200])
            except (ValueError, OSError) as exc:
                raise QueryUnavailable(f"{name} {endpoint}: {exc}") from exc
            snapshot = {"endpoint": endpoint, "request": request, "response": response}
            save(path, snapshot)
        self.calls.append(f"{endpoint} → {path.name}")
        return snapshot


def list_files(evidence, kb_id):
    found = []
    seen = set()
    total = None
    page = 1
    while True:
        snapshot = evidence.query(f"files-{page}", "/log_file/list/" + quote(kb_id, safe=""),
                                  {"page_num": page, "page_cnt": 100})
        result = snapshot["response"]["result"]
        if total is None:
            total = result["total"]
        ids = [row["id"] for row in result["log_files"]]
        if total != result["total"] or set(ids) & seen or len(set(ids)) != len(ids):
            raise ValueError("日志列表在取证期间发生变化，请使用新工作目录")
        seen.update(ids)
        found.extend(result["log_files"])
        if len(found) == result["total"]:
            return found
        if len(result["log_files"]) != 100 or len(found) > result["total"]:
            raise ValueError("日志列表分页不完整或总数变化，请重新核验范围")
        page += 1


def error_snapshot(evidence, scope, operation):
    request = {**scope, "operation": operation, "interval": "minute", "sort_by": "timestamp",
               "sort_desc": False, "page_num": 1, "page_cnt": 100}
    pages = []
    while True:
        kind = "errors" if request.get("start_time") and request.get("end_time") else "error-survey"
        page = evidence.query(f"{kind}-{operation}-{request['page_num']}", error_features.ENDPOINT, request)
        pages.append({"request": request, "response": page["response"]})
        result = page["response"]["result"]
        if not (request.get("start_time") and request.get("end_time")):
            events = result["events"]
            if not events:
                evidence.record_missing(f"{operation} 时间聚合未返回事件，无法确定错误分布的起止时间")
                return
            if len(events) != result["total"] or scope.get("start_time") or scope.get("end_time"):
                return
            # 已拿到全部非空桶。按真实边界取一次有界快照供提取器使用，保持报告范围不变。
            request = {**request, "start_time": min(row["start_time"] for row in events),
                       "end_time": max(row["end_time"] for row in events)}
            pages.clear()
            continue
        if request["page_num"] * request["page_cnt"] >= result["total"]:
            break
        request = {**request, "page_num": request["page_num"] + 1}
    snapshot = {"series": [{"pages": pages}]}
    save(evidence.directory / f"error-series-{operation}.json", snapshot)
    save(evidence.directory / f"error-features-{operation}.json", error_features.build_error(snapshot))


def collect_error_traces(evidence, scope, codes):
    """保留同范围代表 trace 与关联日志，样本数不用于推算总体。"""
    operation = scope["operation"]
    snapshot = evidence.query(f"trace-events-{operation}", "/log_failure_event_result/list_trace_events",
                              {**scope, "status_codes": codes, "page_num": 1, "page_cnt": 5})
    result = snapshot["response"]["result"]
    events = result["trace_failure_event_results"]
    trace_ids = list(dict.fromkeys(row["trace_id"] for row in events if row.get("trace_id")))
    if trace_ids:
        request = {"kb_id": scope["kb_id"], "trace_ids": trace_ids}
        if scope.get("log_id"):
            request["log_id"] = scope["log_id"]
        evidence.query(f"trace-logs-{operation}", "/log_failure_event_result/list_log_events", request)
        print(f"{operation} 代表 trace {len(trace_ids)} 条，关联日志见 trace-logs-{operation}.json")


def collect_stages(evidence, request):
    operation = request["operation"]
    stages = evidence.query("stages-" + operation, "/stats/stages", request)
    result = stages["response"]["result"]
    features = latency_features.build_features({"current": stages})
    save(evidence.directory / f"latency-features-{operation}.json", features)
    rows = []
    for bucket in result["items"]:
        f = features["features_by_bucket"][bucket["key"]]
        rows.append({"name": bucket["name"], "p99": "—", "anomaly_rate": "—", "status": "unassessed",
                     "detail": f"归因样本 {f['trace_cnt']} 条，其中异常标记 {f['anomalous_cnt']} 条"})
    print(f"{operation} 归因样本 {result['sample_cnt']} 条")
    truncated = "已截断" if result["truncated"] else "未截断"
    return result, {"operation": operation, "total_p99_ms": "—", "stages": rows,
                    "conclusion": f"互斥归因桶共 {result['sample_cnt']} 条样本；{truncated}"}


def collect_latency_cards(evidence, request):
    operation = request["operation"]
    cards = []
    for mode, label in (("avg", "平均时延"), ("p9999", "P99.99 时延")):
        metric_request = {**request, "bucket_seconds": 3600, "sample_mode": mode}
        snap = evidence.query(f"{mode}-{operation}", "/log_parse_result/metrics/latency", metric_request)
        points = snap["response"]["result"]["metrics"]
        if len(points) == 1 and type(points[0].get("total_latency")) in (float, int):
            cards.append({"label": label, "sub": f"1小时桶 / {operation} / {request['log_id']}",
                          "source": {"endpoint": snap["endpoint"], "request": metric_request,
                                     "returned_points": 1, "response_path": "result.metrics[0].total_latency",
                                     "observed_total_latency_ms": points[0]["total_latency"]}})
    if len(cards) == 2:
        save(evidence.directory / f"latency-cards-{operation}.json", cards)
    else:
        print(f"{operation} 同范围 AVG/P99.99 缺少单桶响应，省略指标卡")


def collect(evidence, args):
    started_at = time.time()
    kb_id = args.kb_id
    kb = evidence.query("kb", "/log_kb/" + quote(kb_id, safe=""))["response"]["result"]["kb"]
    files = list_files(evidence, kb_id)
    selected = [f for f in files if not args.log_id or f["id"] == args.log_id]
    selected_ids = {f["id"] for f in selected}
    if not selected or any(str(f.get("log_type")).lower() != "kvcache" for f in selected):
        raise ValueError("指定范围没有 KVCache 日志或含其他日志类型，请核对文件或使用对应诊断流程")
    statuses = {f.get("overall_status") for f in selected}
    print(f"日志 {len(selected)} 份，解析任务状态", sorted(str(value) for value in statuses))
    scope = {k: v for k, v in vars(args).items() if k in ("kb_id", "log_id", "start_time", "end_time") and v}
    trace_scope = {k: scope[k] for k in ("start_time", "end_time") if k in scope}
    if args.log_id:
        trace_scope["source_log_ids"] = [args.log_id]
    if args.operation:
        trace_scope["operation"] = args.operation
    # 全库恰有一份日志时可以精确传递它的 ID，报告级范围仍保留用户原意。
    if len(selected) == 1:
        scope["log_id"] = selected[0]["id"]
    tables = []
    statistics = {"stage_breakdowns": tables}
    operations = [args.operation] if args.operation else ["GET", "SET"]
    events = []
    stages = {}
    slow_traces = {}
    for operation in operations:
        request = {**scope, "operation": operation}
        slow_traces[operation] = set(trace_plan.collect_latency_traces(evidence, request, selected_ids))
        with evidence.optional():
            stages[operation], table = collect_stages(evidence, request)
            tables.append(table)
        # Missing a whole operation or a page could change the primary fault. Retry before grouping.
        dim = evidence.query(f"error_codes-{operation}", "/stats/error_codes", request)
        top = dim["response"]["result"]["items"][:5]
        print(f"{operation} Top 错误码", [(row["status_code"], row["trace_cnt"]) for row in top])
        if top:
            rows = trace_plan.collect_events(evidence, request)
            if not rows or any(row["log_id"] not in selected_ids for row in rows):
                raise ValueError(f"{operation} 异常事件为空或超出所选日志范围，请重新取证")
            events.extend(rows)
            with evidence.optional():
                collect_error_traces(evidence, request, [row["status_code"] for row in top])
        for dimension in ("pods", "links"):
            with evidence.optional():
                evidence.query(f"{dimension}-{operation}", "/stats/" + dimension, request)
        if len(operations) > 1:
            with evidence.optional():
                evidence.query(f"heatmap-{operation}", "/stats/heatmap", request)
        if not args.log_id or len(files) == 1:
            # 时间聚合端点不支持 log_id。仅在查询等价于所选范围时使用。
            with evidence.optional():
                error_snapshot(evidence, {k: v for k, v in scope.items() if k != "log_id"}, operation)
        else:
            print(f"{operation} 时间聚合接口不支持多文件库内限定单文件，本次省略")
        if all(request.get(k) for k in ("log_id", "start_time", "end_time")):
            with evidence.optional():
                collect_latency_cards(evidence, request)
    heat_scope = {**scope, **({"operation": args.operation} if args.operation else {})}
    with evidence.optional():
        heatmap = evidence.query("heatmap-report", "/stats/heatmap", heat_scope)["response"]["result"]["items"]
        peak = max((slot["fault_trace_cnt"] for slot in heatmap), default=0)
        if heatmap:
            statistics["heatmap_metric"] = "fault"
            statistics["time_heatmap"] = [
                {"time": slot["window_start"], "pct": round(100 * slot["fault_trace_cnt"] / peak, 2) if peak else 0,
                 "level": 0 if not slot["fault_trace_cnt"] else 1}
                for slot in heatmap
            ]
    save(evidence.directory / "collection-status.json", {"missing": evidence.missing})
    draft = evidence.directory / "draft.json"
    base_path = evidence.directory / "collected-draft.json"
    previous = json.loads(base_path.read_text(encoding="utf-8")) if base_path.exists() else {}
    # 同一工作目录续跑时沿用首次取证的会话和计时起点。
    previous_workflow = previous.get("workflow", {})
    started_at = previous_workflow.get("_started_at", started_at)
    session_id = previous_workflow.get("session_id") or os.environ.get("OPENCODE_SESSION_ID", "").strip()
    if session_id.lower() in ("", "null", "none"):
        session_id = f"diag-{uuid4()}"
    header = previous.get("report") or {"title": f"{kb['name']} 诊断报告", "report_id": str(uuid4()),
                                        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    step = {"title": "KVCache 固定取证", "api_calls": evidence.calls,
            "result": f"核验 {len(selected)} 份日志；缺失查询 {len(evidence.missing)} 项"}
    basic = {"kb_id": kb_id, "kb_name": kb["name"], "operation": args.operation or "GET / SET",
             "parse_ok": statuses == {"successful"}, "log_file": "、".join(f["name"] for f in selected),
             "trace_scope": trace_scope}
    collected = {"report": header, "basic_info": basic, "statistics": statistics,
                 "incident_summary": {}, "faults": [], "experience_refs": [],
                 "workflow": {"session_id": session_id,
                              "_started_at": started_at, "duration": f"{max(0, time.time() - started_at):.3f}s",
                              "api_calls": len(evidence.calls), "total_steps": 1, "steps": [step]}}
    if not draft.exists() or json.loads(draft.read_text(encoding="utf-8")) == previous:
        save(draft, collected)
    elif previous != collected:
        print(f"草稿已编辑，本次补齐的数据见 {base_path}")
    save(base_path, collected)
    errors = {op: json.loads(path.read_text(encoding="utf-8")) for op in operations
              if (path := evidence.directory / f"error-features-{op}.json").exists()}
    plan = trace_plan.build_plan(events, stages, {"kb_id": kb_id, **trace_scope}, errors, slow_traces=slow_traces)
    save(evidence.directory / "trace-plan.json", plan)
    if plan["faults"]:
        print(f"自动分组 {len(plan['faults'])} 项，主故障 F01；分类时使用 --auto-observations")
    else:
        print("未取得可分组的异常证据，请核对采集缺口和当前范围", file=sys.stderr)
    summary = build_summary(evidence.directory, heat_scope, operations, evidence.missing)
    save(evidence.directory / "evidence-summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
    print(f"证据摘要 {evidence.directory.resolve()}/evidence-summary.json；"
          f"分组与证据见 trace-plan.json，草稿 {draft.resolve()}。")


def api_time(value):
    try:
        timestamp = datetime.strptime(value.replace("T", " "), "%Y-%m-%d %H:%M:%S")
    except ValueError as exc:
        raise argparse.ArgumentTypeError("请使用现场本地时间 YYYY-MM-DD HH:MM:SS，精确到秒") from exc
    return timestamp.isoformat(sep=" ")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kb_id")
    parser.add_argument("work_dir", type=Path, nargs="?",
                        help="省略时为新任务创建独立临时目录；仅在续跑或已分配独立目录时指定")
    parser.add_argument("--api-base", default=os.environ.get("WITTY_API_BASE", "http://127.0.0.1:9772"))
    parser.add_argument("--log-id")
    parser.add_argument("--operation", choices=("GET", "SET"))
    parser.add_argument("--start-time", type=api_time)
    parser.add_argument("--end-time", type=api_time)
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", args.kb_id):
        parser.error("kb_id 须使用 /log_kb/list 返回的 id（1～64 位字母、数字、下划线或连字符，以字母或数字开头）")
    if args.start_time and args.end_time and args.start_time >= args.end_time:
        parser.error("开始时间须早于结束时间")
    identity = {k: v for k, v in vars(args).items() if k != "work_dir"}
    try:
        directory = args.work_dir or Path(mkdtemp(prefix="witty-report-"))
        directory.mkdir(parents=True, exist_ok=True)
        print(f"工作目录 {directory.resolve()}", flush=True)
        with (directory / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            manifest = directory / "scope.json"
            if manifest.exists():
                if json.loads(manifest.read_text(encoding="utf-8")) != identity:
                    raise ValueError("工作目录已有其他范围的快照，请新建目录")
            elif any(p.name != ".lock" for p in directory.iterdir()):
                raise ValueError("请指定空目录以创建取证快照")
            else:
                save(manifest, identity)
            collect(Evidence(directory, args.api_base), args)
    except (KeyError, ValueError, OSError, TypeError) as exc:
        print(f"取证未完成: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
