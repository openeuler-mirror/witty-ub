import contextlib
import copy
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import skill_runtime
from skill_runtime import SCRIPTS
sys.path.insert(0,str(SCRIPTS.parents[1]/'diagnostic-report-generation/scripts'))
import default_matching as engine
import cosine_matching
import generate_report
import match_cases
import mined_log_features_v2 as extraction
import render_report
from test_fixed_policy import inputs
from test_render_report_cli import report_data

SIGNAL='client_sdk|access_recorder.cpp|general|totalus|us|mean'
KEY='mined2:numeric_units:'+SIGNAL
HARDWARE_CLASSIFICATION = {'domain': '硬件', 'component': '硬件故障', 'type': '网卡故障-时延高'}


def fixtures():
    profile,structured,raw,_=inputs()
    context=engine.unknown_context();context['provenance']['source']='log_message_columns'
    context['families']['numeric_units']={SIGNAL:1.}
    classes=list(engine.feature_vectors.LABELS)
    model={'schema_version':'label-reranker-v1','kind':'logistic','view':'numeric_units',
        'feature_names':[KEY],'classes':classes,'coefficients':[[2.] if x=='硬件故障' else [0.] for x in classes],
        'intercept':[0.]*5,'metadata':{'feature_version':extraction.VERSION,'model_id':'test-numeric'}}
    bank={'schema_version':cosine_matching.VERSION,'feature_version':extraction.VERSION,'sources':[
        {'source_id':'history','identity':[],'vector':{KEY:1.,'query:legacy:operation:GET':1.}}],
        'cases':[{'id':'h1','source_id':'history','label':'Worker故障'}]}
    return profile,structured,raw,context,model,bank


class DefaultPolicyTests(unittest.TestCase):
    def test_packaged_bank_during_first_import(self):
        for state in [{'status': 'importing', 'confirmed_case_count': 42},
                      {'status': 'idle', 'confirmed_case_count': 0}]:
            with self.subTest(state=state), \
                    patch.object(match_cases, '_http_json', return_value={'result': state}), \
                    patch.object(match_cases, 'fetch_report_cases') as fetch:
                candidates, labels, packaged = generate_report._report_cases(
                    None, 'http://backend', engine.ASSETS)
                self.assertTrue(packaged)
                self.assertEqual(len(candidates), 577)
                self.assertEqual(len({c['source_id'] for c in candidates}), 537)
                self.assertTrue(all(c['status'] == 'confirmed' and c['verification_closed']
                                    and c['second_level_label'] for c in labels))
                fetch.assert_not_called()

    def test_reimported_case_ids_resolve_full_vectors_by_report(self):
        bank = engine.asset('cosine_bank', engine.ASSETS)
        case = bank['cases'][0]
        source = next(s for s in bank['sources'] if s['source_id'] == case['source_id'])
        live = dict(case, id='new-database-id')
        rows, coverage = cosine_matching.rank(source['vector'], bank, [live])
        self.assertEqual(rows[0]['case_id'], live['id'])
        self.assertAlmostEqual(rows[0]['score_norm'], 1.)
        self.assertEqual(coverage['known_query_features'], sum(bool(v) for v in source['vector'].values()))
        self.assertFalse(cosine_matching.rank(source['vector'], bank, [live], [case['source_id']])[0])

    def test_bootstrap_report_uses_snapshot_labels_without_database_links(self):
        q, s, r, c, model, bank = fixtures()
        bank['cases'][0].update(label='硬件故障', status='confirmed', verification_closed=True,
                                second_level_label=HARDWARE_CLASSIFICATION['type'])
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(engine.model_registry, 'active_directory', return_value=None), \
                patch.object(match_cases, 'initial_import', return_value=True), \
                patch.object(engine, 'asset', return_value=bank), \
                patch.object(engine, 'observe', return_value=(q, s, r, c)):
            result = generate_report.label_report(report_data(), work_dir=tmp, api_base='http://backend',
                                                  classifier_model=model)
        fault = result['faults'][0]
        self.assertEqual(fault['label_matching']['feature_usage']['case_source'], 'packaged_snapshot')
        self.assertEqual(fault['conclusion']['type'], HARDWARE_CLASSIFICATION['type'])
        self.assertEqual(fault['knowledge_matches'], [])
        self.assertEqual(fault['label_matching']['knowledge_case_ids'], [])

    def test_published_and_explicit_cases_take_precedence(self):
        live = [{'status': 'confirmed', 'verification_closed': True, 'id': 'live'}]
        with patch.object(match_cases, 'initial_import') as status, \
                patch.object(match_cases, 'fetch_report_cases', return_value=live) as fetch:
            self.assertEqual(generate_report._report_cases(None, 'http://backend', Path('/active')),
                             (live, live, False))
            self.assertEqual(generate_report._report_cases([], 'http://backend', engine.ASSETS),
                             ([], [], False))
            status.assert_not_called()
            fetch.assert_called_once()

    def test_parallel_observations_match_serial_including_provenance(self):
        data = report_data()
        with tempfile.TemporaryDirectory() as tmp:
            logs = Path(tmp)
            row = '2026-11-18T00:00:00 | I | access_recorder.cpp:12 | host | 1:2 | trace | cluster | totalUs=1000\n'
            (logs / 'ds_client.log').write_text(row)
            with gzip.open(logs / 'worker.log.gz', 'wt') as stream:
                stream.write(row.replace('| I |', '| E |').replace('totalUs=1000', 'timeout=20ms'))
            expected = engine.observe(data, logs)
            with patch.object(extraction, 'scan', side_effect=AssertionError('unexpected serial scan')):
                self.assertEqual(engine.observe(data, logs, parallel=True), expected)
            with patch.object(engine, 'ProcessPoolExecutor', side_effect=PermissionError):
                self.assertEqual(engine.observe(data, logs, parallel=True), expected)

    def test_parallel_observations_reject_different_log_contents(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs = Path(tmp)
            path = logs / 'worker.log'
            path.write_text('original\n')
            original = extraction.v1.scan(logs)
            path.write_text('updated\n')
            with patch.object(engine, 'ProcessPoolExecutor') as pool:
                worker = pool.return_value.__enter__.return_value
                worker.submit.return_value.result.return_value = original
                with self.assertRaisesRegex(ValueError, 'Log files changed'):
                    engine.observe(report_data(), logs, parallel=True)

    def test_peer_success_requires_target_cluster_distinct_trace_and_time_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            def row(time, ip, trace, cluster, message):
                return f'2026-12-01 00:00:{time}|I|worker|{ip}|pid|{trace}|{cluster}|{message}\n'
            failure = row('10', '10.0.0.1', 'failed', 'cluster', 'Not connected to 10.0.0.2:42')
            (path/'worker.log').write_text(failure)
            invalid = [
                ('15.001', '10.0.0.2', 'ok', 'cluster', '0'),
                ('09', '10.0.0.2', 'ok', 'cluster', '0'),
                ('12', '10.0.0.1', 'ok', 'cluster', '0'),
                ('12', '10.0.0.2', 'failed', 'cluster', '0'),
                ('12', '10.0.0.2', '-', 'cluster', '0'),
                ('12', '10.0.0.2', 'ok', 'other', '0'),
                ('12', '10.0.0.2', 'ok', 'cluster', '1'),
            ]
            (path/'access.log').write_text(''.join(row(*r) for r in invalid))
            groups = [['failed'], ['ok'], []]
            self.assertEqual(engine.peer_activity.scan(path, groups), (None, [None]*3))
            with gzip.open(path/'access.log.gz', 'wt') as out:
                out.write(row('15', '10.0.0.2', 'ok', 'cluster', '0'))
            report, faults = engine.peer_activity.scan(path, groups)
            self.assertTrue(engine.peer_activity.valid_witness(report))
            self.assertEqual(report['support'], 'hard_rpc')
            self.assertEqual(report['delay_ms'], 5000)
            self.assertEqual(report['success_trace_id'], 'ok')
            self.assertEqual(faults, [report, None, None])

    def test_reconnect_needs_a_second_target_and_trace_from_same_worker_in_scope(self):
        def row(time, host, pid, trace, cluster, message):
            return f'2026-12-01T00:00:{time}|W|worker|{host}|{pid}|{trace}|{cluster}|{message}\n'

        def reconnect(time='15', host='10.0.0.1', pid='41:99', trace='second', cluster='c', dst='10.0.0.3'):
            return row(time, host, pid, trace, cluster,
                       f'TryReconnectRemoteWorker triggered, remoteAddress={dst}:42')

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path/'access.log').write_text(row('11', '10.0.0.2', '7:8', 'ok', 'c', '0'))
            groups = [['first'], ['second'], ['first', 'second']]
            def scan(second, first_pid='41:1'):
                first = reconnect(time='10', trace='first', dst='10.0.0.2', pid=first_pid)
                (path/'worker.log').write_text(first + second)
                return engine.peer_activity.scan(path, groups)

            for invalid in ('', reconnect(time='15.001'), reconnect(time='04.999'),
                            reconnect(dst='10.0.0.2'), reconnect(trace='first'),
                            reconnect(cluster='other'), reconnect(host='10.0.0.4'), reconnect(pid='42:1')):
                with self.subTest(second=invalid):
                    self.assertEqual(scan(invalid), (None, [None]*3))
            self.assertEqual(scan(reconnect(pid='-'), first_pid='-'), (None, [None]*3))
            for time, offset in [('05', -5000), ('15', 5000)]:
                report, faults = scan(reconnect(time=time))
                self.assertEqual(faults, [None, None, report])
                self.assertTrue(engine.peer_activity.valid_witness(report))
                self.assertEqual(report['support'], 'two_reconnect_targets')
                self.assertEqual((report['src_pid'], report['second_dst'], report['second_error_trace_id'],
                                  report['reconnect_offset_ms']), ('41', '10.0.0.3', 'second', offset))
                self.assertFalse(engine.peer_activity.valid_witness({**report, 'second_dst': report['dst']}))

    def test_retry_pair_requires_matching_remote_reads_at_both_targets(self):
        def row(second, host, trace, msg):
            return f'2026-12-01T00:00:{second}|I|worker|10.0.0.{host}|42:9|{trace}|cluster|{msg}\n'
        def read(second, host, trace, key='k', code='0', size=8):
            return row(second, host, trace, f'{code}|DS_POSIX_REMOTE_MGET|100|{size}|{{Object_key:[{key}]}}|')

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path/'worker.log').write_text(
                row('10', 1, 'a', 'TryReconnectRemoteWorker triggered remoteAddress=10.0.0.2:42') +
                row('15', 1, 'b', 'TryReconnectRemoteWorker triggered remoteAddress=10.0.0.3:42'))
            prefix = read('20', 2, 'a', code='1006', size=0) + read('25', 2, 'a') + read('04', 3, 'b', code='1006')
            def scan(last):
                (path/'access.log').write_text(prefix + last)
                return engine.peer_activity.scan(path, [['a'], ['b'], ['a','b']])
            ranking = ['Worker故障', 'OS故障', '硬件故障']
            for last in ['', read('02', 3, 'b'), read('09.001', 3, 'b'), read('09', 3, 'b', size=0),
                         read('09', 3, 'b', key='other'), read('09', 3, 'x'), read('09', 4, 'b')]:
                with self.subTest(last=last):
                    self.assertIsNone(engine.peer_activity.select_override(ranking, scan(last)[0]))
            report, faults = scan(read('09', 3, 'b'))
            self.assertIsNone(faults[0])
            self.assertIsNone(faults[1])
            self.assertEqual(report, faults[2])
            method, proof = engine.peer_activity.select_override(ranking, report)
            self.assertEqual(method, 'two_target_retry_recovery')
            self.assertEqual([t['retry_delay_ms'] for t in proof['targets']], [5000, 5000])
            self.assertIsNone(engine.peer_activity.select_override(['Worker故障','OS故障','容器故障','硬件故障'], report))
            fourth = ['Worker故障', 'OS故障', 'SDK故障', '硬件故障']
            scores = dict(zip(fourth, [0.7, 0.102, 0.1, 0.098]))
            self.assertEqual(engine.peer_activity.select_override(fourth, report, scores)[0],
                             'retry_needs_template_vote')
            scores['硬件故障'] = 0.07
            self.assertIsNone(engine.peer_activity.select_override(fourth, report, scores))
            self.assertIsNone(engine.peer_activity.select_override(['OS故障','Worker故障','硬件故障'], report))
            proof['targets'][0]['returned_bytes'] = 0
            self.assertIsNone(engine.peer_activity.select_override(ranking, report))

    def test_peer_override_uses_weighted_worker_hardware_order_only(self):
        q, s, r, c, model, bank = fixtures()
        model['view'] = 'all_context_v2'
        model['metadata']['family_weights'] = engine.family_training.WEIGHTS.copy()
        model['coefficients'][model['classes'].index('Worker故障')] = [4.]
        def decision():
            return engine.match(q, None, s, r, c, model=model, references=bank)['decision']
        original = decision()
        self.assertEqual(original['label'], 'Worker故障')
        c['peer_activity'] = dict(cluster='c', src='10.0.0.1', dst='10.0.0.2',
                                  error_trace_id='failed', success_trace_id='ok', delay_ms=100)
        self.assertEqual(decision()['label'], 'Worker故障')  # Old sidecar lacks the error kind.
        c['peer_activity'].update(support='hard_rpc', rpc_error='RPC peer dead')
        with patch.dict(c, peer_activity={'delay_ms': 1}):
            self.assertEqual(decision()['label'], 'Worker故障')
        changed = decision()
        self.assertEqual((changed['classifier_label'], changed['label']), ('Worker故障', '硬件故障'))
        self.assertEqual(changed['override_method'], 'peer_activity_5s')
        self.assertEqual(changed['scores'], original['scores'])
        del model['metadata']['family_weights']
        self.assertEqual(decision()['label'], 'Worker故障')
        model['metadata']['family_weights'] = engine.family_training.WEIGHTS.copy()
        model['coefficients'][model['classes'].index('容器故障')] = [3.]
        self.assertEqual(decision()['label'], 'Worker故障')
        q['status_codes'] = ['9']
        self.assertEqual(decision()['method'], 'misoperation_rule')

    def test_software_evidence_refines_only_weighted_classifier_decisions(self):
        q, s, r, c, model, bank = fixtures()
        model['view'] = 'all_context_v2'
        model['coefficients'][model['classes'].index('Worker故障')] = [4.]
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / 'kvcache.INFO.log'
            log.write_text('2026-12-01T12:12:12 | W | urma_manager.cpp:2 | worker | 1:2 | t | cluster | Failed to import target jetty\n')
            c['software_evidence'], = engine.software_evidence.scan(tmp, [{'t'}])

        def match(**kwargs):
            return engine.match(q, None, s, r, c, model=model, references=bank, **kwargs)['decision']

        self.assertEqual(match()['label'], 'Worker故障')
        model['metadata']['family_weights'] = engine.family_training.WEIGHTS.copy()
        decision = match()
        self.assertEqual((decision['classifier_label'], decision['label']), ('Worker故障', 'URMA故障'))
        self.assertEqual(decision['software_selection']['steps'][0]['rows'][0]['line'], 1)
        self.assertNotIn('software_selection', match(allow_classifier=False))
        q['status_codes'] = ['9']
        self.assertEqual(match()['method'], 'misoperation_rule')

    def test_two_target_retry_os_review_requires_both_votes_in_the_same_scope(self):
        q, s, r, c, model, bank = fixtures()
        model['view'] = 'all_context_v2'
        model['metadata']['family_weights'] = engine.family_training.WEIGHTS.copy()
        model['coefficients'][model['classes'].index('Worker故障')] = [4.]
        c['families']['templates'] = {'remote_read': 1.}
        template = 'mined2:templates:remote_read'
        query = extraction.vector('all_context_v2', cosine_matching.observed_vector(q, s, r), c)
        retry = 'two_target_retry_recovery'
        pending = 'retry_needs_template_vote'
        for branch, full_label, template_label, expected_method in (
            (pending, 'OS故障', '硬件故障', 'two_target_retry_template_consensus'),
            (pending, 'OS故障', 'OS故障', None),
            (pending, '硬件故障', None, None),
            (retry, 'OS故障', 'OS故障', 'two_target_retry_os_consensus'),
            (retry, 'OS故障', '硬件故障', retry),
            (retry, 'OS故障', None, retry),
            (retry, '硬件故障', 'OS故障', retry),
            ('peer_activity_5s', 'OS故障', 'OS故障', 'peer_activity_5s'),
        ):
            with self.subTest(branch=branch, full=full_label, template=template_label):
                cases = [
                    dict(id='same-source', label='Worker故障', all_context_vector=query),
                    dict(id='same-identity', identity=['query'], label='Worker故障', all_context_vector=query),
                    dict(id='full', label=full_label, all_context_vector={k:v for k,v in query.items() if k != template}),
                ]
                if template_label:
                    cases.append(dict(id='template', label=template_label, all_context_vector={template:1.}))
                with patch.object(engine.peer_activity, 'select_override', return_value=(branch, {'support': branch})):
                    matched = engine.match(q, cases, s, r, c, model=model, references=bank,
                                           excluded_sources=['same-source'], query_identities=['query'], knowledge_cases=[])
                decision = matched['decision']
                self.assertEqual(matched['retrieval_decision']['label'], full_label)
                if expected_method is None:
                    self.assertEqual(decision['label'], 'Worker故障')
                    self.assertNotIn('override_method', decision)
                    self.assertEqual(decision['template_k4']['label'], template_label)
                    continue
                self.assertEqual(decision['classifier_label'], 'Worker故障')
                self.assertEqual(decision['peer_activity']['support'], branch)
                self.assertEqual(decision['override_method'], expected_method)
                self.assertEqual(decision['label'], 'OS故障' if expected_method == 'two_target_retry_os_consensus' else '硬件故障')
                if branch == pending or (branch == retry and full_label == 'OS故障'):
                    self.assertEqual(decision['template_k4']['label'], template_label)
                    self.assertEqual(decision['template_k4']['supporting_case_ids'], ['template'] if template_label else [])
                else:
                    self.assertNotIn('template_k4', decision)

    def test_hardware_review_requires_log_pair_and_confirming_template_margin(self):
        hw, container, os_label = '硬件故障', '容器故障', 'OS故障'
        def row(key, label, score, source=None):
            return dict(case_id=key, source_id=source or key, first_level_label=label, score_norm=score)
        def review(rule, full, templates, **extra):
            decision = dict(method='all_context_classifier', label=hw, scores={hw: .9, container: .1}, **extra)
            with patch.object(cosine_matching, 'rank', return_value=(templates, {})) as rank:
                engine._review_hardware(decision, {rule:[{}]}, cosine_matching.decide(full), full,
                                        {}, {}, [], {'excluded'}, ['identity'])
                if rank.called:
                    self.assertEqual(rank.call_args.args[-2:], ({'excluded'}, ['identity']))
                    self.assertEqual(rank.call_args.kwargs['key_prefixes'], ('mined2:templates:',))
            return decision['label']

        create, replica = 'create_then_set_timeout', 'remote_replica_recovery'
        full = [row('h', hw, .90), row('c', container, .85)]
        templates = [row('c', container, .90), row('h', hw, .81), row('b', container, .7)]
        self.assertEqual(review(create, full, templates), container)
        self.assertEqual(review('unrelated', full, templates), hw)
        self.assertEqual(review(create, full, []), hw)
        self.assertEqual(review(create, full, templates[:2] + [row('b', container, .7, 'c')]), hw)
        self.assertEqual(review(create, full, [row('other', container, .9)] + templates[1:]), hw)
        self.assertEqual(review(create, full, templates, transport_evidence={'rule':'ub_completion'}), hw)
        strong = [row('os', os_label, .5), row('h', hw, .4)]
        close = [row('os', os_label, .41), row('h', hw, .4)]
        self.assertEqual(review(replica, strong, strong), os_label)
        self.assertEqual(review(replica, close, strong), hw)
        self.assertEqual(review(replica, strong, close), hw)
        self.assertEqual(review(replica, strong, strong, override_method='two_target_retry_recovery'), hw)

    def test_transport_vote_excludes_related_sources_and_invalid_types(self):
        down, blip = 'ub端口故障-down', 'ub端口故障-闪断'
        cases = [dict(id=k, source_id=source, label='硬件故障', status='confirmed', second_level_label=t)
                 for k, source, t in [('a','1',blip), ('b','2',down), ('c','2',down), ('d','3',down)]]
        matched = dict(decision=dict(label='硬件故障', transport_evidence=dict(rule='ub_bidirectional_wait')),
                       knowledge_candidates=[dict(case_id=c['id'], score_norm=1.) for c in cases],
                       candidates=[])
        def suggest():
            return engine.suggest_second_level([], matched, cases, [down, blip], ['self'])
        self.assertEqual(suggest()['supporting_case_ids'], ['b', 'd'])
        for changes in [{'status':'pending'}, {'identity':['self']}, {'second_level_label':'unknown'}]:
            with self.subTest(changes=changes), patch.dict(cases[-1], changes):
                self.assertIsNone(suggest()['label'])
        matched['excluded_source_ids'] = ['3']
        self.assertIsNone(suggest()['label'])

    def test_generated_report_uses_final_label_for_live_knowledge_cases(self):
        q, s, r, c, model, bank = fixtures()
        data = report_data()
        fault = data["faults"][0]
        fault["knowledge_matches"] = [
            {"id": "UB-CASE-000001", "source": "diag_case_library", "match_logic": "旧案例"},
            {"id": "kvcache_access_022", "match_logic": "故障模式知识"},
        ]
        base = {"first_level_label": "硬件故障", "status": "confirmed",
                "status_codes": ["1004"], "operation": "GET"}
        rows = [
            {**base, "id": "wrong-label", "first_level_label": "Worker故障"},
            {**base, "id": "hardware", "verification_json": {"closed_loop": True}, "case_no": "UB-CASE-000002", "symptom_summary": "历史硬件现象",
             "second_level_label": HARDWARE_CLASSIFICATION['type']},
            {**base, "id": "draft", "status": "draft"},
            {**base, "id": "operation-only", "status_codes": []},
            {**base, "id": "same-report", "report_id": data["report"]["report_id"]},
        ]
        response = {"matches": [{"case": row} for row in rows], "total": len(rows)}

        def assets(kind, *args):
            return model if kind == "numeric_classifier" else bank

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(engine, "observe", return_value=(q, s, r, c)), \
                patch.object(engine, "asset", side_effect=assets), \
                patch.object(match_cases, "initial_import", return_value=False), \
                patch.object(match_cases, "_search_all", return_value=response) as search, \
                patch.dict(os.environ, {"WITTY_API_BASE": "http://case-service"}), \
                patch.object(render_report, "cleanup_old_reports",
                             return_value=render_report.CleanupOutcome([], {}, None)), \
                contextlib.redirect_stdout(io.StringIO()):
            root = Path(tmp)
            (root / "draft.json").write_text(json.dumps(data))
            self.assertEqual(generate_report.main([str(root / "draft.json"), str(root / "report.html")]), 0)
            search.assert_called_once_with("http://case-service", {
                "scope": "all", "include_status": ["confirmed"], "page_cnt": 100,
            }, 30)
            result = json.loads((root / "report.json").read_text())
            html = (root / "report.html").read_text()
            matches = json.loads((root / "report.matching/report.matches.json").read_text())

        self.assertEqual([row["case_id"] for row in matches["candidates"]], ["hardware"])
        self.assertEqual(matches["retrieval_decision"]["label"], "硬件故障")
        self.assertEqual(matches["decision"]["label"], "硬件故障")
        self.assertEqual([row["case_id"] for row in matches["knowledge_candidates"]], ["hardware"])
        fault = result["faults"][0]
        self.assertEqual([entry["id"] for entry in fault["knowledge_matches"]],
                         ["kvcache_access_022", "hardware"])
        case = fault["knowledge_matches"][1]
        self.assertEqual(case["domain"], fault["conclusion"]["domain"])
        self.assertIn("UB-CASE-000002", html)
        self.assertNotIn("UB-CASE-000001", html)
        case["domain"] = "软件"
        errors, _ = render_report.validate(result)
        self.assertTrue(any("历史案例的故障分类必须与所属故障的匹配结果一致" in error for error in errors))

    def test_case_and_catalog_fallback_cannot_override_the_model_component(self):
        q, s, r, c, model, bank = fixtures()
        data = report_data()
        fault = data['faults'][0]
        worker_classification = {'domain': '软件', 'component': 'Worker故障', 'type': 'Worker故障-进程退出'}
        fault['conclusion'].update(worker_classification)
        cases = [{'id': 'worker-match', 'label': 'Worker故障', 'status': 'confirmed',
                  'second_level_label': 'Worker故障-进程退出', 'profile': q,
                  'all_context_vector': {KEY: 1.}}]

        def assets(kind, *args):
            return model if kind == 'numeric_classifier' else bank

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(engine, 'observe', return_value=(q, s, r, c)), \
                patch.object(engine, 'asset', side_effect=assets):
            work_dir = Path(tmp)
            pending = generate_report.label_report(data, cases, work_dir=work_dir)['faults'][0]
            self.assertEqual(pending['conclusion']['component'], '硬件故障')
            self.assertIsNone(pending['conclusion']['type'])
            self.assertEqual(pending['label_matching']['fault_type_decision']['method'], 'unresolved')
            fault['classification_fallback'] = worker_classification
            with self.assertRaisesRegex(ValueError, '脚本选定的「硬件 → 硬件故障」'):
                generate_report.label_report(data, cases, work_dir=work_dir)
            fault['classification_fallback'] = HARDWARE_CLASSIFICATION
            result = generate_report.label_report(data, cases, work_dir=work_dir)

        fault = result['faults'][0]
        self.assertEqual(fault['label_matching']['decision']['label'], '硬件故障')
        self.assertEqual(fault['label_matching']['fault_type_decision']['method'], 'catalog_fallback')
        self.assertEqual(fault['label_matching']['fault_type_decision']['classification'], HARDWARE_CLASSIFICATION)
        self.assertEqual(fault['knowledge_matches'], [])
        self.assertEqual(render_report.validate(result)[0], [])

    def test_case_sorting_can_reuse_published_vectors_by_case_id(self):
        q, s, r, c, model, bank = fixtures()
        bank["cases"][0]["id"] = "measured-case"
        cases = [{"id": "measured-case", "source_id": "report:alias",
                  "label": "硬件故障", "status": "confirmed"}]
        result = engine.match(q, None, s, r, c, model=model, references=bank, knowledge_cases=cases)
        self.assertEqual([row["case_id"] for row in result["knowledge_candidates"]], ["measured-case"])
        result = engine.match(q, None, s, r, c, model=model, references=bank, knowledge_cases=cases,
                              excluded_sources=["history"])
        self.assertEqual(result["knowledge_candidates"], [])

    def test_library_stage_snapshot_can_match_without_raw_logs(self):
        q, _, r, _, _, _ = fixtures()
        q["status_codes"] = []
        stage = {"key": "get_client", "trace_cnt": 1, "p90_ms": 8., "metric_name": "主阶段耗时"}
        cases = match_cases.case_envelopes([{"case": {
            "id": "stored-stage", "status": "confirmed", "first_level_label": "Worker故障",
            "operation": "GET", "stage_features_json": {"sample_cnt": 10, "buckets": [stage]},
        }}])
        data = report_data()
        data["faults"][0]["latency"] = {"stages": [{"features": {
            "operation": "GET", "bucket_key": "get_client", "trace_cnt": 1, "sample_cnt": 10,
            "metric_name": "主阶段耗时", "distribution": {"p90_ms": 8.},
        }}]}
        _, structured, _ = engine.fixed_matching.extract_report(data)
        bank = {"schema_version": cosine_matching.VERSION, "sources": [], "cases": []}
        # Exercise stage-based retrieval independently of the installed classifier's component.
        result = engine.match(q, cases, structured, r, references=bank, allow_classifier=False)
        self.assertEqual([row["case_id"] for row in result["knowledge_candidates"]], ["stored-stage"])

    def test_misoperation_case_must_match_the_rule_label_pair(self):
        q, s, r, c, model, bank = fixtures()
        q["status_codes"] = ["9"]
        base = {"label": "业务故障", "status": "confirmed", "profile": q}
        cases = [{**base, "id": "other-user-case"},
                 {**base, "id": "usage-case", "second_level_label": "误操作故障-KVCache使用问题"}]
        result = engine.match(q, cases, s, r, c, model=model, references=bank)
        self.assertEqual(result["decision"]["method"], "misoperation_rule")
        self.assertEqual([row["case_id"] for row in result["knowledge_candidates"]], ["usage-case"])

    def test_external_fault_vectors_from_same_source_do_not_overwrite_each_other(self):
        bank={'schema_version':cosine_matching.VERSION,'sources':[],'cases':[]}
        cases=[{'id':'a','source_id':'shared','label':'Worker故障','all_context_vector':{'x':1.}},
               {'id':'b','source_id':'shared','label':'硬件故障','all_context_vector':{'y':1.}}]
        rows,coverage=cosine_matching.rank({'x':1.},bank,cases)
        self.assertEqual([r['score_norm'] for r in rows],[1.,0.])
        self.assertEqual(coverage['reference_sources'],1)

    def test_cosine_support_cases_are_confined_to_the_actual_decision_window(self):
        rows=[{'case_id':str(i),'first_level_label':label,'score_norm':score} for i,(label,score) in enumerate(
            [('Worker故障',.6),('硬件故障',.59),('Worker故障',.58),('硬件故障',.57),('Worker故障',.56)])]
        decision=cosine_matching.decide(rows)
        self.assertEqual(decision['supporting_case_ids'],['0','2'])
        rows[0]['score_norm']=.9
        decision=cosine_matching.decide(rows)
        self.assertEqual(decision['supporting_case_ids'],['0'])

    def test_primary_and_cosine_reference_are_both_computed(self):
        q,s,r,c,model,bank=fixtures()
        result=engine.match(q,None,s,r,c,model=model,references=bank)
        self.assertEqual(result['decision']['label'],'硬件故障')
        self.assertEqual(result['retrieval_decision']['label'],'Worker故障')
        self.assertEqual(result['decision']['method'],'numeric_units_classifier')
        self.assertFalse(result['fallback_used'])
        self.assertTrue(result['disagreement'])

    def test_missing_numeric_unknown_numeric_and_broken_model_use_cosine(self):
        q,s,r,c,model,bank=fixtures()
        for context,override,reason in ((engine.unknown_context(),model,'numeric_observations_unavailable'),
             ({**c,'families':{**c['families'],'numeric_units':{'never_seen':1.}}},model,'numeric_features_unknown_to_model'),
             (c,{},'numeric_model_unavailable')):
            with self.subTest(reason=reason):
                result=engine.match(q,None,s,r,context,model=override,references=bank)
                self.assertEqual(result['decision']['label'],'Worker故障')
                self.assertEqual(result['decision']['method'],'all_feature_cosine_k4')
                self.assertIn(reason,result['decision']['fallback_reason'])

    def test_query_source_is_excluded_and_empty_reference_does_not_disable_primary(self):
        q,s,r,c,model,bank=fixtures()
        bank['sources'][0]['identity']=['kb_id:self']
        result=engine.match(q,None,s,r,c,model=model,references=bank,query_identities=['kb_id:self'])
        self.assertEqual(result['decision']['label'],'硬件故障')
        self.assertEqual(result['candidates'],[])
        self.assertIn('history',result['excluded_source_ids'])

    def test_multifault_uses_only_cited_log_rows_and_falls_back_per_fault(self):
        *_, model, bank = fixtures()
        worker_code = 'query:legacy:status_codes:1004'
        bank['sources'][0]['vector'] = {worker_code: 1.}
        data = report_data()
        data['faults'][0]['evidence_traces'] = [{'trace_id': 'primary'}]
        data['faults'].append({'id': 'F02', 'evidence_traces': [{'trace_id': 'secondary', 'status_code': '1004'}]})

        with tempfile.TemporaryDirectory() as tmp, patch.object(engine, 'asset', return_value=bank):
            root = Path(tmp)
            logs = root / 'logs'
            logs.mkdir()
            out = root / 'out'

            def run(primary_message):
                rows = [('unrelated', 'totalUs=999'), ('primary', primary_message), ('secondary', 'worker stalled')]
                with gzip.open(logs / 'ds_client.INFO.log.gz', 'wt') as stream:
                    for trace, message in rows:
                        stream.write(f'2026-11-18T00:00:00 | I | access_recorder.cpp:12 | host | 1:2 | {trace} | cluster | {message}\n')
                return generate_report.label_report(data, work_dir=out, log_dir=logs, classifier_model=model)

            result = run('totalUs=1000')
            first, second = [f['label_matching'] for f in result['faults']]
            self.assertEqual(result['label_matching']['decision']['model_scope'], 'report')
            self.assertEqual(first['decision']['method'], 'numeric_units_classifier')
            self.assertEqual(first['decision']['model_scope'], 'fault')
            self.assertEqual(first['decision']['label'], '硬件故障')
            self.assertFalse(first['fallback_used'])
            self.assertTrue(second['fallback_used'])
            self.assertEqual(second['decision']['method'], 'all_feature_cosine_k4')
            self.assertEqual(second['decision']['label'], 'Worker故障')
            sidecar = out / (second['evidence_prefix'] + '.matches.json')
            second_match = sidecar.read_bytes()
            self.assertEqual(json.loads(second_match)['decision']['fallback_reason'], 'numeric_observations_unavailable')

            changed = run('worker restarted')
            self.assertTrue(changed['faults'][0]['label_matching']['fallback_used'])
            self.assertEqual(changed['faults'][1]['label_matching'], second)
            self.assertEqual(sidecar.read_bytes(), second_match)

            # Only faults explicitly citing this trace may use its numeric observations.
            data['faults'][1]['latency'] = {'stages': [{'features': {'top_traces': [{'trace_id': 'primary'}]}}]}
            data['faults'].append({'id': 'F03', 'evidence_traces': [{'status_code': '1004'}]})
            shared = run('totalUs=1000')
            self.assertEqual([f['label_matching']['fallback_used'] for f in shared['faults']], [False, False, True])

    def test_multifault_classifier_can_use_structured_evidence_without_logs(self):
        *_, model, bank = fixtures()
        model = {**model, 'view': 'all_context_v2', 'feature_names': ['query:legacy:status_codes:1004']}
        bank['sources'][0]['vector'] = {'query:legacy:status_codes:1001': 1.}
        data = report_data()
        data['statistics']['code_distribution'] = {'items': [{'code': '9'}]}
        data['faults'][0]['evidence_traces'] = [{'status_code': '1004'}]
        data['faults'].append({'id': 'F02', 'evidence_traces': [{'status_code': '1001'}]})

        def asset(kind, directory):
            return model if kind == 'numeric_classifier' else bank

        with tempfile.TemporaryDirectory() as tmp, patch.object(engine, 'asset', side_effect=asset):
            result = generate_report.label_report(data, work_dir=tmp)
        self.assertEqual(result['label_matching']['decision']['method'], 'misoperation_rule')
        first, second = [f['label_matching']['decision'] for f in result['faults']]
        self.assertEqual(first['method'], 'all_context_classifier')
        self.assertEqual(second['method'], 'all_feature_cosine_k4')
        self.assertEqual(second['fallback_reason'], 'all_context_features_unknown_to_model')

    def test_report_pins_bundle_for_global_and_each_fault_prediction(self):
        q,s,r,c,model,bank=fixtures();data=report_data()
        second=copy.deepcopy(data['faults'][0]);second.update(id='F02',role='secondary');data['faults'].append(second)
        seen=[]
        def assets(kind,directory=None):
            seen.append(directory)
            return model if kind=='numeric_classifier' else bank
        with tempfile.TemporaryDirectory() as tmp,patch.object(engine,'observe',return_value=(q,s,r,c)),patch.object(engine,'asset',side_effect=assets),patch.object(engine.model_registry,'active_directory',side_effect=[Path(tmp)/'first',Path(tmp)/'second']) as active:
            generate_report.label_report(data,work_dir=Path(tmp)/'out')
            self.assertEqual(active.call_count,1)
            self.assertTrue(seen and all(directory==Path(tmp)/'first' for directory in seen))

    def test_normal_html_command_uses_default_without_model_flag(self):
        q,s,r,c,model,bank=fixtures();data=report_data()
        data['faults'][0]['classification_fallback'] = HARDWARE_CLASSIFICATION
        def assets(kind,*args):return model if kind=='numeric_classifier' else bank
        with tempfile.TemporaryDirectory() as tmp,patch.object(engine,'observe',return_value=(q,s,r,c)),patch.object(engine,'asset',side_effect=assets):
            root=Path(tmp);(root/'draft.json').write_text(json.dumps(data))
            with contextlib.redirect_stdout(io.StringIO()),patch.object(render_report,'cleanup_old_reports',return_value=render_report.CleanupOutcome([],{},None)):
                code=generate_report.main([str(root/'draft.json'),str(root/'report.html')])
            self.assertEqual(code,0)
            result=json.loads((root/'report.json').read_text());html=(root/'report.html').read_text()
            self.assertEqual(result['faults'][0]['conclusion']['domain'],'硬件')
            self.assertEqual(result['label_matching']['retrieval_decision']['label'],'Worker故障')
            self.assertEqual(result['label_matching']['decision']['method'], 'numeric_units_classifier')
            self.assertIn('故障类型依据：字典兜底（待核实）',html)
            self.assertNotIn('余弦 K4 参考投票：Worker故障',html)
            self.assertIn('分类器与参考投票结果不同',html)
            self.assertTrue(result['label_matching']['disagreement'])

    def test_invalid_case_filters_stop_before_any_http_request(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(match_cases, '_http_json') as http:
            path = Path(tmp) / 'features.json'
            for features, flags in [
                ({'min_confidence': '0.8'}, []),
                ({'min_confidence': 1.1}, []),
                ({'fault_type': 'brpc'}, []),
                ({'operation': 'GET / SET'}, ['--operation-filter']),
                ({}, ['--source', 'legacy']),
            ]:
                with self.subTest(features=features, flags=flags):
                    path.write_text(json.dumps(features))
                    self.assertEqual(match_cases.main([str(path), *flags]), 2)
            http.assert_not_called()

    def test_http_matching_uses_numeric_sidecar_and_same_fallback(self):
        q,s,r,c,model,bank=fixtures()
        response={'matches':[{'case':{'id':'history','first_level_label':'Worker故障',**q,'structured':s}}],'total':1}
        def assets(kind,*args):return model if kind=='numeric_classifier' else bank
        with tempfile.TemporaryDirectory() as tmp,patch.object(engine,'asset',side_effect=assets),patch.object(match_cases,'_search_all',return_value=response):
            root=Path(tmp)
            for name,value in (('query.json',q),('query.structured.json',s),('query.raw.json',r),('query.mined.json',c)):
                (root/name).write_text(json.dumps(value))
            with contextlib.redirect_stdout(io.StringIO()):
                code=match_cases.main([str(root/'query.json'),'--json',str(root/'result.json')])
            self.assertEqual(code,0);result=json.loads((root/'result.json').read_text())
            self.assertEqual(result['decision']['method'],'numeric_units_classifier')
            self.assertEqual(result['decision']['label'],'硬件故障')
            self.assertEqual(result['retrieval_decision']['label'],'Worker故障')

    def test_portable_normal_command_uses_only_skills_and_standard_library(self):
        _,_,_,_,model,bank=fixtures()
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);skills=root/'skills'
            for name in ('case-matching','diagnostic-report-generation'):
                shutil.copytree(SCRIPTS.parents[1]/name,skills/name,ignore=shutil.ignore_patterns('__pycache__'))
            assets=skills/'case-matching/assets/default_label_policy';manifest={'files':{}}
            for kind,value in (('numeric_classifier',model),('cosine_bank',bank)):
                path=assets/(kind+'.json.gz')
                with gzip.open(path,'wt') as stream:json.dump(value,stream)
                manifest['files'][kind]={'path':path.name,'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
            (assets/'manifest.json').write_text(json.dumps(manifest))
            data = report_data()
            data['faults'][0]['evidence_traces'] = [{'trace_id': 'trace', 'kind': 'latency'}]
            data['faults'][0]['classification_fallback'] = HARDWARE_CLASSIFICATION
            (root/'draft.json').write_text(json.dumps(data));logs=root/'logs';logs.mkdir()
            (logs/'ds_client_1.INFO.log').write_text('2026-11-18T00:00:00 | I | access_recorder.cpp:12 | hostA | 1:2 | trace | cluster | totalUs=1000\n')
            command=[sys.executable,'-S',str(skills/'diagnostic-report-generation/scripts/generate_report.py'),
                str(root/'draft.json'),str(root/'labelled.json'),'--labels-only','--log-dir',str(logs)]
            env = {**os.environ, 'WITTY_CLASSIFIER_MODEL_DIR': str(root/'model-registry')}
            subprocess.run(command,cwd=root,env=env,check=True,capture_output=True)
            result=json.loads((root/'labelled.json').read_text())
            self.assertEqual(result['label_matching']['decision']['method'],'numeric_units_classifier')
            self.assertEqual(result['faults'][0]['conclusion']['domain'],'硬件')
            self.assertEqual(result['label_matching']['retrieval_decision']['label'],'Worker故障')


if __name__=='__main__':unittest.main()
