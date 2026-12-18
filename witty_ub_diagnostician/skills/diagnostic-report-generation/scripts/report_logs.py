"""Resolve KVCache logs from the same asset and scope as report collection."""
from contextlib import contextmanager
import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from prepare_report import Evidence, list_files
from report_trace_counts import report_scope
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


def _filter(source, target, ids, scope):
    from software_evidence import _records
    opener = gzip.open if source.suffix == ".gz" else open
    with opener(source, "rt", encoding="utf-8", errors="replace") as src, opener(target, "wt", encoding="utf-8") as dst:
        for _, text in _records(src):
            fields = text.split("|", 7)
            stamp = fields[0].strip().replace("T", " ")
            if scope.get("start_time") and stamp < scope["start_time"]:
                continue
            if scope.get("end_time") and stamp >= scope["end_time"]:
                continue
            if scope.get("operation") and fields[5].strip() not in ids:
                continue
            dst.write(text)


@contextmanager
def resolve_logs(payload, directory, explicit, api_base, trace_ids):
    scope = report_scope(payload)
    if explicit is not None:
        if not explicit.is_dir():
            raise ValueError(f"日志目录不可用：{explicit}")
        yield explicit, {"source": "explicit"}
        return
    if not api_base or not scope or not scope.get("kb_id"):
        yield None, None
        return
    rows = _lookup(directory, scope, api_base)
    audit = {"source": "asset", "log_ids": [r["id"] for r in rows]}
    with TemporaryDirectory() as tmp:
        paths, prepared = sources(rows, scope["kb_id"], api_base, Path(tmp))
        with _scoped_logs(paths, scope, trace_ids, prepared) as logs:
            yield logs, audit


@contextmanager
def _scoped_logs(paths, scope, trace_ids, prepared):
    scoped = any(scope.get(k) for k in ("operation", "start_time", "end_time"))
    # A nonstandard foo.log can coexist with foo.log_split_{access,runtime}.log.
    # Keep the complete original once, including lines outside the split formats.
    duplicates = set()
    for path in prepared:
        for derived in path.rglob("*.log_split_*.log"):
            if derived.name.endswith((".log_split_access.log", ".log_split_runtime.log")):
                if derived.with_name(derived.name.rsplit("_split_", 1)[0]).is_file():
                    duplicates.add(derived)
    if len(paths) == 1 and paths[0].is_dir() and not scoped and not duplicates:
        if not any(f.is_file() and f.name.endswith((".log", ".log.gz")) for f in paths[0].rglob("*")):
            raise ValueError("原始目录内未找到 .log 或 .log.gz 文件")
        yield paths[0]
        return
    # Never broaden a multi-upload query to the common parent of the selected sources.
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        seen = set()
        for index, path in enumerate(paths):
            for f in path.rglob("*") if path.is_dir() else [path]:
                if f in duplicates or not f.is_file() or not f.name.endswith((".log", ".log.gz")) or f.resolve() in seen:
                    continue
                seen.add(f.resolve())
                target = root / str(index) / (f.relative_to(path) if path.is_dir() else f.name)
                target.parent.mkdir(parents=True, exist_ok=True)
                if scoped:
                    _filter(f, target, trace_ids, scope)
                else:
                    target.symlink_to(f)
        if not seen:
            raise ValueError("未找到原始日志，压缩包请提供解压后的 --log-dir")
        yield root
