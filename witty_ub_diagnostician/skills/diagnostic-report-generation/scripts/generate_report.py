#!/usr/bin/env python3
"""Agent report workflow: fixed label policy, then the shared HTML renderer."""
import argparse
from collections import defaultdict
from contextlib import ExitStack
import copy
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory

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
from report_trace_counts import attach_trace_counts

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


def _label_legacy_report(payload, cases=None, log_dir=None, work_dir=None, api_base=None,classifier_model=None):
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
        observations = _fault_observations(faults, log_dir)
    else:
        observations = [default_matching.observe(observed_payload, log_dir)]
    for (index, target), (query, structured, raw, context) in zip(targets, observations):
        candidate_cases = cases
        stem = 'report' if index is None else f'fault-{index}'
        hashes = _write_evidence(work_dir, stem, query, structured, raw, context)
        if cases is not None:
            if classifier_model is not None:
                from classifier_matching import match as classify
                matched=classify(query,cases,structured,raw,classifier_model)
            else:matched = fixed_matching.match(query, cases, structured, raw)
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
    for suffix,value in values.items():
        (directory/(stem+suffix)).write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False)+'\n')
    return {suffix:hashlib.sha256((directory/(stem+suffix)).read_bytes()).hexdigest() for suffix in values}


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


def _historical_classification(target, matched, cases, query_identities, component):
    modes = baseline_matching.extract_report({'faults': [target]})['failure_mode_ids']
    suggestion = default_matching.suggest_second_level(
        modes, matched, cases, fault_types_for_case_label(component), query_identities,
        matched.get('query_features'),
    )
    if suggestion['label']:
        return (classification_from_case_labels(component, suggestion['label']),
                {**suggestion, 'method': 'case_feature_consensus'})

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
        if classification[2] and (component is None or classification[1] == component):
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
    else:
        if 'type' not in conclusion:
            migrate_classification(conclusion)
        if component is None:
            draft = complete_classification(conclusion)
        else:
            draft_path = classification_from_case_labels(component, conclusion.get('type'))
            draft = draft_path if draft_path[2] else None
        historical, selection = _historical_classification(target, matched, cases, query_identities, component)
        classification = draft or historical
        if draft:
            case_suggestion = {**selection, 'label': historical[2]} if historical else None
            selection = {'method': 'draft'}
            if case_suggestion:
                selection['case_suggestion'] = case_suggestion
        elif not historical and fallback is not None:
            classification = complete_classification(fallback)
            field = f"{target.get('id') or 'conclusion'}.classification_fallback"
            if not classification:
                raise ValueError(f'{field}：必须填写 log_label.json 中同一条完整的 domain / component / type')
            if component is not None and classification[:2] != component_path[:2]:
                raise ValueError(f'{field}：必须在脚本选定的「{component_path[0]} → {component}」下选择类型')
            selection = {'method': 'catalog_fallback', 'reason': fallback.get('reason') or selection['reason']}

    if not classification:
        classification = component_path
    write_classification(conclusion, classification)
    target['label_matching']['fault_type_decision'] = {
        **selection, 'label': classification[2],
        'classification': _classification_values(classification) if classification[2] else None,
    }


def _fault_observations(faults, log_dir, peer_witnesses=None, software_witnesses=None):
    """Partition original log rows by cited trace before running the shared extractors."""
    trace_ids = [default_matching.peer_activity.fault_trace_ids(fault) for fault in faults]
    owners = defaultdict(list)
    for index, ids in enumerate(trace_ids):
        for trace_id in ids:
            owners[trace_id.encode()].append(index)
    with TemporaryDirectory() as tmp:
        directories = [Path(tmp) / str(index) for index in range(len(faults))]
        files = (sorted(p for p in Path(log_dir).rglob('*') if p.is_file() and p.name.endswith(('.log', '.log.gz')))
                 if owners and log_dir is not None else [])
        for source in files:
            relative = source.relative_to(log_dir)
            opener = gzip.open if source.suffix == '.gz' else open
            with opener(source, 'rb') as stream, ExitStack() as stack:
                outputs = {}
                for row in stream:
                    fields = row.split(b'|', 7)
                    if len(fields) != 8:
                        continue
                    for index in owners.get(fields[5].strip(), ()):
                        if index not in outputs:
                            path = directories[index] / relative
                            path.parent.mkdir(parents=True, exist_ok=True)
                            outputs[index] = stack.enter_context(opener(path, 'wb'))
                        outputs[index].write(row)

        for i, (fault, ids, directory) in enumerate(zip(faults, trace_ids, directories)):
            observations = default_matching.observe({'faults': [fault]}, directory if directory.exists() else None,
                peer_witness=None if peer_witnesses is None else peer_witnesses[i],
                software_witness=None if software_witnesses is None else software_witnesses[i])
            context = observations[3]
            context['provenance']['trace_filter'] = ids
            yield observations


def label_report(payload,cases=None,log_dir=None,work_dir=None,api_base=None,classifier_model=None):
    """Classify each fault from its own observations, with a report-wide audit record."""
    if cases is not None:
        cases = [match_cases.case_for_matching(case) for case in cases]
    api_base = api_base or os.environ.get('WITTY_API_BASE')
    model=classifier_model
    if isinstance(model,(str,Path)):model=default_matching.load_file(str(model))
    if model is not None and model.get('view') not in default_matching.CLASSIFIER_METHODS:
        return _label_legacy_report(payload,cases,log_dir,work_dir,api_base,model)
    result=copy.deepcopy(payload);directory=Path(work_dir);directory.mkdir(parents=True,exist_ok=True)
    faults = result.get('faults')
    targets = list(enumerate(faults)) if isinstance(faults, list) and faults else [(None, result)]
    if isinstance(faults, list) and faults:
        result.pop('knowledge_matches', None)
    observed_payload = payload if faults else {**payload, 'faults': [payload]}
    assets_dir=default_matching.model_registry.active_directory() or default_matching.ASSETS
    trace_groups = [default_matching.peer_activity.fault_trace_ids(f) for f in faults] if len(targets) > 1 else []
    report_peer, fault_peers = default_matching.peer_activity.scan(log_dir, trace_groups)
    software = default_matching.software_evidence
    groups = [software.report_anchors(observed_payload)]
    if len(targets) > 1:
        groups.extend(software.anchors(f) for f in faults)
    report_software, *fault_software = software.scan(log_dir, groups)
    profile,structured,raw,context=default_matching.observe(observed_payload,log_dir,peer_witness=report_peer,
                                                           software_witness=report_software)
    hashes=_write_evidence(directory,'report',profile,structured,raw,context)
    knowledge_cases = cases
    decision_cases = cases
    if cases is None and api_base:
        knowledge_cases = match_cases.fetch_report_cases(api_base)
        decision_cases = [case for case in knowledge_cases or []
                          if case.get('status') == 'confirmed' and case.get('verification_closed')]
    query_identities = default_matching.identities(payload)
    report_files = context['provenance']['files']
    report_hash = default_matching.digest(sorted(f['sha256'] for f in report_files)) if report_files else None

    def match_observations(observations, scope, include_catalog):
        query, observed, raw_logs, mined = observations
        return default_matching.match(
            query, decision_cases, observed, raw_logs, mined, model=model, assets_dir=assets_dir,
            query_identities=query_identities, knowledge_cases=knowledge_cases,
            scope=scope, report_log_content_sha256=report_hash, include_catalog_candidates=include_catalog,
        )

    matched = match_observations((profile, structured, raw, context), 'report', len(targets) == 1)
    (directory/'report.matches.json').write_text(json.dumps(matched,ensure_ascii=False,indent=2)+'\n')
    result['label_matching']=_matching_record(matched,'report','report',hashes,raw)
    if len(targets)==1:
        _,target=targets[0]
        target['label_matching']=_matching_record(matched,'report','report',hashes,raw)
        _apply_label(target, matched, knowledge_cases, query_identities)
        _apply_knowledge_matches(target,matched,knowledge_cases)
    else:
        for index, observations in enumerate(_fault_observations(faults, log_dir, fault_peers, fault_software)):
            target = faults[index]
            stem = f'fault-{index}'
            fault_hashes = _write_evidence(directory, stem, *observations)
            fault_match = match_observations(observations, 'fault', True)
            target['label_matching'] = _matching_record(fault_match, 'fault', stem, fault_hashes, observations[2])
            _apply_label(target, fault_match, knowledge_cases, query_identities)
            _apply_knowledge_matches(target,fault_match,knowledge_cases)
            (directory/(stem+'.matches.json')).write_text(json.dumps(fault_match,ensure_ascii=False,indent=2)+'\n')
    update_incident_classification(result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('data', type=Path, help='Agent 准备的观测和诊断报告 JSON')
    parser.add_argument('out', type=Path, nargs='?', help='输出 HTML；默认沿用报告 skill 的持久化目录')
    parser.add_argument('--cases', type=Path, help='已准备案例信封；不提供时检索已确认案例库')
    parser.add_argument('--log-dir', type=Path, help='本次现场原始日志；缺失时明确记录未知观测')
    parser.add_argument('--api-base', help='在线案例库地址，默认读取 WITTY_API_BASE')
    parser.add_argument('--trace-stats', type=Path, help='离线模式下使用同范围 /stats/report_trace_counts 的完整响应')
    parser.add_argument('--classifier-model',type=Path,help='覆盖默认分类器权重；退化路径为全特征余弦 K4')
    parser.add_argument('--allow-incomplete', action='store_true')
    parser.add_argument('--labels-only', action='store_true', help='只生成已应用固定标签的 JSON，不渲染 HTML')
    args = parser.parse_args(argv)
    payload = json.loads(args.data.read_text())
    bundle = json.loads(args.cases.read_text()) if args.cases else None
    cases = bundle.get('cases') if isinstance(bundle, dict) else bundle
    import render_report
    from types import SimpleNamespace
    output = args.out
    if output is None:
        output = (args.data.with_name(args.data.stem+'.labelled.json') if args.labels_only else
                  render_report.output_path(SimpleNamespace(out=None, kb_id=None, no_sidecar=False), payload))
    if args.labels_only and output.resolve()==args.data.resolve():
        parser.error('标签输出不能覆盖输入原稿')
    work = output.with_name(output.stem+'.matching')
    try:
        labelled = label_report(payload, cases, args.log_dir, work, args.api_base,args.classifier_model)
    except ValueError as error:
        parser.error(str(error))
    labelled_path = work/'labelled_report.json'
    unresolved = []
    for fault in labelled.get('faults') or [labelled]:
        conclusion = fault.get('conclusion')
        if not complete_classification(conclusion):
            component = (conclusion or {}).get('component')
            component_hint = f'脚本选定「{component}」' if component else '脚本未选出组件'
            unresolved.append(f"{fault.get('id') or 'conclusion'}（{component_hint}）")
    if not unresolved:
        try:
            attach_trace_counts(labelled, args.api_base or os.environ.get('WITTY_API_BASE'), args.trace_stats)
        except (ValueError, OSError) as error:
            parser.error(str(error))
    labelled_path.write_text(json.dumps(labelled, ensure_ascii=False, indent=2)+'\n')
    if unresolved:
        print(f"故障 {', '.join(unresolved)} 需要补齐故障分类。"
              f"请查看 {labelled_path}，从 log_label.json 为已选组件补选类型，"
              '组件未定时选择完整路径。将完整路径填入原稿对应故障的 classification_fallback 后重跑。',
              file=sys.stderr)
        return 2
    if args.labels_only:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(labelled_path.read_text())
        print(output)
        return 0
    render_args = [str(labelled_path), str(output)]
    if args.allow_incomplete:
        render_args.append('--allow-incomplete')
    return render_report.main(render_args)


if __name__=='__main__':
    raise SystemExit(main())
