"""Check a staged Agent or backend report bundle without a database or active model."""
import argparse
import hashlib
from inspect import signature
import json
from pathlib import Path
import sys
from unittest.mock import Mock, patch


def verify(classifier, archive=None):
    sys.path.insert(0, str(classifier / "scripts"))
    import default_matching
    import generate_report
    import match_cases
    import trace_plan

    assets = default_matching.ASSETS
    if assets.resolve() != (classifier / "assets/default_label_policy").resolve():
        raise ValueError("Classifier loaded from a different bundle")
    default_matching.verify_packaged_assets()
    manifest = json.loads((assets / "manifest.json").read_bytes())
    expected_archive = manifest["files"]["cosine_bank"]["archive_sha256"]
    if archive and hashlib.sha256(archive.read_bytes()).hexdigest() != expected_archive:
        raise ValueError("The built-in reports do not match the classifier snapshot")

    # Exercise the cold path even on hosts with a published model.
    with patch.object(match_cases, "_http_json", return_value={"result": {"status": "importing"}}):
        cases, _, packaged = generate_report._report_cases(None, "http://localhost", assets)
    if (not packaged or not manifest.get("reference_version") or not cases
            or len(cases) != manifest["reference_cases"]
            or not all(c["source_id"].startswith("report:report_hist_") and c["verification_closed"]
                       and c["status"] == "confirmed" and c["label"] for c in cases)):
        raise ValueError("Missing or incomplete startup reference bank")

    event = dict(id="1", log_id="log", operation="GET", trace_id="fault",
                 timestamp="2026-01-01 00:00:00", status_code=["1004"], cluster_names=["c"])
    slow = dict(event, id="2", trace_id="slow", status_code=[], is_anomalous=True)
    evidence = Mock()
    evidence.query.return_value = {"response": {"result": {"total": 1, "log_parse_results": [slow]}}}
    traces = set(trace_plan.collect_latency_traces(evidence, {"operation": "GET"}, {"log"}))
    plan = trace_plan.build_plan([event], {}, {}, slow_traces={"GET": traces})
    if plan["anomaly_traces"] != {"log": ["fault", "slow"]}:
        raise ValueError("Missing fault or latency trace in classification scope")
    if ("anomaly_traces" not in signature(generate_report.label_report).parameters
            or "by_log" not in signature(generate_report.resolve_logs).parameters):
        raise ValueError("Missing per-log anomaly filtering")
    print(f"Verified report runtime: {manifest['reference_version']}, {len(cases)} cases")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--classifier", type=Path, default=Path(__file__).resolve().parents[2] / "case-matching")
    parser.add_argument("--archive", type=Path)
    args = parser.parse_args()
    verify(args.classifier, args.archive)
