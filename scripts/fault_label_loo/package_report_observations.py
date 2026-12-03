"""Package label-free training inputs for every report in the built-in archive."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

from prepare_domain_component_loo import file_sha, read_gzip
import default_matching as runtime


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
    snapshots = {}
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
            if key in snapshots or not row['identity'] or row['identity'] != runtime.identities(payload):
                raise ValueError(f'Ambiguous report identity: {name}')
            if not row['log_files'] or not any(row['context']['families']['numeric_units'].values()):
                raise ValueError(f'Missing numeric log observations: {name}')
            snapshots[key] = {
                'vector': runtime.extraction.vector('all_context_v2', row['base'], row['context']),
                'log_content_sha256': runtime.digest(sorted(f['sha256'] for f in row['log_files'])),
            }
    if remaining:
        raise ValueError(f'{len(remaining)} frozen reports missing from the archive')

    path = assets / 'report_observations.json.gz'
    encoded = json.dumps(snapshots, ensure_ascii=False, allow_nan=False, sort_keys=True,
                         separators=(',', ':')).encode()
    path.write_bytes(gzip.compress(encoded, compresslevel=6, mtime=0))
    manifest['files']['report_observations'] = {
        'path': path.name, 'sha256': file_sha(path), 'reports': len(snapshots),
        'archive_sha256': file_sha(archive),
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('assets', 'archive', 'observations'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    package(args.assets, args.archive, args.observations)
