# Copyright (c) Huawei Technologies Co., Ltd. 2023-2025. All rights reserved.
"""Synchronize the deployment-shipped report archive.

Containers follow the packaged archive. Other installations keep their original
reports and case decisions unless the operator explicitly forces replacement.

Reports are content-addressed. Only retire IDs from the previous deployment
after the new package has imported completely.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select, text

from latency.ENUM.phenomenon import PhenomenonContentSource, VerificationLevel
from latency.common.local_time import local_now
from latency.database.engine import PGManager
from latency.database.managers.phenomenon_index import PhenomenonIndexPGManager
from latency.database.models import (
    DiagCaseLibrary, DiagCaseLibrarySignal, DiagnosticReportIndex, PhenomenonIndex,
    ReportImportBatch, ReportImportItem,
)
from latency.schemas.diag_case_library import ArchiveDiagCaseRequest
from latency.services.diag_case_library import DiagCaseLibraryService
from latency.services.diagnostic_report import report_root
from latency.services.fault_classifier import CLASSIFIER_TRAINING_LOCK_KEY, sync_packaged_data
from latency.services.phenomenon_index import PhenomenonIndexService
from latency.services.report_import import (
    CASE_CONFIRMED,
    STATUS_DUPLICATE,
    STATUS_IMPORTED,
    ImportOptions,
    import_reports,
)

logger = logging.getLogger(__name__)

STATE_VERSION = 1
MAX_BUILTIN_ZIP_ENTRIES = 2000
# One built-in sync at a time across replicas; released with the transaction.
ARCHIVE_LOCK_KEY = 0x57554B42
DEFAULT_SOURCE_NAME = "内置定界报告"
SUPERSEDE_REASON = "内置定界报告已由新版本替换"
# Only content-addressed imported reports may be removed by supersede.
REPORT_ID_RE = re.compile(r"^report_hist_[0-9a-f]{8,64}$")
REPORT_SUFFIXES = (".html", ".json", ".source.json", ".import.json")

STATUS_COMPLETED = "completed"
STATUS_PARTIAL = "partial"
STATUS_BUSY = "busy"
FINALIZED_BATCH_STATES = {STATUS_COMPLETED, STATUS_PARTIAL, "failed"}


async def builtin_import_batches() -> set[str]:
    """Installation evidence comes from the current database, not the report volume."""
    async with PGManager.session() as session:
        rows = await session.execute(
            select(ReportImportBatch.status).distinct().where(
                ReportImportBatch.source_name == DEFAULT_SOURCE_NAME,
                ReportImportBatch.declared_verified.is_(True),
                ReportImportBatch.build_cases.is_(True),
            )
        )
        return set(rows.scalars().all())


async def bootstrap_incomplete() -> bool:
    if os.environ.get("WITTY_BUILTIN_REPORTS", "1") == "0":
        return False
    batches = await builtin_import_batches()
    return "running" in batches and batches.isdisjoint(FINALIZED_BATCH_STATES)


async def import_in_progress() -> bool:
    """Read the existing batch lock without competing with the importer."""
    async with PGManager.connection() as connection:
        result = await connection.execute(
            text("""
                SELECT EXISTS (
                    SELECT 1 FROM pg_locks
                    WHERE locktype = 'advisory'
                      AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
                      AND classid = 0 AND objid::bigint = :key AND objsubid = 1
                      AND mode = 'ExclusiveLock' AND granted
                )
            """),
            {"key": ARCHIVE_LOCK_KEY},
        )
        return bool(result.scalar())


def archive_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_state(state_path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict) or payload.get("version") != STATE_VERSION:
        return {}
    return payload


def _write_state(state_path: Path, payload: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(
        prefix=f".{state_path.stem}.", suffix=".tmp", dir=str(state_path.parent)
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temp_path, state_path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


async def _cases_bound_to(report_id: str) -> list[DiagCaseLibrary]:
    """Every live case derived from one report, including drafts."""
    async with PGManager.session() as session:
        rows = await session.execute(
            select(DiagCaseLibrary)
            .where(
                DiagCaseLibrary.report_id == report_id,
                DiagCaseLibrary.existed_status.is_(True),
                DiagCaseLibrary.status != "archived",
            )
            .order_by(DiagCaseLibrary.created_at)
        )
        return list(rows.scalars().all())


async def _missing_report_rows(report_ids: list[str]) -> list[str]:
    """Report ids the state file claims to have imported but the database lost."""
    if not report_ids:
        return []
    async with PGManager.session() as session:
        rows = await session.execute(
            select(DiagnosticReportIndex.report_id).where(
                DiagnosticReportIndex.report_id.in_(report_ids)
            )
        )
        present = {str(value) for value in rows.scalars().all()}
    return [report_id for report_id in report_ids if report_id not in present]


def _remove_report_files(report_id: str) -> list[str]:
    if not REPORT_ID_RE.match(report_id):
        raise ValueError(f"refusing to remove non-imported report id: {report_id}")
    root = report_root()
    removed: list[str] = []
    for suffix in REPORT_SUFFIXES:
        path = root / f"{report_id}{suffix}"
        if path.is_file():
            path.unlink()
            removed.append(path.name)
    return removed


async def _delete_builtin_cases(report_id: str) -> dict[str, Any]:
    """Delete only cases created by a verified built-in import, in one transaction."""
    async with PGManager.session() as session:
        # Match against the original importer, which can change between deployments.
        # An 'existing' outcome only links an earlier case and does not confer ownership.
        batches = await session.execute(
            select(ReportImportBatch.imported_by, ReportImportItem.case_result_json)
            .join(ReportImportItem, ReportImportItem.batch_id == ReportImportBatch.batch_id)
            .where(
                ReportImportItem.report_id == report_id,
                ReportImportItem.status.in_((STATUS_IMPORTED, STATUS_DUPLICATE)),
                ReportImportBatch.source_name == DEFAULT_SOURCE_NAME,
                ReportImportBatch.declared_verified.is_(True),
                ReportImportBatch.build_cases.is_(True),
            )
        )
        owned = {
            (item["case_id"], importer)
            for importer, outcomes in batches
            for item in outcomes or []
            if item.get("status") == CASE_CONFIRMED and item.get("case_id")
        }
        cases = await session.execute(
            select(DiagCaseLibrary.id, DiagCaseLibrary.created_by, DiagCaseLibrary.confirmation_source)
            .where(DiagCaseLibrary.report_id == report_id, DiagCaseLibrary.existed_status.is_(True))
            .order_by(DiagCaseLibrary.id).with_for_update()
        )
        deleted, retained = [], []
        for case_id, creator, source in cases:
            if source == "import" and (case_id, creator) in owned:
                deleted.append(case_id)
            else:
                retained.append(case_id)

        disabled = 0
        if deleted:
            cards = await session.execute(
                select(PhenomenonIndex).where(PhenomenonIndex.case_id.in_(deleted))
                .order_by(PhenomenonIndex.doc_id).with_for_update()
            )
            for card in cards.scalars():
                # Keep report-backed text when the source report is still in use.
                if not retained or card.content_source != PhenomenonContentSource.REPORT:
                    await PhenomenonIndexPGManager.disable_card(
                        card.doc_id, reason="builtin_case_deleted", session=session
                    )
                    disabled += 1
                await PhenomenonIndexPGManager.remove_case_pointer(
                    card.doc_id, fallback_verification=VerificationLevel.SUSPECTED.value, session=session
                )
            await session.execute(delete(DiagCaseLibrarySignal).where(DiagCaseLibrarySignal.case_id.in_(deleted)))
            await session.execute(delete(DiagCaseLibrary).where(DiagCaseLibrary.id.in_(deleted)))
        return {"deleted_cases": deleted, "retained_cases": retained, "disabled_cards": disabled}


async def supersede_report(report_id: str, operator: str) -> dict[str, Any]:
    """Remove obsolete packaged cases in containers, preserving host archive semantics."""
    if not REPORT_ID_RE.fullmatch(report_id):
        raise ValueError(f"refusing to supersede non-imported report id: {report_id}")
    if sync_packaged_data():
        result = await _delete_builtin_cases(report_id)
        if result["retained_cases"]:
            return {"report_id": report_id, **result, "removed_files": []}
    else:
        archived = []
        for case in await _cases_bound_to(report_id):
            await DiagCaseLibraryService.archive_case(
                case.id, ArchiveDiagCaseRequest(archived_by=operator, archive_reason=SUPERSEDE_REASON)
            )
            archived.append(case.id)
        result = {"archived_cases": archived}
    cleanup = await PhenomenonIndexService.handle_report_deleted(report_id)
    removed = _remove_report_files(report_id)
    return {
        "report_id": report_id,
        **result,
        "disabled_cards": result.get("disabled_cards", 0) + int(cleanup.get("disabled") or 0),
        "removed_files": removed,
    }


async def sync_builtin_reports(
    archive: Path,
    state_path: Path,
    operator: str,
    *,
    force: bool = False,
    supersede: bool = True,
) -> dict[str, Any]:
    """Check database and import state under the caller's deployment lock."""
    if not archive.is_file():
        return {"status": "skipped", "reason": "archive_missing", "archive": str(archive)}
    digest = archive_sha256(archive)
    state = read_state(state_path)
    follow_package = sync_packaged_data()
    same_archive = state.get("archive_sha256") == digest
    recorded = [
        str(rid) for rid in state.get("report_ids") or [] if REPORT_ID_RE.match(str(rid))
    ]
    if (
        not force
        and state.get("status") in {STATUS_COMPLETED, STATUS_PARTIAL}
        and (recorded or same_archive)
    ):
        # Index rows alone can be rebuilt from the report volume after a database reset.
        missing = await _missing_report_rows(recorded)
        finalized = (await builtin_import_batches()).intersection(FINALIZED_BATCH_STATES)
        current = (
            same_archive and state["status"] == STATUS_COMPLETED and STATUS_COMPLETED in finalized
            and bool(recorded) and not missing and not state.get("pending_supersede")
        )
        if finalized and (not follow_package or current):
            return {
                "status": "skipped",
                "reason": "already_imported" if same_archive else "existing_installation",
                "archive_sha256": state.get("archive_sha256"),
                "report_count": len(recorded) - len(missing),
            }
        if not finalized:
            logger.warning("No finalized built-in batch in this database; importing again")
            state = {}
            recorded = []
        else:
            logger.info("Refreshing built-in reports: %s -> %s, previous status=%s, missing=%d",
                        state.get("archive_sha256"), digest, state["status"], len(missing))

    result = await import_reports(
        archive,
        ImportOptions(
            operator=operator,
            source_name=DEFAULT_SOURCE_NAME,
            declared_verified=True,
            build_cases=True,
            index=True,
            # 一线运维沉淀的真实报告，字段不全都属于可接受的采集差异：
            # 放行后缺失项会写进案例的适用范围，不静默丢弃。
            allow_incomplete=True,
            max_zip_entries=MAX_BUILTIN_ZIP_ENTRIES,
        ),
    )
    active_ids = [
        item.report_id
        for item in result.items
        if item.report_id
        and item.status in {STATUS_IMPORTED, STATUS_DUPLICATE}
        and REPORT_ID_RE.match(item.report_id)
    ]
    failures = [
        {"file": item.original_name, "error": item.error or item.status}
        for item in result.items
        if item.status not in {STATUS_IMPORTED, STATUS_DUPLICATE} or (follow_package and item.error)
    ]
    if follow_package and not failures and (not active_ids or result.status != STATUS_COMPLETED):
        failures.append({"file": archive.name, "error": "incomplete_case_import"})

    superseded: list[dict[str, Any]] = []
    pending: list[str] = []
    if supersede:
        # A partial import must not retire the last usable archive. Keep the
        # previous IDs across retries, including any failed cleanup operations.
        active = set(active_ids)
        previous = dict.fromkeys(recorded + (state.get("pending_supersede") or []))
        stale = [rid for rid in previous if rid not in active and REPORT_ID_RE.fullmatch(rid)]
        if follow_package and failures:
            pending, stale = stale, []
        for report_id in stale:
            try:
                superseded.append(await supersede_report(report_id, operator))
            except Exception as exc:  # noqa: BLE001 - keep the rest of the set consistent
                logger.exception("supersede failed for %s", report_id)
                pending.append(report_id)
                failures.append({"file": report_id, "error": f"supersede_failed: {exc}"})

    status = STATUS_COMPLETED if not failures else STATUS_PARTIAL
    _write_state(
        state_path,
        {
            "version": STATE_VERSION,
            "archive": archive.name,
            "archive_sha256": digest,
            "status": status,
            "imported_at": local_now().strftime("%Y-%m-%d %H:%M:%S"),
            "operator": operator,
            "report_ids": active_ids,
            "pending_supersede": pending,
            "failures": failures,
            "summary": result.summary,
            "superseded": superseded,
        },
    )
    return {
        "status": status,
        "archive_sha256": digest,
        "report_count": len(active_ids),
        "failures": failures,
        "superseded": superseded,
        "summary": result.summary,
    }


async def sync_builtin_reports_locked(
    archive: Path,
    state_path: Path,
    operator: str,
    *,
    force: bool = False,
    supersede: bool = True,
) -> dict[str, Any]:
    """Serialize the sync across replicas and train only on completed batches."""
    async with PGManager.connection() as connection:
        acquired = (
            await connection.execute(
                text("SELECT pg_try_advisory_xact_lock(:key)"),
                {"key": ARCHIVE_LOCK_KEY},
            )
        ).scalar()
        if not acquired:
            return {"status": STATUS_BUSY, "reason": "another_instance_importing"}
        # Each imported report commits independently on other connections.
        # The trainer skips its poll while this transaction holds the batch lock.
        await connection.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": CLASSIFIER_TRAINING_LOCK_KEY},
        )
        return await sync_builtin_reports(
            archive, state_path, operator, force=force, supersede=supersede
        )
