import gzip
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import skill_runtime
import software_evidence as software


class SoftwareEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, path, rows):
        path = self.root / path
        opener = gzip.open if path.suffix == '.gz' else open
        with opener(path, 'wt') as f:
            for second, trace, host, message in rows:
                f.write(f'2026-12-01T09:00:{second}|E|urma_manager.cpp:20|{host}|2:3|{trace}|C|{message}\n')

    def decision(self, facts, label='Worker故障'):
        decision = dict(method='all_context_classifier', label=label)
        software.apply(decision, facts)
        return decision

    def post(self, dst, ret=1):
        return ('1004|DS_KV_CLIENT_SET|us|8|params|[URMA_WRITE]: [urma_request_id:1] '
                f'call urma_post_jetty_send_wr failed, ret: {ret}, '
                f'urmaSrcAddress=10.0.0.1:0, urmaDstAddress=10.0.0.{dst}:1')

    def test_post_needs_distinct_anchored_peers_same_client_code_and_window(self):
        host = '10.0.0.1'
        self.write('ds_client_access_x.log.gz', [
            ('01', 'A', host, self.post(2)), ('11', 'B', host, self.post(3)),
            ('03', 'C', host, self.post(2)), ('03', 'D', host, self.post(3, 2)),
            ('03', 'E', host, self.post(3, 0)), ('03', 'F', '10.0.0.4', self.post(3)),
            ('11.001', 'G', host, self.post(3)), ('03', 'H', host, self.post(3).replace('SET', 'GET')),
        ])
        groups = [{'A', t} for t in 'ABCDEFGH']
        results = software.scan(self.root, groups)
        self.assertEqual([i for i, facts in enumerate(results) if 'urma_post_api' in facts], [1])
        decision = self.decision(results[1], '硬件故障')
        self.assertEqual((decision['label'], decision['override_method']), ('URMA故障', 'urma_post_api'))
        self.assertEqual(self.decision({**results[1], 'send_lane_burst': [{}]*50})['label'], 'UDMA故障')

    def test_bond_import_uses_event_time_and_same_destination(self):
        self.write('ds_client_access_x.log', [('06', 'A', '10.0.0.1', self.post(2)),
                                               ('06', 'B', '10.0.0.1', self.post(3))])
        self.write('kvcache.INFO.log', [
            ('02', 'C', '10.0.0.2', 'Failed to import target jetty'),
            ('01', 'C', '10.0.0.2', 'bondp_import_jetty:1 [liburma]Failed to init target active indices'),
        ])
        valid, wrong, split = software.scan(self.root, [{'A', 'C'}, {'B', 'C'}, {'A'}])
        self.assertEqual(self.decision(valid, '容器故障')['label'], 'UDMA故障')
        self.assertEqual([r['line'] for r in valid['bond_import_and_post']], [2, 1, 1])
        self.assertNotIn('bond_import_and_post', wrong)
        self.assertNotIn('bond_import_and_post', split)

    def test_completion_requires_worker_and_client_on_same_transfer(self):
        message = ('Polling failed with an error, urma_request_id:9, urmaSrcAddress=10.0.0.1:1, '
                   'urmaDstAddress=10.0.0.2:0, cqeStatus=9')
        self.write('kvcache.INFO.log', [('01', t, '10.0.0.1', '[URMA_COMPLETION_FAILED] ' + message)
                                       for t in 'AB'])
        get = '1004|DS_KV_CLIENT_GET|us|0|params|' + message
        self.write('ds_client_access_x.log', [('01', 'A', '10.0.0.2', get),
                                              ('01', 'B', '10.0.0.2', get.replace('id:9', 'id:8'))])
        a, b = software.scan(self.root, [{'A'}, {'B'}])
        self.assertEqual(self.decision(a, '硬件故障')['transport_evidence']['rule'], 'ub_completion')
        self.assertNotIn('transport_evidence', self.decision(b, '硬件故障'))
        self.assertNotIn('transport_evidence', self.decision(a))

    def test_rpc_requires_timeout_and_peer_failure_in_same_cluster(self):
        prefix = '39|DS_KV_CLIENT_SET|us|0|params|[brpc errno='
        self.write('ds_client_access_x.log', [('01', 'A', 'sdk', prefix + '112]'),
                                              ('02', 'B', 'sdk', prefix + '1008]')])
        pair, single = software.scan(self.root, [{'A', 'B'}, {'A'}])
        for facts, cluster, expected in [(pair, 'C', True), (pair, 'other', False), (single, 'C', False)]:
            decision = dict(method='all_context_classifier', label='硬件故障',
                            peer_activity=dict(support='hard_rpc', cluster=cluster))
            software.apply(decision, facts)
            self.assertEqual('transport_evidence' in decision, expected)

    def test_driver_pair_window_and_fault_scope_from_gzip(self):
        err = 'urma_tlv_ioctl ioctl failed, ret=-1, errno=5, cmd=4'
        jetty = 'Failed to import target jetty'
        self.write('kvcache.INFO.log.gz', [('01', 'A', 'h', err), ('02', 'A', 'h', jetty),
                                          ('01', 'B', 'h', err), ('02.001', 'B', 'h', jetty)])
        a, b, c = software.scan(self.root, [{'A'}, {'B'}, {'C'}])
        self.assertEqual(self.decision(a)['label'], 'UDMA故障')
        self.assertEqual([r['line'] for r in a['driver_import']], [1, 2])
        self.assertEqual(self.decision(b)['label'], 'URMA故障')
        self.assertFalse(c)

    def test_deadlines_require_separate_hosts_and_traces_and_anchor(self):
        msg = 'Create still failed for worker 10.0.0.3:5: code: [RPC deadline exceeded]'
        self.write('ds_client_INFO.log', [('01', 'A', 'h1', msg), ('02', 'B', 'h1', msg),
                                         ('06', 'B', 'h2', msg), ('12', 'C', 'h3', msg)])
        a, c = software.scan(self.root, [{'A'}, {'C'}])
        self.assertEqual(self.decision(a, '硬件故障')['label'], 'Worker故障')
        self.assertFalse(c)

    def test_replica_byte_match_and_case_wide_tcp_fallback(self):
        def ok(op, size):
            return f'0|{op}|us|{size}|Object_key: obj'
        self.write('kvcache.INFO.log', [('01', 'unrelated', 'w', 'fallback to TCP code: [OK]')])
        self.write('access.log', [('01', t, 'w1', '2005|DS_POSIX_REMOTE_GET|us|0|Object_key: obj')
                                  for t in ('A', 'B')] +
                                 [('02', t, 'w2', ok('DS_POSIX_GET', 24)) for t in ('A', 'B')])
        self.write('ds_client_access_y.log', [('03', 'A', 'sdk', ok('DS_KV_CLIENT_GET', 24)),
                                             ('03', 'B', 'sdk', ok('DS_KV_CLIENT_GET', 23))])
        a, b = software.scan(self.root, [{'A'}, {'B'}])
        self.assertEqual(self.decision(a)['override_method'], 'replica_get_recovery')
        self.assertEqual(self.decision(b)['label'], '容器故障')
        self.assertNotIn('software_selection', self.decision(a, '容器故障'))

    def test_create_then_timeout_requires_same_object_bytes_worker_and_route(self):
        self.write('access.log', [
            ('01', t, '10.0.0.' + h, f'0|DS_POSIX_CREATE|us|{size}|Object_key: {obj}')
            for t, h, size, obj in [('A','2',8,'a'), ('B','2',7,'b'), ('C','3',8,'c'),
                                    ('D','2',8,'other'), ('E','3',8,'e')]])
        self.write('ds_client_access_x.log', [
            ('02', t, '10.0.0.1', f'1010|DS_KV_CLIENT_SET|us|8|Object_key: {t.lower()}|'
             f'[URMA_WAIT_TIMEOUT] [urma_request_id:10] urmaSrcAddress=10.0.0.1:0 urmaDstAddress=10.0.0.{h}:1')
            for t, h in [('A','2'), ('B','2'), ('C','2'), ('D','2'), ('E','3')]])
        outcomes = software.scan(self.root, [set(t) for t in ('A','B','C','D','AE','AB')])
        self.assertEqual([bool(f.get('create_then_set_timeout')) for f in outcomes],
                         [True, False, False, False, False, False])

    def test_remote_get_requires_repeated_misses_and_full_recovery_on_other_replica(self):
        misses, reads, clients = [], [], []
        for trace, obj, host, size, time in [('A','x','w2',8,'01'), ('B','y','w2',8,'02'),
                                             ('C','x','w2',8,'03'), ('D','z','w1',8,'04'),
                                             ('E','z','w2',7,'05')]:
            misses.append((time, trace, 'w1', f'2005|DS_POSIX_REMOTE_GET|us|0|Object_key: {obj}'))
            reads.append((time, trace, host, f'0|DS_POSIX_REMOTE_GET|us|{size}|Object_key: {obj}'))
            clients.append((time, trace, 'sdk', f'0|DS_KV_CLIENT_GET|us|8|Object_key: [{obj}]'))
        self.write('access.log', misses + reads)
        self.write('ds_client_access_y.log', clients)
        groups = [set(t) for t in ('AB', 'A', 'AC', 'AD', 'AE')]
        results = software.scan(self.root, groups)
        self.assertEqual([len(f.get('remote_replica_recovery', [])) for f in results], [6, 0, 0, 0, 0])
        self.assertNotIn('replica_get_recovery', results[0])

    def test_mixed_stages_require_two_fault_anchors_and_matching_request(self):
        route = '[urma_request_id:10] urmaSrcAddress=10.0.0.1:11 urmaDstAddress=10.0.0.2:22'
        wait = '[URMA_WRITE_PHASE] status=code: [Urma wait for completion timed out] ' + route
        terminal = '1010|DS_KV_CLIENT_GET|us|0|params|error\n[URMA_WAIT_TIMEOUT] '
        self.write('kvcache.INFO.log', [('01', 'A', '10.0.0.1', 'Failed to import target jetty'),
                                       ('01', 'B', '10.0.0.1', wait), ('01', 'C', '10.0.0.1', wait)])
        self.write('ds_client_access_y.log', [('02', 'A', 'sdk', '1010|DS_KV_CLIENT_GET|us|0|params'),
                                             ('02', 'B', 'sdk', terminal + route),
                                             ('02', 'C', 'sdk', terminal + route.replace('id:10', 'id:11'))])
        mixed, split, mismatch = software.scan(self.root, [{'A', 'B'}, {'A'}, {'A', 'C'}])
        self.assertEqual(self.decision(mixed)['override_method'], 'mixed_urma_stages')
        self.assertEqual(self.decision(split)['label'], 'URMA故障')
        self.assertEqual(self.decision(mismatch)['label'], 'URMA故障')
        self.assertNotIn('software_selection', self.decision(mixed, 'URMA故障'))

    def test_reconnect_signature_selects_urma_when_worker_labelled(self):
        keep = 'Urma needs to reconnet. No existing connection requires creation.'
        self.write('kvcache.INFO.log', [('0%d' % (i % 10), 'unrelated', 'h', keep) for i in range(6)])
        a, = software.scan(self.root, [{'Z'}])
        self.assertEqual(self.decision(a)['label'], 'URMA故障')
        self.assertEqual(self.decision(a)['override_method'], 'urma_reconnect')

    def test_reconnect_rule_abstains_when_existing_link_dropped(self):
        keep = 'No existing connection requires creation.'
        drop = 'Urma connect has disconnected and needs to be reconnected!'
        self.write('kvcache.INFO.log',
                   [('0%d' % (i % 10), 'unrelated', 'h', keep) for i in range(6)]
                   + [('09', 'unrelated', 'h', drop)])
        b, = software.scan(self.root, [{'Z'}])
        self.assertNotEqual(self.decision(b)['label'], 'URMA故障')

    def test_send_lane_burst_selects_udma(self):
        msg = '[URMA_SEND_LANE_FORCE_RELEASE] send lane forced release'
        self.write('kvcache.INFO.log', [('0%d' % (i % 10), 'unrelated', 'h', msg) for i in range(50)])
        a, = software.scan(self.root, [{'Z'}])
        self.assertEqual(self.decision(a)['label'], 'UDMA故障')
        self.assertEqual(self.decision(a)['override_method'], 'send_lane_burst')
