from contextlib import contextmanager
import json
from pathlib import Path
import queue
import socket
import subprocess
import sys
from tempfile import TemporaryFile
import threading
import urllib.request

import pytest

ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def launch(data, port=0, *, code=None):
    entry = [str(ROOT / "desktop_entry.py")] if code is None else ["-c", code]
    # Match the desktop host: diagnostics must keep flowing while the parent waits.
    with TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as diagnostic:
        with subprocess.Popen(
            [sys.executable, "-B", *entry, "--data-dir", str(data), "--port", str(port)],
            cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=diagnostic, text=True,
        ) as process:
            try:
                yield process, diagnostic
            finally:
                stop(process, diagnostic)


def read_diagnostic(diagnostic):
    diagnostic.seek(0)
    return diagnostic.read()


def readiness(process, diagnostic):
    output = queue.Queue()
    threading.Thread(target=lambda: output.put(process.stdout.readline()), daemon=True).start()
    line = output.get(timeout=15)
    if not line:
        stop(process, diagnostic)
        raise AssertionError(read_diagnostic(diagnostic))
    return json.loads(line)


def stop(process, diagnostic):
    if process.stdin and not process.stdin.closed:
        process.stdin.close()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired as exc:
        process.kill()
        process.wait()
        raise AssertionError(
            f"Desktop backend did not exit within 15 seconds after stdin closed.\n{read_diagnostic(diagnostic)}"
        ) from exc


def test_owned_service_is_ready_on_dynamic_loopback_and_drains_on_eof(tmp_path):
    with launch(tmp_path / "应用数据") as (process, diagnostic):
        ready = readiness(process, diagnostic)
        assert ready["protocol"] == 1
        base = ready["base_url"]
        assert base.startswith("http://127.0.0.1:")
        with urllib.request.urlopen(base + "/session", timeout=5) as response:
            session = json.load(response)
        assert session["capabilities"]["scan_jobs"]
        health = base.split("/api/")[0] + "/health"
        with urllib.request.urlopen(health, timeout=5) as response:
            assert json.load(response)["status"] == "ready"
        stop(process, diagnostic)
        assert process.returncode == 0, read_diagnostic(diagnostic)
        with pytest.raises(OSError):
            urllib.request.urlopen(health, timeout=1)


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
    with launch(tmp_path / "data", code=code) as (process, diagnostic):
        assert readiness(process, diagnostic)['protocol'] == 1
        exit_code = process.wait(timeout=15)
        log = read_diagnostic(diagnostic)
        assert exit_code == 0, log
        assert '_enter_buffered_busy' not in log


def test_owner_eof_bounds_wait_for_an_in_flight_response(tmp_path):
    code = f'''import asyncio, sys
sys.path.insert(0, {str(ROOT)!r})
from fastapi.responses import StreamingResponse
from app.main import app
from app.desktop import main

@app.get("/test-pending-response")
async def pending_response():
    async def body():
        yield b"ready"
        await asyncio.Event().wait()
    return StreamingResponse(body())

main()
'''
    with launch(tmp_path, code=code) as (process, diagnostic):
        origin = readiness(process, diagnostic)["base_url"].split("/api/")[0]
        with urllib.request.urlopen(origin + "/test-pending-response", timeout=5) as response:
            assert response.read(5) == b"ready"
            stop(process, diagnostic)
        log = read_diagnostic(diagnostic)
        assert process.returncode == 0, log
        assert "timeout graceful shutdown exceeded" in log
        assert "Application shutdown complete." in log


def test_port_conflict_does_not_claim_foreign_service(tmp_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        with launch(tmp_path, listener.getsockname()[1]) as (process, _):
            assert process.wait(timeout=10) != 0
            assert process.stdout.read() == ""
            assert listener.fileno() != -1


def test_two_backends_cannot_recover_the_same_ledger(tmp_path):
    with launch(tmp_path) as (first, diagnostic):
        base = readiness(first, diagnostic)["base_url"]
        with launch(tmp_path) as (second, second_diagnostic):
            assert second.wait(timeout=10) != 0
            assert second.stdout.read() == ""
            assert "already in use" in read_diagnostic(second_diagnostic)
        with urllib.request.urlopen(base + "/session", timeout=5) as response:
            assert response.status == 200 and response.read()
        stop(first, diagnostic)
        assert first.returncode == 0, read_diagnostic(diagnostic)
    with launch(tmp_path) as (third, diagnostic):
        assert readiness(third, diagnostic)["protocol"] == 1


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
