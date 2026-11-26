"""Actual single-service user entry: built UI, session guard and graceful stop."""
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading

import httpx

ROOT = Path(__file__).resolve().parents[1]


def test_built_user_app_serves_ui_and_api_without_dev_server(tmp_path):
    process = subprocess.Popen([sys.executable, '-B', str(ROOT / 'run_app.py'), '--port', '0',
        '--no-browser', '--data-dir', str(tmp_path / 'data')], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=dict(os.environ, SPACEDELETOR_ENABLE_CLOUD='0'))
    ready = queue.Queue()
    base = None
    threading.Thread(target=lambda: ready.put(process.stdout.readline()), daemon=True).start()
    try:
        line = ready.get(timeout=20)
        assert line, process.stderr.read()
        info = json.loads(line)
        assert info['application'] == 'spacedeletor-user'
        base = info['url'].rstrip('/')
        with httpx.Client(trust_env=False, timeout=5) as client:
            html = client.get(base + '/')
            assert html.status_code == 200 and '/assets/' in html.text
            assert client.get(base + '/api/v1/runtime').json()['pid'] == info['pid']
            assert client.post(base + '/api/v1/runtime/shutdown').status_code == 403
            token = client.get(base + '/api/v1/workspace/session').json()['session_token']
            headers = {'X-Workspace-Session': token, 'Origin': base}
            project = tmp_path / 'project'
            (project / '__pycache__').mkdir(parents=True)
            (project / 'pyproject.toml').write_text('[project]\nname="fixture"')
            (project / 'main.py').write_text('value=1')
            (project / '__pycache__/main.cpython-312.pyc').write_bytes(b'artificial')
            scan = client.post(base + '/api/v1/workspace/scan', headers=headers,
                               json={'root_path': str(project)})
            assert scan.status_code == 200
            assert len(scan.json()['candidates']) == 1
            reused = subprocess.run([sys.executable, '-B', str(ROOT / 'run_app.py'),
                '--port', str(httpx.URL(base).port), '--no-browser'], capture_output=True, text=True, timeout=10)
            assert reused.returncode == 0 and json.loads(reused.stdout)['reused_existing_app']
            stopped = client.post(base + '/api/v1/runtime/shutdown', headers=headers)
            assert stopped.status_code == 200
        assert process.wait(timeout=15) == 0
        assert (project / '__pycache__').is_dir()
    finally:
        if base and process.poll() is None:
            try:
                with httpx.Client(trust_env=False, timeout=2) as client:
                    token = client.get(base + '/api/v1/workspace/session').json()['session_token']
                    client.post(base + '/api/v1/runtime/shutdown', headers={'X-Workspace-Session': token})
                process.wait(timeout=10)
            except (httpx.HTTPError, subprocess.TimeoutExpired):
                pass
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
