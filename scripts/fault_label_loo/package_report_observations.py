"""Refresh all report observations in the K4 bank, retaining verified reference case IDs."""
import argparse
from collections import Counter
import gzip
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

from prepare_domain_component_loo import file_sha, read_gzip
import default_matching as runtime


def archive_name(source):
    return source.get('archive_name', Path(source['source_id']).name)


def archive_classifier_reuse(archive, sources, model, model_sha):
    """Derive the original deployment's reuse baseline from the frozen report archive."""
    metadata = model['metadata']
    by_name = {archive_name(source): source for source in sources}
    training_names = set(metadata['training_source_ids'])
    if len(by_name) != len(sources) or set(by_name) != training_names:
        return None
    labeled = []
    with ZipFile(archive) as reports:
        for entry in reports.infolist():
            if entry.is_dir() or not entry.filename.endswith('.json'):
                continue
            source = by_name.pop(Path(entry.filename).name, None)
            if source is None:
                return None
            payload = json.loads(reports.read(entry))
            if runtime.report_observation_key(payload) != source['report_observation_key']:
                return None
            components = {(fault.get('conclusion') or {}).get('component') for fault in payload['faults']}
            labels = sorted(components.intersection(model['classes']))
            labeled.append({**source, 'labels': labels})
    counts = Counter(label for source in labeled for label in source['labels'])
    if by_name or len(labeled) != metadata['training_reports'] or counts != metadata['class_counts']:
        return None
    corpus_sha = runtime.training_corpus_digest(labeled)
    training_sha = metadata.get('training_corpus_sha256')
    if corpus_sha is None or (training_sha and corpus_sha != training_sha):
        return None
    return {'training_corpus_sha256': corpus_sha, 'model_sha256': model_sha,
            'label_source': 'offline_ground_truth' if training_sha else 'packaged_report_archive'}


def package(assets, archive, observations):
    manifest_path = assets / 'manifest.json'
    manifest = json.loads(manifest_path.read_bytes())
    if file_sha(observations) != manifest['observations_sha256']:
        raise ValueError('Frozen observations differ from the verified training run')
    if manifest['feature_version'] != runtime.extraction.VERSION:
        raise ValueError('Feature extractor version mismatch')
    for name, expected in manifest['extractor_sha256'].items():
        if file_sha(Path(runtime.__file__).parent / name) != expected:
            raise ValueError(f'Extractor checksum mismatch: {name}')

    rows = read_gzip(observations)['reports']
    remaining = {row['source_id']: row for row in rows}
    if len(remaining) != len(rows) or not rows:
        raise ValueError('Empty or duplicate frozen report inventory')
    bank = runtime.asset('cosine_bank', assets)
    reference_ids = {case['source_id'] for case in bank['cases']}
    references = {archive_name(s): s for s in bank['sources'] if s['source_id'] in reference_ids}
    if len(references) != len(reference_ids):
        raise ValueError('Missing or ambiguous K4 reference sources')
    sources = []
    keys = set()
    with ZipFile(archive) as reports:
        for entry in reports.infolist():
            if entry.is_dir() or not entry.filename.endswith('.json'):
                continue
            name = Path(entry.filename).name
            row = remaining.pop(name, None)
            data = reports.read(entry)
            if row is None or hashlib.sha256(data).hexdigest() != row['report_sha256']:
                raise ValueError(f'Missing or stale observations for {name}')
            payload = json.loads(data)
            key = runtime.report_observation_key(payload)
            if key in keys or not row['identity'] or row['identity'] != runtime.identities(payload):
                raise ValueError(f'Ambiguous report identity: {name}')
            if not row['log_files'] or not any(row['context']['families']['numeric_units'].values()):
                raise ValueError(f'Missing numeric log observations: {name}')
            keys.add(key)
            reference = references.pop(name, None)
            identity = set(row['identity'])
            if reference:
                if identity.isdisjoint(reference['identity']):
                    raise ValueError(f'K4 reference identity mismatch: {name}')
                identity.update(reference['identity'])
            sources.append({
                'source_id': reference['source_id'] if reference else name,
                'archive_name': name,
                'identity': sorted(identity),
                'report_observation_key': key,
                'report_observation_fingerprint': runtime.digest(runtime.fixed_matching.extract_report(payload)[:2]),
                'vector': runtime.extraction.vector('all_context_v2', row['base'], row['context']),
                'log_content_sha256': runtime.digest(sorted(f['sha256'] for f in row['log_files'])),
            })
    if remaining or references:
        raise ValueError(f'Archive missing {len(remaining)} frozen reports or {len(references)} reference sources')

    model = runtime.asset('numeric_classifier', assets)
    reuse = archive_classifier_reuse(archive, sources, model, manifest['files']['numeric_classifier']['sha256'])
    path = assets / 'cosine_bank.json.gz'
    encoded = json.dumps({**bank, 'sources': sources}, ensure_ascii=False, allow_nan=False, sort_keys=True,
                         separators=(',', ':')).encode()
    tmp = path.with_suffix('.tmp')
    tmp.write_bytes(gzip.compress(encoded, compresslevel=6, mtime=0))
    tmp.replace(path)
    manifest['files'].pop('report_observations', None)
    manifest['files']['cosine_bank'] = {
        'path': path.name, 'sha256': file_sha(path), 'reports': len(sources),
        'archive_sha256': file_sha(archive),
    }
    manifest.pop('classifier_reuse', None)
    if reuse is not None:
        manifest['classifier_reuse'] = reuse
    tmp = manifest_path.with_suffix('.tmp')
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n')
    tmp.replace(manifest_path)
    (assets / 'report_observations.json.gz').unlink(missing_ok=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('assets', 'archive', 'observations'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    package(args.assets, args.archive, args.observations)
