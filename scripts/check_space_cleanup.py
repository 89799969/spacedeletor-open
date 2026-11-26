"""Dedicated artificial fixture recycling verification script (SC-21).

Follows SPACE_COMPARISON_TEST_PLAN.md:
Never operates on real user files, real D: user data, or historical Recycle Bin contents.
Operates exclusively on newly generated disposable items under .runtime/space-acceptance/<run_id>/recycle_fixtures.
Supports --simulate-recycler and --real-recycle.
Saves recycle.json.
"""
import argparse
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.space.models import (
    ItemStatus,
    PlanStatus,
    PolicyRecord,
    Session,
)
from app.space.plans import SpacePlanManager
from app.space.scanner import SpaceScanner
from app.space.sources import NativeDirectorySource
from app.space.store import SpaceStore
from app.space.paths import is_path_within


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True, help="Run ID")
    parser.add_argument("--fixture-only", action="store_true", default=True, help="Operate only on artificial fixtures")
    parser.add_argument("--simulate-recycler", action="store_true", help="Use simulated recycler")
    parser.add_argument("--real-recycle", action="store_true", help="Use real Windows Recycle Bin for disposable fixture")
    args = parser.parse_args()

    base_dir = ROOT / ".runtime/space-acceptance" / args.run_id
    base_dir.mkdir(parents=True, exist_ok=True)
    report_file = base_dir / "recycle.json"

    # Dedicated disposable recycle fixture directory
    recycle_root = base_dir / "recycle_fixtures"
    if recycle_root.exists():
        # Clean previous test run within this run-id
        for p in sorted(recycle_root.rglob("*"), reverse=True):
            try:
                if p.is_file():
                    p.unlink()
                elif p.is_dir():
                    p.rmdir()
            except OSError:
                pass
    recycle_root.mkdir(parents=True, exist_ok=True)

    # Strictly ensure recycle_root is within .runtime/space-acceptance
    if not is_path_within(ROOT / ".runtime", recycle_root):
        sys.exit("安全边界违规：回收目标必须位于 .runtime 内部可丢弃夹具目录！")

    # Create artificial targets
    target_file = recycle_root / "disposable_test_file.txt"
    target_file.write_bytes(b"Artificial disposable content for recycle test")

    target_dir = recycle_root / "disposable_test_dir"
    target_dir.mkdir(exist_ok=True)
    (target_dir / "sub_file.dat").write_bytes(b"Subfile content")

    db_path = base_dir / "recycle_test.sqlite"
    if db_path.exists():
        db_path.unlink()
    store = SpaceStore(db_path)
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    sess_id = f"s_recycle_{int(time.time())}"
    sess = Session(sess_id, str(recycle_root), "vol_rec", {}, None, 1, now_iso, now_iso)
    pol = PolicyRecord(sess_id, 1, [], [], now_iso)
    store.create_session(sess, pol)

    scanner = SpaceScanner(store, NativeDirectorySource(), runtime_dirs=[base_dir])
    scanner.scan(sess_id, 1, recycle_root)

    file_node = store.get_node_by_path(sess_id, 1, "disposable_test_file.txt")
    dir_node = store.get_node_by_path(sess_id, 1, "disposable_test_dir")
    assert file_node and dir_node

    mgr = SpacePlanManager(store, runtime_dirs=[base_dir])

    report = {
        "run_id": args.run_id,
        "mode": "real_windows_recycle" if args.real_recycle else "simulate_recycler",
        "fixture_root": str(recycle_root),
        "status": "FAILED",
        "items": [],
        "receipts": [],
        "errors": [],
    }

    print(f"Running recycle test (mode: {report['mode']})...")

    try:
        # Create preview for both items
        plan = mgr.create_preview(
            sess_id, "req-rec-prev", 1, [file_node.id, dir_node.id], 1
        )
        assert plan.total_items == 2

        # Approve
        appr = mgr.approve_plan(plan.id, "req-rec-appr", 1)
        token = appr["approval_token"]

        # Execute
        use_sim = not args.real_recycle
        exec_res = mgr.execute_plan(
            plan.id, "req-rec-exec", token, 1, simulate_recycler=use_sim
        )
        print("exec_res:", exec_res)
        plan_items = store.get_plan_items(plan.id)
        for it in plan_items:
            print("Item:", it.relative_path, "status:", it.status, "error:", it.error, "receipt:", it.receipt)

        assert exec_res["items_success"] == 2
        assert not target_file.exists(), "原文件仍存在于原路径！"
        assert not target_dir.exists(), "原目录仍存在于原路径！"

        plan_items = store.get_plan_items(plan.id)
        for it in plan_items:
            assert it.status == ItemStatus.MOVED_TO_TRASH
            report["items"].append({
                "relative_path": it.relative_path,
                "status": it.status.value,
                "receipt": it.receipt,
            })
            if it.receipt:
                report["receipts"].append(it.receipt)

        report["status"] = "PASSED"
        print(f"Recycle test {report['mode']} PASSED successfully!")

    except Exception as e:
        import traceback
        traceback.print_exc()
        report["status"] = "FAILED"
        report["errors"].append(repr(e))
        print(f"Recycle test FAILED: {repr(e)}")

    report_file.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Report saved to {report_file}")
    return 0 if report["status"] == "PASSED" else 1


if __name__ == "__main__":
    sys.exit(main())
