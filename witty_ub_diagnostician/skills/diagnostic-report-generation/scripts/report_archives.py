"""Retrieve only KB-bound uploads. Materialise regular log files in a private scratch directory."""
import gzip
from http.client import HTTPException
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tarfile
from urllib.parse import urlencode
from urllib.request import build_opener, ProxyHandler
import zipfile
import zlib


ARCHIVES = (".zip", ".tar.gz", ".tgz")
LOGS = (".log", ".log.gz")
MAX_MEMBERS = 100_000


def prepared_logs(row, kb_id, api_base, target):
    log_id = row["id"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", log_id):
        raise ValueError("无效的日志 ID")
    root = Path(os.environ.get("WITTY_DIR", "/var/witty-ub")) / "report-logs"
    local = os.environ.get("WITTY_REMOTE_UPLOADS") != "1" and root.is_dir()
    query = urlencode({"kb_id": kb_id, "local": int(local)})
    url = f"{api_base.rstrip('/')}/case_library/report_logs/{log_id}?{query}"
    try:
        with build_opener(ProxyHandler({})).open(url, timeout=300) as response:
            if response.status != 200:
                raise ValueError("预处理日志响应不完整")
            if local:
                revision = json.load(response).get("revision")
                cache = root / log_id
                if not revision or (cache / "revision").read_text() != revision:
                    raise ValueError("本机预处理卷与后端不一致，请检查挂载")
                return cache / "logs"
            # Decode directly from the response. Drain through the gzip footer
            # to reject truncated transfers even when TAR already saw EOF.
            with gzip.GzipFile(fileobj=response) as stream:
                extract(Path(f"{log_id}.tar.gz"), target, stream)
                while stream.read(1024 * 1024):
                    pass
            return target
    except (OSError, EOFError, HTTPException, zlib.error) as exc:
        raise ValueError(f"日志 {log_id} 取证失败，请核对挂载、后端版本和资产绑定，或提供 --log-dir：{exc}") from exc


def extract(source, target, stream=None):
    """Never extract links, special files or archive-provided paths outside target."""
    remaining = shutil.disk_usage(target.parent).free
    found = False

    def copy(name, size, opener):
        nonlocal remaining, found
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or "\\" in name:
            raise ValueError(f"归档中存在不安全的路径：{name}")
        if not name.endswith(LOGS):
            return
        remaining -= size
        if remaining < 0:
            raise ValueError("临时目录可用空间不足，无法解压日志")
        dest = target / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        with opener() as src, dest.open("xb") as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
        found = True

    try:
        if source.name.lower().endswith(".zip"):
            with zipfile.ZipFile(source) as archive:
                if len(archive.infolist()) > MAX_MEMBERS:
                    raise ValueError("ZIP 归档文件数过多")
                for member in archive.infolist():
                    kind = stat.S_IFMT(member.external_attr >> 16)
                    if not member.is_dir() and kind in (0, stat.S_IFREG):
                        copy(member.filename, member.file_size, lambda: archive.open(member))
        else:
            with tarfile.open(source, "r|" if stream else "r|gz", fileobj=stream) as archive:
                for i, member in enumerate(archive):
                    if i >= MAX_MEMBERS:
                        raise ValueError("TAR 归档文件数过多")
                    if member.isfile():
                        copy(member.name, member.size, lambda: archive.extractfile(member))
    except (zipfile.BadZipFile, tarfile.TarError, EOFError, RuntimeError, zlib.error) as exc:
        raise ValueError(f"无法解压日志归档 {source.name}：{exc}") from exc
    if not found:
        raise ValueError(f"归档 {source.name} 未找到 .log 或 .log.gz 文件，请提供解压后的 --log-dir")


def sources(rows, kb_id, api_base, scratch):
    paths = []
    prepared = set()
    for index, row in enumerate(rows):
        path = Path(row.get("file_path") or "")
        if not path.is_absolute() or path.resolve() == Path("/"):
            raise ValueError(f"日志 {row['id']} 的路径无效，请提供 --log-dir")
        managed = (path.parent.name == "file_upload" and
                   any(path.name == row["id"] + ext for ext in (*ARCHIVES, ".rar")))
        if managed:
            path = prepared_logs(row, kb_id, api_base, scratch / str(index))
            prepared.add(path.resolve())
        elif path.name.lower().endswith(ARCHIVES) and not path.is_dir():
            # A user-provided local archive is never exposed by the backend.
            unpacked = scratch / str(index)
            extract(path, unpacked)
            path = unpacked
        elif not os.access(path, os.R_OK):
            raise ValueError(f"日志 {row['id']} 的本地路径不可读，请同路径挂载原始日志或提供 --log-dir")
        paths.append(path.resolve())
    return sorted(set(paths)), prepared
