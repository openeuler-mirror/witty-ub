"""从本次 KVCache 取证快照生成有界摘要，证据路径相对于工作目录。"""
import json


def log_excerpts(rows):
    # 先展示告警/错误，按代码位置和故障模式去重，避免同一重试占满摘要。
    seen = set()
    excerpts = []
    for row in sorted(rows, key=lambda r: r.get("level") not in ("W", "E", "F", "WARN", "ERROR", "FATAL")):
        message = row.get("message") or row.get("raw_text") or ""
        signature = (row.get("filename") or message, tuple(row.get("failure_mode") or []))
        if not message or signature in seen:
            continue
        seen.add(signature)
        excerpts.append({**{k: row[k] for k in ("trace_id", "timestamp", "filename", "level") if k in row},
                         "message": message[:400]})
        if len(excerpts) == 8:
            break
    return excerpts


def build_summary(directory, scope, operations, missing):
    def result(name):
        path = directory / (name + ".json")
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))["response"]["result"]
        return None

    summary = {"scope": scope, "operations": {}, "missing": missing}
    for op in operations:
        item = {"sources": {}}
        summary["operations"][op] = item
        stages = result("stages-" + op)
        if stages is not None:
            buckets = stages["items"]
            item["attribution_sample"] = {
                "sample_cnt": stages["sample_cnt"], "anomalous_cnt": sum(b["fail_cnt"] for b in buckets),
                "truncated": stages["truncated"], "note": stages.get("note"),
                "buckets": [{**{k: b[k] for k in ("key", "name", "trace_cnt", "fail_cnt")},
                             "top_traces": b.get("top_traces", [])[:2]} for b in buckets if b["trace_cnt"]]}
            item["sources"]["attribution_sample"] = f"stages-{op}.json"
        for key, name, field, limit in (
            ("error_codes", "error_codes", "items", 5),
            ("pods", "pods", "items", 3),
            ("links", "links", "items", 3),
            ("error_traces", "trace-events", "trace_failure_event_results", 5),
            ("log_excerpts", "trace-logs", "log_failure_event_results", 8),
        ):
            source = f"{name}-{op}"
            snapshot = result(source)
            if snapshot is None:
                continue
            rows = snapshot[field]
            if key == "error_traces":
                item[key] = [{k: row[k] for k in ("trace_id", "timestamp", "status_code", "failure_mode",
                                                   "src_ip", "dst_ip") if k in row} for row in rows[:limit]]
            elif key == "log_excerpts":
                item[key] = log_excerpts(rows)
            else:
                item[key] = rows[:limit]
            item["sources"][key] = source + ".json"
        source = "heatmap-report" if len(operations) == 1 else "heatmap-" + op
        heat = result(source)
        if heat is not None:
            item["hot_windows"] = sorted((row for row in heat["items"] if row["fault_trace_cnt"]),
                                         key=lambda row: -row["fault_trace_cnt"])[:5]
            item["window_size"] = heat.get("window_size")
            item["sources"]["hot_windows"] = source + ".json"
    return summary
