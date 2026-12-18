"""Keep the single KVCache upload preprocessing pass for subsequent reports."""
import fcntl
import hashlib
import os
from pathlib import Path
import re
import shutil

from latency.config.config import Config
from latency.ENUM.general import DiagnosisConfigLogType
from latency.task.log_preprocessor import (
    LogPreprocessResult, WITTY_DIR_DEFAULT, get_archive_extension,
    _is_preprocess_complete, preprocess_log_dir,
)


def cache_dir(log_id: str, witty_dir: str | None = None) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", log_id):
        raise ValueError("无效的日志 ID")
    return Path(witty_dir or os.getenv("WITTY_DIR", WITTY_DIR_DEFAULT)) / "report-logs" / log_id


def managed_archive(row) -> Path | None:
    """Local user paths and BRPC retain their existing lifecycle."""
    from latency.task.deletion import default_upload_root

    if getattr(row, "log_type", None) != DiagnosisConfigLogType.KVCACHE:
        return None
    path = Path(row.file_path)
    suffix = get_archive_extension(str(path))
    if not suffix or path.name != row.id + suffix or path.is_symlink():
        return None
    if path.parent.resolve() != Path(default_upload_root()).resolve():
        return None
    return path


def prepare_upload(row, cancel_event=None) -> LogPreprocessResult:
    """Serialize worker and legacy-report preparation on the immutable upload.

    The revision is outside the extracted tree, so neither a supplied archive
    member nor an interrupted extraction can publish an incomplete directory.
    """
    source = managed_archive(row)
    if source is None:
        raise ValueError("只允许预处理受管的 KVCache 上传归档")
    root = cache_dir(row.id)
    logs = root / "logs"
    marker = root / "revision"
    with source.open("rb") as archive:
        fcntl.flock(archive, fcntl.LOCK_EX)
        info = os.fstat(archive.fileno())
        if not os.path.samestat(info, source.stat()):
            raise ValueError("日志归档已替换")
        patterns = Config().get_default_diagnosis_config().log_filename_pattern.model_dump_json()
        key = f"v1:{source.name}:{info.st_size}:{info.st_mtime_ns}:{patterns}"
        revision = hashlib.sha256(key.encode()).hexdigest()
        if marker.is_file() and marker.read_text() == revision and _is_preprocess_complete(str(logs)):
            return LogPreprocessResult(str(source), str(logs), 0, 0, 0, reused=True)

        if root.exists():
            shutil.rmtree(root)
        root.mkdir(parents=True)
        try:
            result = preprocess_log_dir(str(source), str(logs), cancel_event=cancel_event)
            # A malformed archive can return zero rather than raising. Preserve
            # the worker's zero-trace behavior but never publish it to reports.
            if result.extracted_count:
                pending = root / "revision.tmp"
                pending.write_text(revision)
                pending.replace(marker)
            return result
        except BaseException:
            shutil.rmtree(root, ignore_errors=True)
            raise


def stream_logs(logs: Path):
    """Stream only regular report logs as tar.gz without a second on-disk archive."""
    import tarfile
    import zlib

    compressor = zlib.compressobj(level=1, wbits=31)

    def blocks():
        for path in logs.rglob("*"):
            if not path.name.endswith((".log", ".log.gz")) or path.is_symlink() or not path.is_file():
                continue
            with path.open("rb") as stream:
                header = tarfile.TarInfo(path.relative_to(logs).as_posix())
                header.size = os.fstat(stream.fileno()).st_size
                yield header.tobuf()
                while chunk := stream.read(1024 * 1024):
                    yield chunk
                yield bytes(-header.size % tarfile.BLOCKSIZE)
        yield bytes(2 * tarfile.BLOCKSIZE)

    for block in blocks():
        if chunk := compressor.compress(block):
            yield chunk
    yield compressor.flush()
