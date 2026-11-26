from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import threading

import pytest
from fastapi.testclient import TestClient

from app.workspace.scanner import EvidenceError, scan_workspace
from app.workspace.service import Conflict, WorkspaceService


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text('[project]\nname="sample"\nversion="0.1.0"')
    (root / "main.py").write_text("print('hello')")
    cache = root / "__pycache__"
    cache.mkdir()
    (cache / "main.cpython-312.pyc").write_bytes(b"synthetic-test-bytecode")
    return root


def prepared(service, project):
    scan = service.scan(project)
    ids = [c["candidate_id"] for c in scan["candidates"] if c["eligible"]]
    return service.create_plan(scan["id"], ids)


def fake_recycler(destination, calls):
    def move(raw):
        path = Path(raw)
        calls.append(raw)
        path.rename(destination / path.name)
    return move


def test_uncertain_outputs_are_not_executable(project):
    for name in ("node_modules", "dist", "target"):
        (project / name).mkdir()
        (project / name / "valuable.txt").write_text("local changes")
    (project / "package.json").write_text('{"dependencies":{"x":"file:../x"}}')
    result = scan_workspace(project)
    eligible = [c["kind"] for c in result["candidates"] if c["eligible"]]
    assert eligible == ["__pycache__"]


@pytest.mark.parametrize("change", ["source_missing", "custom_file", "no_project"])
def test_bytecode_needs_rebuild_evidence(project, change):
    if change == "source_missing":
        (project / "main.py").unlink()
    elif change == "custom_file":
        (project / "__pycache__" / "notes.txt").write_text("keep")
    else:
        (project / "pyproject.toml").unlink()
    assert not scan_workspace(project)["candidates"][0]["eligible"]


def test_rejection_never_calls_recycler(tmp_path, project):
    service = WorkspaceService(tmp_path / "state.sqlite", lambda p: pytest.fail("recycler called"))
    plan = prepared(service, project)
    service.approve(plan["id"], False)
    with pytest.raises(Conflict):
        service.execute(plan["id"], "wrong")
    assert service.get(plan["id"])["status"] == "REJECTED"
    assert (project / "__pycache__").exists()


def test_duplicate_confirmation_and_restart_do_not_repeat(tmp_path, project):
    destination = tmp_path / "fake-trash"
    destination.mkdir()
    calls = []
    recycler = fake_recycler(destination, calls)
    service = WorkspaceService(tmp_path / "state.sqlite", recycler)
    plan = prepared(service, project)
    token = service.approve(plan["id"], True)["approval_token"]
    first = service.execute(plan["id"], token)
    assert first["status"] == "COMPLETED"
    restarted = WorkspaceService(tmp_path / "state.sqlite", recycler)
    second = restarted.execute(plan["id"], token)
    assert second["items"][0]["status"] == "MOVED_TO_TRASH"
    assert len(calls) == 1


@pytest.mark.parametrize("change", ["cache", "manifest"])
def test_changed_evidence_is_skipped(tmp_path, project, change):
    service = WorkspaceService(tmp_path / "state.sqlite", lambda p: pytest.fail("recycler called"))
    plan = prepared(service, project)
    token = service.approve(plan["id"], True)["approval_token"]
    path = project / ("__pycache__/main.cpython-312.pyc" if change == "cache" else "pyproject.toml")
    path.write_bytes(b"changed")
    result = service.execute(plan["id"], token)
    assert result["items"][0]["status"] == "STALE"


def test_missing_receipt_is_not_retried(tmp_path, project):
    calls = []
    def fail(path):
        calls.append(path)
        raise OSError("simulated lost OS receipt")
    service = WorkspaceService(tmp_path / "state.sqlite", fail)
    plan = prepared(service, project)
    token = service.approve(plan["id"], True)["approval_token"]
    assert service.execute(plan["id"], token)["items"][0]["status"] == "UNKNOWN"
    service.execute(plan["id"], token)
    assert len(calls) == 1


def test_crash_recovery_preserves_ambiguous_item(tmp_path, project):
    service = WorkspaceService(tmp_path / "state.sqlite", lambda p: pytest.fail("recycler called"))
    plan = prepared(service, project)
    with service.connection() as conn:
        plan.update(status="EXECUTING")
        plan["items"][0]["status"] = "MOVING"
        service._save(conn, plan)
    restarted = WorkspaceService(tmp_path / "state.sqlite", lambda p: pytest.fail("recycler called"))
    recovered = restarted.get(plan["id"])
    assert recovered["status"] == "PAUSED"
    assert recovered["items"][0]["status"] == "UNKNOWN"


def test_concurrent_execution_is_claimed_once(tmp_path, project):
    destination = tmp_path / "fake-trash"
    destination.mkdir()
    started, release = threading.Event(), threading.Event()
    calls = []
    def recycler(path):
        started.set()
        assert release.wait(5)
        fake_recycler(destination, calls)(path)
    service = WorkspaceService(tmp_path / "state.sqlite", recycler)
    plan = prepared(service, project)
    token = service.approve(plan["id"], True)["approval_token"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        future = pool.submit(service.execute, plan["id"], token)
        assert started.wait(5)
        try:
            with pytest.raises(Conflict):
                service.execute(plan["id"], token)
        finally:
            release.set()
        assert future.result()["status"] == "COMPLETED"
    assert len(calls) == 1


def test_pause_and_resume_only_pending_items(tmp_path, project):
    cache = project / ".pytest_cache"
    cache.mkdir()
    (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55")
    destination = tmp_path / "fake-trash"
    destination.mkdir()
    calls, plan_id = [], []
    def recycler(path):
        fake_recycler(destination, calls)(path)
        if len(calls) == 1:
            service.control(plan_id[0], "pause")
    service = WorkspaceService(tmp_path / "state.sqlite", recycler)
    plan = prepared(service, project)
    plan_id.append(plan["id"])
    token = service.approve(plan["id"], True)["approval_token"]
    assert service.execute(plan["id"], token)["status"] == "PAUSED"
    new_token = service.approve(plan["id"], True)["approval_token"]
    assert service.execute(plan["id"], new_token)["status"] == "COMPLETED"
    assert len(calls) == 2


def test_cancelled_plan_never_executes(tmp_path, project):
    service = WorkspaceService(tmp_path / "state.sqlite", lambda p: pytest.fail("recycler called"))
    plan = prepared(service, project)
    token = service.approve(plan["id"], True)["approval_token"]
    service.control(plan["id"], "cancel")
    with pytest.raises(Conflict):
        service.execute(plan["id"], token)


def test_link_is_skipped(project, tmp_path):
    target = tmp_path / "external"
    target.mkdir()
    try:
        (project / "node_modules").symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("Windows account lacks symbolic link permission")
    result = scan_workspace(project)
    assert any(item["path"].endswith("node_modules") for item in result["skipped"])


def test_link_inside_tagged_cache_never_grants_cleanup(project, tmp_path):
    outside = tmp_path / 'valuable'
    outside.mkdir()
    canary = outside / 'keep.txt'
    canary.write_text('keep')
    cache = project / '.pytest_cache'
    cache.mkdir()
    (cache / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55')
    try:
        (cache / 'external').symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip('Windows account lacks symbolic link permission')
    result = scan_workspace(project)
    assert not any(row['path'] == str(cache) for row in result['candidates'])
    assert any(row['path'] == str(cache) and '链接' in row['reason'] for row in result['skipped'])
    assert canary.read_text() == 'keep'


def test_git_repository_inside_tagged_cache_is_preserved(project):
    cache = project / '.pytest_cache'
    cache.mkdir()
    (cache / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55')
    (cache / '.git').mkdir()
    (cache / '.git' / 'config').write_text('local work')
    result = scan_workspace(project)
    assert not any(row['path'] == str(cache) for row in result['candidates'])
    assert any(row['path'] == str(cache) and 'Git' in row['reason'] for row in result['skipped'])


def test_expired_and_forged_plan_are_rejected(tmp_path, project):
    service = WorkspaceService(tmp_path / "state.sqlite", lambda p: pytest.fail("recycler called"))
    plan = prepared(service, project)
    with pytest.raises(EvidenceError):
        service.create_plan(plan["scan_id"], ["forged-candidate"])
    with service.connection() as conn:
        plan["expires_at"] = 0
        service._save(conn, plan)
    with pytest.raises(Conflict):
        service.approve(plan["id"], True)


@pytest.mark.skipif(__import__('os').getenv('SPACEDELETOR_TEST_RECYCLE') != '1', reason='Explicit disposable-fixture OS integration test')
def test_real_recycle_of_disposable_fixture(tmp_path, project):
    service = WorkspaceService(tmp_path / "state.sqlite")
    try:
        plan = prepared(service, project)
        token = service.approve(plan["id"], True)["approval_token"]
        result = service.execute(plan["id"], token)
        assert result['status'] == 'COMPLETED', result
        assert result['items'][0]['status'] == 'MOVED_TO_TRASH'
        assert not (project / '__pycache__').exists()
        assert (project / 'main.py').exists()
        if __import__('os').name == 'nt':
            receipt = result['items'][0]['recycle_receipt']
            assert receipt['backend'] == 'windows_ifileoperation'
            assert receipt['source'] == str(project / '__pycache__')
            destination = Path(receipt['destination'])
            assert (destination / 'main.cpython-312.pyc').read_bytes() == b'synthetic-test-bytecode'
            assert service.execute(plan['id'], token)['items'][0]['recycle_receipt'] == receipt
    finally:
        service.close()


def test_api_preview_approval_receipt_and_origin(tmp_path, project):
    from app.main import app
    from app.workspace.api import get_service
    destination = tmp_path / "fake-trash"
    destination.mkdir()
    service = WorkspaceService(tmp_path / "state.sqlite", fake_recycler(destination, []))
    app.dependency_overrides[get_service] = lambda: service
    try:
        with TestClient(app, base_url='http://127.0.0.1') as client:
            token = client.get('/api/v1/workspace/session').json()['session_token']
            headers = {'X-Workspace-Session': token}
            assert client.post('/api/v1/workspace/scan', json={'root_path': str(project)}).status_code == 403
            assert client.get('/api/v1/workspace/session', headers={'Origin': 'https://untrusted.example'}).status_code == 403
            scan = client.post('/api/v1/workspace/scan', headers=headers, json={'root_path': str(project)}).json()
            plan = client.post('/api/v1/workspace/plans', headers=headers, json={'scan_id': scan['id'], 'candidate_ids': [scan['candidates'][0]['candidate_id']]}).json()
            approval = client.post(f"/api/v1/workspace/plans/{plan['id']}/approval", headers=headers, json={'approved': True}).json()
            assert 'approval_hash' not in approval['plan']
            response = client.post(f"/api/v1/workspace/plans/{plan['id']}/execute", headers=headers, json={'approval_token': approval['approval_token']})
            assert response.status_code == 200
            assert response.json()['status'] == 'COMPLETED'
    finally:
        app.dependency_overrides.clear()


def test_recent_plan_receipts_and_missing_record(tmp_path, project, monkeypatch):
    from app.main import app
    from app.workspace.api import get_service
    monkeypatch.delenv("SPACEDELETOR_ENABLE_CLOUD", raising=False)
    service = WorkspaceService(tmp_path / "history.sqlite", lambda p: pytest.fail("unexpected execution"))
    first = prepared(service, project)
    second = prepared(service, project)
    service.approve(first["id"], True)
    app.dependency_overrides[get_service] = lambda: service
    try:
        with TestClient(app, base_url='http://127.0.0.1') as client:
            session = client.get("/api/v1/workspace/session").json()
            assert session["capabilities"]["cloud_advice"] is False
            headers = {"X-Workspace-Session": session["session_token"]}
            assert client.get("/api/v1/workspace/plans").status_code == 403
            plans = client.get("/api/v1/workspace/plans?limit=1", headers=headers).json()["plans"]
            assert plans[0]["id"] == first["id"]
            assert "approval_hash" not in plans[0]
            assert client.get("/api/v1/workspace/plans?limit=51", headers=headers).status_code == 422
            assert client.get("/api/v1/workspace/plans/missing", headers=headers).status_code == 404
            assert len(service.recent_plans()) == 2
            assert service.get(second["id"])["status"] == "DRAFT"
    finally:
        app.dependency_overrides.clear()
