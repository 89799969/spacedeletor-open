"""API tests for /api/v1/space routes (SC-12, SC-13)."""
import time
from threading import Event
from pathlib import Path
import pytest
from fastapi.testclient import TestClient

from app.main import app
import app.workspace.api as ws_api
from app.space.api import get_space_service
from app.space.service import SpaceService

HEADERS = {
    "Host": "127.0.0.1",
    "Origin": "http://127.0.0.1:1420",
    "X-Workspace-Session": ws_api.SESSION_TOKEN,
}


def test_volume_listing_does_not_open_the_history_store(monkeypatch):
    def open_history():
        pytest.fail("The volume route attempted to initialize the history database")

    with monkeypatch.context() as patch:
        patch.setitem(app.dependency_overrides, get_space_service, open_history)
        with TestClient(app, base_url="http://127.0.0.1") as client:
            response = client.get("/api/v1/space/volumes", headers=HEADERS)
    assert response.status_code == 200
    assert isinstance(response.json()["volumes"], list)


def test_background_preview_cancel_before_publication(tmp_path, space_client, monkeypatch):
    client, service = space_client
    root = tmp_path / "preview"
    target = root / "candidate"
    target.mkdir(parents=True)
    (target / "sample.bin").write_bytes(b"preview data")
    session = service.create_session("preview-session", str(root))
    service.scanner.scan(session.id, 1, root)
    node_id = service.store.get_node_by_path(session.id, 1, "candidate").id
    saving = Event()
    finish = Event()
    prepare = service.plan_manager.prepare_preview

    def hold_before_publication(*args, **kwargs):
        prepared = prepare(*args, **kwargs)
        saving.set()
        assert finish.wait(5)
        return prepared

    monkeypatch.setattr(service.plan_manager, "prepare_preview", hold_before_publication)
    response = client.post(f"/api/v1/space/sessions/{session.id}/preview-jobs", headers=HEADERS, json={
        "request_id": "preview-cancel", "generation": 1, "node_ids": [node_id],
        "policy_revision": 1, "background": True,
    })
    assert response.status_code == 202
    job_path = f"/api/v1/space/jobs/{response.json()['id']}"
    try:
        assert saving.wait(5)
        running = client.get(job_path, headers=HEADERS).json()
        assert running["status"] == "RUNNING"
        assert running["metrics"]["stage"] == "saving"
        assert running["metrics"]["bytes_read"] == 0
        assert running["metrics"]["entries_checked"] == 1
        cancellation = client.post(f"{job_path}/cancel", headers=HEADERS)
        assert cancellation.status_code == 200
        assert cancellation.json()["status"] == "CANCELLING"
        assert client.get(job_path, headers=HEADERS).json()["status"] == "CANCELLING"
    finally:
        finish.set()

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        job = client.get(job_path, headers=HEADERS).json()
        if job["status"] == "CANCELLED":
            break
        time.sleep(0.01)
    assert job["status"] == "CANCELLED"
    assert "plan_id" not in job["metrics"]
    assert service.list_session_plans(session.id) == []
    assert (target / "sample.bin").read_bytes() == b"preview data"


@pytest.fixture
def space_client(tmp_path):
    service = SpaceService(tmp_path / "space_runtime")
    app.dependency_overrides[get_space_service] = lambda: service
    try:
        with TestClient(app, base_url="http://127.0.0.1") as client:
            yield client, service
    finally:
        app.dependency_overrides.clear()
        service.close()


def test_sc13_space_api_authority_and_session_guards(space_client):
    """SC-13: /api/v1/space routes require valid session token, Host, and Origin."""
    client, _ = space_client

    # Missing session token -> 403
    r = client.get("/api/v1/space/volumes", headers={"Host": "127.0.0.1", "Origin": "http://127.0.0.1:1420"})
    assert r.status_code == 403

    # Invalid origin -> 403
    r = client.get("/api/v1/space/volumes", headers={
        "Host": "127.0.0.1",
        "Origin": "https://attacker.com",
        "X-Workspace-Session": ws_api.SESSION_TOKEN
    })
    assert r.status_code == 403

    # Untrusted Host -> 400
    r = client.get("/api/v1/space/volumes", headers={
        "Host": "untrusted.invalid",
        "Origin": "http://127.0.0.1:1420",
        "X-Workspace-Session": ws_api.SESSION_TOKEN
    })
    assert r.status_code == 400

    # Authorized access -> 200
    r = client.get("/api/v1/space/volumes", headers=HEADERS)
    assert r.status_code == 200
    assert "volumes" in r.json()


def test_sc12_session_scan_and_pagination(tmp_path, space_client):
    """SC-12: Session creation, scan execution, cursor pagination, and overview."""
    client, service = space_client

    # Create dummy folder with 120 files to test pagination
    scan_target = tmp_path / "target_folder"
    scan_target.mkdir()
    for i in range(120):
        (scan_target / f"file_{i:03d}.txt").write_bytes(b"X" * (i + 1))

    # 1. Create session
    r = client.post("/api/v1/space/sessions", headers=HEADERS, json={
        "request_id": "req-s1",
        "root_path": str(scan_target),
        "goal_bytes": 1000000
    })
    assert r.status_code == 201
    sess_data = r.json()
    sess_id = sess_data["id"]

    # 2. Start scan job
    r = client.post(f"/api/v1/space/sessions/{sess_id}/scan-jobs", headers=HEADERS, json={
        "request_id": "req-scan-1",
        "mode": "full_metadata"
    })
    assert r.status_code == 202
    job_id = r.json()["id"]

    # Wait for completion
    for _ in range(50):
        rj = client.get(f"/api/v1/space/jobs/{job_id}", headers=HEADERS)
        if rj.json()["status"] == "COMPLETED":
            break
        time.sleep(0.05)
    assert rj.json()["status"] == "COMPLETED"

    # 3. Overview
    ro = client.get(f"/api/v1/space/sessions/{sess_id}/overview", headers=HEADERS)
    assert ro.status_code == 200
    overview = ro.json()
    assert overview["total_files"] == 120
    assert overview["coverage_status"] == "COMPLETE"

    # 4. Pagination (limit 50)
    rp1 = client.get(f"/api/v1/space/sessions/{sess_id}/entries?limit=50&sort=size_desc", headers=HEADERS)
    assert rp1.status_code == 200
    p1 = rp1.json()
    assert len(p1["items"]) == 50
    assert p1["next_cursor"] is not None
    # Verify sorted descending by size
    sizes_p1 = [it["size_bytes"] for it in p1["items"]]
    assert sizes_p1 == sorted(sizes_p1, reverse=True)

    # Page 2 using cursor
    rp2 = client.get(f"/api/v1/space/sessions/{sess_id}/entries?limit=50&sort=size_desc&cursor={p1['next_cursor']}", headers=HEADERS)
    assert rp2.status_code == 200
    p2 = rp2.json()
    assert len(p2["items"]) == 50
    sizes_p2 = [it["size_bytes"] for it in p2["items"]]
    assert sizes_p2 == sorted(sizes_p2, reverse=True)
    assert sizes_p1[-1] >= sizes_p2[0]  # ordering preserved across pages

    # Page 3 (remaining 20 files + root directory if parent_id is None)
    rp3 = client.get(f"/api/v1/space/sessions/{sess_id}/entries?limit=50&sort=size_desc&cursor={p2['next_cursor']}", headers=HEADERS)
    assert rp3.status_code == 200
    p3 = rp3.json()
    assert len(p3["items"]) >= 20

    # 5. List sessions summary (reuse capability)
    rsess = client.get("/api/v1/space/sessions", headers=HEADERS)
    assert rsess.status_code == 200
    sessions_list = rsess.json()["sessions"]
    assert len(sessions_list) >= 1
    found = next(s for s in sessions_list if s["id"] == sess_id)
    assert found["total_files"] == 120
    assert found["logical_bytes"] > 0
    assert found["latest_generation"] == 1

    # 6. Delete session
    rdel = client.delete(f"/api/v1/space/sessions/{sess_id}", headers=HEADERS)
    assert rdel.status_code == 200
    assert rdel.json()["deleted"] is True

    # Verify deleted
    r_check = client.get(f"/api/v1/space/sessions/{sess_id}", headers=HEADERS)
    assert r_check.status_code == 404


def test_directory_page_orders_by_displayed_aggregate_and_stable_ties(tmp_path, space_client):
    client, service = space_client
    root = tmp_path / "size-order"
    for name, size in [("a-small", 10), ("b-large", 42), ("c-tie", 42)]:
        directory = root / name
        directory.mkdir(parents=True)
        (directory / "nested.bin").write_bytes(bytes(size))
    sess = service.create_session("sort-session", str(root))
    service.scanner.scan(sess.id, 1, root)
    overview = service.get_overview(sess.id, generation=1)
    params = {"generation": 1, "parent_id": overview["root_node_id"], "kind": "dir", "limit": 1}
    items = []
    for _ in range(3):
        response = client.get(f"/api/v1/space/sessions/{sess.id}/entries", params=params, headers=HEADERS)
        assert response.status_code == 200
        page = response.json()
        items.extend(page["items"])
        if page["next_cursor"] is None:
            break
        params["cursor"] = page["next_cursor"]
    assert [item["size_bytes"] for item in items] == [42, 42, 10]
    assert {item["name"] for item in items[:2]} == {"b-large", "c-tie"}
    assert items[0]["id"] < items[1]["id"] and items[2]["name"] == "a-small"

