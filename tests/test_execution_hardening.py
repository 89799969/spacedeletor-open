"""Tests for execution hardening, parent/child deduplication, same-content replacement,
expiry recheck, recycler failure recording UNKNOWN, and restart recovery.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import pytest
import time

from app.space.bindings import ContentBindingVerifier
from app.space.models import (
    Conflict,
    ItemStatus,
    NodeKind,
    PlanStatus,
    PolicyRecord,
    Session,
    StaleError,
    ValidationError,
)
from app.space.plans import SpacePlanManager
from app.space.scanner import SpaceScanner
from app.space.sources import NativeDirectorySource
from app.space.store import SpaceStore


@pytest.fixture
def plan_test_env(tmp_path):
    root = tmp_path / "plan_exec_root"
    root.mkdir()
    (root / "dir_a").mkdir()
    (root / "dir_a/file_1.txt").write_bytes(b"content of file 1")
    (root / "dir_a/file_2.txt").write_bytes(b"content of file 2")
    (root / "file_root.txt").write_bytes(b"content of root file")

    store = SpaceStore(tmp_path / "plan_hardening.sqlite")
    sess = Session(
        id="s_hard",
        root_path=str(root),
        volume_identity="vol_hard",
        root_identity={},
        goal_bytes=None,
        policy_revision=1,
        created_at="2026-11-24T00:00:00Z",
        updated_at="2026-11-24T00:00:00Z",
    )
    pol = PolicyRecord("s_hard", 1, [], [], "2026-11-24T00:00:00Z")
    store.create_session(sess, pol)

    scanner = SpaceScanner(store, NativeDirectorySource())
    scanner.scan("s_hard", generation=1, root_path=root)

    mgr = SpacePlanManager(store)
    return root, store, mgr


def test_parent_child_duplicate_target_deduplication(plan_test_env):
    """Parent directory and child file both selected -> only parent is included in execution plan."""
    root, store, mgr = plan_test_env
    parent_node = store.get_node_by_path("s_hard", 1, "dir_a")
    child_node = store.get_node_by_path("s_hard", 1, "dir_a/file_1.txt")
    root_file_node = store.get_node_by_path("s_hard", 1, "file_root.txt")
    assert parent_node is not None and child_node is not None

    # Request with both parent dir_a and child dir_a/file_1.txt
    plan = mgr.create_preview(
        session_id="s_hard",
        request_id="req-dedup-1",
        generation=1,
        node_ids=[parent_node.id, child_node.id, root_file_node.id],
        policy_revision=1,
    )

    items = store.get_plan_items(plan.id)
    # Child file_1.txt should have been deduplicated out because dir_a subsumes it
    item_paths = [it.relative_path for it in items]
    assert "dir_a" in item_paths
    assert "file_root.txt" in item_paths
    assert "dir_a/file_1.txt" not in item_paths
    assert len(items) == 2


def test_expiry_rechecked_before_execution(plan_test_env):
    """A plan that expires between approval and execution must be rejected before any mutation."""
    root, store, mgr = plan_test_env
    file_node = store.get_node_by_path("s_hard", 1, "file_root.txt")

    plan = mgr.create_preview(
        session_id="s_hard",
        request_id="req-exp-1",
        generation=1,
        node_ids=[file_node.id],
        policy_revision=1,
    )
    appr = mgr.approve_plan(plan.id, "req-appr-1", 1)
    token = appr["approval_token"]

    # Manually backdate expires_at to 10 minutes ago
    past_iso = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with store._lock, store._connect() as conn:
        conn.execute("UPDATE plans SET expires_at = ? WHERE id = ?", (past_iso, plan.id))

    # Execution must fail due to expired TTL
    with pytest.raises(Conflict, match="计划已过期"):
        mgr.execute_plan(plan.id, "req-exec-exp", token, 1, simulate_recycler=True)

    # Verify plan was marked FAILED
    updated_plan = store.get_plan(plan.id)
    assert updated_plan.status == PlanStatus.FAILED


def test_same_content_replacement_detected(tmp_path):
    """File replaced with another file of exact same content is rejected by identity check."""
    fpath = tmp_path / "doc.txt"
    fpath.write_bytes(b"SAME EXACT CONTENT 12345")

    verifier = ContentBindingVerifier()
    binding = verifier.bind_file(fpath)

    # Check initially succeeds
    verifier.verify_file(fpath, binding)

    # Replace file by unlinking and recreating on disk
    # (On Windows and POSIX, this changes the inode / file ID)
    old_ino = binding["identity"]["st_ino"]
    fpath.unlink()
    fpath.write_bytes(b"SAME EXACT CONTENT 12345")
    new_ino = fpath.stat().st_ino

    if new_ino != old_ino and old_ino != 0:
        # Verified that the filesystem assigned a new file index
        with pytest.raises(StaleError, match="已被另一个相同或不同内容的对象替换"):
            verifier.verify_file(fpath, binding)
    else:
        # Simulate inode mismatch explicitly in binding
        tampered_binding = dict(binding)
        tampered_binding["identity"] = {"st_dev": binding["identity"]["st_dev"], "st_ino": 999999999}
        with pytest.raises(StaleError, match="已被另一个相同或不同内容的对象替换"):
            verifier.verify_file(fpath, tampered_binding)


def test_cancel_during_metadata_recheck_preserves_selected_directory(plan_test_env, monkeypatch):
    root, store, mgr = plan_test_env
    target = store.get_node_by_path("s_hard", 1, "dir_a")
    plan = mgr.create_preview("s_hard", "metadata-preview", 1, [target.id], 1)
    approval = mgr.approve_plan(plan.id, "metadata-approve", 1)
    cancelled = False
    metadata_stat = ContentBindingVerifier._metadata_stat

    def cancel_after_first_child(path):
        nonlocal cancelled
        st = metadata_stat(path)
        if path.parent == root / "dir_a":
            cancelled = True
        return st

    monkeypatch.setattr(ContentBindingVerifier, "_metadata_stat", staticmethod(cancel_after_first_child))
    result = mgr.execute_plan(
        plan.id, "metadata-execute", approval["approval_token"], 1,
        simulate_recycler=True, is_cancelled=lambda: cancelled,
    )
    assert result["status"] == "CANCELLED"
    assert result["items_cancelled"] == 1
    assert store.get_plan_items(plan.id)[0].status == ItemStatus.CANCELLED
    assert {p.name for p in (root / "dir_a").iterdir()} == {"file_1.txt", "file_2.txt"}


def test_recycler_exception_recorded_as_unknown(plan_test_env):
    """Once OS mutation begins, an exception from the recycler records UNKNOWN, not FAILED."""
    root, store, mgr = plan_test_env
    file_node = store.get_node_by_path("s_hard", 1, "file_root.txt")

    plan = mgr.create_preview(
        session_id="s_hard",
        request_id="req-rec-err-1",
        generation=1,
        node_ids=[file_node.id],
        policy_revision=1,
    )
    appr = mgr.approve_plan(plan.id, "req-appr-2", 1)
    token = appr["approval_token"]

    # Monkeypatch recycler to simulate an OS crash/exception halfway through
    from app.space import plans
    original_recycle = plans.recycle

    def broken_recycle(path):
        raise OSError("Access denied or device error during system recycle operation")

    plans.recycle = broken_recycle
    try:
        res = mgr.execute_plan(plan.id, "req-exec-rec-err", token, 1, simulate_recycler=False)
        assert res["items_unknown"] == 1
        assert res["items_failed"] == 0

        items = store.get_plan_items(plan.id)
        assert items[0].status == ItemStatus.UNKNOWN
        assert "结果不确定" in items[0].error
    finally:
        plans.recycle = original_recycle


def test_restart_recovery_of_moving_items(tmp_path):
    """Orphaned MOVING items and EXECUTING plans are recovered as UNKNOWN on restart."""
    store = SpaceStore(tmp_path / "recovery_test.sqlite")
    sess = Session("s_rec", str(tmp_path), None, {}, None, 1, "2026-11-24T00:00:00Z", "2026-11-24T00:00:00Z")
    pol = PolicyRecord("s_rec", 1, [], [], "2026-11-24T00:00:00Z")
    store.create_session(sess, pol)

    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    # Create fake node
    from app.space.models import NodeRecord
    node = NodeRecord(None, "s_rec", 1, None, "file.txt", "file.txt", NodeKind.FILE, {}, 100, 0.0, 0.0, {}, "OBSERVED", None)
    nid = store.insert_node(node)

    # Insert plan in EXECUTING state and item in MOVING state
    from app.space.models import PlanRecord
    plan = PlanRecord("p_rec", "s_rec", 1, 1, "user", None, now_iso, PlanStatus.EXECUTING, 1, 100, now_iso, now_iso)
    store.create_plan(plan, [{
        "node_id": nid,
        "relative_path": "file.txt",
        "kind": "file",
        "size_bytes": 100,
        "content_binding": {"format": "space-file-sha256-v1", "size_bytes": 100, "sha256": "abc"},
        "status": ItemStatus.MOVING.value,
        "updated_at": now_iso,
    }])

    # Initialize a new SpacePlanManager (simulating service restart)
    new_mgr = SpacePlanManager(store)

    # Check that MOVING items became UNKNOWN and plan is no longer EXECUTING
    items = store.get_plan_items("p_rec")
    assert items[0].status == ItemStatus.UNKNOWN
    assert "重启恢复" in items[0].error

    p = store.get_plan("p_rec")
    assert p.status == PlanStatus.COMPLETED


def test_configurable_content_budget(plan_test_env):
    """Explicitly configured budget (e.g. 32 GiB) is persisted and verified."""
    root, store, mgr = plan_test_env
    file_node = store.get_node_by_path("s_hard", 1, "file_root.txt")

    # Configure 32 GiB budget
    plan = mgr.create_preview(
        session_id="s_hard",
        request_id="req-budg-1",
        generation=1,
        node_ids=[file_node.id],
        policy_revision=1,
        budget_gib=32,
    )
    assert plan.content_budget_bytes == 32 * 1024 * 1024 * 1024

    # Fetch from store
    fetched = store.get_plan(plan.id)
    assert fetched.content_budget_bytes == 32 * 1024 * 1024 * 1024


def test_lock_contention_preserves_token_for_retry(plan_test_env):
    """When execution lock is busy, token must NOT be revoked; retry with same token succeeds; second execution fails."""
    from app.space.models import GLOBAL_EXECUTION_LOCK
    root, store, mgr = plan_test_env
    file_node = store.get_node_by_path("s_hard", 1, "file_root.txt")

    plan = mgr.create_preview("s_hard", "req-p1", 1, [file_node.id], 1)
    approval = mgr.approve_plan(plan.id, "req-app1", 1)
    token = approval["approval_token"]

    # 1. Simulate external concurrent task holding the global execution lock
    assert GLOBAL_EXECUTION_LOCK.acquire(blocking=False) is True
    try:
        # Attempt to execute while lock is busy
        with pytest.raises(Conflict, match="当前已有其他清理任务正在执行中"):
            mgr.execute_plan(plan.id, "req-exec-busy", token, 1, simulate_recycler=True)
    finally:
        GLOBAL_EXECUTION_LOCK.release()

    # 2. Lock is now free: retrying with the EXACT SAME token MUST SUCCEED because it was not consumed
    res = mgr.execute_plan(plan.id, "req-exec-ok", token, 1, simulate_recycler=True)
    assert res["status"] == "COMPLETED"
    assert res["items_success"] == 1
    assert res["moved_to_trash_bytes"] > 0

    # 3. Third attempt with the same token MUST FAIL (single-use enforced)
    with pytest.raises((Conflict, ValidationError)):
        mgr.execute_plan(plan.id, "req-exec-reuse", token, 1, simulate_recycler=True)


def test_root_replaced_by_junction_rejected_at_execution_boundary(tmp_path):
    """Codex synthetic reproduction regression test:
    Preview sample.txt under normal root; rename root to moved_files;
    create junction at original root pointing to moved_files; execute plan.
    Must be rejected with ProtectionViolation before recycler is called.
    """
    from app.space.models import ProtectionViolation
    from app.space.paths import get_file_or_root_identity, get_volume_identity
    import shutil

    orig_root = tmp_path / "orig_root"
    orig_root.mkdir()
    sample_file = orig_root / "sample.txt"
    sample_file.write_bytes(b"sample file content for junction regression test")

    store = SpaceStore(tmp_path / "junction_test.sqlite")
    root_id = get_file_or_root_identity(orig_root)
    vol_id = get_volume_identity(orig_root)
    sess = Session(
        id="s_junc",
        root_path=str(orig_root),
        volume_identity=vol_id,
        root_identity=root_id,
        goal_bytes=None,
        policy_revision=1,
        created_at="2026-11-24T00:00:00Z",
        updated_at="2026-11-24T00:00:00Z",
    )
    pol = PolicyRecord("s_junc", 1, [], [], "2026-11-24T00:00:00Z")
    store.create_session(sess, pol)

    scanner = SpaceScanner(store, NativeDirectorySource())
    scanner.scan("s_junc", generation=1, root_path=orig_root)

    mgr = SpacePlanManager(store, [])
    sample_node = store.get_node_by_path("s_junc", 1, "sample.txt")
    assert sample_node is not None

    # 1. Preview plan
    plan = mgr.create_preview("s_junc", "req-p-junc", 1, [sample_node.id], 1)
    assert plan.status == PlanStatus.DRAFT

    # 2. Approve plan
    approval = mgr.approve_plan(plan.id, "req-app-junc", 1)
    token = approval["approval_token"]

    # 3. Rename original root to sibling moved-files
    moved_files = tmp_path / "moved_files"
    orig_root.rename(moved_files)
    assert moved_files.exists()
    assert not orig_root.exists()

    # 4. Create junction at original root pointing to moved-files
    created_junction = False
    try:
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(moved_files.resolve()), str(orig_root.resolve()))
            created_junction = True
        else:
            orig_root.symlink_to(moved_files, target_is_directory=True)
            created_junction = True
    except (PermissionError, OSError) as e:
        pytest.skip(f"Junction/symlink creation unavailable in current restricted environment: {e}")

    try:
        assert orig_root.exists()
        # 5. Execute plan: MUST be rejected with ProtectionViolation before recycler is touched
        with pytest.raises(ProtectionViolation):
            mgr.execute_plan(plan.id, "req-exec-junc", token, 1, simulate_recycler=True)
        assert store.get_plan(plan.id).status == PlanStatus.FAILED

        # 6. Verify sample file still exists untouched in moved_files
        assert (moved_files / "sample.txt").exists()
        assert (moved_files / "sample.txt").read_bytes() == b"sample file content for junction regression test"
    finally:
        # Non-recursive cleanup
        if created_junction:
            if os.name == "nt":
                os.rmdir(str(orig_root))
            else:
                orig_root.unlink()


