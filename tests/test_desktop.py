import json
from pathlib import Path
import queue
import socket
import subprocess
import sys
import threading
import urllib.request

import pytest

ROOT = Path(__file__).resolve().parents[1]


def launch(data, port=0):
    return subprocess.Popen([sys.executable, "-B", str(ROOT / "desktop_entry.py"), "--data-dir", str(data),
                             "--port", str(port)], cwd=ROOT, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def readiness(process):
    output = queue.Queue()
    threading.Thread(target=lambda: output.put(process.stdout.readline()), daemon=True).start()
    line = output.get(timeout=15)
    if not line:
        raise AssertionError(process.stderr.read())
    return json.loads(line)


def stop(process):
    if process.stdin and not process.stdin.closed:
        process.stdin.close()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        raise


def test_owned_service_is_ready_on_dynamic_loopback_and_drains_on_eof(tmp_path):
    process = launch(tmp_path / "应用数据")
    try:
        ready = readiness(process)
        assert ready["protocol"] == 1
        base = ready["base_url"]
        assert base.startswith("http://127.0.0.1:")
        with urllib.request.urlopen(base + "/session", timeout=5) as response:
            session = json.load(response)
        assert session["capabilities"]["scan_jobs"]
        health = base.split("/api/")[0] + "/health"
        with urllib.request.urlopen(health, timeout=5) as response:
            assert json.load(response)["status"] == "ready"
        process.stdin.close()
        assert process.wait(timeout=15) == 0
        with pytest.raises(OSError):
            urllib.request.urlopen(health, timeout=1)
    finally:
        stop(process)


def test_interrupt_with_owner_pipe_open_exits_without_buffered_stdin_crash(tmp_path):
    # A synthetic SIGINT is raised after readiness. Keep the owner's pipe open:
    # the daemon must not hold a BufferedReader lock during interpreter exit.
    code = f'''import sys, threading, time, _thread
sys.path.insert(0, {str(ROOT)!r})
import app.desktop as desktop
original = desktop.OwnedServer.startup
async def startup(self, sockets=None):
    await original(self, sockets)
    if self.started:
        def interrupt():
            time.sleep(.15)
            _thread.interrupt_main()
        threading.Thread(target=interrupt, daemon=True).start()
desktop.OwnedServer.startup = startup
desktop.main()
'''
    process = subprocess.Popen([sys.executable, '-B', '-c', code, '--data-dir', str(tmp_path / 'data')],
                               cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True)
    try:
        assert readiness(process)['protocol'] == 1
        exit_code = process.wait(timeout=15)
        diagnostic = process.stderr.read()
        assert exit_code == 0, diagnostic
        assert '_enter_buffered_busy' not in diagnostic
    finally:
        stop(process)


def test_port_conflict_does_not_claim_foreign_service(tmp_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        process = launch(tmp_path, listener.getsockname()[1])
        try:
            assert process.wait(timeout=10) != 0
            assert process.stdout.read() == ""
            assert listener.fileno() != -1
        finally:
            stop(process)


def test_two_backends_cannot_recover_the_same_ledger(tmp_path):
    first = launch(tmp_path)
    try:
        base = readiness(first)["base_url"]
        second = launch(tmp_path)
        try:
            assert second.wait(timeout=10) != 0
            assert second.stdout.read() == ""
            assert "already in use" in second.stderr.read()
        finally:
            stop(second)
        with urllib.request.urlopen(base + "/session", timeout=5) as response:
            assert response.status == 200
    finally:
        stop(first)
    third = launch(tmp_path)
    try:
        assert readiness(third)["protocol"] == 1
    finally:
        stop(third)


def test_missing_runtime_staging_never_deletes_outside_owned_directory(tmp_path):
    from scripts.prepare_desktop import stage
    outside = tmp_path / "keep"
    outside.mkdir()
    marker = outside / "personal.txt"
    marker.write_text("keep")
    with pytest.raises(ValueError, match="staging path"):
        stage(tmp_path, outside)
    assert marker.read_text() == "keep"


@pytest.mark.skipif(__import__('os').name != 'nt', reason='Windows recycler dependency selection')
def test_development_launcher_checks_recycle_components_before_selecting_python(tmp_path, monkeypatch):
    import start_dev
    portable = tmp_path / '.runtime/python/python.exe'
    venv = tmp_path / '.venv/Scripts/python.exe'
    for path in (portable, venv):
        path.parent.mkdir(parents=True)
        path.write_text('fixture executable, not launched')
    calls = []
    def probe(command, **kwargs):
        calls.append(command)
        code = command[-1]
        # Existing portable interpreter has the web stack but lacks pywin32.
        unavailable = command[0] == str(portable) and 'pythoncom' in code
        return subprocess.CompletedProcess(command, 1 if unavailable else 0)
    monkeypatch.setattr(start_dev.subprocess, 'run', probe)
    assert start_dev.select_python(tmp_path) == str(venv)
    assert all('send2trash' in command[-1] and 'pythoncom' in command[-1] for command in calls)
