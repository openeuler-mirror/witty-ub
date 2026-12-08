"""Correlate explicit peer errors with successful Worker requests on another trace."""
from bisect import bisect_left
from collections import defaultdict
from datetime import datetime
import gzip
from pathlib import Path
import re

IP = r'((?:\d{1,3}\.){3}\d{1,3})'
EDGE = re.compile(r'\[' + IP + r':\d+\]-[^|\[\]]{1,90}->\[' + IP + r':\d+\]')
PEER = re.compile(r'(?:remoteAddress=|Not connected to )' + IP + r':\d+', re.I)
ERROR = re.compile(r'RPC peer dead|Host is down|Not connected to |TryReconnectRemoteWorker triggered|'
                   r'Connection refused|connection reset by peer', re.I)
WINDOW_SECONDS = 5


def valid_witness(value):
    if not isinstance(value, dict):
        return False
    keys = ('cluster', 'src', 'dst', 'error_trace_id', 'success_trace_id')
    if any(not isinstance(value.get(k), str) or value[k].strip() in ('', '-') for k in keys):
        return False
    delay = value.get('delay_ms')
    return (value['src'] != value['dst'] and value['error_trace_id'] != value['success_trace_id']
            and type(delay) in (int, float) and 0 <= delay <= WINDOW_SECONDS * 1000)


def fault_trace_ids(fault):
    anchors = list(fault.get('evidence_traces') or [])
    for stage in (fault.get('latency') or {}).get('stages') or []:
        features = stage.get('features') or []
        for feature in [features] if isinstance(features, dict) else features:
            anchors.extend(feature.get('top_traces') or [])
    return sorted({a['trace_id'] for a in anchors if isinstance(a, dict)
                   and isinstance(a.get('trace_id'), str) and a['trace_id'].strip()})


def scan(directory, trace_groups=()):
    """Return one reproducible witness per scope. Only the error must belong to the scope."""
    report = None
    faults = [None for _ in trace_groups]
    if directory is None:
        return report, faults
    owners = defaultdict(list)
    for i, traces in enumerate(trace_groups):
        for trace in traces:
            owners[trace].append(i)
    successes = defaultdict(list)
    errors = set()
    for file in sorted(Path(directory).rglob('*')):
        if not file.name.endswith(('.log', '.log.gz')) or not file.is_file():
            continue
        access = file.name in ('access.log', 'access.log.gz')
        opener = gzip.open if file.suffix == '.gz' else open
        with opener(file, 'rt', encoding='utf-8', errors='replace') as lines:
            for line in lines:
                fields = line.split('|', 7)
                if len(fields) != 8:
                    continue
                message = fields[7]
                ok = access and message.partition('|')[0].strip() == '0'
                failure = ERROR.search(message)
                if not (ok or failure):
                    continue
                cluster, trace, local = (fields[i].strip() for i in (6, 5, 3))
                if cluster in ('', '-') or trace in ('', '-'):
                    continue
                try:
                    time = datetime.fromisoformat(fields[0].strip()).timestamp()
                except (ValueError, OverflowError, OSError):
                    continue
                if ok:
                    successes[cluster, local].append((time, trace))
                if failure:
                    edge = EDGE.search(message)
                    if edge:
                        src, dst = edge.groups()
                    else:
                        peer = PEER.search(message)
                        if not peer:
                            continue
                        src, dst = local, peer[1]
                    if src != dst and re.fullmatch(IP, src):
                        errors.add((time, cluster, src, dst, trace))

    for values in successes.values():
        values.sort()
    for time, cluster, src, dst, trace in sorted(errors):
        scopes = [i for i in owners.get(trace, ()) if faults[i] is None]
        if report and not scopes:
            continue
        events = successes.get((cluster, dst), [])
        start = bisect_left(events, (time, ''))
        for i in range(start, len(events)):
            observed, other = events[i]
            if observed - time > WINDOW_SECONDS:
                break
            if trace == other:
                continue
            witness = dict(cluster=cluster, src=src, dst=dst, error_trace_id=trace,
                           success_trace_id=other, delay_ms=round((observed-time)*1000, 3))
            if report is None:
                report = witness
            for scope in scopes:
                faults[scope] = witness
            break
        if report and all(faults):
            break
    return report, faults
