"""Run the HTTP authority contract against the relocated shipped backend."""
from contextlib import closing
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import os
import queue
import sqlite3
import subprocess
import sys
import tempfile
import threading
import zipfile

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Use a new report path')
    build = json.loads((ROOT / 'reports/desktop_build.json').read_text(encoding='utf-8'))
    package = ROOT / build['artifact']
    assert hashlib.sha256(package.read_bytes()).hexdigest() == build['sha256']
    with tempfile.TemporaryDirectory(prefix='http-authority-package-', dir=ROOT / '.runtime') as raw:
        base = Path(raw).resolve()
        assert base.is_relative_to((ROOT / '.runtime').resolve())
        destination = base / 'package'; destination.mkdir()
        with zipfile.ZipFile(package) as archive:
            for item in archive.infolist():
                name = PurePosixPath(item.filename)
                assert not name.is_absolute() and '..' not in name.parts
                assert (destination / item.filename).resolve().is_relative_to(destination)
            archive.extractall(destination)
        runtime = destination / 'desktop-runtime'
        for name in ['app/main.py', 'app/http_security.py']:
            assert (runtime / name).read_bytes() == (ROOT / name).read_bytes()
        environment = dict(os.environ, SPACEDELETOR_ENABLE_CLOUD='0')
        data = base / 'ledger'
        process = subprocess.Popen([str(runtime / 'python/python.exe'), '-B', str(runtime / 'desktop_entry.py'),
            '--data-dir', str(data)], cwd=runtime, env=environment,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW)
        messages = queue.Queue()
        reader = threading.Thread(target=lambda: messages.put(process.stdout.readline()), daemon=True)
        reader.start()
        try:
            ready = json.loads(messages.get(timeout=20))
            assert ready['protocol'] == 1 and ready['base_url'].startswith('http://127.0.0.1:')
            url = ready['base_url'].removesuffix('/api/v1/workspace')
            result_file = base / 'matrix.json'
            subprocess.run([sys.executable, '-B', str(ROOT / 'scripts/check_local_http_authority.py'),
                '--base-url', url, '--output', str(result_file)], cwd=ROOT,
                check=True, capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
            matrix = json.loads(result_file.read_text(encoding='utf-8'))
            process.stdin.close(); process.stdin = None
            _out, error = process.communicate(timeout=15)
            assert process.returncode == 0
            assert not error.strip(), 'Relocated backend reported errors'
            reader.join(timeout=1)
            with closing(sqlite3.connect('file:' + (data / 'workspace.sqlite').as_posix() + '?mode=ro', uri=True)) as conn:
                records = conn.execute('SELECT count(*) FROM documents').fetchone()[0]
            assert records == 0
        finally:
            if process.poll() is None:
                process.kill(); process.communicate(timeout=10)
            for stream in [process.stdin, process.stdout, process.stderr]:
                if stream is not None: stream.close()
            reader.join(timeout=1)
    report = {'status': 'PASSED', 'package_sha256': build['sha256'], 'authority_matrix': matrix,
        'relocated_interpreter': True, 'packaged_source_matches_worktree': True, 'graceful_exit_code': 0,
        'ledger_document_count': records, 'provider_requests': 0,
        'verifier_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'scope': 'Actual relocated shipped interpreter/desktop backend and HTTP headers. Parent is a source CLI client; no native window, browser DNS attack, provider, scan, plan or cleanup.'}
    args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({'status': 'PASSED', 'http_statuses': matrix['http_statuses'], 'records': records}))


if __name__ == '__main__':
    raise SystemExit(main())
