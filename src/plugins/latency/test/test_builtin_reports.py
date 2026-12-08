# Copyright (c) Huawei Technologies Co., Ltd. 2023-2025. All rights reserved.
"""Built-in archive sync: hash gating, per-file failures and supersede."""
from __future__ import annotations

from contextlib import asynccontextmanager
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from latency.services import builtin_reports as module
from latency.services.builtin_reports import (
    STATUS_BUSY,
    STATUS_COMPLETED,
    STATUS_PARTIAL,
    archive_sha256,
    read_state,
    supersede_report,
    sync_builtin_reports,
    sync_builtin_reports_locked,
)
from latency.services.report_import import collect_json_entries

OLD_ID = "report_hist_" + "a" * 64
NEW_ID = "report_hist_" + "b" * 64


def _item(name: str, report_id: str | None, status: str = "imported", error: str | None = None):
    return SimpleNamespace(
        original_name=name, report_id=report_id, status=status, error=error
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    archive = tmp_path / "reports.zip"
    archive.write_bytes(b"archive-v1")
    state_path = tmp_path / "state" / "import-state.json"
    calls: list[Path] = []

    async def fake_import(source, options):
        calls.append(source)
        assert options.declared_verified is True
        assert options.build_cases is True
        assert options.max_zip_entries == module.MAX_BUILTIN_ZIP_ENTRIES
        return SimpleNamespace(
            items=[_item("one.json", NEW_ID), _item("two.json", None, "duplicate")],
            summary={"imported": 1, "duplicate": 1, "failed": 0},
        )

    async def all_present(_report_ids):
        return []

    async def finalized_batch():
        return {STATUS_COMPLETED}

    monkeypatch.setattr(module, "import_reports", fake_import)
    monkeypatch.setattr(module, "report_root", lambda: tmp_path)
    monkeypatch.setattr(module, "_missing_report_rows", all_present)
    monkeypatch.setattr(module, "builtin_import_batches", finalized_batch)
    return SimpleNamespace(
        archive=archive, state_path=state_path, calls=calls, tmp_path=tmp_path
    )


def test_shipped_archive_fits_builtin_import_limits():
    repo_root = Path(__file__).resolve().parents[4]
    archive = repo_root / "data/builtin-reports/builtin-diagnostic-reports.zip"
    assert collect_json_entries(archive, max_zip_entries=module.MAX_BUILTIN_ZIP_ENTRIES)


async def test_unchanged_archive_is_skipped_without_import(env):
    first = await sync_builtin_reports(env.archive, env.state_path, "importer")
    assert first["status"] == STATUS_COMPLETED
    assert first["report_count"] == 1
    assert len(env.calls) == 1

    second = await sync_builtin_reports(env.archive, env.state_path, "importer")
    assert second["status"] == "skipped"
    assert second["reason"] == "already_imported"
    assert len(env.calls) == 1

    state = read_state(env.state_path)
    assert state["archive_sha256"] == archive_sha256(env.archive)
    assert state["report_ids"] == [NEW_ID]


async def test_replaced_archive_reimports_and_supersedes_missing_report(env, monkeypatch):
    await sync_builtin_reports(env.archive, env.state_path, "importer")

    archived: list[str] = []
    deleted: list[str] = []

    async def fake_cases(report_id):
        return [SimpleNamespace(id="case-1", status="confirmed")]

    async def fake_archive(case_id, request):
        archived.append((case_id, request.archive_reason))
        return SimpleNamespace(case=None)

    async def fake_deleted(report_id):
        deleted.append(report_id)
        return {"disabled": 2}

    monkeypatch.setattr(module, "_cases_bound_to", fake_cases)
    monkeypatch.setattr(module.DiagCaseLibraryService, "archive_case", fake_archive)
    monkeypatch.setattr(
        module.PhenomenonIndexService, "handle_report_deleted", fake_deleted
    )
    for suffix in (".html", ".json", ".source.json"):
        (env.tmp_path / f"{OLD_ID}{suffix}").write_text("x", encoding="utf-8")
    (env.tmp_path / f"{NEW_ID}.html").write_text("keep", encoding="utf-8")
    state = read_state(env.state_path)
    state["report_ids"] = [OLD_ID]
    env.state_path.write_text(json.dumps(state), encoding="utf-8")

    env.archive.write_bytes(b"archive-v2")
    upgraded = await sync_builtin_reports(env.archive, env.state_path, "importer")
    assert upgraded["status"] == "skipped"
    assert upgraded["reason"] == "existing_installation"
    assert read_state(env.state_path)["report_ids"] == [OLD_ID]
    assert len(env.calls) == 1
    assert archived == deleted == []

    result = await sync_builtin_reports(env.archive, env.state_path, "importer", force=True)

    assert result["status"] == STATUS_COMPLETED
    assert len(env.calls) == 2
    assert [entry["report_id"] for entry in result["superseded"]] == [OLD_ID]
    assert result["superseded"][0]["archived_cases"] == ["case-1"]
    assert result["superseded"][0]["disabled_cards"] == 2
    assert archived[0][0] == "case-1"
    assert deleted == [OLD_ID]
    assert not (env.tmp_path / f"{OLD_ID}.html").exists()
    assert not (env.tmp_path / f"{OLD_ID}.source.json").exists()
    assert (env.tmp_path / f"{NEW_ID}.html").exists()
    assert read_state(env.state_path)["report_ids"] == [NEW_ID]


async def test_per_file_failure_is_recorded_and_not_retried(env, monkeypatch):
    async def failing_import(source, options):
        return SimpleNamespace(
            items=[
                _item("one.json", NEW_ID),
                _item("broken.json", "report_hist_" + "c" * 64, "failed", "renderer_rejected: bad"),
            ],
            summary={"imported": 1, "duplicate": 0, "failed": 1},
        )

    monkeypatch.setattr(module, "import_reports", failing_import)
    first = await sync_builtin_reports(env.archive, env.state_path, "importer")
    assert first["status"] == STATUS_PARTIAL
    assert first["failures"] == [{"file": "broken.json", "error": "renderer_rejected: bad"}]
    assert read_state(env.state_path)["status"] == STATUS_PARTIAL

    second = await sync_builtin_reports(env.archive, env.state_path, "importer")
    assert second["status"] == "skipped"

    forced = await sync_builtin_reports(
        env.archive, env.state_path, "importer", force=True
    )
    assert forced["status"] == STATUS_PARTIAL


async def test_unexpected_error_leaves_state_for_retry(env, monkeypatch):
    async def boom(source, options):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(module, "import_reports", boom)
    with pytest.raises(RuntimeError):
        await sync_builtin_reports(env.archive, env.state_path, "importer")
    assert not env.state_path.exists()


async def test_supersede_refuses_non_imported_report_ids(env):
    with pytest.raises(ValueError, match="refusing to supersede"):
        await supersede_report("../../etc/passwd", "importer")


async def test_busy_when_another_instance_holds_the_lock(env, monkeypatch):
    class FakeConnection:
        async def execute(self, statement, params):
            return SimpleNamespace(scalar=lambda: False)

    class FakeContext:
        async def __aenter__(self):
            return FakeConnection()

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(module.PGManager, "connection", staticmethod(lambda: FakeContext()))
    result = await sync_builtin_reports_locked(env.archive, env.state_path, "importer")
    assert result["status"] == STATUS_BUSY
    assert env.calls == []


async def test_batch_holds_classifier_lock_through_import_and_supersede(env, monkeypatch):
    held = set()

    class FakeConnection:
        async def execute(self, statement, params):
            held.add((str(statement), params["key"]))
            return SimpleNamespace(scalar=lambda: True)

    @asynccontextmanager
    async def connection():
        try:
            yield FakeConnection()
        finally:
            held.clear()

    import_reports = module.import_reports
    training_lock = (
        "SELECT pg_advisory_xact_lock(:key)", module.CLASSIFIER_TRAINING_LOCK_KEY,
    )

    async def check_import(*args):
        assert training_lock in held
        return await import_reports(*args)

    async def check_supersede(report_id, operator):
        assert training_lock in held
        return {"report_id": report_id}

    monkeypatch.setattr(module.PGManager, "connection", connection)
    monkeypatch.setattr(module, "import_reports", check_import)
    monkeypatch.setattr(module, "supersede_report", check_supersede)
    module._write_state(env.state_path, {"version": module.STATE_VERSION, "report_ids": [OLD_ID]})
    result = await sync_builtin_reports_locked(env.archive, env.state_path, "importer")
    assert result["status"] == STATUS_COMPLETED
    assert result["superseded"] == [{"report_id": OLD_ID}]
    assert not held


async def test_skip_is_rejected_when_the_database_lost_the_imported_reports(
    env, monkeypatch
):
    """状态文件/报告卷可能比数据库活得久；空库必须重新导入而不是跳过。"""
    await sync_builtin_reports(env.archive, env.state_path, "importer")
    assert len(env.calls) == 1

    async def lost(_report_ids):
        return [NEW_ID]

    async def no_batches():
        return set()

    monkeypatch.setattr(module, "_missing_report_rows", lost)
    monkeypatch.setattr(module, "builtin_import_batches", no_batches)
    second = await sync_builtin_reports(env.archive, env.state_path, "importer")

    assert second["status"] == STATUS_COMPLETED
    assert len(env.calls) == 2


async def test_import_resumes_when_only_index_rows_survived_database_reset(env, monkeypatch):
    module._write_state(env.state_path, {
        "version": module.STATE_VERSION, "archive_sha256": archive_sha256(env.archive),
        "status": STATUS_PARTIAL, "report_ids": [OLD_ID, NEW_ID],
    })

    async def rebuilt_index(_report_ids):
        return [OLD_ID]

    async def interrupted():
        return {"running"}

    monkeypatch.setattr(module, "_missing_report_rows", rebuilt_index)
    monkeypatch.setattr(module, "builtin_import_batches", interrupted)
    assert await module.bootstrap_incomplete()
    result = await sync_builtin_reports(env.archive, env.state_path, "importer")
    assert result["status"] == STATUS_COMPLETED
    assert result["superseded"] == []
    assert env.calls == [env.archive]
