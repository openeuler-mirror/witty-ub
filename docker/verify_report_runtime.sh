#!/bin/bash
# Run at image build time and before replacing an installed container.
set -euo pipefail
trap 'echo "Report runtime check failed at line $LINENO: $BASH_COMMAND" >&2' ERR
export PYTHONDONTWRITEBYTECODE=1
root=/var/witty-ub

check_runtime() {
    local classifier="$1" report_scripts="$2"
    shift 2
    python3 -BS "$report_scripts/verify_runtime.py" --classifier "$classifier" "$@"
    PYTHONPATH="$classifier/scripts" python3 -S -c '
import match_cases, software_evidence
if "3" in match_cases.MISOPERATION_FAULT_CODES:
    raise SystemExit("Outdated misoperation rules")
for rule, expected in [("urma_post_api", "URMA故障"), ("send_wr_fail", "Worker故障")]:
    decision = {"label": "Worker故障", "method": "classifier"}
    software_evidence.apply(decision, {rule: ["probe"]})
    if decision["label"] != expected:
        raise SystemExit(f"Unexpected classification for {rule}")
'
}

# Older images reject this first argument before a deployment replaces a container.
case "${1:-}" in
--report-runtime-v3|--report-runtime-v2|--report-cache-v1) shift ;;
esac
case "${1:?missing role}" in
all|backend|frontend) ;;
*) exit 2 ;;
esac
if [ "$1" != frontend ]; then
    test -s /usr/local/bin/migrate_uploads.py
    grep -Fq 'export WITTY_SYNC_PACKAGED_DATA=' /entrypoint.sh
    check_runtime "$root/classifier-runtime" "$(dirname "$WITTY_REPORT_RENDERER")" \
        --archive "${WITTY_BUILTIN_REPORT_ARCHIVE:-/usr/share/witty-ub/builtin-reports/reports.zip}"
    grep -Fq 'TraceFailureEvent.id.asc()' "$root/latency/database/managers/log_failure_event.py"
    PYTHONPATH="$root" "$root/latency/.venv/bin/python" -c '
from inspect import signature
from pathlib import Path
from latency.services.log_file import LogFileService
from latency.access.builtin_reports_cli import sync_exit_code
from latency.services.fault_classifier import report_sync_status
if sync_exit_code({"status": "partial"}) != 10:
    raise SystemExit("Missing built-in report failure notification")
from latency.routers.case_library import download_log_file, report_logs
from latency.routers.diag_case_library import get_classifier_training_status
from latency.routers.log_parse_result import list_log_parse_results, ListLogParseResultRequest
from latency.schemas.response import LogParseResultModel
from latency.task.report_cache import cache_dir
from latency.task.task_handler import prepare_upload
if not {"is_anomalous", "operation", "sort_fields"} <= ListLogParseResultRequest.model_fields.keys():
    raise SystemExit("Missing latency trace filters")
if not {"id", "log_id", "trace_id", "timestamp", "is_anomalous"} <= LogParseResultModel.model_fields.keys():
    raise SystemExit("Incomplete latency trace response")
if cache_dir("probe") != Path("/var/witty-ub/report-logs/probe"):
    raise SystemExit("Report cache path does not match the Docker volume")
if Path(LogFileService.get_upload_path("check.zip")) != Path("/var/witty-ub/latency/file/file_upload/check.zip"):
    raise SystemExit("Upload path does not match the Docker volume")
if "kb_id" not in signature(download_log_file).parameters:
    raise SystemExit("Missing KB-scoped log download")
'
    grep -Fq 'URMA故障-远端内存读写失败' "$WITTY_LABEL_TAXONOMY_FILE"
    "$root/latency/.venv/bin/python" "$WITTY_REPORT_RENDERER" --spec observations >/dev/null
fi
if [ "$1" != backend ]; then
    skills="$root/witty_ub_diagnostician/.opencode/skills"
    report="$skills/diagnostic-report-generation"
    check_runtime "$skills/case-matching" "$report/scripts"
    if [ "$1" = all ]; then
        cmp "$root/classifier-runtime/assets/default_label_policy/manifest.json" \
            "$skills/case-matching/assets/default_label_policy/manifest.json"
    fi
    grep -Fq 'URMA故障-远端内存读写失败' "$report/references/log_label.json"
    test -s "$report/templates/report.html"
    python3 -c 'import jinja2'
    python3 "$report/scripts/prepare_report.py" --help >/dev/null
    python3 "$report/scripts/generate_report.py" --help | grep -F -- --auto-observations >/dev/null
    python3 "$report/scripts/render_report.py" --spec observations >/dev/null
    test -s "$skills/experience-skill/search.sh"
    grep -Fq '/case_library/report_logs/' "$report/scripts/report_archives.py"
    test -s "$skills/case-matching/references/QUERY_API.md"
    test -s "$report/references/REPORT_DETAILS.md"
    grep -Fq 'prepare_report.py' "$skills/../agents/witty-ub-diagnostician.md"
    test -x "$skills/experience-skill/scripts/.venv/bin/python"
    grep -Fq 'print_document_path' "$skills/experience-skill/scripts/src/experience_skill_cli/console.py"
fi
