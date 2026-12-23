"""Resolve KVCache logs from the same asset and scope as report collection."""
from contextlib import contextmanager
import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from prepare_report import Evidence, list_files
from report_trace_counts import is_brpc, report_scope
from report_archives import sources


def select_sources(files, scope):
    ids = scope.get("source_log_ids")
    if ids is not None and (not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i for i in ids)):
        raise ValueError("无效的 source_log_ids")
    rows = [f for f in files if (ids is None or f["id"] in ids)
            and (not scope.get("log_file") or f["name"] == scope["log_file"])]
    if not rows or (ids and {r["id"] for r in rows} != set(ids)):
        raise ValueError("指定日志不属于本次资产库或已不可用")
    if any(r.get("kb_id", scope["kb_id"]) != scope["kb_id"] or
           str(r.get("log_type")).lower() != "kvcache" for r in rows):
        raise ValueError("自动定位日志时发现其他资产库或非 KVCache 数据")
    return sorted(rows, key=lambda r: r["id"])


def _lookup(directory, scope, api_base):
    # An explicit API is authoritative. Do not use a server address supplied by a draft.
    with TemporaryDirectory() as temp:
        live = list_files(Evidence(Path(temp), api_base), scope["kb_id"])
    selected = select_sources(live, scope)
    if (directory / "scope.json").exists() and (directory / "files-1.json").exists():
        class Cached:
            def query(self, name, endpoint, request):
                snapshot = json.loads((directory / (name + ".json")).read_text(encoding="utf-8"))
                if snapshot["endpoint"] != endpoint or snapshot["request"] != request:
                    raise ValueError("资产库与取证快照不一致")
                return snapshot
        prior = select_sources(list_files(Cached(), scope["kb_id"]), scope)
        if [(r["id"], r.get("file_path")) for r in selected] != [(r["id"], r.get("file_path")) for r in prior]:
            raise ValueError("取证后日志来源已变化，请重新取证")
    return selected


def trace_lines(stream, scope):
    """Bind continuation lines to the record header, never to IDs mentioned in messages."""
    start = (scope.get("start_time") or "").encode()
    end = (scope.get("end_time") or "").encode()
    tid = None
    for row in stream:
        if row[4:5] == b"-" and row[10:11] in (b"T", b" "):
            fields = row.split(b"|", 7)
            stamp = fields[0].strip().replace(b"T", b" ")
            tid = fields[5].strip() if len(fields) == 8 and stamp >= start and (not end or stamp < end) else None
        if tid and tid != b"-":
            yield tid, row


def _filter(source, target, ids, scope):
    opener = gzip.open if source.suffix == ".gz" else open
    matched = set()
    with opener(source, "rb") as src, opener(target, "wb") as dst:
        for tid, row in trace_lines(src, scope):
            if tid in ids:
                matched.add(tid)
                dst.write(row)
    return matched


@contextmanager
def resolve_logs(payload, directory, explicit, api_base, trace_ids, *, by_log=None):
    scope = report_scope(payload)
    if explicit is not None:
        if not explicit.is_dir():
            raise ValueError(f"日志目录不可用：{explicit}")
        if is_brpc(payload):
            yield explicit, {"source": "explicit"}
            return
        with _scoped_logs({None: explicit}, scope or {}, trace_ids, set()) as (logs, count):
            yield logs, {"source": "explicit", "trace_filter": {"requested": len(trace_ids), "matched": count}}
        return
    if not api_base or not scope or not scope.get("kb_id"):
        yield None, None
        return
    rows = _lookup(directory, scope, api_base)
    audit = {"source": "asset", "log_ids": [r["id"] for r in rows]}
    if by_log is not None and not set(by_log).issubset(audit["log_ids"]):
        raise ValueError("异常 Trace 清单与当前资产绑定不一致")
    with TemporaryDirectory() as tmp:
        paths, prepared = sources(rows, scope["kb_id"], api_base, Path(tmp))
        with _scoped_logs(paths, scope, trace_ids, prepared, by_log) as (logs, count):
            audit["trace_filter"] = {"requested": len(trace_ids), "matched": count}
            yield logs, audit


@contextmanager
def _scoped_logs(paths, scope, trace_ids, prepared, by_log=None):
    # A nonstandard foo.log can coexist with foo.log_split_{access,runtime}.log.
    # Keep the complete original once, including lines outside the split formats.
    duplicates = set()
    for path in prepared:
        for derived in path.rglob("*.log_split_*.log"):
            if derived.name.endswith((".log_split_access.log", ".log_split_runtime.log")):
                if derived.with_name(derived.name.rsplit("_split_", 1)[0]).is_file():
                    duplicates.add(derived)
    # Never broaden a multi-upload query to the common parent of the selected sources.
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        seen = set()
        matched = set()
        for index, (log_id, path) in enumerate(paths.items()):
            allowed = trace_ids if by_log is None else by_log.get(log_id, ())
            ids = {tid.encode() for tid in allowed if tid.strip() not in ("", "-")}
            if not ids:
                continue
            for f in path.rglob("*") if path.is_dir() else [path]:
                if f in duplicates or not f.is_file() or not f.name.endswith((".log", ".log.gz")) or f.resolve() in seen:
                    continue
                seen.add(f.resolve())
                base = root if len(paths) == 1 else root / str(index)
                target = base / (f.relative_to(path) if path.is_dir() else f.name)
                target.parent.mkdir(parents=True, exist_ok=True)
                matched.update(_filter(f, target, ids, scope))
        if not matched:
            raise ValueError("未匹配到异常 Trace 日志，请核对取证范围和原始日志")
        yield root, len(matched)
