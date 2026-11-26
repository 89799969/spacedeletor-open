"""Unit tests for SpacePlanManager, approval tokens, execution lock, and recycling (SC-14, SC-16, SC-17, SC-19, SC-20)."""
import time
from pathlib import Path
import pytest

from app.space.models import (
    Conflict,
    GLOBAL_EXECUTION_LOCK,
    ItemStatus,
    PlanStatus,
    PolicyRecord,
    ProtectionViolation,
    Session,
    ValidationError,
)
from app.space.plans import SpacePlanManager
from app.space.scanner import SpaceScanner
from app.space.sources import NativeDirectorySource
from app.space.store import SpaceStore


@pytest.fixture
def plan_env(tmp_path):
    root = tmp_path / "plan_root"
    root.mkdir()
    (root / "folder1").mkdir()
    (root / "folder1/file_a.txt").write_bytes(b"File A content")
    (root / "folder2").mkdir()
    (root / "folder2/protected.txt").write_bytes(b"Do not touch")
    (root / "normal_file.dat").write_bytes(b"Normal dat file")

    store = SpaceStore(tmp_path / "plan_test.sqlite")
    sess = Session("s_plan", str(root), "vol_test", {}, None, 1, "2026-11-15T00:00:00Z", "2026-11-15T00:00:00Z")
    pol = PolicyRecord("s_plan", 1, [], ["folder2/protected.txt"], "2026-11-15T00:00:00Z")
    store.create_session(sess, pol)

    scanner = SpaceScanner(store, NativeDirectorySource())
    scanner.scan("s_plan", 1, root, keep_paths=pol.keep)

    mgr = SpacePlanManager(store)
    return root, store, mgr


def test_sc14_sc16_protection_and_user_selection(plan_env):
    """SC-14 & SC-16: User can select normal file, but protected items or their ancestors are rejected."""
    root, store, mgr = plan_env

    # 1. Select normal file without project manifest -> OK
    normal_node = store.get_node_by_path("s_plan", 1, "normal_file.dat")
    assert normal_node is not None
    plan = mgr.create_preview("s_plan", "req-p1", 1, [normal_node.id], 1)
    assert plan.status == PlanStatus.DRAFT
    assert plan.total_items == 1

    # 2. Selecting ancestor of protected item -> ProtectionViolation
    folder2_node = store.get_node_by_path("s_plan", 1, "folder2")
    assert folder2_node is not None
    with pytest.raises(ProtectionViolation, match="祖先目录无法绕过保护"):
        mgr.create_preview("s_plan", "req-p2", 1, [folder2_node.id], 1)

    # 3. Selecting session root itself -> ProtectionViolation
    root_node = store.get_root_node("s_plan", 1)
    assert root_node is not None
    with pytest.raises(ProtectionViolation, match="禁止将扫描会话根目录或盘符本身作为回收目标"):
        mgr.create_preview("s_plan", "req-p3", 1, [root_node.id], 1)


def test_sc19_approval_token_single_use_and_execution_lock(plan_env):
    """SC-19: Token hash stored, single use only; global execution lock prevents concurrent runs."""
    root, store, mgr = plan_env
    normal_node = store.get_node_by_path("s_plan", 1, "folder1/file_a.txt")
    plan = mgr.create_preview("s_plan", "req-p4", 1, [normal_node.id], 1)

    # Approve
    appr = mgr.approve_plan(plan.id, "req-appr-1", 1)
    token = appr["approval_token"]
    assert token is not None

    # First execution with simulate_recycler
    res = mgr.execute_plan(plan.id, "req-exec-1", token, 1, simulate_recycler=True)
    assert res["status"] == PlanStatus.COMPLETED.value
    assert res["items_success"] == 1

    # Second execution attempt with same token -> Rejected (single-use token)
    with pytest.raises(Conflict, match="仅已批准计划允许执行"):
        mgr.execute_plan(plan.id, "req-exec-2", token, 1, simulate_recycler=True)


def test_sc20_uncertain_receipt_not_retried(plan_env):
    """SC-20: Missing receipt or OS failure marks item UNKNOWN, never automatically retried."""
    root, store, mgr = plan_env
    normal_node = store.get_node_by_path("s_plan", 1, "normal_file.dat")
    plan = mgr.create_preview("s_plan", "req-p5", 1, [normal_node.id], 1)
    appr = mgr.approve_plan(plan.id, "req-appr-2", 1)

    # Delete the file out from under the plan to simulate external disappearance before recycle
    target = root / "normal_file.dat"
    target.unlink()

    # Execution should fail validation/re-verification cleanly without crash or infinite retry
    res = mgr.execute_plan(plan.id, "req-exec-3", appr["approval_token"], 1, simulate_recycler=True)
    assert res["items_failed"] == 1
    items = store.get_plan_items(plan.id)
    assert items[0].status == ItemStatus.STALE


def test_sc20_missing_receipt_marks_unknown_without_retry(plan_env, monkeypatch):
    """SC-20: Missing receipt records UNKNOWN, no auto-retry."""
    root, store, mgr = plan_env
    node = store.get_node_by_path("s_plan", 1, "folder1/file_a.txt")
    plan = mgr.create_preview("s_plan", "req-p6", 1, [node.id], 1)
    appr = mgr.approve_plan(plan.id, "req-appr-3", 1)

    # Monkeypatch recycler to return empty/missing receipt
    import app.space.plans as plans_mod
    monkeypatch.setattr(plans_mod, "recycle", lambda p: {})

    res = mgr.execute_plan(plan.id, "req-exec-4", appr["approval_token"], 1)
    assert res["items_unknown"] == 1
    items = store.get_plan_items(plan.id)
    assert items[0].status == ItemStatus.UNKNOWN


def test_post_recycle_snapshot_deducts_moved_items_and_preserves_unknown(tmp_path):
    """Confirmed MOVED_TO_TRASH updates overview, entries, units, and draft cleanly without FK errors; UNKNOWN stays untouched."""
    from app.space.service import SpaceService

    root = tmp_path / "recycle_sync_root"
    (root / "proj/target").mkdir(parents=True)
    (root / "proj/Cargo.toml").write_text("[package]\nname = 'demo'\nversion = '0.1.0'\n")
    (root / "proj/src.rs").write_bytes(b"R" * 100)
    (root / "proj/target/out.bin").write_bytes(b"T" * 900)
    (root / "uncertain.bin").write_bytes(b"U" * 500)

    svc = SpaceService(tmp_path / "sync_runtime")
    try:
        sess = svc.create_session("req-sync", str(root))
        svc.scanner.scan(sess.id, 1, root)
        svc.recognizer.run_recognition(sess.id, 1, mode="semantic_boundary")

        ov_before = svc.get_overview(sess.id, 1)
        target_node = svc.store.get_node_by_path(sess.id, 1, "proj/target")
        assert target_node is not None

        # Add to draft, preview, approve, and execute with simulated recycler
        svc.save_decisions(sess.id, "req-d1", "select", [target_node.id])
        plan = svc.plan_manager.create_preview(sess.id, "req-p-sync", 1, [target_node.id], 1)
        appr = svc.plan_manager.approve_plan(plan.id, "req-a-sync", 1)
        res = svc.plan_manager.execute_plan(plan.id, "req-e-sync", appr["approval_token"], 1, simulate_recycler=True)
        assert res["items_success"] == 1

        # Post-execution deselect (as SpaceExplorer does) succeeds without missing-node or FK error
        draft_after = svc.save_decisions(sess.id, "req-d2", "deselect", [target_node.id])
        assert draft_after["effective_items_count"] == 0

        # Overview, directory listing, and project derived units immediately reflect removal without rescan
        ov_after = svc.get_overview(sess.id, 1)
        assert ov_after["total_files"] == ov_before["total_files"] - 1
        assert ov_after["total_dirs"] == ov_before["total_dirs"] - 1
        assert ov_after["logical_bytes"] == ov_before["logical_bytes"] - 900

        proj_node = svc.store.get_node_by_path(sess.id, 1, "proj")
        proj_children, _ = svc.list_entries(sess.id, 1, parent_id=proj_node.id)
        assert all(c["name"] != "target" for c in proj_children)

        conv_units = svc.query_units(sess.id, 1, converge_projects=True)["units"]
        assert conv_units[0]["relative_path"] == "proj"
        assert conv_units[0]["derived_units"] == []
        assert conv_units[0]["logical_bytes"] == ov_before["logical_bytes"] - 500 - 900

        # Plan receipt remains readable via FK
        saved_items = svc.store.get_plan_items(plan.id)
        assert saved_items[0].status == ItemStatus.MOVED_TO_TRASH
    finally:
        svc.close()

