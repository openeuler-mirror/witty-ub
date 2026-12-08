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
HARD_ERROR = re.compile(r'RPC peer dead|Host is down|Not connected to |Connection refused|connection reset by peer', re.I)
ERROR = re.compile(HARD_ERROR.pattern + r'|TryReconnectRemoteWorker triggered', re.I)
WINDOW_SECONDS = 5


def valid_witness(value):
    if not isinstance(value, dict):
        return False
    keys = ('cluster', 'src', 'dst', 'error_trace_id', 'success_trace_id')
    if any(not isinstance(value.get(k), str) or value[k].strip() in ('', '-') for k in keys):
        return False
    delay = value.get('delay_ms')
    if (value['src'] == value['dst'] or value['error_trace_id'] == value['success_trace_id']
            or type(delay) not in (int, float) or not 0 <= delay <= WINDOW_SECONDS * 1000):
        return False
    if value.get('support') == 'hard_rpc':
        error = value.get('rpc_error')
        return isinstance(error, str) and HARD_ERROR.fullmatch(error) is not None
    if value.get('support') != 'two_reconnect_targets':
        return False
    peer, trace = value.get('second_dst'), value.get('second_error_trace_id')
    offset = value.get('reconnect_offset_ms')
    pid = value.get('src_pid')
    return (isinstance(pid, str) and pid.isdecimal()
            and isinstance(peer, str) and re.fullmatch(IP, peer) is not None
            and peer not in (value['src'], value['dst'])
            and isinstance(trace, str) and trace.strip() not in ('', '-', value['error_trace_id'])
            and type(offset) in (int, float) and abs(offset) <= WINDOW_SECONDS * 1000)


def fault_trace_ids(fault):
    anchors = list(fault.get('evidence_traces') or [])
    for stage in (fault.get('latency') or {}).get('stages') or []:
        features = stage.get('features') or []
        for feature in [features] if isinstance(features, dict) else features:
            anchors.extend(feature.get('top_traces') or [])
    return sorted({a['trace_id'] for a in anchors if isinstance(a, dict)
                   and isinstance(a.get('trace_id'), str) and a['trace_id'].strip()})


def _witness(errors, successes):
    # Input errors are time ordered and already restricted to this report or fault.
    reconnects = defaultdict(list)
    for time, cluster, src, dst, trace, pid, hard in errors:
        if not hard:
            reconnects[cluster, src, pid].append((time, dst, trace))

    for time, cluster, src, dst, trace, pid, hard in errors:
        events = successes.get((cluster, dst), [])
        start = bisect_left(events, (time,))
        for i in range(start, len(events)):
            observed, other = events[i]
            if observed - time > WINDOW_SECONDS:
                break
            if other == trace:
                continue
            witness = dict(cluster=cluster, src=src, dst=dst, error_trace_id=trace,
                           success_trace_id=other, delay_ms=round((observed - time) * 1000, 3))
            if hard:
                return dict(witness, support='hard_rpc', rpc_error=hard)
            peers = reconnects[cluster, src, pid]
            first = bisect_left(peers, (time - WINDOW_SECONDS,))
            for j in range(first, len(peers)):
                at, second_dst, second_trace = peers[j]
                if at - time > WINDOW_SECONDS:
                    break
                if second_dst != dst and second_trace != trace:
                    return dict(witness, support='two_reconnect_targets', src_pid=pid,
                                second_dst=second_dst, second_error_trace_id=second_trace,
                                reconnect_offset_ms=round((at - time) * 1000, 3))
            # Another success cannot change whether this reconnect has corroboration.
            break
    return None


def scan(directory, trace_groups=()):
    """Both reconnect errors must belong to the fault. The access success can be on another trace."""
    trace_groups = [set(traces) for traces in trace_groups]
    if directory is None:
        return None, [None] * len(trace_groups)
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
                    if src == dst or not re.fullmatch(IP, src):
                        continue
                    hard = HARD_ERROR.search(message)
                    pid = fields[4].partition(':')[0].strip()
                    if not hard and (local != src or not pid.isdecimal()):
                        continue
                    errors.add((time, cluster, src, dst, trace, pid, hard.group() if hard else ''))

    for values in successes.values():
        values.sort()
    ordered = sorted(errors)
    return _witness(ordered, successes), [
        _witness([event for event in ordered if event[4] in traces], successes) for traces in trace_groups]
