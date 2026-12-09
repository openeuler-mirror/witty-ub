#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""KVCache 日志清洗脚本（按故障 trace 裁剪，仅保留 kvcache 运行时/接口日志）。

背景
----
输入目录的每一个「一级子目录」表示一个案例（case）。每个案例内有若干按节点
划分的子目录（如 ``*-data-worker1`` / ``*-kvclient-1``），其中存放 worker 与
client 的运行日志和接口（访问）日志：

    <case>/
    ├── <node>-data-worker<N>/
    │   ├── kvcache.{INFO,WARNING,ERROR}.log       # worker 运行日志
    │   └── access.log                             # worker 接口日志
    └── <node>-kvclient-<N>/
        ├── ds_client_<pid>.{INFO,WARNING,ERROR}.log  # client 运行日志
        └── ds_client_access_<pid>.log                # client 接口日志

清洗规则
--------
1) 故障 trace 识别：扫描案例内所有接口日志（client ``ds_client_access*.log`` 与
   worker ``access.log``），逐行按 ``|`` 解析，满足以下条件的 trace 记为故障 trace：
       - trace_id 非空
       - 且存在故障：status_code 非 0，或 cost > 阈值（默认 2.5ms=2500us）
   不按 action（handle）做白名单过滤，宁多勿少。
   列下标默认 trace=5 / status=7 / cost=9；若版本新增列，按 handle（``DS_`` 前缀）
   反推列位置，避免索引错位导致整案静默漏判。
2) 若案例没有任何故障 trace → 整个案例丢弃（输出中不出现该案例）。
3) 对保留的案例：
   - 保留 kvcache 运行时日志（``kvcache.INFO/WARNING/ERROR.log``、
     ``kvcache_coordinator.*.log``、``ds_client_<pid>.INFO/WARNING/ERROR.log``、
     ``*_runtime.log``、``*_split_runtime.log``、``*_operation.log``、``resource.log``）
     与接口日志（``access.log``、``ds_client_access_<pid>.log``），
     并只保留属于故障 trace 的行（列匹配失败时回退到行内 ``trace_id=`` / UUID）；
   - 其余文件（``request_out.log``、``env`` 及 ``log/KvLogStableCollector/**`` 下的
     ubse/ubm/mami/dmesg/messages 等非 kvcache 日志）一律丢弃；
   - 过滤后无命中行的日志仍写出空文件，保持目录结构完整。

用法
----
    python clean_kvcache_logs.py <src_folder>            # 输出到同级 <src_folder>_cleaned
    python clean_kvcache_logs.py <src_folder> -o OUT     # 指定输出目录
    python clean_kvcache_logs.py <src_folder> --dry-run  # 只统计，不落盘
    python clean_kvcache_logs.py <src_folder> --cost-us 3000   # 自定义 cost 阈值（单位 us）
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

# ────────────────────────── 规则配置 ──────────────────────────
# cost 阈值：2.5ms = 2500us（access 日志 cost 字段单位 us）
COST_THRESHOLD_US = 2500.0

# 运行时日志文件名匹配（kvcache / coordinator / ds_client / worker 运行日志、
# operation、runtime、resource，按 basename；带 .1/.2 轮转后缀也接受）
RUNTIME_RE = re.compile(
    r"^(?:kvcache|kvcache_coordinator|ds_client[^.]*|datasystem_worker)"
    r"\.(?:INFO|WARNING|ERROR)(?:\.[0-9]+)?\.log(?:\.[0-9]+)?$"
    r"|^[^.]*?_(?:operation|runtime|split_runtime)\.log(?:\.[0-9]+)?$"
    r"|^resource\.log(?:\.[0-9]+)?$",
    re.IGNORECASE,
)
# 接口（访问）日志文件名匹配：client 与 worker 都由 access_recorder 输出，文件名形态一致，
# 故障 trace 识别与行保留都按这一范围处理（与线上 access 日志下发范围一致）
ACCESS_RE = re.compile(
    r"^(?:ds_client_access.*|.*_split_access.*|.*_access|access.*)\.log(?:\.[0-9]+)?$",
    re.IGNORECASE,
)

# 日志字段下标（以 ``|`` 分隔，0 基）——标准 13 字段布局：
#   time|level|file:line|pod|pid:tid|trace_id|cluster|status|handle|elapsed|size|req|resp
IDX_TIME, IDX_TRACE, IDX_STATUS, IDX_ACTION, IDX_COST = 0, 5, 7, 8, 9
STD_LAYOUT = (IDX_TRACE, IDX_STATUS, IDX_COST)
# handle（如 DS_POSIX_GET）：用于在列数变化时反推 trace/status/cost 列
HANDLE_RE = re.compile(r"^DS_[A-Z0-9_]+$")
# 行内 trace 回退（与 latency LogParser.resolve_trace_id 口径一致）
TRACE_FIELD_RE = re.compile(
    r"\btrace[_-]?id\s*(?:=|:)\s*(?P<trace>[^,\s\]\}\)]+)", re.IGNORECASE)
UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_LAYOUT_WARNED: set[str] = set()


def is_filtered_log(filename: str) -> bool:
    """是否是需保留的 kvcache 运行时/接口日志（只有这类文件进入输出并做 trace 过滤）。"""
    return bool(RUNTIME_RE.match(filename) or ACCESS_RE.match(filename))


def is_access_log(filename: str) -> bool:
    """是否是接口日志（client/worker 均可，用于识别故障 trace）。"""
    return bool(ACCESS_RE.match(filename))


def iter_files(root: Path):
    """递归遍历目录下的普通文件，跳过隐藏文件/目录（.DS_Store 等）。"""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for fn in filenames:
            if fn.startswith("."):
                continue
            yield Path(dirpath) / fn


def detect_access_layout(path: Path, sample_lines: int = 200) -> tuple[int, int, int]:
    """探测接口日志的 (trace, status, cost) 列下标。

    标准 13 字段布局返回 ``STD_LAYOUT``。若版本新增/删减列导致 handle 不在第 9 列，
    按 ``DS_`` 前缀反推：trace = handle-3、status = handle-1、cost = handle+1，
    避免索引错位把整案的故障行静默判成正常行。
    """
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for _ in range(sample_lines):
                line = fh.readline()
                if not line:
                    break
                fields = [f.strip() for f in line.split("|")]
                for idx, value in enumerate(fields):
                    if idx >= 3 and idx + 1 < len(fields) and HANDLE_RE.match(value):
                        return idx - 3, idx - 1, idx + 1
    except OSError:
        pass
    return STD_LAYOUT


def _warn_layout_once(path: Path, layout: tuple[int, int, int]) -> None:
    """列布局与标准不同时提示一次，便于发现版本格式漂移。"""
    key = f"{path.name}:{layout}"
    if key in _LAYOUT_WARNED:
        return
    _LAYOUT_WARNED.add(key)
    print(f"    [WARN] 列布局与标准不同 {path.name}: trace/status/cost={layout}"
          f"（标准 {STD_LAYOUT}），已按探测结果解析", file=sys.stderr)


def scan_fault_traces(case_dir: Path, cost_threshold: float) -> set[str]:
    """扫描案例内的接口日志（client/worker），返回故障 trace_id 集合。

    不按 handle 白名单过滤：只要 trace 可定位且存在故障即计入（宁多勿少）。
    """
    traces: set[str] = set()
    for path in iter_files(case_dir):
        if not is_access_log(path.name):
            continue
        trace_idx, status_idx, cost_idx = detect_access_layout(path)
        if (trace_idx, status_idx, cost_idx) != STD_LAYOUT:
            _warn_layout_once(path, (trace_idx, status_idx, cost_idx))
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    fields = line.split("|")
                    if len(fields) <= trace_idx:
                        continue
                    trace = fields[trace_idx].strip()
                    if not trace:
                        continue
                    status = 0
                    if len(fields) > status_idx:
                        try:
                            status = int(fields[status_idx].strip())
                        except ValueError:
                            status = 0
                    cost = 0.0
                    if len(fields) > cost_idx:
                        try:
                            cost = float(fields[cost_idx].strip())
                        except ValueError:
                            cost = 0.0
                    if status != 0 or cost > cost_threshold:
                        traces.add(trace)
        except OSError as exc:
            print(f"    [WARN] 读取失败，跳过: {path} ({exc})", file=sys.stderr)
    return traces


def matches_trace(fields: list[str], line: str, traces: set[str], trace_idx: int) -> bool:
    """判断行是否属于故障 trace：先比 trace 列，再回退到行内 trace_id / UUID。"""
    raw = fields[trace_idx].strip() if len(fields) > trace_idx else ""
    if raw and raw in traces:
        return True
    match = TRACE_FIELD_RE.search(line)
    if match:
        candidate = match.group("trace").strip().strip("[]{}()\"'")
        return candidate in traces
    if raw:
        return False
    uuid_match = UUID_RE.search(line)
    return bool(uuid_match and uuid_match.group(0) in traces)


def write_filtered(src: Path, dst: Path, traces: set[str], trace_idx: int = IDX_TRACE) -> int:
    """按 trace 过滤写出日志，返回保留的行数。"""
    kept = 0
    dst.parent.mkdir(parents=True, exist_ok=True)
    with src.open("r", encoding="utf-8", errors="replace") as fin, \
            dst.open("w", encoding="utf-8", newline="") as fout:
        for line in fin:
            fields = line.split("|")
            if matches_trace(fields, line, traces, trace_idx):
                fout.write(line)
                kept += 1
    return kept


def clean_case(case_dir: Path, out_case_dir: Path, dry_run: bool, cost_threshold: float) -> dict:
    """清洗单个案例，返回统计信息。"""
    stat = {"traces": 0, "kept": False, "filtered": 0, "skipped": 0,
            "lines_kept": 0}
    traces = scan_fault_traces(case_dir, cost_threshold)
    stat["traces"] = len(traces)
    if not traces:
        return stat  # 无故障 trace → 整案例丢弃
    stat["kept"] = True
    if dry_run:
        return stat

    for src in iter_files(case_dir):
        # 只保留 kvcache 运行时/接口日志；其余（request_out/env/ubse/ubm 等）丢弃
        if not is_filtered_log(src.name):
            stat["skipped"] += 1
            continue
        rel = src.relative_to(case_dir)
        dst = out_case_dir / rel
        trace_idx = detect_access_layout(src)[0] if is_access_log(src.name) else IDX_TRACE
        stat["lines_kept"] += write_filtered(src, dst, traces, trace_idx)
        stat["filtered"] += 1
    return stat


def main() -> int:
    ap = argparse.ArgumentParser(description="KVCache 日志清洗（故障 trace 裁剪，仅保留 kvcache 运行时/接口日志）")
    ap.add_argument("src", help="源文件夹（其一级子目录被视为案例）")
    ap.add_argument("-o", "--out", default=None,
                    help="输出目录（默认：同级 <src>_cleaned）")
    ap.add_argument("--cost-us", type=float, default=COST_THRESHOLD_US,
                    help=f"cost 故障阈值，单位 us（默认 {COST_THRESHOLD_US:.0f} = 2.5ms）")
    ap.add_argument("--dry-run", action="store_true", help="只统计，不落盘")
    args = ap.parse_args()
    cost_threshold = args.cost_us

    src = Path(args.src).expanduser().resolve()
    if not src.is_dir():
        print(f"[错误] 源文件夹不存在或不是目录: {src}", file=sys.stderr)
        return 2
    out = Path(args.out).expanduser().resolve() if args.out else src.with_name(src.name + "_cleaned")

    cases = sorted(p for p in src.iterdir() if p.is_dir() and not p.name.startswith("."))
    print(f"[配置] 源={src}")
    print(f"[配置] 输出={out}" + ("   [dry-run 未落盘]" if args.dry_run else ""))
    print(f"[配置] cost 阈值={cost_threshold:.0f}us  （不按 handle 过滤，status!=0 或 cost 超阈值即计入）")
    print(f"[配置] 案例数={len(cases)}\n")

    total = {"kept": 0, "dropped": 0, "traces": 0, "filtered": 0,
             "skipped": 0, "lines_kept": 0}
    for case in cases:
        stat = clean_case(case, out / case.name, args.dry_run, cost_threshold)
        if stat["kept"]:
            total["kept"] += 1
            total["traces"] += stat["traces"]
            total["filtered"] += stat["filtered"]
            total["skipped"] += stat["skipped"]
            total["lines_kept"] += stat["lines_kept"]
            print(f"  [保留] {case.name}  故障 trace={stat['traces']}  "
                  f"保留日志={stat['filtered']}  丢弃文件={stat['skipped']}  "
                  f"保留行={stat['lines_kept']}")
        else:
            total["dropped"] += 1
            print(f"  [丢弃] {case.name}  （无故障 trace）")

    print("\n[完成] 案例：保留 {kept} / 丢弃 {dropped}；故障 trace 合计 {traces}；"
          "保留 kvcache 日志 {filtered} 个（保留行 {lines}），"
          "丢弃非 kvcache 文件 {skipped} 个。".format(
              kept=total["kept"], dropped=total["dropped"], traces=total["traces"],
              filtered=total["filtered"], lines=total["lines_kept"],
              skipped=total["skipped"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
