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
