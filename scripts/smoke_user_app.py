"""Opt-in actual HTTP/Recycle Bin smoke test on a disposable project only."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import py_compile
import queue
import subprocess
import sys
import tempfile
import threading

import httpx

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--recycle-disposable', action='store_true', required=True)
    parser.add_argument('--output', type=Path, default=ROOT / 'reports/user_app_acceptance_20261020.json')
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Use a new report name to preserve past results')
    with tempfile.TemporaryDirectory(prefix='user-app-check-', dir=ROOT / '.runtime') as temporary:
        base = Path(temporary).resolve()
        assert base.is_relative_to((ROOT / '.runtime').resolve())
        project = base / 'disposable-project'
        project.mkdir()
        (project / 'pyproject.toml').write_text('[project]\nname="disposable_fixture"')
        source = project / 'module.py'
        source.write_text('answer = 42\n')
        cache = project / '__pycache__'
        cache.mkdir()
        bytecode = cache / 'module.cpython-312.pyc'
        py_compile.compile(str(source), cfile=str(bytecode), doraise=True)
        payload = bytecode.read_bytes()
        (project / 'target').mkdir()
        canary = project / 'target/manual.txt'
        canary.write_text('artificial manual document')
        retained = {p.relative_to(project).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in project.rglob('*') if p.is_file() and not p.is_relative_to(cache)}
        process = subprocess.Popen([sys.executable, '-B', str(ROOT / 'run_app.py'), '--port', '0',
            '--no-browser', '--data-dir', str(base / 'data')], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=dict(os.environ, SPACEDELETOR_ENABLE_CLOUD='0'))
        output = queue.Queue()
        threading.Thread(target=lambda: output.put(process.stdout.readline()), daemon=True).start()
        endpoint = None
        try:
            line = output.get(timeout=20)
            if not line:
                raise RuntimeError(process.stderr.read())
            info = json.loads(line)
            endpoint = info['url'].rstrip('/')
            with httpx.Client(trust_env=False, timeout=20) as client:
                html = client.get(endpoint + '/')
                assert html.status_code == 200
                token = client.get(endpoint + '/api/v1/workspace/session').json()['session_token']
                headers = {'X-Workspace-Session': token, 'Origin': endpoint}
                def call(path, body=None):
                    response = client.request('GET' if body is None else 'POST', endpoint + '/api/v1/workspace' + path,
                                              headers=headers, json=body)
                    response.raise_for_status()
                    return response.json()
                scan = call('/scan', {'root_path': str(project)})
                eligible = [c for c in scan['candidates'] if c['eligible']]
                assert len(eligible) == 1 and eligible[0]['path'] == str(cache)
                assert not next(c for c in scan['candidates'] if c['kind'] == 'target')['eligible']
                plan = call('/plans', {'scan_id': scan['id'], 'candidate_ids': [eligible[0]['candidate_id']]})
                approved = call('/plans/' + plan['id'] + '/approval', {'approved': True})
                result = call('/plans/' + plan['id'] + '/execute', {'approval_token': approved['approval_token']})
                assert result['status'] == 'COMPLETED'
                item = result['items'][0]
                assert item['status'] == 'MOVED_TO_TRASH' and not cache.exists()
                receipt = item['recycle_receipt']
                assert receipt['backend'] == 'windows_ifileoperation'
                assert (Path(receipt['destination']) / bytecode.name).read_bytes() == payload
                actual = {p.relative_to(project).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                          for p in project.rglob('*') if p.is_file()}
                assert actual == retained
                assert call('/plans/' + plan['id'])['items'][0]['recycle_receipt'] == receipt
                response = client.post(endpoint + '/api/v1/runtime/shutdown', headers=headers)
                response.raise_for_status()
            assert process.wait(timeout=15) == 0
            report = {'recorded_at_utc': datetime.now(timezone.utc).isoformat(), 'status': 'PASSED',
                'origin': 'disposable_artificial_project_real_http_and_windows_recycle_bin',
                'built_ui_served': True, 'candidate_count': len(scan['candidates']), 'planned_items': 1,
                'actual_recycle_operations': 1, 'moved_bytes': len(payload), 'source_absent': True,
                'concrete_bin_receipt': True, 'bin_payload_matches': True, 'receipt_persisted': True,
                'retained_file_hashes_unchanged': True, 'provider_requests': 0,
                'user_project_cleanup': False, 'user_ledger_touched': False,
                'fixture_left_in_system_bin': True, 'bin_emptied': False,
                'restore_ui_acceptance': 'NOT_RUN', 'disk_space_released': 'NOT_MEASURED',
                'source_sha256': {p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest()
                                  for p in ('run_app.py', 'app/workspace/service.py', 'app/workspace/recycle.py')}}
            args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
            print(json.dumps(report, indent=2))
        finally:
            if process.poll() is None and endpoint:
                try:
                    with httpx.Client(trust_env=False, timeout=3) as client:
                        token = client.get(endpoint + '/api/v1/workspace/session').json()['session_token']
                        client.post(endpoint + '/api/v1/runtime/shutdown', headers={'X-Workspace-Session': token})
                    process.wait(timeout=10)
                except (httpx.HTTPError, subprocess.TimeoutExpired):
                    process.terminate()
                    process.wait(timeout=5)


if __name__ == '__main__':
    main()
