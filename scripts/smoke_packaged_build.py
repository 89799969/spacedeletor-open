"""Exercise the delivered build helper against the delivered backend, offline."""
import json
from contextlib import closing
from pathlib import Path
import queue
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]


def main(runtime, cargo):
    runtime = Path(runtime).resolve()
    python = str(runtime / 'python/python.exe')
    entry = str(runtime / 'managed_cargo_entry.py')
    with tempfile.TemporaryDirectory(prefix='packaged-build-', dir=ROOT / '.runtime') as raw:
        base = Path(raw)
        project, data = base / 'rust-project', base / '应用数据'
        (project / 'src').mkdir(parents=True)
        (project / 'Cargo.toml').write_text('[package]\nname="packaged_demo"\nversion="0.1.0"\nedition="2021"\n')
        (project / 'src/lib.rs').write_text('pub fn answer() -> u32 { 42 }')
        (project / 'src/main.rs').write_text('fn main() { println!("{}", packaged_demo::answer()); }')
        subprocess.run([cargo, 'generate-lockfile', '--offline', '--manifest-path', str(project / 'Cargo.toml')],
                       cwd=base, check=True, capture_output=True)
        help_result = subprocess.run([python, '-B', entry, '--help'], cwd=base,
                                     capture_output=True, text=True, check=True, timeout=10)
        assert 'workspace.sqlite' in help_result.stdout
        missing = subprocess.run([python, '-B', entry, str(project)], cwd=base,
                                 capture_output=True, text=True, timeout=10)
        assert missing.returncode == 2 and '--database' in missing.stderr
        assert not data.exists()
        with (base / 'backend.log').open('w', encoding='utf-8') as log:
            process = subprocess.Popen([python, '-B', str(runtime / 'desktop_entry.py'), '--data-dir', str(data)],
                                       cwd=base, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True)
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
                command = [python, '-B', entry, str(project), '--database', str(data / 'workspace.sqlite'),
                           '--cargo', cargo]
                started = time.perf_counter()
                build = subprocess.run(command, cwd=base, capture_output=True, text=True, check=True, timeout=60)
                result = json.loads(build.stdout)
                total_ms = round((time.perf_counter() - started) * 1000, 2)
                job = call('/scans', {'root_path': str(project)}, token)
                deadline = time.monotonic() + 15
                while job['status'] in {'QUEUED', 'RUNNING'} and time.monotonic() < deadline:
                    time.sleep(.05)
                    job = call('/scans/' + job['id'], token=token)
                assert job['status'] == 'COMPLETED', job
                scan = call('/scans/' + job['id'] + '/result', token=token)
                candidate = next(c for c in scan['candidates'] if c['path'] == result['target'])
                assert candidate['eligible'] and candidate['owned_build_digest']
                reuse = subprocess.run([*command, '--reuse', result['target']], cwd=base,
                                       capture_output=True, text=True, check=True, timeout=60)
                assert json.loads(reuse.stdout)['target'] == result['target']
                assert len(list((project / '.spacedeletor-builds').iterdir())) == 1
                # A rejected project must neither allocate another output nor
                # claim/damage the current READY generation. An absent Cargo
                # executable also proves rejection happened before tool startup.
                manifest = project / 'Cargo.toml'
                valid_manifest = manifest.read_text()
                with closing(sqlite3.connect(data / 'workspace.sqlite')) as conn:
                    prior_records = conn.execute('SELECT * FROM owned_builds ORDER BY id').fetchall()
                manifest.write_text(valid_manifest + '\n[workspace]\n')
                try:
                    for existing in (False, True):
                        rejected_command = [*command, '--cargo', str(base / 'absent-cargo.exe')]
                        if existing:
                            rejected_command += ['--reuse', result['target']]
                        rejected = subprocess.run(rejected_command, cwd=base, capture_output=True,
                                                  text=True, timeout=10)
                        assert rejected.returncode == 2 and 'workspace' in rejected.stderr, rejected.stderr
                        assert len(list((project / '.spacedeletor-builds').iterdir())) == 1
                        with closing(sqlite3.connect(data / 'workspace.sqlite')) as conn:
                            assert conn.execute('SELECT * FROM owned_builds ORDER BY id').fetchall() == prior_records
                finally:
                    manifest.write_text(valid_manifest)
                process.stdin.close()
                assert process.wait(timeout=15) == 0
                report = {'packaged_helper': 'PASSED', 'explicit_ledger_required': True,
                          'source_checkout_required': False, 'system_python_required': False,
                          'installed_cargo_required': True, 'real_offline_compilation': True,
                          'running_packaged_backend_recognized_record': True,
                          'reuse_created_no_duplicate_cache': True, 'eligible_bytes': scan['eligible_bytes'],
                          'invalid_new_and_reuse_preflight_preserved_records': True,
                          'invalid_preflight_started_no_cargo_process': True,
                          'prepare_ms': result['prepare_ms'], 'build_ms': result['build_ms'],
                          'seal_ms': result['seal_ms'],
                          'helper_total_ms': total_ms, 'no_cleanup_executed': True, 'graceful_exit_code': 0}
            finally:
                if process.poll() is None:
                    if not process.stdin.closed:
                        process.stdin.close()
                    try:
                        process.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
    report['temporary_fixture_removed'] = not base.exists()
    return report
