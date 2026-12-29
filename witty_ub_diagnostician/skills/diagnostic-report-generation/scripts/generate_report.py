#!/usr/bin/env python3
"""Agent report workflow: fixed label policy, then the shared HTML renderer."""
import argparse
from collections import defaultdict
from contextlib import ExitStack, contextmanager
import copy
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryDirectory, mkdtemp
from time import perf_counter

from fault_observations import assemble_observations
from fault_classification import (
    CLASSIFICATION_FIELDS,
    classification_from_case_labels,
    complete_classification,
    fault_types_for_case_label,
    migrate_classification,
    update_incident_classification,
    write_classification,
)

CASE_SCRIPTS = Path(__file__).resolve().parents[2]/'case-matching/scripts'
sys.path.insert(0, str(CASE_SCRIPTS))
import fixed_matching
import match_cases
import default_matching
import baseline_matching
from report_trace_counts import attach_trace_counts, is_brpc
from report_logs import resolve_logs, trace_lines
from trace_plan import classification_fault, read_plan

HISTORICAL_SOURCE = 'diag_case_library'
KNOWLEDGE_SOURCES = {
    'failure_mode_knowledge', 'status_code_knowledge', 'experience-skill', 'rag',
}
KNOWLEDGE_ID = re.compile(
    r'(?:(?:curated:|failure_mode:)?[a-z][a-z0-9]*(?:_[a-z0-9]+){2,}'
    r'|(?:experience:|EXP-)[a-z][a-z0-9]*(?:-[a-z][a-z0-9]*)+)'
)
CASE_ID = re.compile(
    r'(?:experience:|exp-)?(?:ub-case-\d+|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})',
    re.IGNORECASE,
)


class ClassificationTimings:
    """Aggregate wall time across the report and all faults in this invocation."""

    def __init__(self):
        self.started = perf_counter()
        self.seconds = defaultdict(float)

    @contextmanager
    def measure(self, stage):
        start = perf_counter()
        try:
            yield
        finally:
            self.seconds[stage] += perf_counter() - start

    def print_summary(self):
        total = perf_counter() - self.started
        stages = [f'{name} {seconds:.3f}s' for name, seconds in self.seconds.items()]
        stages.append(f'其他 {total - sum(self.seconds.values()):.3f}s')
        print(f'分类耗时 {total:.3f}s（{"，".join(stages)}）', file=sys.stderr)


def _classification_values(classification):
    return {field: value for field, value in zip(CLASSIFICATION_FIELDS, classification)
            if value is not None}


def _is_knowledge_reference(entry, history_ids):
    identifier = str(entry.get('id') or '')
    if identifier in history_ids or CASE_ID.fullmatch(identifier):
        return False
    source = entry.get('source')
    if source:
        return isinstance(source, str) and source in KNOWLEDGE_SOURCES
    return bool(KNOWLEDGE_ID.fullmatch(identifier))


def _apply_knowledge_matches(target, matched, cases):
    history = {case['id']: case for case in cases or [] if case.get('status') == 'confirmed'}
    history_ids = {identifier for case in cases or []
                   for identifier in (case['id'], case.get('case_no')) if identifier}
    knowledge = [entry for entry in target.get('knowledge_matches') or []
                 if isinstance(entry, dict) and _is_knowledge_reference(entry, history_ids)]
    label = target['conclusion'].get('component')
    candidate_ids = []
    if label:
        candidates = matched.get('catalog_candidates', matched.get('knowledge_candidates', matched['candidates']))
        for row in candidates:
            case = history.get(row['case_id'])
            if not case or case['label'] != label or row['score_norm'] <= 0:
                continue
            if case['id'] in candidate_ids:
                continue
            candidate_ids.append(case['id'])
            score = row['score_norm']
            classification = classification_from_case_labels(case['label'], case.get('second_level_label'))
            knowledge.append({
                'id': case['id'],
                'case_no': case.get('case_no'),
                'source': HISTORICAL_SOURCE,
                **_classification_values(classification),
                'score_norm': score,
                'match_logic': f'故障归类一致，观测特征相似度 {score:.3f}',
                'symptom': case.get('symptom_summary') or '',
                'root_cause': case.get('root_cause_summary') or '',
                'solution': case.get('recommendation') or '',
                'applicability': 'reference',
            })
            if len(candidate_ids) == 3:
                break
    target['knowledge_matches'] = knowledge
    target['label_matching']['knowledge_case_ids'] = candidate_ids


def _label_legacy_report(payload, cases, log_dir, work_dir, api_base, classifier_model, timings):
    """Use the same extraction, ranking and decision entry points as LOO."""
    result = copy.deepcopy(payload)
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    faults = result.get('faults')
    targets = list(enumerate(faults)) if isinstance(faults, list) and faults else [(None, result)]
    if isinstance(faults, list) and faults:
        result.pop('knowledge_matches', None)
    observed_payload = payload if faults else {**payload, 'faults': [payload]}
    query_identities = default_matching.identities(payload)
    if len(targets) > 1:
        observations = _fault_observations(faults, log_dir, timings)
    else:
        with timings.measure('特征提取'):
            observations = [default_matching.observe(observed_payload, log_dir)]
    for (index, target), (query, structured, raw, context) in zip(targets, observations):
        candidate_cases = cases
        stem = 'report' if index is None else f'fault-{index}'
        hashes = _write_evidence(work_dir, stem, query, structured, raw, context)
        with timings.measure('案例匹配与分类'):
            if cases is not None:
                if classifier_model is not None:
                    from classifier_matching import match as classify
                    matched = classify(query, cases, structured, raw, classifier_model)
                else:
                    matched = fixed_matching.match(query, cases, structured, raw)
            else:
                argv = [str(work_dir/(stem+'.json')), '--json', str(work_dir/(stem+'.matches.json'))]
                if api_base:
                    argv += ['--api-base', api_base]
                code = match_cases.main(argv)
                if code:
                    raise ValueError(f'固定标签匹配失败，exit={code}')
                matched = json.loads((work_dir/(stem+'.matches.json')).read_text())
                candidate_cases = matched['case_envelopes']
                if classifier_model is not None:
                    from classifier_matching import apply_classifier
                    matched = apply_classifier(matched, query, structured, raw, classifier_model)
        target['label_matching'] = {'policy': matched['policy'], 'decision': _audit_decision(matched['decision']),
            'retrieval_decision': _audit_decision(matched.get('retrieval_decision')), 'evidence_prefix': stem,
            'scope': 'fault' if index is not None else 'report',
            'fallback_used': matched.get('fallback_used', False),
            'observation_hashes': hashes,
            'log_files': raw.get('provenance', {}).get('files', [])}
        _apply_label(target, matched, candidate_cases, query_identities)
        _apply_knowledge_matches(target, matched, candidate_cases)
        (work_dir/(stem+'.matches.json')).write_text(json.dumps(matched, ensure_ascii=False, indent=2)+'\n')
    update_incident_classification(result)
    return result


def _write_evidence(directory,stem,profile,structured,raw,context):
    values={'.json':profile,'.structured.json':structured,'.raw.json':raw,'.mined.json':context}
    hashes = {}
    for suffix, value in values.items():
        content = (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
        (directory / (stem + suffix)).write_bytes(content)
        hashes[suffix] = hashlib.sha256(content).hexdigest()
    return hashes


def _audit_decision(decision):
    if decision is None:
        return None
    audit = {key: value for key, value in decision.items() if key != 'second_level_label'}
    classification = classification_from_case_labels(decision.get('label'), decision.get('second_level_label'))
    audit.update(_classification_values(classification))
    return audit


def _matching_record(matched,scope,stem,hashes,raw):
    return {'policy':matched['policy'],'decision':_audit_decision(matched['decision']),
            'retrieval_decision':_audit_decision(matched.get('retrieval_decision')),
            'feature_usage':matched.get('feature_usage'),'fallback_used':matched.get('fallback_used',False),
            'disagreement':matched.get('disagreement',False),
            'scope':scope,'evidence_prefix':stem,'observation_hashes':hashes,
            'excluded_source_ids':matched.get('excluded_source_ids',[]),
            'log_files':raw.get('provenance',{}).get('files',[])}


def _suggest_classification(target, matched, cases, query_identities, component):
    modes = baseline_matching.extract_report({'faults': [target]})['failure_mode_ids']
    suggestion = default_matching.suggest_second_level(
        modes, matched, cases, fault_types_for_case_label(component), query_identities,
        matched.get('query_features'),
    )
    if suggestion['label']:
        return (classification_from_case_labels(component, suggestion['label']),
                {'method': 'case_feature_consensus', **suggestion})

    confirmed = {case['id']: case for case in cases or [] if case.get('status') == 'confirmed'}
    excluded_sources = set(matched.get('excluded_source_ids', ()))
    query_identities = set(query_identities)
    candidates = matched.get('catalog_candidates', matched.get('knowledge_candidates', matched['candidates']))
    for row in candidates:
        case = confirmed.get(row['case_id'])
        if (not case or row['score_norm'] <= 0
                or (case.get('source_id') or case['id']) in excluded_sources
                or set(case.get('identity') or ()) & query_identities):
            continue
        classification = classification_from_case_labels(case['label'], case.get('second_level_label'))
        if classification[2] and classification[1] == component:
            return classification, {'method': 'matched_case', 'supporting_case_ids': [case['id']],
                                    'reason': suggestion['reason']}
    return None, {'method': 'unresolved', 'reason': suggestion['reason']}


def _apply_label(target, matched, cases, query_identities):
    decision = matched['decision']
    conclusion = target.setdefault('conclusion', {})
    fallback = target.pop('classification_fallback', None)
    component_path = classification_from_case_labels(decision.get('label'), None)
    component = component_path[1]
    if decision['method'] == 'misoperation_rule':
        classification = classification_from_case_labels(decision['label'], decision.get('second_level_label'))
        selection = {'method': 'misoperation_rule', 'misoperation_codes': decision.get('misoperation_codes', [])}
    elif component is None:
        classification = component_path
        selection = {'method': 'unresolved', 'reason': 'script_component_unresolved'}
    else:
        if 'type' not in conclusion:
            migrate_classification(conclusion)
        draft_path = classification_from_case_labels(component, conclusion.get('type'))
        draft = draft_path if draft_path[2] else None
        suggested, selection = _suggest_classification(target, matched, cases, query_identities, component)
        classification = draft or suggested
        if draft:
            case_suggestion = {**selection, 'label': suggested[2]} if suggested else None
            selection = {'method': 'draft'}
            if case_suggestion:
                key = 'trace_suggestion' if case_suggestion['method'] == 'trace_evidence' else 'case_suggestion'
                selection[key] = case_suggestion
        elif not suggested and fallback is not None:
            field = f"{target.get('id') or 'conclusion'}.classification_fallback"
            if not isinstance(fallback, dict):
                raise ValueError(f'{field}：必须提供 type')
            # 兼容携带完整路径的旧草稿；前两级始终来自脚本。
            if any(key in fallback and fallback[key] != value
                   for key, value in zip(('domain', 'component'), component_path[:2])):
                raise ValueError(f'{field}：必须在脚本选定的「{component_path[0]} → {component}」下选择类型')
            classification = classification_from_case_labels(component, fallback.get('type'))
            if not classification[2]:
                raise ValueError(f'{field}.type：须取自 log_label.json 的「{component}」')
            selection = {'method': 'catalog_fallback', 'reason': fallback.get('reason') or selection['reason']}

    if not classification:
        classification = component_path
    write_classification(conclusion, classification)
    target['label_matching']['fault_type_decision'] = {
        **selection, 'label': classification[2],
        'classification': _classification_values(classification) if classification[2] else None,
    }


def _fault_observations(faults, log_dir, timings, peer_witnesses=None, software_witnesses=None, trace_ids=None):
    """Partition original log rows by cited trace before running the shared extractors."""
    if trace_ids is None:
        trace_ids = [default_matching.peer_activity.fault_trace_ids(fault) for fault in faults]
    owners = defaultdict(list)
    for index, ids in enumerate(trace_ids):
        for trace_id in ids:
            owners[trace_id.encode()].append(index)
    with TemporaryDirectory() as tmp:
        directories = [Path(tmp) / str(index) for index in range(len(faults))]
        with timings.measure('按 trace 切分日志'):
            files = (sorted(p for p in Path(log_dir).rglob('*') if p.is_file() and p.name.endswith(('.log', '.log.gz')))
                     if owners and log_dir is not None else [])
            for source in files:
                relative = source.relative_to(log_dir)
                opener = gzip.open if source.suffix == '.gz' else open
                with opener(source, 'rb') as stream, ExitStack() as stack:
                    outputs = {}
                    for tid, row in trace_lines(stream, {}):
                        for index in owners.get(tid, ()):
                            if index not in outputs:
                                path = directories[index] / relative
                                path.parent.mkdir(parents=True, exist_ok=True)
                                outputs[index] = stack.enter_context(opener(path, 'wb'))
                            outputs[index].write(row)

        for i, (fault, ids, directory) in enumerate(zip(faults, trace_ids, directories)):
            with timings.measure('特征提取'):
                observations = default_matching.observe({'faults': [fault]}, directory if directory.exists() else None,
                    peer_witness=None if peer_witnesses is None else peer_witnesses[i],
                    software_witness=None if software_witnesses is None else software_witnesses[i])
            context = observations[3]
            context['provenance']['trace_filter'] = ids
            yield observations


def label_report(payload, cases=None, log_dir=None, work_dir=None, api_base=None, classifier_model=None, *,
                 timings=None, evidence_groups=None, anomaly_traces=None, source_directory=None, source_api=None):
    """Resolve and restrict the logs before any classifier, rule or similarity scan."""
    if anomaly_traces is not None:
        ids = {tid for traces in anomaly_traces.values() for tid in traces}
    elif evidence_groups:
        ids = {tid for group in evidence_groups.values() for tid in group["trace_ids"]}
    else:
        # Manual/legacy drafts without a plan can only attest to their cited traces.
        ids = {tid for fault in payload.get("faults") or [payload]
               for tid in default_matching.software_evidence.anchors(fault)}
    with resolve_logs(payload, source_directory, log_dir, source_api, ids, by_log=anomaly_traces) as (logs, audit):
        if evidence_groups and audit and audit["source"] == "asset":
            if any(g.get("log_id") and g["log_id"] not in audit["log_ids"] for g in evidence_groups.values()):
                raise ValueError("自动分组所用日志与当前资产绑定不一致")
        result = _label_report(payload, cases, logs, work_dir, api_base, classifier_model,
                               timings=timings, evidence_groups=evidence_groups)
        if audit and "label_matching" in result:
            result["label_matching"]["log_source"] = audit
        return result


def _report_cases(cases, api_base, assets_dir):
    """Keep reference labels separate from links to confirmed database cases."""
    if cases is not None or not api_base:
        return cases, cases, False
    if assets_dir == default_matching.ASSETS and match_cases.initial_import(api_base):
        packaged = default_matching.asset('cosine_bank', assets_dir)['cases']
        # Packaged IDs are stable report/fault keys, never live case links.
        return packaged, packaged, True
    live = match_cases.fetch_report_cases(api_base)
    closed = [case for case in live if case.get('status') == 'confirmed' and case.get('verification_closed')]
    return closed, live, False


def _label_report(payload, cases, log_dir, work_dir, api_base, classifier_model, *, timings, evidence_groups):
    """Classify each fault from its own observations, with a report-wide audit record."""
    if timings is None:
        timings = ClassificationTimings()
    if cases is not None:
        cases = [match_cases.case_for_matching(case) for case in cases]
    api_base = api_base or os.environ.get('WITTY_API_BASE')
    model=classifier_model
    if isinstance(model,(str,Path)):model=default_matching.load_file(str(model))
    if model is not None and model.get('view') not in default_matching.CLASSIFIER_METHODS:
        return _label_legacy_report(payload, cases, log_dir, work_dir, api_base, model, timings)
    result=copy.deepcopy(payload);directory=Path(work_dir);directory.mkdir(parents=True,exist_ok=True)
    faults = result.get('faults')
    targets = list(enumerate(faults)) if isinstance(faults, list) and faults else [(None, result)]
    if isinstance(faults, list) and faults:
        result.pop('knowledge_matches', None)
    observed_payload = payload if faults else {**payload, 'faults': [payload]}
    assets_dir=default_matching.model_registry.active_directory() or default_matching.ASSETS
    trace_groups = [default_matching.peer_activity.fault_trace_ids(f) for f in faults] if len(targets) > 1 else []
    if evidence_groups:
        trace_groups = [evidence_groups[f["id"]]["trace_ids"] for f in faults]
        observed_payload = {**observed_payload, "faults": [
            classification_fault(f, evidence_groups[f["id"]]) for f in faults]}
    with timings.measure('节点通信日志扫描'):
        report_peer, fault_peers = default_matching.peer_activity.scan(log_dir, trace_groups)
    software = default_matching.software_evidence
    groups = [software.report_anchors(observed_payload)]
    if evidence_groups:
        groups = [set(evidence_groups[payload["incident_summary"]["primary_fault_id"]]["trace_ids"])]
        groups.extend(map(set, trace_groups))
    elif len(targets) > 1:
        groups.extend(software.anchors(f) for f in faults)
    with timings.measure('软件证据日志扫描'):
        report_software, *fault_software = software.scan(log_dir, groups)
    with timings.measure('特征提取'):
        profile, structured, raw, context = default_matching.observe(
            observed_payload, log_dir, peer_witness=report_peer, software_witness=report_software,
            parallel=True,
        )
    hashes=_write_evidence(directory,'report',profile,structured,raw,context)
    with timings.measure('案例库读取'):
        decision_cases, knowledge_cases, packaged = _report_cases(cases, api_base, assets_dir)
    linked_cases = [] if packaged else knowledge_cases
    query_identities = default_matching.identities(payload)
    report_files = context['provenance']['files']
    report_hash = default_matching.digest(sorted(f['sha256'] for f in report_files)) if report_files else None

    def match_observations(observations, scope, include_catalog):
        query, observed, raw_logs, mined = observations
        with timings.measure('案例匹配与分类'):
            matched = default_matching.match(
                query, decision_cases, observed, raw_logs, mined, model=model, assets_dir=assets_dir,
                query_identities=query_identities, knowledge_cases=knowledge_cases,
                scope=scope, report_log_content_sha256=report_hash, include_catalog_candidates=include_catalog,
            )
            if packaged:
                matched['feature_usage']['case_source'] = 'packaged_snapshot'
            return matched

    matched = match_observations((profile, structured, raw, context), 'report', len(targets) == 1)
    (directory/'report.matches.json').write_text(json.dumps(matched,ensure_ascii=False,indent=2)+'\n')
    result['label_matching']=_matching_record(matched,'report','report',hashes,raw)
    if len(targets)==1:
        _,target=targets[0]
        target['label_matching']=_matching_record(matched,'report','report',hashes,raw)
        _apply_label(target, matched, knowledge_cases, query_identities)
        _apply_knowledge_matches(target,matched,linked_cases)
    else:
        for index, observations in enumerate(_fault_observations(
                observed_payload["faults"], log_dir, timings, fault_peers, fault_software, trace_groups)):
            target = faults[index]
            stem = f'fault-{index}'
            fault_hashes = _write_evidence(directory, stem, *observations)
            fault_match = match_observations(observations, 'fault', True)
            target['label_matching'] = _matching_record(fault_match, 'fault', stem, fault_hashes, observations[2])
            _apply_label(target, fault_match, knowledge_cases, query_identities)
            _apply_knowledge_matches(target,fault_match,linked_cases)
            (directory/(stem+'.matches.json')).write_text(json.dumps(fault_match,ensure_ascii=False,indent=2)+'\n')
    if evidence_groups:
        for f in faults:
            group = evidence_groups[f["id"]]
            f["label_matching"]["trace_group"] = {**{k: v for k, v in group.items() if k != "trace_ids"},
                                                    "trace_count": len(group["trace_ids"])}
    update_incident_classification(result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('data', type=Path, help='Agent 准备的观测和诊断报告 JSON')
    parser.add_argument('out', type=Path, nargs='?', help='输出 HTML；默认沿用报告 skill 的持久化目录')
    parser.add_argument('--cases', type=Path, help='已准备案例信封；不提供时检索已确认案例库')
    parser.add_argument('--log-dir', type=Path, help='显式指定原始日志目录，在线 KVCache 默认按资产库定位')
    parser.add_argument('--api-base', help='在线案例库地址，默认读取 WITTY_API_BASE')
    parser.add_argument('--trace-stats', type=Path, help='离线模式下使用同范围 /stats/report_trace_counts 的完整响应')
    parser.add_argument('--classifier-model',type=Path,help='覆盖默认分类器权重；退化路径为全特征余弦 K4')
    parser.add_argument('--allow-incomplete', action='store_true')
    parser.add_argument('--labels-only', action='store_true', help='只生成已应用固定标签的 JSON，不渲染 HTML')
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--auto-observations', action='store_true', help='使用 prepare_report 自动分组与跨 Trace 证据')
    selection.add_argument('--observations', type=Path, help='与取证草稿组装的逐故障观测 JSON，配合 --labels-only')
    args = parser.parse_args(argv)
    timings = ClassificationTimings()
    payload = json.loads(args.data.read_text())
    if args.labels_only and not args.observations and not payload.get("faults") and (args.data.parent / "trace-plan.json").exists():
        args.auto_observations = True
    plan = None
    if args.auto_observations or args.observations:
        if not args.labels_only:
            parser.error('--observations 需要 --labels-only，取得定界后再补写报告正文')
        try:
            if args.auto_observations:
                plan = read_plan(args.data.parent, payload)
                records = plan
            else:
                records = json.loads(args.observations.read_text(encoding='utf-8'))
            payload = assemble_observations(payload, records, args.data.parent)
        except (OSError, KeyError, ValueError) as error:
            parser.error(str(error))
    bundle = json.loads(args.cases.read_text()) if args.cases else None
    cases = bundle.get('cases') if isinstance(bundle, dict) else bundle
    import render_report
    output = args.out
    if args.labels_only and output is None:
        output = args.data.with_name(args.data.stem + '.labelled.json')
    if plan and output.resolve() == (args.data.parent / 'trace-plan.json').resolve():
        parser.error('标签输出不能覆盖自动分组')
    if args.observations and output.resolve() == args.observations.resolve():
        parser.error('标签输出不能覆盖观测输入')
    if args.labels_only and output.resolve() == args.data.resolve():
        parser.error('标签输出不能覆盖输入原稿')
    # 分类过程始终独立。标签模式在目标文件系统上暂存，完成后再一起发布标签和观测。
    if args.labels_only:
        output.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(mkdtemp(prefix='witty-report-', dir=output.parent if args.labels_only else None))
    work = stage / 'observations.matching'
    try:
        api = args.api_base or os.environ.get('WITTY_API_BASE')
        if (plan or args.observations) and not (args.cases and args.log_dir):
            api = api or 'http://127.0.0.1:9772'
        groups = plan["groups"] if plan else None
        source_api = api if not args.cases or plan or args.observations else None
        scope_plan = plan
        if (not plan and not is_brpc(payload) and "trace_scope" in (payload.get("basic_info") or {})
                and (args.data.parent / "trace-plan.json").is_file()):
            scope_plan = read_plan(args.data.parent, payload)
        if scope_plan and "anomaly_traces" not in scope_plan:
            raise ValueError("旧取证计划缺少异常 Trace 清单，请重新运行 prepare_report.py")
        labelled = label_report(payload, cases, args.log_dir, work, api, args.classifier_model,
                                timings=timings, evidence_groups=groups, source_directory=args.data.parent,
                                source_api=source_api, anomaly_traces=scope_plan["anomaly_traces"] if scope_plan else None)
        if plan and not labelled["label_matching"]["log_files"]:
            raise ValueError("自动定界未读取到原始日志，请核对日志目录和取证范围")
    except (ValueError, OSError) as error:
        timings.print_summary()
        parser.error(str(error))
    labelled_path = work/'labelled_report.json'
    unresolved = []
    for fault in labelled.get('faults') or [labelled]:
        conclusion = fault.get('conclusion')
        if not complete_classification(conclusion):
            component = (conclusion or {}).get('component')
            fault_id = fault.get('id') or 'conclusion'
            if component:
                unresolved.append(f"{fault_id} 需要补齐故障分类：仅在脚本选定的「{conclusion['domain']} → {component}」"
                                  "下补选 classification_fallback.type 并说明 reason。")
            else:
                unresolved.append(f"{fault_id} 脚本未定界故障域与组件。请说明缺少的现场观测，取得新证据后再运行脚本。")
    if not unresolved:
        try:
            with timings.measure('Trace 统计'):
                attach_trace_counts(labelled, api, args.trace_stats)
        except (ValueError, OSError) as error:
            timings.print_summary()
            parser.error(str(error))
    labelled_path.write_text(json.dumps(labelled, ensure_ascii=False, indent=2)+'\n')
    timings.print_summary()
    if unresolved:
        print(*unresolved, f"中间结果 {labelled_path}", sep="\n", file=sys.stderr)
        return 2
    for fault in labelled.get("faults") or [labelled]:
        conclusion = fault["conclusion"]
        selection = fault.get("label_matching", {}).get("fault_type_decision", {})
        path = " → ".join(conclusion[key] for key in CLASSIFICATION_FIELDS)
        print(f"{fault.get('id') or 'conclusion'}: {path}（域与组件由脚本确定；类型来源 {selection.get('method', '未记录')}；分类完整）", file=sys.stderr)
    if args.labels_only:
        try:
            shutil.copyfile(labelled_path, stage / 'labels.json')
            with render_report.publication_lock(output.parent):
                render_report.available_path(output, explicit=True)
                render_report.commit_files([(work, output.with_suffix('.matching')),
                                            (stage / 'labels.json', output)])
        except render_report.Fatal as exc:
            return render_report.print_fatal(exc)
        except OSError as exc:
            return render_report.print_fatal(render_report.Fatal(f"标签写盘失败: {exc}", code=5))
        finally:
            shutil.rmtree(stage)
        print(output)
        return 0
    render_args = [str(labelled_path)]
    if output is not None:
        render_args.append(str(output))
    if args.allow_incomplete:
        render_args.append('--allow-incomplete')
    else:
        validation = render_report.main([str(labelled_path), '--validate-only'])
        if validation:
            return validation
        render_args.append('--check-sections')
    status = render_report.main(render_args)
    if status == 0:
        shutil.rmtree(stage)
    return status


if __name__=='__main__':
    raise SystemExit(main())
