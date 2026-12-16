"""Correlate peer errors with independent activity or successful retries at both targets."""
from bisect import bisect_left
from collections import defaultdict
from datetime import datetime
import gzip
import math
from pathlib import Path
import re

IP = r'((?:\d{1,3}\.){3}\d{1,3})'
EDGE = re.compile(r'\[' + IP + r':\d+\]-[^|\[\]]{1,90}->\[' + IP + r':\d+\]')
REMOTE_ADDRESS = re.compile(r'remoteAddress=' + IP + r':\d+', re.I)
OBJECT_LIST = re.compile(r'\bObject_key:\s*\[([^\]]+)\]')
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


def _valid_retry_target(target):
    if not isinstance(target, dict):
        return False
    dst, trace, objects = (target.get(k) for k in ('dst', 'trace_id', 'object_keys'))
    delay, size = target.get('retry_delay_ms'), target.get('returned_bytes')
    return (isinstance(dst, str) and re.fullmatch(IP, dst) is not None
            and isinstance(trace, str) and trace.strip() not in ('', '-')
            and isinstance(objects, str) and bool(objects.strip())
            and type(delay) in (int, float) and 0 <= delay <= WINDOW_SECONDS * 1000
            and type(size) is int and size > 0)


def select_override(ranked, evidence, scores=None):
    if ranked[:1] != ['Worker故障'] or not isinstance(evidence, dict):
        return None
    if ranked[1:2] == ['硬件故障'] and valid_witness(evidence):
        return 'peer_activity_5s', {k: v for k, v in evidence.items() if k != 'retry_pair'}
    pair = evidence.get('retry_pair')
    if not isinstance(pair, dict) or pair.get('support') != 'two_target_retry_recovery':
        return None
    targets = pair.get('targets')
    if not isinstance(targets, list) or len(targets) != 2 or not all(map(_valid_retry_target, targets)):
        return None
    src, cluster, pid = (pair.get(k) for k in ('src', 'cluster', 'src_pid'))
    gap = pair.get('reconnect_gap_ms')
    a, b = targets
    if (isinstance(src, str) and re.fullmatch(IP, src) and len({src, a['dst'], b['dst']}) == 3
            and a['trace_id'] != b['trace_id'] and isinstance(cluster, str) and cluster.strip() not in ('', '-')
            and isinstance(pid, str) and pid.isdecimal()
            and type(gap) in (int, float) and 0 <= gap <= WINDOW_SECONDS * 1000):
        if '硬件故障' in ranked[1:3]:
            return 'two_target_retry_recovery', pair
        # Near the top-three boundary require an independent template vote.
        if (ranked[3:4] == ['硬件故障'] and scores and scores.get('硬件故障', 0) > 0
                and math.isclose(scores['硬件故障'], scores[ranked[2]], rel_tol=0.05)):
            return 'retry_needs_template_vote', pair
    return None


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


def _recovered_reads(reads):
    recovered = {}
    for (cluster, dst, trace, objects), events in reads.items():
        failed = None
        for time, code, size in sorted(events, key=lambda event: (event[0], event[1] == '0')):
            if code == '1006':
                failed = time
            elif failed is not None and time - failed <= WINDOW_SECONDS:
                recovered.setdefault((cluster, dst, trace), dict(
                    dst=dst, trace_id=trace, object_keys=objects, returned_bytes=size,
                    retry_delay_ms=round((time - failed) * 1000, 3)))
                break
    return recovered


def _scope_evidence(errors, successes, retries, recovered, traces=None):
    evidence = _witness(errors if traces is None else [e for e in errors if e[4] in traces], successes)
    for (cluster, src, pid), events in retries.items():
        eligible = [(time, dst, trace) for time, dst, trace in sorted(events)
                    if (traces is None or trace in traces) and (cluster, dst, trace) in recovered]
        for i, (time, dst, trace) in enumerate(eligible):
            for j in range(i + 1, len(eligible)):
                at, other_dst, other_trace = eligible[j]
                if at - time > WINDOW_SECONDS:
                    break
                if dst != other_dst and trace != other_trace:
                    pair = dict(support='two_target_retry_recovery', cluster=cluster, src=src, src_pid=pid,
                                reconnect_gap_ms=round((at - time) * 1000, 3),
                                targets=[recovered[cluster, dst, trace], recovered[cluster, other_dst, other_trace]])
                    return dict(evidence or {}, retry_pair=pair)
    return evidence


def scan(directory, trace_groups=()):
    """Both reconnect errors must belong to the fault. The access success can be on another trace."""
    trace_groups = [set(traces) for traces in trace_groups]
    if directory is None:
        return None, [None] * len(trace_groups)
    successes = defaultdict(list)
    errors = set()
    retries = defaultdict(set)
    reads = defaultdict(list)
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
                columns = message.split('|', 5) if access else []
                code = columns[0].strip() if columns else None
                ok = code == '0'
                mget = (code in ('1006', '0') and len(columns) >= 5
                        and columns[1].strip() == 'DS_POSIX_REMOTE_MGET')
                failure = ERROR.search(message)
                if not (ok or mget or failure):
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
                if mget:
                    objects = OBJECT_LIST.search(columns[4])
                    try:
                        size = int(columns[3]) if ok else 0
                    except ValueError:
                        size = 0
                    if objects and objects[1].strip() and (code == '1006' or size > 0):
                        reads[cluster, local, trace, objects[1]].append((time, code, size))
                if failure:
                    pid = fields[4].partition(':')[0].strip()
                    if 'tryreconnectremoteworker triggered' in message.lower() and pid.isdecimal():
                        peer = REMOTE_ADDRESS.search(message)
                        if peer and peer[1] != local and re.fullmatch(IP, local):
                            retries[cluster, local, pid].add((time, peer[1], trace))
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
                    if not hard and (local != src or not pid.isdecimal()):
                        continue
                    errors.add((time, cluster, src, dst, trace, pid, hard.group() if hard else ''))

    for values in successes.values():
        values.sort()
    ordered = sorted(errors)
    recovered = _recovered_reads(reads)
    return _scope_evidence(ordered, successes, retries, recovered), [
        _scope_evidence(ordered, successes, retries, recovered, traces) for traces in trace_groups]
