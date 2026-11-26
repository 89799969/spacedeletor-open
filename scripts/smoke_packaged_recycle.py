"""Opt-in HTTP/OS acceptance using only a newly created disposable workspace.

Never scans user projects, empties the Recycle Bin or retries an uncertain move.
The one recycled fixture remains in the system bin for manual restoration.
"""
import hashlib
import json
from pathlib import Path
import queue
import subprocess
import tempfile
import threading
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]


def main(runtime):
    runtime = Path(runtime).resolve()
    if not (runtime.is_relative_to((ROOT / '.runtime').resolve())
            or runtime == ROOT / 'frontend/src-tauri/desktop-runtime'):
        raise ValueError('Use only a verified, workspace-local packaged runtime')
    python = str(runtime / 'python/python.exe')
    with tempfile.TemporaryDirectory(prefix='recycle-acceptance-', dir=ROOT / '.runtime') as raw:
        base = Path(raw).resolve()
        assert base.is_relative_to((ROOT / '.runtime').resolve())
        project, data = base / '临时测试项目', base / 'isolated-data'
        project.mkdir()
        (project / 'pyproject.toml').write_text('[project]\nname="recycle_fixture"\nversion="0.1.0"\n')
        source = project / '模块.py'
        source.write_text('answer = 42\n', encoding='utf-8')
        cache = project / '__pycache__'
        cache.mkdir()
        bytecode = cache / '模块.cpython-312.pyc'
        subprocess.run([python, '-B', '-c',
                        'import py_compile,sys;py_compile.compile(sys.argv[1],cfile=sys.argv[2],doraise=True)',
                        str(source), str(bytecode)], cwd=base, check=True, timeout=10)
        payload = bytecode.read_bytes()
        (project / 'target').mkdir()
        canary = project / 'target/请保留.txt'
        canary.write_text('manual content', encoding='utf-8')
        retained = {str(p.relative_to(project)): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in project.rglob('*') if p.is_file() and not p.is_relative_to(cache)}
        with (base / 'backend.log').open('w', encoding='utf-8') as log:
            process = subprocess.Popen([python, '-B', str(runtime / 'desktop_entry.py'), '--data-dir', str(data)],
                                       cwd=base, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=log, text=True)
            try:
                output = queue.Queue()
                threading.Thread(target=lambda: output.put(process.stdout.readline()), daemon=True).start()
                ready = json.loads(output.get(timeout=15))
                endpoint = ready['base_url']
                def call(path, body=None, token=''):
                    request = urllib.request.Request(endpoint + path,
                        data=None if body is None else json.dumps(body).encode(),
                        headers={'Content-Type': 'application/json', 'X-Workspace-Session': token})
                    with urllib.request.urlopen(request, timeout=15) as response:
                        return json.load(response)
                token = call('/session')['session_token']
                job = call('/scans', {'root_path': str(project)}, token)
                deadline = time.monotonic() + 15
                while job['status'] in {'QUEUED', 'RUNNING'} and time.monotonic() < deadline:
                    time.sleep(.05)
                    job = call('/scans/' + job['id'], token=token)
                assert job['status'] == 'COMPLETED', job
                scan = call('/scans/' + job['id'] + '/result', token=token)
                eligible = [c for c in scan['candidates'] if c['eligible']]
                assert len(eligible) == 1 and eligible[0]['path'] == str(cache)
                assert not next(c for c in scan['candidates'] if c['path'] == str(project / 'target'))['eligible']
                plan = call('/plans', {'scan_id': scan['id'], 'candidate_ids': [eligible[0]['candidate_id']]}, token)
                approval = call('/plans/' + plan['id'] + '/approval', {'approved': True}, token)
                # One HTTP execution only; any failure exits without retrying it.
                result = call('/plans/' + plan['id'] + '/execute',
                              {'approval_token': approval['approval_token']}, token)
                assert result['status'] == 'COMPLETED', result
                item = result['items'][0]
                assert item['status'] == 'MOVED_TO_TRASH' and not cache.exists()
                receipt = item['recycle_receipt']
                assert receipt['backend'] == 'windows_ifileoperation' and receipt['source'] == str(cache)
                destination = Path(receipt['destination'])
                assert (destination / bytecode.name).read_bytes() == payload
                actual = {str(p.relative_to(project)): hashlib.sha256(p.read_bytes()).hexdigest()
                          for p in project.rglob('*') if p.is_file()}
                assert actual == retained
                persisted = call('/plans/' + plan['id'], token=token)
                assert persisted['items'][0]['recycle_receipt'] == receipt
                process.stdin.close()
                assert process.wait(timeout=15) == 0
                report = {'packaged_http_and_os_recycle': 'PASSED',
                          'real_compiled_bytecode': True, 'unicode_source_path': True,
                          'candidates': len(scan['candidates']), 'planned_items': 1,
                          'moved_bytes': len(payload), 'source_absent': True,
                          'concrete_bin_item_receipt': True, 'bin_payload_sha256': hashlib.sha256(payload).hexdigest(),
                          'bin_payload_matches': True, 'receipt_persisted': True,
                          'retained_source_and_unknown_target_hashes_unchanged': True,
                          'graceful_exit_code': 0, 'user_project_cleanup': False,
                          'bin_emptied': False, 'restore_ui_acceptance': 'NOT_RUN',
                          'disk_space_released': 'NOT_MEASURED',
                          'fixture_left_in_system_bin': True}
            finally:
                if process.poll() is None:
                    if not process.stdin.closed:
                        process.stdin.close()
                    try:
                        process.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
    report['temporary_workspace_removed'] = not base.exists()
    return report
