"""Run paired fixed-input and service-to-HTML KVCache report regressions."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from skill_runtime import SCRIPTS

REPORT = SCRIPTS.parents[1] / "diagnostic-report-generation/scripts"
FIELDS = ("domain", "component", "type")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run_script(work, name, *args):
    with work.with_suffix(".log").open("a", encoding="utf-8") as log:
        subprocess.run([sys.executable, REPORT / name, *args], stdout=log, stderr=log, check=True,
                       env={k: v for k, v in os.environ.items() if k != "WITTY_API_BASE"})


def render_check(work, data):
    # Exercise the real explanation contract and HTML checks without publishing or inventing root causes.
    faults = data["faults"]
    explanation = {"incident_summary": {"one_line_conclusion": "自动回归样本，仅核验观测与定界。"},
                   "faults": [{"id": f["id"], "conclusion": {"one_line_conclusion": f["title"]}}
                              for f in faults]}
    if len(faults) > 1:
        explanation["fault_relations"] = [
            {"from": faults[0]["id"], "to": f["id"], "type": "independent",
             "evidence": "分组回归样本，未推断因果。", "confidence": 0}
            for f in faults[1:]]
    write(work / "explanation.json", explanation)
    run_script(work, "render_report.py", work / "labels.json", work / "check.html",
               "--explanation", work / "explanation.json", "--check-sections")
    def labels(items):
        return {f["id"]: (f["role"], *(f["conclusion"][k] for k in FIELDS)) for f in items}

    if labels(read(work / "check.json")["faults"]) != labels(faults):
        raise ValueError("渲染改变了定界记录")


def run_one(args, name, asset):
    work = args.out / name
    labels = work / "labels.json"
    if args.mode == "fixed":
        source = args.inputs / (name + ".json")
        logs = (args.logs / asset).resolve()
        if not logs.is_relative_to(args.logs.resolve()) or not logs.is_dir():
            raise ValueError(f"找不到原日志 {asset}")
        work.mkdir()
        run_script(work, "generate_report.py", source, labels, "--labels-only", "--cases", args.cases,
                   "--log-dir", logs)
    else:
        run_script(work, "prepare_report.py", asset, work, "--api-base", args.api_base)
        run_script(work, "generate_report.py", work / "draft.json", labels, "--labels-only",
                   "--auto-observations", "--api-base", args.api_base,
                   *(["--cases", args.cases] if args.cases else []))
    data = read(labels)
    if args.mode == "e2e":
        if data["basic_info"]["kb_id"] != asset or not data["label_matching"]["log_files"]:
            raise ValueError("资产绑定错误或未读取原日志")
        render_check(work, data)
    primary, = [f for f in data["faults"] if f["role"] == "primary"]
    if primary["id"] != data["incident_summary"]["primary_fault_id"]:
        raise ValueError("主故障不一致")
    return primary["id"], {f["id"]: [f["conclusion"][k] for k in FIELDS] for f in data["faults"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["fixed", "e2e"])
    parser.add_argument("--assets", type=Path, required=True, help="JSON object mapping case keys to KB IDs")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--cases", type=Path, help="Frozen confirmed-case envelopes")
    parser.add_argument("--inputs", type=Path)
    parser.add_argument("--logs", type=Path)
    parser.add_argument("--api-base", default="http://127.0.0.1:9772")
    parser.add_argument("--expect", type=Path, help="Expected fault IDs and labels by case")
    parser.add_argument("--gt", type=Path, help="Markdown table with case key in column 2 and labels in 5–7")
    parser.add_argument("--jobs", type=int, default=2)
    args = parser.parse_args()
    if args.mode == "fixed" and not all((args.cases, args.inputs, args.logs)):
        parser.error("fixed needs --inputs, --logs and --cases")
    assets = read(args.assets)
    if not assets or not all(re.fullmatch(r"[\w-]+", n) for n in assets) or args.jobs < 1:
        parser.error("invalid case selection or concurrency")
    if args.mode == "fixed":
        assets = {n: read(args.inputs / (n + ".json"))["basic_info"]["kb_name"] for n in assets}
    args.out.mkdir(parents=True, exist_ok=False)
    results, errors = {}, {}
    with ThreadPoolExecutor(args.jobs) as pool:
        tasks = {n: pool.submit(run_one, args, n, a) for n, a in assets.items()}
        for n, task in tasks.items():
            try:
                results[n] = task.result()
            except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
                errors[n] = str(exc)
    # Never pass expected labels or ground truth to collection, grouping or classification.
    write(args.out / "predictions.json", {n: rows for n, (_, rows) in results.items()})
    summary = {"mode": args.mode, "total": len(assets), "completed": len(results), "errors": errors}
    if args.expect:
        expected = read(args.expect)
        summary["differences"] = [n for n, (_, rows) in results.items() if rows != expected.get(n)]
    if args.gt:
        truth = {}
        for line in args.gt.read_text(encoding="utf-8").splitlines():
            if re.match(r"^\|\s*\d+\s*\|", line):
                cols = [s.strip().strip(chr(96)) for s in line.strip().strip("|").split("|")]
                if len(cols) != 7 or cols[1] in truth:
                    raise ValueError(f"无效或重复的 GT 行 {line}")
                truth[cols[1]] = cols[4:7]
        hits = [0, 0, 0]
        with (args.out / "scores.csv").open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["案例", "主故障", "GT域", "GT组件", "GT类型", "预测域", "预测组件", "预测类型"])
            for n, (pid, rows) in results.items():
                writer.writerow([n, pid, *truth[n], *rows[pid]])
                for i, (a, b) in enumerate(zip(truth[n], rows[pid])):
                    hits[i] += a == b
        summary["hits"] = dict(zip(FIELDS, hits))
    write(args.out / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False))
    return int(bool(errors or summary.get("differences")))


if __name__ == "__main__":
    sys.exit(main())
