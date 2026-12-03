"""Explicit alternative to K4, using a supplied trained model and shared features."""
import json
from pathlib import Path
import feature_vectors
import fixed_matching
import portable_classifier


def features(profile,structured,raw,rows,view):
    values=feature_vectors.build_observations(profile,structured,raw)
    if view=='base_observations':
        return {k:v for k,v in values.items() if k.startswith(('query:legacy:','query:semantic:'))}
    if view=='all_observations':return values
    if view=='all_observations_and_retrieval':
        values.update(feature_vectors.retrieval_features(rows))
        for label in feature_vectors.LABELS:
            candidates=[r for r in rows if r['first_level_label']==label]
            if candidates:
                for key,value in candidates[0].get('all_feature_values',{}).items():
                    values[f'retrieval:{label}:all:{key}:known']=float(value is not None)
                    values[f'retrieval:{label}:all:{key}']=value or 0.
        return values
    raise ValueError('Unknown classifier feature view')


def apply_classifier(result, profile, structured, raw, model):
    if isinstance(model,(str,Path)):model=json.loads(Path(model).read_text())
    if model.get('metadata',{}).get('feature_version')!=feature_vectors.VERSION:
        raise ValueError('Classifier feature version does not match current extractor')
    if result['decision']['method'] in ('misoperation_rule','user_usage_rule'):return result
    values=features(profile,structured,raw,result['candidates'],model['view'])
    if model['feature_names'] and not any(values.get(name) for name in model['feature_names']):
        reason = 'classifier_features_unknown_to_model' if any(values.values()) else 'classifier_observations_unavailable'
        vote = result['decision'] if result['policy'] == fixed_matching.POLICY else result['retrieval_decision']
        decision = {**vote, 'fallback_reason': reason, 'fallback_used': True}
        result.update(decision=decision, fallback_used=True, disagreement=False)
    else:
        decision=portable_classifier.predict(model,values)
        decision.update(method='explicit_classifier',model_id=model['metadata']['model_id'],
                        policy='all-feature-classifier-v1')
        reference_label = result['retrieval_decision']['label']
        result.update(decision=decision, policy=decision['policy'], fallback_used=False,
                      disagreement=bool(reference_label and reference_label != decision['label']))
    if 'label_vote' in result:
        result['label_vote'] = decision
    result.pop('knowledge_candidates', None)
    return result


def match(profile,cases,structured,raw,model):
    result = fixed_matching.match(profile,cases,structured,raw)
    return apply_classifier(result, profile, structured, raw, model)
