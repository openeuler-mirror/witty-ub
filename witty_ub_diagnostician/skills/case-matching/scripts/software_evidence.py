"""Correlate KVCache records for software component selection after classifier voting."""
from bisect import bisect_left
from collections import defaultdict
from datetime import datetime, timezone
import gzip
from itertools import combinations
from pathlib import Path
import re

DRIVER = re.compile(r'\burma_tlv_ioctl\b.*?ioctl failed,\s*ret=(-?\d+),\s*errno=(\d+),\s*cmd=(\d+)', re.I)
CREATE = re.compile(r'Create still failed for worker ([\d.]+:\d+):\s*code:\s*\[RPC deadline exceeded\]', re.I)
OBJECT = re.compile(r'\bObject_key:\s*\[?([^,\]\s}]+)')
REQUEST = re.compile(r'\[urma_request_id:(\d+)\]', re.I)
SOURCE = re.compile(r'\burmaSrcAddress=([\d.]+):')
DEST = re.compile(r'\burmaDstAddress=([\d.]+):')
POST = re.compile(r'\bcall urma_post_jetty_send_wr failed,\s*ret:\s*(-?\d+)\b')
CQE = re.compile(r'\burma_request_id:(\d+),.*?\bcqeStatus=(\d+)\b')
BRPC = re.compile(r'\[brpc errno=(\d+)\b')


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


def _completion(message):
    error = CQE.search(message)
    src, dst = SOURCE.search(message), DEST.search(message)
    if error and error[2] != '0' and src and dst and src[1] != dst[1]:
        return error[1], src[1], dst[1], error[2]


def _access(events, client, message, ref):
    fields = [s.strip() for s in message.split('|', 5)]
    if len(fields) < 5:
        return
    status, op, _, size, params = fields[:5]
    obj = OBJECT.search(params)
    if client and op in ('DS_KV_CLIENT_GET', 'DS_KV_CLIENT_SET') and status not in ('', '0'):
        events['client_failure'].setdefault(op, ref)
        detail = fields[5] if len(fields) == 6 else ''
        if status == '1010' and '[URMA_WAIT_TIMEOUT]' in detail:
            transfer = _transfer(detail)
            if transfer:
                events['client_wait'][op, transfer] = ref
                request, src, dst = transfer
                if (op == 'DS_KV_CLIENT_SET' and src == ref['host'] and dst != src
                        and obj and size.isdecimal() and int(size) > 0):
                    events['set_wait'][obj[1], int(size), dst] = dict(ref, request=request, dst=dst)
        if status == '1004' and '[URMA_WRITE]' in detail:
            error, transfer = POST.search(detail), _transfer(detail)
            if error and int(error[1]) and transfer and transfer[1] != transfer[2]:
                request, src, dst = transfer
                if ref['host'] == (src if op == 'DS_KV_CLIENT_SET' else dst):
                    events['post_failure'][op] = dict(ref, request=request, src=src, dst=dst, ret=error[1])
        if status == '1004' and op == 'DS_KV_CLIENT_GET' and 'Polling failed with an error' in detail:
            key = _completion(detail)
            if key and key[2] == ref['host']:
                events['client_cqe'][key] = dict(ref, request=key[0], cqe_status=key[3])
        rpc = BRPC.search(detail)
        if rpc:
            events['rpc'][ref['host']] = dict(ref, errno=rpc[1])
    if not obj or not size.isdecimal():
        return
    if not client and op == 'DS_POSIX_REMOTE_GET' and status == '2005':
        events['miss'][obj[1], ref['host']] = ref
    elif status == '0' and int(size) > 0:
        if client and op == 'DS_KV_CLIENT_GET':
            events['client_ok'][obj[1], int(size)] = ref
        elif not client and op == 'DS_POSIX_GET':
            events['local_ok'][obj[1], int(size), ref['host']] = ref
        elif not client and op == 'DS_POSIX_REMOTE_GET':
            events['remote_ok'][obj[1], int(size), ref['host']] = ref
        elif not client and op == 'DS_POSIX_CREATE':
            events['create_ok'][obj[1], int(size), ref['host']] = ref


def _transport_witnesses(groups, traces):
    result = {}
    posts, receives = defaultdict(list), defaultdict(list)
    waits, rpc, imports = defaultdict(list), defaultdict(list), defaultdict(list)
    for (cluster, trace), events in groups.items():
        if trace not in traces:
            continue
        for host, rows in events.get('bond_import', {}).items():
            imports[cluster, host].append(rows)
        for op, row in events.get('post_failure', {}).items():
            index = posts if op == 'DS_KV_CLIENT_SET' else receives
            index[cluster, row['host'], row['ret']].append(row)
        for key, client in events.get('client_cqe', {}).items():
            worker = events.get('worker_cqe', {}).get(key)
            if worker:
                result.setdefault('ub_completion', [worker, client])
        for (op, (_, src, dst)), row in events.get('client_wait', {}).items():
            sending = op == 'DS_KV_CLIENT_SET'
            if row['host'] == (src if sending else dst) and src != dst:
                waits[cluster, dst if sending else src].append(dict(row, op=op))
        rpc[cluster].extend(events.get('rpc', {}).values())

    for (cluster, client, ret), rows in posts.items():
        for post in rows:
            for pair in imports[cluster, post['dst']]:
                if _near(post, pair[-1], 5):
                    result.setdefault('bond_import_and_post', pair + [post])
        for a, b in combinations(rows, 2):
            if a['dst'] != b['dst'] and _near(a, b, 10):
                result.setdefault('urma_post_api', [a, b])
                break
    for index, key, rule in ((receives, 'src', 'ub_receive'), (waits, 'op', 'ub_bidirectional_wait')):
        for rows in index.values():
            for a, b in combinations(rows, 2):
                if a[key] != b[key] and _near(a, b, 10):
                    result.setdefault(rule, [a, b])
                    break
    for rows in rpc.values():
        for a, b in combinations(rows, 2):
            codes = {a['errno'], b['errno']}
            if '112' in codes and codes & {'110', '1008'} and _near(a, b, 60):
                result.setdefault('rpc_peer_failure', {})[a['cluster']] = [a, b]
                break
    return result


def _near(a, b, seconds):
    first, second = _time(a['time']), _time(b['time'])
    return a['trace_id'] != b['trace_id'] and None not in (first, second) and abs(first - second) <= seconds


def _fault_witnesses(groups, traces, peers, fallback):
    result = {'tcp_fallback_ok': [fallback]} if fallback else {}
    result.update(_transport_witnesses(groups, traces))
    imports = defaultdict(dict)
    waits = defaultdict(dict)
    recoveries = defaultdict(list)
    failures, paired = set(), set()
    routes = set()
    for (cluster, trace), events in groups.items():
        if trace not in traces:
            continue
        if events['client_failure']:
            failures.add((cluster, trace))
        for key, client in events['set_wait'].items():
            create = events['create_ok'].get(key)
            if create and set(events['client_failure']) == {'DS_KV_CLIENT_SET'}:
                routes.add((cluster, client['host'], create['host']))
                paired.add((cluster, trace))
                result.setdefault('create_then_set_timeout', []).extend([create, client])
        for (obj, size, host), worker in events['remote_ok'].items():
            client = events['client_ok'].get((obj, size))
            if not client:
                continue
            for (key, peer), miss in events['miss'].items():
                if key == obj and peer != host:
                    recoveries[cluster, peer].append((obj, [miss, worker, client]))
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
    if len(routes) != 1 or failures != paired:
        result.pop('create_then_set_timeout', None)
    for recovered in recoveries.values():
        for (obj, a), (other, b) in combinations(recovered, 2):
            if obj != other and _near(a[0], b[0], 60):
                result.setdefault('remote_replica_recovery', a + b)
                break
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
    send_wr_fail = []
    urma_write = []
    if log_dir is None:
        return [{} for _ in trace_groups]
    root = Path(log_dir)
    for path in sorted(p for p in root.rglob('*') if p.is_file() and p.name.endswith(('.log', '.log.gz'))):
        relative = str(path.relative_to(root))
        name = path.name.removesuffix('.gz')
        driver = {}
        bond, jetty = {}, {}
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
                if 'post_jetty_send_wr fail' in lower and len(send_wr_fail) < 60:
                    send_wr_fail.append(ref)
                if 'urma_write' in lower and len(urma_write) < 60:
                    urma_write.append(ref)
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
                worker = name == 'kvcache.INFO.log' and source.startswith('urma_manager.cpp:')
                if failed and worker and '[URMA_COMPLETION_FAILED]' in msg:
                    key = _completion(msg)
                    if key and key[1] == host:
                        events['worker_cqe'][key] = dict(ref, request=key[0], cqe_status=key[3])
                if (failed and worker and thread not in ('', '-') and 'bondp_import_jetty:' in msg
                        and '[liburma]Failed to init target active indices' in msg):
                    bond[thread_key] = _time(ts), dict(ref, pid_tid=thread)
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
                    if worker and msg.startswith('Failed to import target jetty'):
                        events['worker_import'][host] = ref
                        if stamp is not None:
                            jetty[thread_key] = stamp, dict(ref, pid_tid=thread)
                if (name == 'kvcache.INFO.log' and source.startswith('urma_manager.cpp:') and '[URMA_WRITE_PHASE]' in msg
                        and 'status=code: [Urma wait for completion timed out]' in msg):
                    transfer = _transfer(msg)
                    if transfer and transfer[1] == host:
                        events['worker_wait'][transfer] = dict(ref, request=transfer[0], src=transfer[1], dst=transfer[2])
                if name == 'access.log' or name.startswith('ds_client_access_'):
                    _access(events, name != 'access.log', msg, ref)
        # Worker logs may be flushed out of order. Compare event timestamps.
        for key, (init, row) in bond.items():
            if init is not None and key in jetty and 0 <= jetty[key][0] - init <= 1:
                cluster, trace, host, _ = key
                groups[cluster, trace]['bond_import'][host] = [row, jetty[key][1]]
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
        if send_wr_fail:
            facts['send_wr_fail'] = send_wr_fail
        if urma_write:
            facts['urma_write'] = urma_write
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
    # Prefer correlated failures to generic connection and fallback symptoms.
    base = decision.get('classifier_label') or before
    if (base == 'Worker故障' and len(facts.get('urma_reconnect') or ()) >= 5
            and not facts.get('link_drop')):
        label = record('urma_reconnect', 'URMA故障')
    if facts.get('bond_import_and_post') and label in ('容器故障', 'Worker故障', 'URMA故障', '硬件故障'):
        label = record('bond_import_and_post', 'UDMA故障')
    elif (facts.get('urma_post_api') and not facts.get('jetty_import')
          and label in ('硬件故障', 'Worker故障', 'URMA故障')):
        label = record('urma_post_api', 'URMA故障')
    if len(facts.get('send_lane_burst') or ()) >= 50:
        label = record('send_lane_burst', 'UDMA故障')
    # A post-jetty send failure accompanied by URMA_WRITE traces and no jetty
    # import marks a data-channel API fault. The hardware cases that share the
    # same send-failure line also emit SEND_LANE_FORCE_RELEASE (lane teardown),
    # so require its complete absence to avoid overriding them.
    if (facts.get('send_wr_fail') and facts.get('urma_write')
            and not facts.get('jetty_import') and not facts.get('send_lane_burst')
            and not facts.get('urma_post_api')):
        label = record('send_wr_fail', 'URMA故障')
    if label == '硬件故障':
        ub = next((rule for rule in ('ub_completion', 'ub_receive', 'ub_bidirectional_wait') if facts.get(rule)), None)
        peer = decision.get('peer_activity') or {}
        rpc = (facts.get('rpc_peer_failure') or {}).get(peer.get('cluster'))
        if ub and not facts.get('rpc_peer_failure'):
            decision['transport_evidence'] = dict(rule=ub, rows=facts[ub])
        elif rpc and not ub and peer.get('support') == 'hard_rpc':
            decision['transport_evidence'] = dict(rule='rpc_peer_failure', rows=rpc)
    if steps:
        decision['software_selection'] = dict(previous_label=before, previous_method=decision.get('override_method') or decision['method'],
                                              steps=steps)
        decision.setdefault('classifier_label', before)
        decision.update(label=label, override_method=steps[-1]['rule'])
