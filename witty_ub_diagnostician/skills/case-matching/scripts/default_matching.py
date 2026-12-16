"""Versioned report classifier with all-feature cosine K4 fallback."""
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack
from functools import lru_cache
import gzip
import hashlib
from itertools import combinations
import json
import math
from multiprocessing import current_process
from pathlib import Path
import re

import baseline_matching
import cosine_matching
import feature_vectors
import fixed_matching
import mined_log_features_v2 as extraction
import portable_classifier
import model_registry
import peer_activity
import software_evidence
import family_training

POLICY='numeric-units-classifier-cosine-fallback-v1'
ASSETS=Path(__file__).resolve().parents[1]/'assets/default_label_policy'
CLASSIFIER_METHODS = {'numeric_units': 'numeric_units_classifier', 'all_context_v2': 'all_context_classifier'}
COMPONENT_LABELS = feature_vectors.COMPONENT_LABELS


def digest(value):return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def training_corpus_digest(sources):
    """Bind the effective training corpus to log content, features and component labels."""
    rows = {}
    for source in sources:
        content = source.get('log_content_sha256')
        labels = source.get('labels')
        if not content or not labels or content in rows:
            return None
        rows[content] = [digest(source['vector']), sorted(set(labels))]
    return digest(rows) if rows else None


@lru_cache(maxsize=8)
def load_file(path,expected_sha=None):
    path=Path(path)
    if expected_sha and hashlib.sha256(path.read_bytes()).hexdigest()!=expected_sha:
        raise ValueError('Runtime asset checksum mismatch: '+path.name)
    with (gzip.open if path.suffix=='.gz' else open)(path,'rt',encoding='utf-8') as stream:return json.load(stream)


def asset(kind,assets_dir=None):
    directory=Path(assets_dir) if assets_dir is not None else model_registry.active_directory() or ASSETS
    # Packaged assets can be refreshed in place. Cache the payloads by their verified hash.
    manifest=json.loads((directory/'manifest.json').read_bytes())
    if manifest.get('feature_version',extraction.VERSION)!=extraction.VERSION:
        raise ValueError('Runtime asset feature version mismatch')
    for name,expected in manifest.get('extractor_sha256',{}).items():
        if hashlib.sha256((Path(__file__).parent/name).read_bytes()).hexdigest()!=expected:
            raise ValueError('Runtime extractor differs from trained assets: '+name)
    item=manifest['files'][kind]
    return load_file(str(directory/item['path']),item['sha256'])


def unknown_context(reason='logs_unavailable'):
    return {'schema_version':extraction.VERSION,'families':{key:{} for key in (
        'all_context','templates','sequences','numeric_units','conditioned','contrasts','temporal')},
        'provenance':{'source':'unavailable','reason':reason,'files':[],'rows':0}}


def identities(payload):
    basic=payload.get('basic_info') or {};values=[]
    if basic.get('kb_id'):values.append('kb_id:'+str(basic['kb_id']))
    report_id=(payload.get('report') or {}).get('report_id')
    if report_id:values.append('report_id:'+str(report_id))
    for key in ('kb_name','log_file'):
        if basic.get(key):values.append('name:'+str(basic[key]))
    return sorted(set(values))


def report_observation_key(payload):
    """Bind frozen features to both the source identity and the report evidence."""
    return digest([identities(payload), fixed_matching.extract_report(payload)[:2]])


_SCAN_LOG_DIR = object()


def _parallel_context(log_dir, files, v1_future):
    # V2 reads only the file manifest from V1 until it merges the feature families.
    # Use the fixed scan's manifest so both processes can work independently.
    partial = {'families': {}, 'provenance': {'files': files}}
    extra = extraction.upgrade(partial, log_dir, expected_files=files)
    context = v1_future.result()
    if context['provenance']['files'] != files:
        raise ValueError('Log files changed during parallel feature extraction')
    context['families'].update(extra['families'])
    context['schema_version'] = extra['schema_version']
    return context


def observe(payload, log_dir=None, *, peer_witness=_SCAN_LOG_DIR, software_witness=_SCAN_LOG_DIR,
            parallel=False):
    with ExitStack() as stack:
        v1_future = None
        if parallel and log_dir is not None and not current_process().daemon:
            try:
                pool = stack.enter_context(ProcessPoolExecutor(max_workers=1))
                v1_future = pool.submit(extraction.v1.scan, log_dir)
            except (OSError, NotImplementedError):
                # Some runtimes restrict process creation or shared semaphores.
                pass
        profile, structured, raw = fixed_matching.extract_report(payload, log_dir)
        if v1_future is not None:
            context = _parallel_context(log_dir, raw['provenance']['files'], v1_future)
        else:
            context = extraction.scan(log_dir) if log_dir is not None else unknown_context()
    witness = peer_activity.scan(log_dir)[0] if peer_witness is _SCAN_LOG_DIR else peer_witness
    if witness:
        context['peer_activity'] = witness
    if software_witness is _SCAN_LOG_DIR:
        software_witness, = software_evidence.scan(log_dir, [software_evidence.report_anchors(payload)])
    if software_witness:
        context['software_evidence'] = software_witness
    return profile,structured,raw,context


def validate_model(model):
    if model.get('schema_version')!=portable_classifier.VERSION or model.get('kind')!='logistic':
        raise ValueError('Expected portable Logistic model')
    view = model.get('view')
    if view not in CLASSIFIER_METHODS or model.get('metadata',{}).get('feature_version')!=extraction.VERSION:
        raise ValueError('Classifier feature version mismatch')
    names=model['feature_names'];classes=model['classes'];weights=model['coefficients'];intercept=model['intercept']
    rows=1 if len(classes)==2 else len(classes)
    if len(weights)!=rows or len(intercept)!=rows or any(len(w)!=len(names) for w in weights):
        raise ValueError('Invalid numeric classifier dimensions')
    if len(classes)<2 or len(set(classes))!=len(classes) or not set(classes)<=set(COMPONENT_LABELS):
        raise ValueError('Classifier label scope mismatch')
    if any(not math.isfinite(v) for w in weights for v in w) or any(not math.isfinite(v) for v in intercept):
        raise ValueError('Invalid numeric classifier coefficients')


def verify_packaged_assets():
    """Check the packaged hashes and schemas without consulting the active registry."""
    model = asset('numeric_classifier', ASSETS)
    validate_model(model)
    bank = asset('cosine_bank', ASSETS)
    if bank['schema_version'] != cosine_matching.VERSION:
        raise ValueError('Unsupported cosine reference bank')
    manifest = json.loads((ASSETS/'manifest.json').read_bytes())
    sources = bank['sources']
    keys = {source.get('report_observation_key') for source in sources}
    if None in keys or len(keys) != len(sources) or len(keys) != manifest['files']['cosine_bank']['reports']:
        raise ValueError('Incomplete packaged report observations')
    reference_ids = {case['source_id'] for case in bank['cases']}
    source_ids = {source['source_id'] for source in sources}
    if len(source_ids) != len(sources) or not reference_ids <= source_ids or len(reference_ids) != manifest['reference_reports']:
        raise ValueError('Invalid packaged K4 reference sources')
    return model['metadata'].get('model_id')


def _predict_classifier(model, features, known_features, scope='report'):
    decision=portable_classifier.predict(model,features)
    model_id=model['metadata'].get('model_id') or 'external-'+digest({
        'weights':model['coefficients'],'intercept':model['intercept']})[:12]
    view = model['view']
    decision.update(method=CLASSIFIER_METHODS[view], model_id=model_id, model_scope=scope)
    feature_count_field = 'known_numeric_features' if view == 'numeric_units' else 'known_classifier_features'
    decision[feature_count_field] = len(known_features)
    return decision


def predict_numeric(model,numeric):
    """Portable numeric inference for historical fold-local evaluation."""
    validate_model(model)
    if model['view'] != 'numeric_units':
        raise ValueError('Expected numeric_units classifier')
    known = {key for key in model['feature_names'] if numeric.get(key)}
    return _predict_classifier(model, numeric, known)


def mami_fuse(rows,mami_hit=False,mami_weight=0.):
    """mami 硬件通道后处理：对本轮 mami 命中的查询，给一级标签为「硬件故障」的
    候选按 mami_weight 做加性加分并重排（不改模型、不进训练）。"""
    if not (mami_hit and mami_weight):return rows
    for row in rows:
        if row.get('first_level_label')=='硬件故障':
            row['score_norm']=min(1.,row.get('score_norm',0.)+mami_weight)
            row['score_raw']=row['score_norm']
    return sorted(rows,key=lambda r:-r['score_norm'])


def rank_knowledge(query, references, cases, decision, excluded_sources=(), query_identities=()):
    """Rank confirmed cases, optionally within the component selected by the model."""
    if not cases or (decision is not None and not decision['label']):
        return []
    eligible = [case for case in cases if case.get('status') == 'confirmed' and case.get('label')]
    if decision is not None:
        second = decision.get('second_level_label') if decision['method'] == 'misoperation_rule' else None
        eligible = [case for case in eligible if case['label'] == decision['label']
                    and (not second or case.get('second_level_label') == second)]
    if not eligible:
        return []
    if references.get('schema_version') != cosine_matching.VERSION:
        references = {'schema_version': cosine_matching.VERSION, 'sources': [], 'cases': []}
    rows, _ = cosine_matching.rank(query, references, eligible, excluded_sources, query_identities,
                                   labels={case['label'] for case in eligible}, require_shared_evidence=True)
    return [row for row in rows if row['score_norm'] > 0]


def _transport_suggestion(matched, cases, allowed_labels, query_identities):
    """Use transport-compatible neighbours only when the fault has direct log support."""
    decision = matched['decision']
    rule = (decision.get('transport_evidence') or {}).get('rule')
    prefixes = {'rpc_peer_failure': '网卡故障-', 'ub_completion': 'ub端口故障-',
                'ub_receive': 'ub端口故障-', 'ub_bidirectional_wait': 'ub端口故障-'}
    if decision['label'] != '硬件故障' or rule not in prefixes:
        return None
    eligible = {c['id']: c for c in cases or () if c.get('status') == 'confirmed'
                and c.get('label') == decision['label'] and c.get('second_level_label') in allowed_labels}
    seen = set(query_identities)
    sources = set(matched.get('excluded_source_ids', ()))
    neighbours = []
    for row in matched.get('knowledge_candidates', ()):
        case = eligible.get(row['case_id'])
        if not case or row['score_norm'] <= 0:
            continue
        source = case.get('source_id') or case['id']
        identities = set(case.get('identity') or ())
        if source in sources or seen & identities:
            continue
        sources.add(source)
        seen.update(identities)
        neighbours.append(case)
        if len(neighbours) == 3:
            break
    support = defaultdict(list)
    for case in neighbours:
        label = case['second_level_label']
        if label.startswith(prefixes[rule]):
            support[label].append(case['id'])
    if not support:
        return None
    # A wait timeout alone is non-specific. Require agreement across sources.
    label = next(iter(support))
    if rule == 'ub_bidirectional_wait':
        label = max(support, key=lambda key: len(support[key]))
        if len(support[label]) < 2:
            return None
    return {'label': label, 'supporting_case_ids': support[label], 'reason': rule,
            'method': 'transport_case_match'}


def suggest_second_level(fault_modes, matched, cases, allowed_labels, query_identities=(), query_vector=None):
    """Predict the second-level label from concept-key cosine similarity within the
    component selected by the model; fall back to same-mode case consensus."""
    if not allowed_labels:
        return {'label': None, 'reason': 'no_allowed_second_level_labels'}
    first = matched['decision']['label']
    if first == 'URMA故障' and matched['decision'].get('override_method') == 'urma_post_api':
        label = 'URMA故障-数据通信API返回值异常'
        if label in allowed_labels:
            return {'label': label, 'method': 'trace_evidence', 'rule': 'urma_post_api'}
    transport = _transport_suggestion(matched, cases, allowed_labels, query_identities)
    if transport:
        return transport
    concept_keys = [key for key, value in (query_vector or {}).items()
                    if value and key.startswith('query:semantic:C:')]
    if len(concept_keys) >= 2:
        references = {'schema_version': cosine_matching.VERSION, 'sources': [], 'cases': []}
        reference_cases = [case for case in cases or [] if case.get('status') == 'confirmed'
                           and case.get('label') == first and case.get('second_level_label') in allowed_labels]
        if reference_cases:
            rows, _ = cosine_matching.rank(query_vector, references, reference_cases, (),
                                           tuple(query_identities), labels={first},
                                           require_shared_evidence=False,
                                           key_prefixes=('query:semantic:C:',))
            rows = [row for row in rows if row['score_norm'] > 0]
            # Guard: a single shared concept key makes every candidate score 1.0, so an
            # unresolved tie must fall back to the mode-consensus path instead.
            if len(rows) >= 2 and rows[0]['score_norm'] <= rows[1]['score_norm']:
                rows = []
            if rows:
                label = rows[0]['second_level_label']
                support = []
                for row in rows:
                    if row['second_level_label'] != label:
                        break
                    support.append(row['case_id'])
                return {'label': label, 'supporting_case_ids': support,
                        'reason': 'concept_key_similarity'}
    modes = {mode for mode in fault_modes if re.fullmatch(baseline_matching.MODE_PART, mode)}
    if not modes:
        return {'label': None, 'reason': 'no_fault_failure_mode'}

    eligible = {case['id']: case for case in cases or [] if case.get('status') == 'confirmed'
                and case.get('label') == first and case.get('second_level_label') in allowed_labels}
    query_identities = set(query_identities)
    labels = set()
    support_by_mode = defaultdict(list)
    for row in matched.get('knowledge_candidates', matched['candidates']):
        case = eligible.get(row['case_id'])
        if not case or row['score_norm'] <= 0:
            continue
        identities = set(case.get('identity') or [])
        if query_identities & identities:
            continue
        identities.add('case_source:' + (case.get('source_id') or case['id']))
        case_modes = set((case.get('profile') or {}).get('failure_mode_ids') or [])
        case_modes.update((case.get('structured') or {}).get('modes') or [])
        for mode in modes & case_modes:
            support_by_mode[mode].append((case['id'], identities))
            labels.add(case['second_level_label'])

    if len(labels) > 1:
        return {'label': None, 'reason': 'conflicting_case_labels'}

    for mode, support in sorted(support_by_mode.items()):
        for (first_id, first_source), (case_id, source) in combinations(support, 2):
            if first_source.isdisjoint(source):
                return {'label': next(iter(labels)), 'failure_mode_id': mode,
                        'supporting_case_ids': [first_id, case_id]}
    return {'label': None, 'reason': 'insufficient_case_support'}


def _template_vote(decision, features, references, cases, excluded, identities):
    rows, _ = cosine_matching.rank(features, references, cases, excluded, identities,
                                   key_prefixes=('mined2:templates:',))
    vote = cosine_matching.decide(rows)
    decision['template_k4'] = {key: vote[key] for key in
                               ('label', 'vote_method', 'distribution', 'supporting_case_ids')}
    return vote, rows


def _review_hardware(decision, facts, retrieval, rows, features, references, cases, excluded, identities):
    """Review raw hardware predictions only. A recovered read or timed-out write alone is ambiguous."""
    if (decision['label'] != '硬件故障' or decision.get('override_method')
            or decision.get('transport_evidence') or len(rows) < 2 or rows[1]['score_norm'] <= 0):
        return
    if (facts.get('remote_replica_recovery') and retrieval['label'] == 'OS故障'
            and retrieval['vote_method'] == 'top1_margin'):
        rule, candidate = 'remote_replica_recovery', rows[0]
    elif (facts.get('create_then_set_timeout') and rows[0]['first_level_label'] == '硬件故障'
          and rows[1]['first_level_label'] == '容器故障'
          and sorted(decision['scores'], key=decision['scores'].get, reverse=True)[1:2] == ['容器故障']):
        rule, candidate = 'create_then_set_timeout', rows[1]
    else:
        return

    vote, templates = _template_vote(decision, features, references, cases, excluded, identities)
    label = candidate['first_level_label']
    if (vote['vote_method'] != 'top1_margin' or vote['label'] != label
            or templates[0]['case_id'] != candidate['case_id'] or templates[1]['score_norm'] <= 0):
        return
    if label == '容器故障':
        # Require corroboration from a second source when reversing the full-vector ranking.
        sources = {r['source_id'] for r in templates[:3]
                   if r['first_level_label'] == label and r['score_norm'] > 0}
        if len(sources) < 2:
            return
    step = dict(rule=rule, label=label, rows=facts[rule], full_case_id=candidate['case_id'],
                template_matches=[{k: r[k] for k in ('case_id', 'source_id', 'first_level_label', 'score_norm')}
                                  for r in templates[:3]])
    decision['software_selection'] = dict(previous_label=decision['label'], previous_method=decision['method'],
                                          steps=[step])
    decision.update(classifier_label=decision['label'], label=label, override_method=rule)


def match(profile,cases=None,structured=None,raw=None,context=None,*,model=None,references=None,
          query_identities=(),excluded_sources=(),allow_classifier=True,fallback_reason=None,assets_dir=None,
          mami_hit=False,mami_weight=0.,knowledge_cases=None,include_catalog_candidates=False,
          scope='report',report_log_content_sha256=None):
    baseline_matching.validate_profile(profile)
    # Pin both assets once per prediction; an atomic activation cannot mix bundles.
    if assets_dir is None:assets_dir=model_registry.active_directory() or ASSETS
    if model is None and allow_classifier:
        try:
            disabled=load_file(str(Path(assets_dir)/'manifest.json')).get('classifier_disabled_reason')
            if disabled:allow_classifier=False;fallback_reason='insufficient_training_data: '+disabled
        except (OSError,ValueError,KeyError):pass
    context=context or unknown_context()
    if context.get('schema_version')!=extraction.VERSION:context=unknown_context('feature_version_mismatch')
    query_identities=sorted(set(query_identities)|set(context.get('provenance',{}).get('source_identities',[])))
    misoperation_codes=set(profile['status_codes'])&baseline_matching.legacy.MISOPERATION_FAULT_CODES
    if knowledge_cases is None:
        knowledge_cases = cases
    if misoperation_codes and not knowledge_cases:
        decision=fixed_matching.decide(profile,structured,raw,[]);decision['policy']=POLICY
        return {'policy':POLICY,'decision':decision,'retrieval_decision':decision,'candidates':[],
                'knowledge_candidates':[], 'feature_usage':{'business_rule':'misoperation_rule'},
                'fallback_used':False,'disagreement':False}
    reference_error=None
    if references is None:
        try:references=asset('cosine_bank',assets_dir)
        except (OSError,ValueError,KeyError) as error:
            references={'schema_version':cosine_matching.VERSION,'sources':[],'cases':[]}
            reference_error=str(error)
    excluded=set(excluded_sources)
    hashes=sorted(f['sha256'] for f in context.get('provenance',{}).get('files',[]))
    fingerprint=digest(hashes) if hashes else None
    for source in references['sources']:
        source_hash = source.get('log_content_sha256')
        if source_hash and source_hash in (fingerprint, report_log_content_sha256):excluded.add(source['source_id'])
        if set(query_identities)&set(source.get('identity',[])):excluded.add(source['source_id'])
    base=cosine_matching.observed_vector(profile,structured,raw)
    all_features=extraction.vector('all_context_v2',base,context)
    if misoperation_codes:
        decision=fixed_matching.decide(profile,structured,raw,[]);decision['policy']=POLICY
        return {'policy':POLICY,'decision':decision,'retrieval_decision':decision,'candidates':[],
                'knowledge_candidates':rank_knowledge(all_features,references,knowledge_cases,decision,
                                                     excluded,query_identities),
                'feature_usage':{'business_rule':'misoperation_rule'},'fallback_used':False,'disagreement':False}
    try:rows,coverage=cosine_matching.rank(all_features,references,cases,excluded,query_identities)
    except ValueError as error:
        rows=[];coverage={'reference_sources':0,'known_query_features':0,'reason':'invalid_reference_bank'}
        reference_error=str(error)
    rows=mami_fuse(rows,mami_hit,mami_weight)
    retrieval=cosine_matching.decide(rows);numeric=extraction.vector('numeric_units',base,context)
    reason=fallback_reason if not allow_classifier else None;decision=None
    classifier_view = 'numeric_units'
    pending_retry = None
    if allow_classifier:
        reason_prefix = 'numeric'
        try:
            if model is None:model=asset('numeric_classifier',assets_dir)
            elif isinstance(model,(str,Path)):model=load_file(str(model))
            if model.get('view') == 'all_context_v2':
                classifier_view = 'all_context_v2'
                reason_prefix = 'all_context'
            validate_model(model)
            features = all_features if classifier_view == 'all_context_v2' else numeric
            known = {key for key in model['feature_names'] if features.get(key)}
            if not any(features.values()):
                reason = f'{reason_prefix}_observations_unavailable'
            elif not known:
                reason = f'{reason_prefix}_features_unknown_to_model'
            else:
                decision = _predict_classifier(model, features, known, scope)
                if classifier_view == 'all_context_v2' and model['metadata'].get('family_weights') == family_training.WEIGHTS:
                    ranked = sorted(decision['scores'], key=decision['scores'].get, reverse=True)
                    override = peer_activity.select_override(ranked, context.get('peer_activity'), decision['scores'])
                    if override and override[0] == 'retry_needs_template_vote':
                        pending_retry = override[1]
                    elif override:
                        method, witness = override
                        decision.update(label='硬件故障', classifier_label='Worker故障',
                                        override_method=method, peer_activity=witness)
        except (OSError,ValueError,KeyError,TypeError,AttributeError) as error:
            reason=f'{reason_prefix}_model_unavailable: {error}'
    if decision is None:
        decision=dict(retrieval);decision['fallback_reason']=reason or 'classifier_not_applicable'
    if mami_hit and mami_weight:
        decision=dict(retrieval);decision.update(method='mami_fused_cosine_k4',mami_applied=True,
                                                  mami_weight=mami_weight,fallback_reason='mami_fusion')
    elif (pending_retry or
          (decision.get('override_method') == 'two_target_retry_recovery' and retrieval['label'] == 'OS故障')):
        template_vote, _ = _template_vote(decision, all_features, references, cases, excluded, query_identities)
        if pending_retry:
            if template_vote['label'] == '硬件故障':
                decision.update(label='硬件故障', classifier_label='Worker故障', peer_activity=pending_retry,
                                override_method='two_target_retry_template_consensus')
        elif template_vote['label'] == 'OS故障':
            decision.update(label='OS故障', override_method='two_target_retry_os_consensus')
    used_classifier = decision['method'] in CLASSIFIER_METHODS.values()
    if (decision['method'] == CLASSIFIER_METHODS['all_context_v2']
            and model['metadata'].get('family_weights') == family_training.WEIGHTS):
        facts = context.get('software_evidence') or {}
        software_evidence.apply(decision, facts)
        _review_hardware(decision, facts, retrieval, rows, all_features, references, cases, excluded, query_identities)
    decision.update(policy=POLICY,fallback_used=not used_classifier)
    disagreement=bool(used_classifier and retrieval['label'] and
                      decision['label']!=retrieval['label'])
    result = {'policy':POLICY,'engine':POLICY,'decision':decision,'retrieval_decision':retrieval,'candidates':rows,
        'query_features':all_features,
        'knowledge_candidates':rank_knowledge(all_features,references,knowledge_cases,decision,
                                             excluded,query_identities),
        'fallback_used':decision['fallback_used'],'disagreement':disagreement,'excluded_source_ids':sorted(excluded),
        'feature_usage':{'classifier_view':classifier_view,'fallback_view':'all_context_v2',
            'numeric_feature_count':len(numeric),'cosine':coverage,'reference_error':reference_error,
            'context_source':context.get('provenance',{}).get('source')}}
    if include_catalog_candidates:
        result['catalog_candidates'] = rank_knowledge(
            all_features, references, knowledge_cases, None, excluded, query_identities,
        )
    return result


def match_report(payload,cases=None,log_dir=None,**kwargs):
    profile,structured,raw,context=observe(payload,log_dir)
    return match(profile,cases,structured,raw,context,query_identities=identities(payload),**kwargs)
