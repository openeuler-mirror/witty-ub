"""Deterministic KVCache triage. Keep the report's five examples separate from scan scope."""
from collections import defaultdict
from datetime import datetime
import json

PAGE_SIZE = 500
IDLE_SECONDS = 180
ENDPOINT = "/log_failure_event_result/list_trace_events"


def collect_events(evidence, request):
    """Read all codes, including rare ones hidden by the overview's top five."""
    rows = []
    seen = set()
    total = None
    op = request["operation"]
    page = 1
    while True:
        params = dict(request, page_num=page, page_cnt=PAGE_SIZE, sort_desc=False)
        snap = evidence.query(f"trace-scope-{op}-{page}", ENDPOINT, params)
        result = snap["response"]["result"]
        if total is None:
            total = result["total"]
        batch = result["trace_failure_event_results"]
        if total != result["total"] or len(batch) != min(PAGE_SIZE, total - len(rows)):
            raise ValueError(f"{op} Trace 分页不完整或数据已变化，请重新取证")
        for event in batch:
            stamp = event["timestamp"].replace("T", " ")
            if (event.get("operation") != op or (request.get("log_id") and event["log_id"] != request["log_id"])
                    or (request.get("start_time") and stamp < request["start_time"])
                    or (request.get("end_time") and stamp >= request["end_time"])):
                raise ValueError(f"{op} Trace 超出请求范围")
            if event["id"] in seen:
                raise ValueError(f"{op} Trace 分页存在重复事件，请重新取证")
            seen.add(event["id"])
            rows.append(event)
        if len(rows) == total:
            return rows
        page += 1


def collect_latency_traces(evidence, request, selected_ids):
    """Stage Top samples mix normal and slow requests and can omit slow-only traces."""
    op = request["operation"]
    seen = set()
    total = None
    page = 1
    while True:
        params = dict(request, is_anomalous=True, page_num=page, page_cnt=PAGE_SIZE,
                      sort_fields=[{"field": key, "order": "asc"} for key in ("trace_id", "timestamp")])
        snap = evidence.query(f"slow-scope-{op}-{page}", "/log_parse_result/list", params)
        result = snap["response"]["result"]
        if total is None:
            total = result["total"]
        batch = result["log_parse_results"]
        if total != result["total"] or len(batch) != min(PAGE_SIZE, total - len(seen)):
            raise ValueError(f"{op} 时延异常 Trace 分页不完整或数据已变化，请重新取证")
        for row in batch:
            stamp = (row.get("timestamp") or "").replace("T", " ")
            trace = (row.get("trace_id") or "").strip()
            if (row.get("is_anomalous") is not True or trace in ("", "-")
                    or row["log_id"] not in selected_ids
                    or (request.get("log_id") and row["log_id"] != request["log_id"])
                    or (request.get("start_time") and stamp < request["start_time"])
                    or (request.get("end_time") and (not stamp or stamp >= request["end_time"]))):
                raise ValueError(f"{op} 时延异常 Trace 无效或超出请求范围")
            if row["id"] in seen:
                raise ValueError(f"{op} 时延异常 Trace 分页存在重复记录，请重新取证")
            seen.add(row["id"])
            yield row["log_id"], trace
        if len(seen) == total:
            return
        page += 1


def codes(row):
    return sorted(set(str(v) for v in row.get("status_code") or [] if str(v) not in ("", "0")))


def family(row):
    # A completed transfer failure is more specific than a retry, miss or slow request.
    values = set(codes(row))
    if values & {"1004", "1009", "1010", "2007"}:
        return 0, "传输异常"
    if values == {"37"}:
        return 1, "无可用 Worker"
    if values & {"1001", "1002", "39"}:
        return 1, "请求超时或目标不可用"
    if values == {"2005"}:
        return 2, "对象未命中"
    if values == {"1006"}:
        return 3, "连接重建"
    return 1, "状态码 " + "/".join(sorted(values))


def groups(events):
    """Keep separate log sources, clusters and disjoint activity windows apart."""
    streams = defaultdict(list)
    sources = {}
    for row in events:
        if codes(row) and row.get("trace_id") not in (None, "", "-"):
            if sources.setdefault(row["trace_id"], row["log_id"]) != row["log_id"]:
                raise ValueError("多个日志来源含相同 Trace，请通过 --log-id 分别取证")
            key = (family(row), row["log_id"], tuple(sorted(filter(None, row.get("cluster_names") or []))))
            streams[key].append(row)
    for key, rows in sorted(streams.items()):
        previous = None
        batch = []
        for row in sorted(rows, key=lambda r: (r["timestamp"], r["trace_id"], r["operation"], codes(r))):
            stamp = datetime.fromisoformat(row["timestamp"])
            if previous and (stamp - previous).total_seconds() > IDLE_SECONDS:
                yield key, batch
                batch = []
            batch.append(row)
            previous = stamp
        if batch:
            yield key, batch


def examples(rows):
    # Cover different symptoms first, then alternate endpoints within each symptom.
    pools = defaultdict(list)
    for r in rows:
        endpoint = r.get("dst_ip") or tuple(sorted(filter(None, r.get("pod_names") or [])))
        pools[tuple(codes(r)), r["operation"], str(endpoint)].append(r)
    rotations = defaultdict(list)
    for key, pool in sorted(pools.items()):
        for depth, row in enumerate(reversed(pool)):
            rotations[key[:2]].append((depth, key[2], row))
    queues = {k: [v[2] for v in sorted(items, key=lambda v: v[:2])] for k, items in rotations.items()}
    picked = {}
    for depth in range(max(map(len, queues.values()))):
        for key in sorted(queues):
            if depth >= len(queues[key]):
                continue
            row = queues[key][depth]
            code = codes(row)[0]
            trace = row["trace_id"]
            item = dict(trace_id=trace, timestamp=row["timestamp"], kind="error", status_code=code,
                        why=f"{row['operation']} 状态码 {'/'.join(codes(row))}，同组按操作、错误码及端点轮选")
            modes = sorted(filter(None, row.get("failure_mode") or []))
            if modes:
                item["failure_mode_id"] = modes[0]
            picked.setdefault(trace, item)
            if len(picked) == 5:
                return list(picked.values())
    return list(picked.values())


def build_plan(events, stages, scope, errors=None, *, slow_traces=None):
    """Create a stable grouping and a reproducible primary, without inferred causal edges."""
    # Keep the complete scan set independent of fault grouping and display limits.
    by_log = defaultdict(set)
    for event in events:
        if codes(event) and event.get("trace_id") not in (None, "", "-"):
            by_log[event["log_id"]].add(event["trace_id"])
    slow_ids = defaultdict(set)
    for op, pairs in (slow_traces or {}).items():
        for log_id, tid in pairs:
            by_log[log_id].add(tid)
            slow_ids[op].add(tid)
    if sum(map(len, by_log.values())) != len(set().union(*by_log.values())):
        raise ValueError("多个日志来源含相同异常 Trace，请通过 --log-id 分别取证")
    ranked = []
    for ((priority, title), log_id, clusters), rows in groups(events):
        ids = sorted({r["trace_id"] for r in rows})
        ops = sorted({r["operation"] for r in rows})
        # A connection setup error alone can be downstream of a general RPC timeout.
        status_codes = sorted({c for r in rows for c in codes(r)})
        if status_codes == ["1009"]:
            priority = 1
        key = (priority, -len(ids), rows[0]["timestamp"], log_id, clusters, title, ids[0])
        record = dict(title=f"{'/'.join(ops)} {title}", category="error", evidence_traces=examples(rows))
        audit = dict(log_id=log_id, clusters=list(clusters), operations=ops, trace_ids=ids,
                     start=rows[0]["timestamp"], end=rows[-1]["timestamp"],
                     status_codes=status_codes,
                     failure_mode_ids=sorted({m for r in rows for m in r.get("failure_mode") or [] if m}))
        ranked.append((key, record, audit))
    for op, features in (errors or {}).items():
        owners = [record for _, record, audit in ranked if op in audit["operations"]]
        if len(owners) == 1:
            owners[0].setdefault("error", {"breakdowns": []})["breakdowns"].extend(features["breakdowns"])
    # Slow-only reports can have no error codes. Only cite measured stage examples.
    for op, snapshot in sorted(stages.items()):
        for bucket in sorted(snapshot["items"], key=lambda b: b["key"]):
            if not bucket["fail_cnt"]:
                continue
            top = sorted(bucket.get("top_traces") or [], key=lambda t: (-t["evidence_ms"], t["trace_id"]))
            if slow_traces is not None:
                top = [t for t in top if t["trace_id"] in slow_ids[op]]
            group = {r["trace_id"] for r in top}
            matches = [entry for entry in ranked if entry[0][0] < 4 and op in entry[2]["operations"]
                       and group.intersection(entry[2]["trace_ids"])]
            ref = dict(operation=op, bucket_key=bucket["key"], name=bucket["name"], status="warn")
            if matches:
                # Whole-bucket statistics are only attributed when all examples belong to this group.
                if len(matches) == 1 and group.issubset(matches[0][2]["trace_ids"]):
                    matches[0][1].setdefault("stage_refs", []).append(ref)
                    matches[0][1]["category"] = "mixed"
                continue
            anchors = {t["trace_id"]: dict(t, kind="latency", why=f"{op} {bucket['key']} 证据耗时 Top")
                       for t in top}
            record = dict(title=f"{op} {bucket['name'].removeprefix(op+'·')}时延异常", category="latency",
                          stage_refs=[ref], evidence_traces=list(anchors.values())[:5])
            ranked.append(((4, -bucket["fail_cnt"], op, bucket["key"]), record,
                           dict(trace_ids=sorted(group), operations=[op], bucket=bucket["key"])))
    faults, evidence = [], {}
    for i, (_, fault, audit) in enumerate(sorted(ranked, key=lambda entry: entry[0]), 1):
        identifier = f"F{i:02d}"
        if audit.get("clusters"):
            fault["title"] += "（" + "、".join(audit["clusters"]) + "）"
        if audit.get("start"):
            fault["title"] += " " + audit["start"]
        faults.append(dict(fault, id=identifier, role="primary" if i == 1 else "independent",
                           status="suspected", severity="P2" if i == 1 else "P3"))
        evidence[identifier] = audit
    plan = {"scope": scope, "faults": faults, "groups": evidence}
    if slow_traces is not None:
        plan["anomaly_traces"] = {key: sorted(ids) for key, ids in sorted(by_log.items())}
    return plan


def classification_fault(fault, group):
    """Feed the two identifier sets to the feature extractors without inventing code/mode pairs."""
    if "status_codes" not in group:
        return fault
    identifiers = [{"status_code": code} for code in group["status_codes"]]
    identifiers.extend({"failure_mode_id": mode} for mode in group.get("failure_mode_ids", []))
    return {**fault, "evidence_traces": identifiers}


def read_plan(directory, payload):
    """Use the collected plan only for the exact request it was created for."""
    from report_trace_counts import report_scope
    plan = json.loads((directory / "trace-plan.json").read_text(encoding="utf-8"))
    if not plan["faults"] or report_scope(payload) != plan["scope"]:
        raise ValueError("自动观测为空或与草稿范围不符，请核对取证目录")
    if set(plan["groups"]) != {fault["id"] for fault in plan["faults"]}:
        raise ValueError("自动分组与故障 ID 不一致")
    for i, fault in enumerate(plan["faults"], 1):
        group = plan["groups"][fault["id"]]
        ids = group["trace_ids"]
        if (fault["id"] != f"F{i:02d}" or fault["role"] != ("primary" if i == 1 else "independent")
                or not isinstance(ids, list) or not all(isinstance(t, str) and t.strip() for t in ids)
                or ids != sorted(set(ids)) or any(t["trace_id"] not in ids for t in fault["evidence_traces"])):
            raise ValueError("自动分组与故障主次或 Trace 不一致，请重新取证")
    if "anomaly_traces" in plan:
        sources = plan["anomaly_traces"]
        if not isinstance(sources, dict) or any(
                not isinstance(ids, list) or not all(isinstance(t, str) and t.strip() not in ("", "-") for t in ids)
                or ids != sorted(set(ids)) for ids in sources.values()):
            raise ValueError("异常 Trace 清单无效，请重新取证")
        allowed = set().union(*sources.values())
        for group in plan["groups"].values():
            ids = sources.get(group["log_id"], []) if group.get("log_id") else allowed
            if not set(group["trace_ids"]).issubset(ids):
                raise ValueError("自动分组超出异常 Trace 清单，请重新取证")
    return plan
