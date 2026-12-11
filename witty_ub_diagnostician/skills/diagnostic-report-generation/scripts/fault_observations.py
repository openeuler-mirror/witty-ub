"""把模型选择的逐故障观测与同一工作目录的固定取证结果组装为分类输入。"""
import json


def assemble_observations(draft, observations, directory):
    if draft.get("faults"):
        raise ValueError("草稿已有故障，请使用 collected-draft.json 组装新观测，或直接分类已有草稿")
    if not isinstance(observations, dict) or not isinstance(observations.get("faults"), list) or not observations["faults"]:
        raise ValueError("observations.json 需要非空 faults 数组")
    ids = set()
    primary = []
    faults = []
    allowed = {"id", "role", "title", "category", "severity", "status", "confidence", "affected_scope",
               "evidence_traces", "stage_refs", "error_operation", "classification_fallback", "type",
               "latency", "error"}
    for record in observations["faults"]:
        if not isinstance(record, dict):
            raise ValueError("faults 中每项须为对象")
        unknown = set(record) - allowed
        if unknown:
            raise ValueError(f"分类前仅提交观测，未知字段 {sorted(unknown)}")
        fault = record.copy()
        identifier = fault.get("id")
        if not isinstance(identifier, str) or not identifier.strip() or identifier in ids:
            raise ValueError("逐故障 id 必须是非空且唯一的字符串")
        ids.add(identifier)
        if fault.get("role") == "primary":
            primary.append(identifier)
        fault["conclusion"] = {"type": fault.pop("type", None)}
        if "error_operation" in fault:
            op = fault.pop("error_operation")
            if op not in ("GET", "SET") or "error" in fault:
                raise ValueError(f"{identifier}: error_operation 须为 GET/SET，和内联 error 二选一")
            features = json.loads((directory / f"error-features-{op}.json").read_text(encoding="utf-8"))
            fault["error"] = {"breakdowns": features["breakdowns"]}
        if "stage_refs" in fault:
            refs = fault.pop("stage_refs")
            if not isinstance(refs, list) or not refs or "latency" in fault:
                raise ValueError(f"{identifier}: stage_refs 须为非空数组，和内联 latency 二选一")
            stages = []
            for ref in refs:
                if not isinstance(ref, dict) or ref.get("operation") not in ("GET", "SET"):
                    raise ValueError(f"{identifier}: stage_refs 需要 operation GET/SET")
                op = ref["operation"]
                snapshot = json.loads((directory / f"latency-features-{op}.json").read_text(encoding="utf-8"))
                key = ref.get("bucket_key")
                if not isinstance(key, str) or key not in snapshot["features_by_bucket"]:
                    raise ValueError(f"{identifier}: {op} 未采集归因桶 {key}")
                status = ref.get("status")
                if status not in ("ok", "warn", "bottleneck"):
                    raise ValueError(f"{identifier}: stage_refs.status 须为 ok/warn/bottleneck")
                stage = {k: ref[k] for k in ("detail", "p99", "baseline", "ratio", "share") if k in ref}
                stages.append({**stage, "name": ref.get("name") or key, "status": status,
                               "features": snapshot["features_by_bucket"][key]})
            fault["latency"] = {"stages": stages}
        faults.append(fault)
    if len(primary) != 1:
        raise ValueError("逐故障观测须有且仅有一条 role=primary")
    return {**draft, "faults": faults,
            "incident_summary": {**draft.get("incident_summary", {}), "primary_fault_id": primary[0],
                                 "fault_count": len(faults)}}


def add_explanation(labelled, explanation):
    """按故障 ID 补写一次正文，保留原始证据和定界记录。"""
    def add_fields(target, fields, path):
        for key, value in fields.items():
            current = target.get(key)
            # 即使范围为空（全库）、计数为 null，也必须保留它们的观测含义。
            fixed = {"domain", "component", "label_matching", "classification_fallback", "evidence_traces",
                     "trace_scope", "trace_counts", "breakdowns", "stages", "knowledge_matches"}
            if key in fixed or (key == "type" and key in target):
                if key not in target or value != current:
                    raise ValueError(f"{path}.{key} 属于分类或取证阶段")
            elif isinstance(value, dict) and isinstance(current, dict):
                add_fields(current, value, f"{path}.{key}")
            elif key not in target or current in (None, "", [], {}) or current == value:
                target[key] = value
            else:
                raise ValueError(f"{path}.{key} 已含观测或定界数据，不能用解释覆盖")

    if not labelled.get("label_matching") or not labelled.get("faults"):
        raise ValueError("请先取得逐故障定界结果")
    if not isinstance(explanation, dict):
        raise ValueError("解释文件须为 JSON 对象")
    allowed = {"incident_summary", "faults", "fault_relations", "action_plan", "experience_refs", "statistics",
               "basic_info"}
    if set(explanation) - allowed:
        raise ValueError(f"未知报告解释字段 {sorted(set(explanation) - allowed)}")
    items = explanation.get("faults")
    if not isinstance(items, list):
        raise ValueError("解释文件需要 faults 数组")
    targets = {fault["id"]: fault for fault in labelled["faults"]}
    remaining = set(targets)
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or item["id"] not in remaining:
            raise ValueError("解释的故障 id 缺失、重复或未参与分类")
        identifier = item["id"]
        remaining.remove(identifier)
        add_fields(targets[identifier], item, identifier)
    if remaining:
        raise ValueError(f"缺少逐故障解释 {sorted(remaining)}")
    add_fields(labelled, {k: v for k, v in explanation.items() if k != "faults"}, "report")
