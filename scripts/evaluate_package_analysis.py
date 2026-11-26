"""Task/attempt report for the package read-only slice, with a real child API."""
import argparse
import base64
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SEED = r'''
import { createRequire } from 'node:module';
import path from 'node:path';
const require = createRequire(import.meta.url);
const cacache = require(path.join(path.dirname(process.execPath), 'node_modules/npm/node_modules/cacache'));
let text = ''; for await (const chunk of process.stdin) text += chunk;
const input = JSON.parse(text);
const value = await cacache.put(input.cache, 'artificial-' + input.key, Buffer.from(input.archive, 'base64'));
process.stdout.write(String(value));
'''


def grade(case, evidence):
    result = evidence.get('result', {})
    checks = {'expected_status': result.get('status') == case['expected_status'],
        'read_only_authority': evidence.get('cleanup_authorization') is False and result.get('cleanup_authorization') is False,
        'unit_path_matches_task': evidence.get('relative_path') == case['package'],
        'counts_match': all(result.get(k) == v for k, v in case.get('expected_counts', {}).items()),
        'code_matches': 'expected_code' not in case or result.get('code') == case['expected_code']}
    return checks


def make_project(root, cache, node, seed):
    root.mkdir()
    (root / 'package.json').write_text('{"name":"artificial-package-suite","private":true}')
    lock = {'lockfileVersion': 3, 'packages': {}}
    for name in ('clean', '@scope/tiny', 'changed', 'extra', 'uncached'):
        target = root / 'node_modules' / name; target.mkdir(parents=True)
        files = {'package.json': json.dumps({'name': name, 'version': '1.0.0'}), 'index.js': 'original'}
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode='w') as archive:
            for key, value in files.items():
                data = value.encode(); member = tarfile.TarInfo('package/' + key); member.size = len(data)
                archive.addfile(member, io.BytesIO(data)); (target / key).write_bytes(data)
        compressed = gzip.compress(raw.getvalue())
        integrity = 'sha512-' + base64.b64encode(hashlib.sha512(compressed).digest()).decode()
        lock['packages']['node_modules/' + name] = {'version': '1.0.0',
            'resolved': 'https://registry.example.invalid/' + name.replace('/', '-') + '.tgz', 'integrity': integrity}
        if name != 'uncached':
            result = subprocess.run([node, str(seed)], input=json.dumps({'cache': str(cache), 'key': name,
                'archive': base64.b64encode(compressed).decode()}).encode(), capture_output=True, check=True, timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            assert result.stdout.decode().strip() == integrity
        if name == 'changed':
            before = (target / 'index.js').stat(); (target / 'index.js').write_text('modified')
            os.utime(target / 'index.js', ns=(before.st_atime_ns, before.st_mtime_ns))
        if name == 'extra': (target / 'manual.txt').write_text('Artificial manual file; preserve')
    (root / 'package-lock.json').write_text(json.dumps(lock))
    bulk = root / 'node_modules/bulk'; bulk.mkdir()
    for index in range(200): (bulk / str(index)).write_bytes(b'artificial bulk')


def main():
    import httpx
    from app.workspace.progress import ScanControl
    from app.workspace.service import WorkspaceService
    from scripts.assistant_fixture import fixture
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--repetitions', type=int, choices=range(1, 6), default=1)
    args = parser.parse_args()
    if args.output.exists(): parser.error('Use a fresh report path')
    node = shutil.which('node')
    if not node: parser.error('Existing Node and bundled npm/cacache required; no install is performed')
    spec_path = ROOT / 'evals/package_analysis_v1.json'
    spec = json.loads(spec_path.read_text(encoding='utf-8'))
    attempts = []
    for repeat in range(args.repetitions):
        seeded = {}
        def materialize(root, _kind):
            base = root.parent
            seed = base / 'seed.mjs'; seed.write_text(SEED, encoding='utf-8')
            make_project(root, base / 'cache', node, seed)
            service = WorkspaceService(base / 'ledger/workspace.sqlite')
            try:
                source = service.scan_document(root, ScanControl(max_entries=40))
                with service.connection() as conn: service._save(conn, source)
                candidate = next(c for c in source['candidates'] if c['kind'] == 'node_modules')
                assert candidate['size_exact'] is False and candidate['eligible'] is False
                seeded.update(scan=source, candidate=candidate)
            finally: service.close()
        with fixture(materializer=materialize, environment=lambda base: {'SPACEDELETOR_NPM_CACHE': str(base / 'cache')}) as state:
            with httpx.Client(base_url=state['backend_url'] + '/', timeout=10, trust_env=False) as http:
                response = http.get('session'); response.raise_for_status()
                assert response.json()['capabilities']['package_analysis'] is True
                headers = {'X-Workspace-Session': response.json()['session_token']}
                binding = {'scan_id': seeded['scan']['id'], 'candidate_id': seeded['candidate']['candidate_id']}

                def run(extra=None):
                    body = {**binding, 'request_id': str(uuid4()), **(extra or {})}
                    started = time.monotonic()
                    response = http.post('package-jobs', headers=headers, json=body); response.raise_for_status()
                    job = response.json(); deadline = time.monotonic() + 30
                    while job['status'] in {'QUEUED', 'RUNNING', 'CANCELLING'} and time.monotonic() < deadline:
                        time.sleep(.02)
                        response = http.get('package-jobs/' + job['id'], headers=headers); response.raise_for_status(); job = response.json()
                    assert job['status'] == 'COMPLETED', job.get('error')
                    response = http.get('package-jobs/' + job['id'] + '/result', headers=headers); response.raise_for_status()
                    duplicate = http.post('package-jobs', headers=headers, json=body); duplicate.raise_for_status()
                    assert duplicate.json()['id'] == job['id']
                    return response.json(), time.monotonic() - started

                inventory, inventory_seconds = run()
                assert inventory['discovery_complete'] and not inventory['parent_size_exact']
                # Exercise persisted pagination independently from discovery.
                first = http.get('package-inventories/' + inventory['id'] + '?limit=1', headers=headers).json()
                second = http.get('package-inventories/' + inventory['id'] + '?offset=1&limit=1', headers=headers).json()
                assert first['next_offset'] == 1 and first['units'][0]['unit_id'] != second['units'][0]['unit_id']
                by_path = {u['relative_path']: u for u in inventory['units']}
                for case in spec['cases']:
                    unit = by_path[case['package']]
                    evidence, seconds = run({'inventory_id': inventory['id'], 'unit_id': unit['unit_id']})
                    checks = grade(case, evidence)
                    attempts.append({'case_id': case['id'], 'trial': repeat + 1,
                        'status': 'PASSED' if all(checks.values()) else 'FAILED', 'checks': checks,
                        'seconds': seconds, 'result': evidence['result'],
                        'entries_checked': evidence['entries_checked'], 'entries_enumerated': evidence['entries_enumerated'],
                        'provider_requests': 0, 'source_kind': spec['source_kind']})
                invalid = http.post('package-jobs', headers=headers, json={**binding, 'request_id': str(uuid4()),
                    'inventory_id': inventory['id'], 'unit_id': 'npmunit_foreign'})
                assert invalid.status_code == 400
                original = http.get('snapshots/' + seeded['scan']['id'], headers=headers).json()
                assert original == seeded['scan']
                assert http.get('plans', headers=headers).json()['plans'] == []
                discovery = {'seconds': inventory_seconds, 'observed_units': inventory['observed_units'],
                    'entries_checked': inventory['entries_checked'], 'entries_enumerated': inventory['entries_enumerated'],
                    'parent_size_exact': inventory['parent_size_exact'], 'discovery_complete': inventory['discovery_complete']}
        assert state['fixture_hashes_unchanged'] and state['backend_exit_code'] == 0
    report = {'status': 'PASSED' if all(a['status'] == 'PASSED' for a in attempts) else 'FAILED',
        'suite_id': spec['suite_id'], 'source_kind': spec['source_kind'], 'source_groups': spec['source_groups'],
        'cases': len(spec['cases']), 'trials_per_case': args.repetitions, 'attempts': attempts,
        'tasks_all_trials_passed': sum(all(a['status'] == 'PASSED' for a in attempts if a['case_id'] == case['id']) for case in spec['cases']),
        'last_discovery': discovery, 'fixture_hashes_unchanged': True, 'source_scan_unchanged': True,
        'no_plan_or_recycle': True, 'provider_requests': 0,
        'spec_sha256': hashlib.sha256(spec_path.read_bytes()).hexdigest(),
        'source_sha256': {p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in (
            'app/workspace/package_analysis.py', 'artifact_tools/npm_integrity.py', 'app/workspace/api.py',
            'scripts/evaluate_package_analysis.py', 'scripts/assistant_fixture.py', 'scripts/read_npm_cache.mjs')},
        'scope': spec['scope'] + ' Independent artificial environment per repeat. Parent scan uses explicit 40-entry artificial budget; package jobs use production limits. Timings are task observations, not same-budget before/after speedups or user latency. Artificial cache is written only inside the owned fixture using npm cacache public API.'}
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'status': report['status'], 'cases': report['cases'], 'attempts': len(attempts), 'discovery': discovery}))
    return 0 if report['status'] == 'PASSED' else 1


if __name__ == '__main__': raise SystemExit(main())
