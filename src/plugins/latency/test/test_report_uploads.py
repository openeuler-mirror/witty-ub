from pathlib import Path
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from latency.database.managers.log_file import LogFilePGManager
from latency.routers.case_library import router
from latency.schemas.log import LogFileModel
from latency.services.log_file import LogFileService
from latency.task import deletion


def test_upload_path_matches_docker_volume(monkeypatch, tmp_path):
    root = tmp_path / "latency"
    monkeypatch.setattr(deletion, "__file__", str(root / "task/deletion.py"))
    expected = root / "file/file_upload"
    assert Path(LogFileService.get_upload_path("item.zip")) == expected / "item.zip"
    assert Path(deletion.default_upload_root()) == expected


def test_report_download_and_legacy_cleanup(monkeypatch, tmp_path):
    root = tmp_path / "file_upload"
    root.mkdir()
    monkeypatch.setattr(deletion, "default_upload_root", lambda: str(root))
    monkeypatch.setenv("WITTY_DIR", str(tmp_path))
    (tmp_path / "legacy").symlink_to(root)
    archive = root / "item.zip"
    archive.write_bytes(b"example")
    row = LogFileModel(id="item", kb_id="demo", file_path=str(tmp_path / "legacy/item.zip"))
    monkeypatch.setattr(LogFilePGManager, "get_log_file_by_log_file_id", AsyncMock(return_value=row))
    app = FastAPI()
    app.include_router(router)
    url = "/case_library/log_file/item"
    with TestClient(app) as client:
        assert client.get(url).content == b"example"
        assert client.get(url + "?kb_id=demo").content == b"example"
        assert client.get(url + "?kb_id=other").status_code == 404
        row.existed_status = False
        assert client.get(url + "?kb_id=demo").status_code == 404
        row.existed_status = True
        row.file_path = str(tmp_path / "external.zip")
        assert client.get(url + "?kb_id=demo").status_code == 404
        row.file_path = str(tmp_path / "legacy/item.zip")
        deletion.cleanup_log_artifacts(row, witty_dir=str(tmp_path), upload_root=str(root))
        assert not archive.exists()
        archive.symlink_to(tmp_path / "private")
        (tmp_path / "private").write_bytes(b"private")
        assert client.get(url).status_code == 404


def _upload(tmp_path, monkeypatch):
    import zipfile

    root = tmp_path / "file_upload"
    root.mkdir()
    monkeypatch.setattr(deletion, "default_upload_root", lambda: str(root))
    monkeypatch.setenv("WITTY_DIR", str(tmp_path))
    archive = root / "item.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("pod/access.log", "standard\n")
        z.writestr("pod/mixed.txt", (" | ".join(["access"] * 13) + "\n"
                                    + " | ".join(["runtime"] * 8) + "\n"))
        z.writestr("pod/no_suffix", " | ".join(["runtime"] * 8) + "\n")
        z.writestr("pod/version.txt", "ignore")
    row = LogFileModel(id="item", kb_id="demo", file_path=str(archive), file_size=archive.stat().st_size)
    monkeypatch.setattr(LogFilePGManager, "get_log_file_by_log_file_id", AsyncMock(return_value=row))
    return row


def test_worker_and_reports_share_exact_preprocessing(monkeypatch, tmp_path):
    import asyncio
    import io
    import tarfile
    from types import SimpleNamespace
    from unittest.mock import Mock

    from latency.task import log_preprocessor, report_cache
    from latency.task.task_handler import BaseWorker, TaskHandler

    row = _upload(tmp_path, monkeypatch)
    old = tmp_path / "baseline"
    log_preprocessor.preprocess_log_dir(row.file_path, str(old))
    prepare = Mock(wraps=log_preprocessor.preprocess_log_dir)
    monkeypatch.setattr(report_cache, "preprocess_log_dir", prepare)
    monkeypatch.setattr(BaseWorker, "report", AsyncMock())
    task = SimpleNamespace(id="worker", op_id=row.id)
    logs = Path(asyncio.run(TaskHandler._preprocess_log_source(task)))
    assert logs == tmp_path / "report-logs/item/logs"

    def files(root):
        return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    assert files(logs) == files(old)
    log_preprocessor.cleanup_preprocess_dir(row.id)
    app = FastAPI()
    app.include_router(router)
    url = "/case_library/report_logs/item?kb_id=demo"
    with TestClient(app) as client:
        assert client.get(url + "&local=1").json()["revision"] == (logs.parent / "revision").read_text()
        response = client.get(url)
        assert response.status_code == 200
        with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as tar:
            streamed = {f.name: tar.extractfile(f).read() for f in tar}
        assert streamed == {k: v for k, v in files(old).items() if k.endswith(".log")}
        assert streamed["pod/mixed.txt_split_access.log"]
        assert streamed["pod/mixed.txt_split_runtime.log"]
        assert streamed["pod/no_suffix_split_runtime.log"]
        assert prepare.call_count == 1
        deletion.cleanup_log_artifacts(row, witty_dir=str(tmp_path), upload_root=str(tmp_path / "file_upload"))
        assert not logs.parent.exists()
        assert client.get(url).status_code == 404


def test_legacy_report_concurrent_rebuild_and_partial_recovery(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from latency.task import report_cache

    row = _upload(tmp_path, monkeypatch)
    root = report_cache.cache_dir(row.id)
    (root / "logs").mkdir(parents=True)
    (root / "logs/.witty_preprocess_done").touch()
    (root / "logs/stale.log").touch()
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(report_cache.prepare_upload, [row] * 4))
    assert sum(result.reused for result in results) == 3
    assert not (root / "logs/stale.log").exists()
    assert (root / "logs/pod/mixed.txt_split_runtime.log").is_file()
    (root / "revision").write_text("stale")
    assert not report_cache.prepare_upload(row).reused


def test_report_stream_rejects_other_assets_and_non_uploads(monkeypatch, tmp_path):
    from latency.task import report_cache
    from latency.ENUM.general import DiagnosisConfigLogType

    row = _upload(tmp_path, monkeypatch)
    app = FastAPI()
    app.include_router(router)
    url = "/case_library/report_logs/item"
    with TestClient(app) as client:
        assert client.get(url).status_code == 422
        assert client.get(url + "?kb_id=other").status_code == 404
        row.existed_status = False
        assert client.get(url + "?kb_id=demo").status_code == 404
        row.existed_status = True
        row.log_type = DiagnosisConfigLogType.UBSOCKET
        assert client.get(url + "?kb_id=demo").status_code == 404
        row.log_type = DiagnosisConfigLogType.KVCACHE
        row.file_path = str(tmp_path / "item.zip")
        assert client.get(url + "?kb_id=demo").status_code == 404
        assert not report_cache.cache_dir(row.id).exists()
