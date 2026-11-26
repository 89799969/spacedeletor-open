from concurrent.futures import ThreadPoolExecutor
import threading
import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.workspace.progress import ScanCancelled, ScanControl
from app.workspace.scanner import ScanLimitExceeded, scan_workspace
from app.workspace.service import Conflict, RecordNotFound, WorkspaceService


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname='fixture'")
    (root / "main.py").write_text("pass")
    cache = root / "__pycache__"
    cache.mkdir()
    (cache / "main.cpython-312.pyc").write_bytes(b"test-bytecode")
    return root


@pytest.fixture
def service(tmp_path):
    instance = WorkspaceService(tmp_path / "jobs.sqlite", lambda path: pytest.fail("scan recycled a file"))
    yield instance
    instance.close()


def terminal(service, job_id):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        job = service.scan_jobs.get(job_id)
        if job["status"] not in {"QUEUED", "RUNNING", "CANCELLING"}:
            return job
        threading.Event().wait(0.01)
    pytest.fail(f"job did not finish: {job}")


def scan_count(service):
    with service.connection() as conn:
        return conn.execute("SELECT count(*) FROM documents WHERE kind='scan'").fetchone()[0]


def test_completed_job_publishes_result_and_keeps_files(service, project):
    output = project / "target"
    output.mkdir()
    (output / "nested").mkdir()
    for index in range(4):
        (output / "nested" / f"{index}.txt").write_text("keep")
    job = service.scan_jobs.start(project)
    done = terminal(service, job["id"])
    result = service.scan_jobs.result(job["id"])
    assert done["status"] == "COMPLETED"
    assert result["scanned_entries"] == 10  # includes contents inside both candidates
    assert done["progress"]["entries_checked"] == result["scanned_entries"]
    assert done["progress"]["files_checked"] == 5
    assert done["progress"]["candidate_count"] == len(result["candidates"])
    assert (project / "__pycache__").exists()
    assert (output / "nested" / "0.txt").exists()
    assert service.scan_jobs.cancel(job["id"])["status"] == "COMPLETED"
    assert scan_count(service) == 1


def test_cancel_interrupts_snapshot_without_partial_result(service, project, monkeypatch):
    import app.workspace.scanner as scanner
    entered, release = threading.Event(), threading.Event()
    original = scanner.snapshot
    def gated(root, target, control=None):
        entered.set()
        assert release.wait(5)
        control.checkpoint()
        return original(root, target, control)
    monkeypatch.setattr(scanner, "snapshot", gated)
    job = service.scan_jobs.start(project)
    try:
        assert entered.wait(5)
        assert service.scan_jobs.cancel(job["id"])["status"] == "CANCELLING"
    finally:
        release.set()
    assert terminal(service, job["id"])["status"] == "CANCELLED"
    assert service.scan_jobs.cancel(job["id"])["status"] == "CANCELLED"
    with pytest.raises(Conflict):
        service.scan_jobs.result(job["id"])
    with pytest.raises(RecordNotFound):
        service.create_plan(job["id"], ["partial"])
    assert scan_count(service) == 0


def test_cancellation_at_publication_boundary_wins_without_orphan_result(service, project, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = service.scan_document
    def gated(root, control=None):
        result = original(root, control)
        entered.set()
        assert release.wait(5)
        return result
    monkeypatch.setattr(service, "scan_document", gated)
    job = service.scan_jobs.start(project)
    try:
        assert entered.wait(5)
        service.scan_jobs.cancel(job["id"])
    finally:
        release.set()
    assert terminal(service, job["id"])["status"] == "CANCELLED"
    assert scan_count(service) == 0


def test_request_id_deduplicates_and_cannot_change_root(service, project, tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = service.scan_document
    calls = []
    def gated(root, control=None):
        calls.append(root)
        entered.set()
        assert release.wait(5)
        return original(root, control)
    monkeypatch.setattr(service, "scan_document", gated)
    request_id = uuid4()
    job = service.scan_jobs.start(project, request_id)
    try:
        assert entered.wait(5)
        assert service.scan_jobs.start(project, request_id)["id"] == job["id"]
        with pytest.raises(Conflict):
            service.scan_jobs.start(tmp_path, request_id)
    finally:
        release.set()
    assert terminal(service, job["id"])["status"] == "COMPLETED"
    assert len(calls) == 1
    assert scan_count(service) == 1


def test_queue_is_bounded_and_queued_cancellation_runs_no_scan(service, project, monkeypatch):
    entered, release, lock = threading.Event(), threading.Event(), threading.Lock()
    original = service.scan_document
    calls = []
    def gated(root, control=None):
        with lock:
            calls.append(root)
            if len(calls) == 2:
                entered.set()
        assert release.wait(5)
        control.checkpoint()
        return original(root, control)
    monkeypatch.setattr(service, "scan_document", gated)
    jobs = []
    try:
        for _ in range(8):
            jobs.append(service.scan_jobs.start(project))
        assert entered.wait(5)
        assert len(calls) == 2
        service.scan_jobs.cancel(jobs[-1]["id"])
        with pytest.raises(Conflict, match="任务过多"):
            service.scan_jobs.start(project)
    finally:
        release.set()
    for job in jobs:
        terminal(service, job["id"])
    assert service.scan_jobs.get(jobs[-1]["id"])["status"] == "CANCELLED"
    assert len(calls) == 7
    assert scan_count(service) == 7


def test_startup_marks_unfinished_jobs_interrupted(tmp_path):
    path = tmp_path / "state.sqlite"
    service = WorkspaceService(path)
    with service.connection() as conn:
        for status in ("QUEUED", "RUNNING", "CANCELLING", "COMPLETED"):
            service._save(conn, {"id": status, "kind": "scan_job", "status": status})
    service.close()
    restarted = WorkspaceService(path)
    try:
        for status in ("QUEUED", "RUNNING", "CANCELLING"):
            assert restarted.scan_jobs.get(status)["status"] == "INTERRUPTED"
            with pytest.raises(Conflict):
                restarted.scan_jobs.result(status)
        assert restarted.scan_jobs.get("COMPLETED")["status"] == "COMPLETED"
    finally:
        restarted.close()


def test_global_budget_includes_candidate_contents(project):
    output = project / "target"
    output.mkdir()
    for index in range(20):
        (output / f"{index}.txt").write_text("keep")
    control = ScanControl(max_entries=10)
    result = scan_workspace(project, control)
    assert result['coverage']['status'] == 'PARTIAL'
    assert result['scanned_entries'] <= 10 and result['coverage']['entries_enumerated'] <= 10
    assert all(not c['eligible'] for c in result['candidates'] if not c.get('size_exact', True))


def test_scan_checks_cancellation_between_nested_entries(project):
    output = project / "target"
    output.mkdir()
    for index in range(20):
        (output / f"{index}.txt").write_text("keep")
    class StopAtEntry(ScanControl):
        def visit(self, path, **kwargs):
            super().visit(path, **kwargs)
            if self.progress["entries_checked"] == 8:
                self.cancelled.set()
    control = StopAtEntry()
    with pytest.raises(ScanCancelled):
        scan_workspace(project, control)
    assert control.progress["entries_checked"] == 8


def test_nested_empty_bytecode_directory_is_retained(project):
    (project / "__pycache__" / "custom").mkdir()
    assert not scan_workspace(project)["candidates"][0]["eligible"]


def test_waiting_job_can_cancel_while_legacy_scans_hold_both_slots(service, project, monkeypatch):
    import app.workspace.service as service_module
    original = service_module.scan_workspace
    entered, release, lock = threading.Event(), threading.Event(), threading.Lock()
    count = []
    def gated(root, control=None, **kwargs):
        with lock:
            count.append(root)
            if len(count) == 2:
                entered.set()
        assert release.wait(5)
        return original(root, control, **kwargs)
    monkeypatch.setattr(service_module, "scan_workspace", gated)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(service.scan, project), pool.submit(service.scan, project)
        try:
            assert entered.wait(5)
            job = service.scan_jobs.start(project)
            service.scan_jobs.cancel(job["id"])
            assert terminal(service, job["id"])["status"] == "CANCELLED"
            assert len(count) == 2
        finally:
            release.set()
        first.result()
        second.result()


def test_unavailable_worker_fails_job_instead_of_leaving_it_queued(service, project, monkeypatch):
    def unavailable(*args):
        raise RuntimeError("worker unavailable")
    monkeypatch.setattr(service.scan_jobs.executor, "submit", unavailable)
    with pytest.raises(Conflict, match="无法启动"):
        service.scan_jobs.start(project)
    with service.connection() as conn:
        assert conn.execute("SELECT json_extract(data, '$.status') FROM documents WHERE kind='scan_job'").fetchone()[0] == "FAILED"


def test_shutdown_cancels_running_scan(service, project, monkeypatch):
    entered = threading.Event()
    def waiting(root, control=None):
        entered.set()
        assert control.cancelled.wait(5)
        control.checkpoint()
    monkeypatch.setattr(service, "scan_document", waiting)
    job = service.scan_jobs.start(project)
    assert entered.wait(5)
    service.close()
    assert service.scan_jobs.get(job["id"])["status"] == "CANCELLED"
    with pytest.raises(Conflict):
        service.scan_jobs.start(project)


def test_api_job_is_nonblocking_authenticated_and_cancellable(service, project, monkeypatch):
    from app.main import app
    from app.workspace.api import get_service
    entered, release = threading.Event(), threading.Event()
    original = service.scan_document
    def gated(root, control=None):
        entered.set()
        assert release.wait(5)
        return original(root, control)
    monkeypatch.setattr(service, "scan_document", gated)
    app.dependency_overrides[get_service] = lambda: service
    try:
        with TestClient(app, base_url='http://127.0.0.1') as client:
            session = client.get("/api/v1/workspace/session").json()
            assert session["capabilities"]["scan_jobs"] is True
            headers = {"X-Workspace-Session": session["session_token"]}
            body = {"root_path": str(project), "request_id": str(uuid4())}
            assert client.post("/api/v1/workspace/scans", json=body).status_code == 403
            response = client.post("/api/v1/workspace/scans", headers=headers, json=body)
            assert response.status_code == 202
            job_id = response.json()["id"]
            assert entered.wait(5)
            assert client.get("/health").status_code == 200
            assert client.get(f"/api/v1/workspace/scans/{job_id}/result", headers=headers).status_code == 409
            assert client.post(f"/api/v1/workspace/scans/{job_id}/cancel", headers=headers).json()["status"] == "CANCELLING"
            release.set()
            assert terminal(service, job_id)["status"] == "CANCELLED"
            assert client.get("/api/v1/workspace/scans/missing", headers=headers).status_code == 404
    finally:
        release.set()
        app.dependency_overrides.clear()
