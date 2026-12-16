"""Correlate KVCache records for software component selection after classifier voting."""
from bisect import bisect_left
from collections import defaultdict
from datetime import datetime, timezone
import gzip
from pathlib import Path
import re

DRIVER = re.compile(r'\burma_tlv_ioctl\b.*?ioctl failed,\s*ret=(-?\d+),\s*errno=(\d+),\s*cmd=(\d+)', re.I)
CREATE = re.compile(r'Create still failed for worker ([\d.]+:\d+):\s*code:\s*\[RPC deadline exceeded\]', re.I)
OBJECT = re.compile(r'\bObject_key:\s*\[?([^,\]\s}]+)')
REQUEST = re.compile(r'\[urma_request_id:(\d+)\]', re.I)
SOURCE = re.compile(r'\burmaSrcAddress=([\d.]+):')
DEST = re.compile(r'\burmaDstAddress=([\d.]+):')


def anchors(fault):
    return {t['trace_id'] for t in fault.get('evidence_traces') or () if isinstance(t, dict)
            and isinstance(t.get('trace_id'), str) and t['trace_id'].strip() not in ('', '-')}


def report_anchors(payload):
    faults = payload.get('faults') or [payload]
    primary = (payload.get('incident_summary') or {}).get('primary_fault_id')
    fault = next((f for f in faults if f.get('id') == primary), faults[0] if len(faults) == 1 else {})
    return anchors(fault)


def _records(stream):
    # Exception text (including the SDK terminal status) may span several lines.
    parts = []
    start = 0
    for number, row in enumerate(stream, 1):
        if row[4:5] == '-' and row[10:11] in ('T', ' ') and row.count('|') >= 7:
            if parts:
                yield start, ''.join(parts)
            start, parts = number, [row]
        elif parts:
            parts.append(row)
    if parts:
        yield start, ''.join(parts)


def _transfer(message):
    fields = [p.search(message) for p in (REQUEST, SOURCE, DEST)]
    if all(fields):
        return tuple(f[1] for f in fields)


def _time(value):
    try:
        stamp = datetime.fromisoformat(value)
        return (stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _access(events, client, message, ref):
    fields = [s.strip() for s in message.split('|', 5)]
    if len(fields) < 5:
        return
    status, op, _, size, params = fields[:5]
    if client and op in ('DS_KV_CLIENT_GET', 'DS_KV_CLIENT_SET') and status not in ('', '0'):
        events['client_failure'].setdefault(op, ref)
        if status == '1010' and len(fields) == 6 and '[URMA_WAIT_TIMEOUT]' in fields[5]:
            transfer = _transfer(fields[5])
            if transfer:
                events['client_wait'][op, transfer] = ref
    obj = OBJECT.search(params)
    if not obj or not size.isdecimal():
        return
    if not client and op == 'DS_POSIX_REMOTE_GET' and status == '2005':
        events['miss'][obj[1], ref['host']] = ref
    elif status == '0' and int(size) > 0:
        if client and op == 'DS_KV_CLIENT_GET':
            events['client_ok'][obj[1], int(size)] = ref
        elif not client and op == 'DS_POSIX_GET':
            events['local_ok'][obj[1], int(size), ref['host']] = ref


def _fault_witnesses(groups, traces, peers, fallback):
    result = {'tcp_fallback_ok': [fallback]} if fallback else {}
    imports = defaultdict(dict)
    waits = defaultdict(dict)
    for (cluster, trace), events in groups.items():
        if trace not in traces:
            continue
        for name in ('driver_import', 'jetty_import'):
            if name in events:
                result.setdefault(name, events[name])
        for host, imp in events['worker_import'].items():
            for op, fail in events['client_failure'].items():
                imports[cluster, host, op][trace] = [imp, fail]
        for (op, transfer), client in events['client_wait'].items():
            wait = events['worker_wait'].get(transfer)
            if wait:
                waits[cluster, wait['host'], op][trace] = [wait, client]
        for (obj, size, host), worker in events['local_ok'].items():
            client = events['client_ok'].get((obj, size))
            if client:
                miss = next((r for (key, peer), r in events['miss'].items() if key == obj and peer != host), None)
                if miss:
                    result.setdefault('replica_get_recovery', [miss, worker, client])
    for key, by_trace in waits.items():
        for trace, rows in by_trace.items():
            other = next((v for t, v in imports[key].items() if t != trace), None)
            if other:
                result.setdefault('mixed_urma_stages', rows + other)
    for times, records in peers:
        for now, first in zip(times, records):
            if first['trace_id'] not in traces:
                continue
            for i in range(bisect_left(times, now - 5), len(times)):
                second = records[i]
                if times[i] > now + 5:
                    break
                if first['host'] != second['host'] and first['trace_id'] != second['trace_id']:
                    result['two_client_deadlines'] = [first, second]
                    return result
    return result


def scan(log_dir, trace_groups):
    """Scan original streams once. TCP fallback and the URMA/UDMA signatures are
    capture-wide observations; they describe cluster-level symptoms rather than a
    single failed trace."""
    scope = set().union(*trace_groups)
    peers = defaultdict(list)
    groups = defaultdict(lambda: defaultdict(dict))
    fallback = None
    # Capture-wide URMA signatures: a connect that keeps re-establishing without an
    # existing link to drop indicates an URMA link-establishment fault, whereas a
    # dropped existing link points at an upstream hardware cause.
    urma_reconnect = []
    link_drop = []
    send_lane = []
    if log_dir is None:
        return [{} for _ in trace_groups]
    root = Path(log_dir)
    for path in sorted(p for p in root.rglob('*') if p.is_file() and p.name.endswith(('.log', '.log.gz'))):
        relative = str(path.relative_to(root))
        name = path.name.removesuffix('.gz')
        driver = {}
        opener = gzip.open if path.suffix == '.gz' else open
        with opener(path, 'rt', encoding='utf-8', errors='replace') as stream:
            for number, row in _records(stream):
                ts, level, source, host, thread, trace, cluster, msg = (s.strip() for s in row.split('|', 7))
                ref = dict(file=relative, line=number, time=ts, host=host, trace_id=trace, cluster=cluster)
                lower = msg.lower()
                if not fallback and 'fallback to tcp' in lower and 'code: [ok]' in lower:
                    fallback = ref
                if 'no existing connection requires creation' in lower and len(urma_reconnect) < 60:
                    urma_reconnect.append(ref)
                if 'disconnected and needs to be reconnected' in lower and len(link_drop) < 60:
                    link_drop.append(ref)
                if 'urma_send_lane_force_release' in lower and len(send_lane) < 60:
                    send_lane.append(ref)
                if any(v in ('', '-') for v in (trace, cluster, host)):
                    continue
                failed = level in ('E', 'W')
                if failed and name.startswith('ds_client_') and 'create still failed' in lower:
                    peer = CREATE.search(msg)
                    stamp = _time(ts)
                    if peer and stamp is not None:
                        peers[cluster, peer[1]].append((stamp, dict(ref, target=peer[1])))
                if trace not in scope:
                    continue
                events = groups[cluster, trace]
                thread_key = (cluster, trace, host, thread)
                if failed and 'urma_tlv_ioctl' in lower:
                    err = DRIVER.search(msg)
                    stamp = _time(ts)
                    if err and int(err[1]) < 0 and int(err[2]) and stamp is not None and thread not in ('', '-'):
                        driver[thread_key] = stamp, dict(ref, pid_tid=thread, ret=err[1], errno=err[2], cmd=err[3])
                if failed and 'failed to import target jetty' in lower:
                    events.setdefault('jetty_import', [ref])
                    prev = driver.get(thread_key)
                    stamp = _time(ts)
                    if prev and stamp is not None and 0 <= stamp - prev[0] <= 1 and prev[1]['line'] < number:
                        events.setdefault('driver_import', [prev[1], dict(ref, pid_tid=thread)])
                    if name == 'kvcache.INFO.log' and source.startswith('urma_manager.cpp:') and msg.startswith('Failed to import target jetty'):
                        events['worker_import'][host] = ref
                if (name == 'kvcache.INFO.log' and source.startswith('urma_manager.cpp:') and '[URMA_WRITE_PHASE]' in msg
                        and 'status=code: [Urma wait for completion timed out]' in msg):
                    transfer = _transfer(msg)
                    if transfer and transfer[1] == host:
                        events['worker_wait'][transfer] = dict(ref, request=transfer[0], src=transfer[1], dst=transfer[2])
                if name == 'access.log' or name.startswith('ds_client_access_'):
                    _access(events, name != 'access.log', msg, ref)
    ordered = []
    for rows in peers.values():
        rows.sort(key=lambda r: r[0])
        ordered.append(([t for t, _ in rows], [ref for _, ref in rows]))
    results = []
    for traces in trace_groups:
        facts = _fault_witnesses(groups, traces, ordered, fallback)
        if urma_reconnect:
            facts['urma_reconnect'] = urma_reconnect
        if link_drop:
            facts['link_drop'] = link_drop
        if send_lane:
            facts['send_lane_burst'] = send_lane
        results.append(facts)
    return results


def apply(decision, facts):
    """Apply ordered refinements and retain both the incoming decision and its evidence."""
    before = label = decision['label']
    steps = []

    def record(rule, component):
        steps.append(dict(rule=rule, label=component, rows=facts[rule]))
        return component

    if label == 'Worker故障' and facts.get('driver_import'):
        label = record('driver_import', 'UDMA故障')
    if facts.get('two_client_deadlines'):
        label = record('two_client_deadlines', 'Worker故障')
    if label == 'Worker故障':
        if facts.get('jetty_import') and not facts.get('driver_import'):
            label = record('jetty_import', 'URMA故障')
            if facts.get('mixed_urma_stages'):
                label = record('mixed_urma_stages', 'Worker故障')
        elif facts.get('tcp_fallback_ok'):
            label = record('tcp_fallback_ok', '容器故障')
            if facts.get('replica_get_recovery'):
                label = record('replica_get_recovery', 'Worker故障')
    # Deterministic capture-wide signature refinements, applied last so they win
    # over the symptom-level rules above. Both are gated on signatures that do not
    # co-occur with the hardware cases in the reference sets.
    base = decision.get('classifier_label') or before
    if (base == 'Worker故障' and len(facts.get('urma_reconnect') or ()) >= 5
            and not facts.get('link_drop')):
        label = record('urma_reconnect', 'URMA故障')
    if len(facts.get('send_lane_burst') or ()) >= 50:
        label = record('send_lane_burst', 'UDMA故障')
    if steps:
        decision['software_selection'] = dict(previous_label=before, previous_method=decision.get('override_method') or decision['method'],
                                              steps=steps)
        decision.setdefault('classifier_label', before)
        decision.update(label=label, override_method=steps[-1]['rule'])
