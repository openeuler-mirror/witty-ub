"""Publish a verified runtime K4 snapshot for use before the first import completes."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path

import skill_runtime  # Locate the Agent scripts.
import default_matching as runtime
import match_cases


def package(assets, version, confirmed):
    manifest_path = assets / 'manifest.json'
    manifest = json.loads(manifest_path.read_bytes())
    seed = runtime.asset('cosine_bank', assets)
    bank = runtime.asset('cosine_bank', version)
    if (runtime.asset('numeric_classifier', assets) != runtime.asset('numeric_classifier', version)
            or runtime.training_corpus_digest(bank['sources']) != manifest['classifier_reuse']['training_corpus_sha256']):
        raise ValueError('Runtime corpus or weights differ from the packaged training run')

    # The trainer needs the original archive lookup keys, which are absent in published bundles.
    frozen = {s['log_content_sha256']: s for s in seed['sources']}
    sources = []
    for source in bank['sources']:
        old = frozen.pop(source['log_content_sha256'])
        if source['vector'] != old['vector'] or not set(source['identity']).intersection(old['identity']):
            raise ValueError('Mismatched report observations: ' + source['source_id'])
        sources.append({
            **old, 'archive_name': old.get('archive_name', Path(old['source_id']).name),
            'source_id': source['source_id'], 'identity': source['identity'],
        })
    if frozen or len(sources) != len(seed['sources']):
        raise ValueError('Incomplete runtime report inventory')

    # Keep the live ranking order for ties. Database UUIDs change on reimport.
    pending = {c['id']: c for c in bank['cases']}
    cases = []
    for item in confirmed:
        if not item.get('label'):
            continue
        ref = pending.pop(item['id'])
        if (item['status'] != 'confirmed' or not item['verification_closed']
                or (item['source_id'], item['label']) != (ref['source_id'], ref['label'])):
            raise ValueError('Unverified or outdated runtime case: ' + item['id'])
        cases.append({
            **{k: item[k] for k in ('source_id', 'label', 'second_level_label', 'identity',
                                     'profile', 'structured', 'status', 'verification_closed')},
            'source_fault_id': ref['source_fault_id'],
            'id': ref['source_id'] + '#' + ref['source_fault_id'],
        })
    if pending or len({c['id'] for c in cases}) != len(bank['cases']):
        raise ValueError('Incomplete or ambiguous confirmed case snapshot')
    payload = json.dumps({**bank, 'sources': sources, 'cases': cases}, ensure_ascii=False,
                         allow_nan=False, sort_keys=True, separators=(',', ':')).encode()
    content = gzip.compress(payload, compresslevel=6, mtime=0)
    entry = manifest['files']['cosine_bank']
    entry['sha256'] = hashlib.sha256(content).hexdigest()
    manifest.update(reference_reports=len({c['source_id'] for c in cases}), reference_cases=len(cases),
                    reference_version=version.name, confirmed_case_count=len(confirmed))
    path = assets / entry['path']
    tmp = path.with_suffix('.tmp')
    tmp.write_bytes(content)
    tmp.replace(path)
    tmp = manifest_path.with_suffix('.tmp')
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n')
    tmp.replace(manifest_path)
    if assets == runtime.ASSETS:
        runtime.verify_packaged_assets()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', type=Path, required=True)
    parser.add_argument('--api-base', required=True)
    args = parser.parse_args()
    package(runtime.ASSETS, args.version, match_cases.fetch_report_cases(args.api_base))
