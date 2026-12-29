# Copyright (c) Huawei Technologies Co., Ltd. 2023-2025. All rights reserved.
"""CLI for importing the deployment-shipped built-in report archive.

Usage:
    python -m latency.access.builtin_reports_cli \
        --archive data/builtin-reports/builtin-diagnostic-reports.zip \
        --state /var/witty-ub/builtin-reports/import-state.json \
        --operator builtin-reports

Containers require a completed sync or a verified unchanged archive. The full
result remains available in the import log even on partial failure.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
from pathlib import Path

from latency.config.config import Config
from latency.database.engine import PGManager
from latency.database.init import init_postgresql_database
from latency.services.builtin_reports import sync_builtin_reports_locked, sync_packaged_data


def sync_exit_code(result: dict) -> int:
    """Exit codes consumed by the container entrypoint without exposing raw DB errors."""
    status = result.get("status")
    if status == "completed" or (status == "skipped" and result.get("reason") == "already_imported"):
        return 0
    return {"partial": 10, "busy": 11, "skipped": 12}.get(status, 1)


async def _run(args: argparse.Namespace) -> dict:
    config = Config().get_config()
    PGManager.initialize(
        config.db.pg_dsn_url(),
        pool_size=config.db.pg_pool_size,
        max_overflow=config.db.pg_max_overflow,
    )
    await init_postgresql_database()
    return await sync_builtin_reports_locked(
        Path(args.archive).expanduser(),
        Path(args.state).expanduser(),
        args.operator,
        force=args.force,
        supersede=not args.no_supersede,
    )


async def _run_and_close(args: argparse.Namespace) -> dict:
    try:
        return await _run(args)
    finally:
        await PGManager.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Import the built-in diagnostic report archive"
    )
    parser.add_argument("--archive", required=True, help="内置报告压缩包路径")
    parser.add_argument("--state", required=True, help="导入状态文件路径")
    parser.add_argument(
        "--operator", default="builtin-reports", help="导入人；写入报告/案例确认记录"
    )
    parser.add_argument(
        "--force", action="store_true", help="忽略状态文件中的哈希，强制重新导入"
    )
    parser.add_argument(
        "--no-supersede", action="store_true", help="保留上一版本报告与案例"
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    result = asyncio.run(_run_and_close(args))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if sync_packaged_data():
        raise SystemExit(sync_exit_code(result))


if __name__ == "__main__":
    main()
