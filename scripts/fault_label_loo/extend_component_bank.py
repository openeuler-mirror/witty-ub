"""Add observations for previously unrepresented components from a verified training run."""
import argparse
import gzip
import json
from pathlib import Path

from prepare_domain_component_loo import file_sha, read_gzip
from score_domain_component_loo import DEFAULT_TAXONOMY, read_targets
import default_matching as runtime


def extend(assets, observations, reports, ground_truth):
    """Preserve existing reference IDs and require agreement between report and CSV labels."""
    manifest_path = assets / 'manifest.json'
    manifest = json.loads(manifest_path.read_text())
    for path, key in ((observations, 'observations_sha256'), (ground_truth, 'gt_sha256'),
                      (DEFAULT_TAXONOMY, 'taxonomy_sha256')):
        if file_sha(path) != manifest[key]:
            raise ValueError(f'Input differs from the packaged training run: {path}')
    bank = runtime.asset('cosine_bank', assets)
    covered = {case['label'] for case in bank['cases']}
    identities = {identity for source in bank['sources'] for identity in source['identity']}
    rows = read_gzip(observations)['reports']
    targets = read_targets(ground_truth.read_bytes(), DEFAULT_TAXONOMY.read_bytes(), rows)
    for row, target in zip(rows, targets, strict=True):
        labels = {fault['component'] for fault in target['faults']}
        if labels <= covered:
            continue
        source = row['source_id']
        path = reports / source
        if file_sha(path) != row['report_sha256'] or labels != {f['component'] for f in row['faults']}:
            raise ValueError(f'Report observations and labels must match the verified source: {source}')
        if not labels <= set(runtime.COMPONENT_LABELS) or identities.intersection(row['identity']):
            raise ValueError(f'Unexpected label or overlapping reference source: {source}')
        report = json.loads(path.read_text())
        bank['sources'].append({
            'source_id': source, 'identity': row['identity'],
            'log_content_sha256': runtime.digest(sorted(f['sha256'] for f in row['log_files'])),
            'report_observation_fingerprint': runtime.digest(runtime.fixed_matching.extract_report(report)[:2]),
            'vector': runtime.extraction.vector('all_context_v2', row['base'], row['context']),
        })
        identities.update(row['identity'])
        for fault in row['faults']:
            bank['cases'].append({'id': source + '#' + fault['fault_id'], 'source_id': source,
                                  'identity': row['identity'], 'label': fault['component']})
    if len(bank['sources']) == manifest['reference_reports']:
        return
    entry = manifest['files']['cosine_bank']
    path = assets / entry['path']
    path.write_bytes(gzip.compress(json.dumps(bank, ensure_ascii=False, allow_nan=False).encode(), mtime=0))
    entry['sha256'] = file_sha(path)
    manifest.update(reference_reports=len(bank['sources']), reference_cases=len(bank['cases']))
    manifest.pop('reference_training_seed', None)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('assets', 'observations', 'reports', 'ground-truth'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    extend(args.assets, args.observations, args.reports, args.ground_truth)
