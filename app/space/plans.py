"""Plan preview, content verification, one-time approval token, and recycling execution."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import secrets
import shutil
import stat
import time
from typing import Callable, Optional
from uuid import uuid4

from app.space.bindings import BindingCancelled, ContentBindingVerifier, MAX_CONTENT_BUDGET_BYTES, MAX_PLAN_ITEMS
from app.space.models import (
    Conflict,
    GLOBAL_EXECUTION_LOCK,
    ItemStatus,
    NodeKind,
    PlanItemRecord,
    PlanRecord,
    PlanStatus,
    ProtectionViolation,
    RecordNotFound,
    StaleError,
    ValidationError,
)
from app.space.paths import check_protection, check_root_identity_and_reparse
from app.space.store import SpaceStore
from app.space.recycle import recycle_space_item as recycle

PLAN_TTL_SECONDS = 1800.0  # 30 minutes


class SpacePlanManager:
    """Manages creation, approval, and execution of cleanup plans for general space."""

    def __init__(self, store: SpaceStore, runtime_dirs: list[Path] = ()):
        self.store = store
        self.runtime_dirs = [d.resolve() for d in runtime_dirs]
        self._recover_orphaned_states()

    def _recover_orphaned_states(self) -> None:
        try:
            with self.store._lock, self.store._connect() as conn:
                conn.execute("""
                    UPDATE plan_items
                    SET status = 'UNKNOWN',
                        error = '服务重启恢复：中断前处于 MOVING 状态，结果不确定，请人工检查原路径与回收站'
                    WHERE status = 'MOVING'
                """)
                conn.execute("""
                    UPDATE plans
                    SET status = 'COMPLETED',
                        updated_at = datetime('now')
                    WHERE status = 'EXECUTING'
                """)
        except Exception:
            pass

    def create_preview(
        self,
        session_id: str,
        request_id: str,
        generation: int,
        node_ids: list[int],
        policy_revision: int,
        authorization: str = "user_selection",
        on_pause_lease: Optional[callable] = None,
        on_release_lease: Optional[callable] = None,
        budget_gib: Optional[int] = None,
        is_cancelled: Optional[callable] = None,
    ) -> PlanRecord:
        plan, items = self.prepare_preview(
            session_id, generation, node_ids, policy_revision, authorization,
            on_pause_lease, on_release_lease, budget_gib, is_cancelled,
        )
        self.store.create_plan(plan, items)
        return plan

    def prepare_preview(
        self,
        session_id: str,
        generation: int,
        node_ids: list[int],
        policy_revision: int,
        authorization: str = "user_selection",
        on_pause_lease: Optional[Callable[[str, str], None]] = None,
        on_release_lease: Optional[Callable[[str, str], None]] = None,
        budget_gib: Optional[int] = None,
        is_cancelled: Optional[Callable[[], bool]] = None,
        on_progress: Optional[Callable[[dict], None]] = None,
    ) -> tuple[PlanRecord, list[dict]]:
        if on_progress:
            on_progress({"stage": "preparing"})
        if not node_ids or len(node_ids) > MAX_PLAN_ITEMS:
            raise ValidationError(f"选择目标数量必须在 1 到 {MAX_PLAN_ITEMS} 之间")

        session = self.store.get_session(session_id)
        policy = self.store.get_policy(session_id)
        if policy.revision != policy_revision:
            raise Conflict(f"策略版本不匹配: 预期 {policy_revision}, 当前 {policy.revision}")

        root_path = check_root_identity_and_reparse(
            session.root_path,
            stored_identity=session.root_identity,
            stored_volume_identity=session.volume_identity,
        )

        # Deduplicate parent/child targets
        resolved_nodes = []
        for n_id in node_ids:
            node = self.store.get_node(n_id)
            if node.session_id != session_id or node.generation != generation:
                raise ValidationError(f"节点 {n_id} 不属于当前会话或代际")
            resolved_nodes.append(node)

        resolved_nodes.sort(key=lambda n: 0 if n.relative_path == "" else (n.relative_path.count("/") + 1))
        deduped_nodes = []
        for n in resolved_nodes:
            c_p = n.relative_path
            def _is_descendant(parent_rel, child_rel):
                if parent_rel == "":
                    return child_rel != ""
                p = parent_rel.rstrip("/") + "/"
                c = child_rel.rstrip("/") + "/"
                return c.startswith(p) and c != p

            if not any(_is_descendant(parent.relative_path, c_p) for parent in deduped_nodes):
                deduped_nodes.append(n)

        # An explicit byte budget retains the content-hash contract for existing callers.
        hash_content = budget_gib is not None
        budget_bytes = 0
        if hash_content:
            budget_bytes = budget_gib * 1024 ** 3 if budget_gib > 0 else MAX_CONTENT_BUDGET_BYTES
        stage = "hashing" if hash_content else "metadata"
        target_progress = {"targets_total": len(deduped_nodes)}

        def report_progress(metrics: dict) -> None:
            on_progress({**target_progress, **metrics})

        verifier = ContentBindingVerifier(
            max_bytes=budget_bytes,
            is_cancelled=is_cancelled,
            on_progress=report_progress if on_progress else None,
        )

        # Acquire pause lease on discovery task
        lease_id = f"preview_{uuid4().hex[:8]}"
        if on_pause_lease:
            on_pause_lease(session_id, lease_id)

        try:
            total_bytes = 0
            items_to_create = []
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

            for index, node in enumerate(deduped_nodes):
                if is_cancelled and is_cancelled():
                    raise ValidationError("预览任务已被取消")
                target_progress.update(target_index=index + 1, current_path=node.relative_path)
                target_path = root_path / node.relative_path if node.relative_path else root_path
                # Check protection
                check_protection(root_path, target_path, policy.keep, policy.exclude_scan, self.runtime_dirs)

                # Verify current on-disk object matches the scanned node's kind and identity (closes TOCTOU gap)
                try:
                    curr_st = target_path.stat(follow_symlinks=False)
                except OSError as exc:
                    raise Conflict(f"目标已不存在或无法访问，请重新扫描确认：{node.relative_path} ({exc})")

                if node.kind == NodeKind.FILE and not stat.S_ISREG(curr_st.st_mode):
                    raise Conflict(f"目标类型已变化（不再是普通文件），请重新扫描确认：{node.relative_path}")
                if node.kind == NodeKind.DIR and not stat.S_ISDIR(curr_st.st_mode):
                    raise Conflict(f"目标类型已变化（不再是目录），请重新扫描确认：{node.relative_path}")

                scanned_ident = node.file_identity or {}
                scanned_ino = scanned_ident.get("st_ino")
                scanned_dev = scanned_ident.get("st_dev")
                if scanned_ino:
                    if curr_st.st_ino != scanned_ino or (scanned_dev is not None and curr_st.st_dev != scanned_dev):
                        raise Conflict(f"对象在扫描后已被同名替换，请重新扫描并确认：{node.relative_path}")
                elif node.kind == NodeKind.FILE:
                    if (
                        curr_st.st_size != node.size_bytes
                        or abs(curr_st.st_mtime - node.mtime) > 1e-3
                        or (node.ctime and abs(curr_st.st_ctime - node.ctime) > 1e-3)
                    ):
                        raise Conflict(f"文件元数据在扫描后已变化，请重新扫描并确认：{node.relative_path}")

                if node.kind == NodeKind.FILE:
                    verifier.report_progress(stage, force=True)
                    binding = (verifier.bind_file(target_path) if hash_content
                               else verifier.bind_file_metadata(target_path))
                    sz = binding["size_bytes"]
                elif node.kind == NodeKind.DIR:
                    if hash_content:
                        verifier.preflight_tree(target_path)
                    verifier.report_progress(stage, force=True)
                    bind_tree = verifier.bind_tree if hash_content else verifier.bind_tree_metadata
                    binding = bind_tree(target_path, root_path, policy.keep, policy.exclude_scan, self.runtime_dirs)
                    sz = binding["total_size_bytes"]
                else:
                    raise ValidationError(f"暂不支持处置类型: {node.kind}")

                if not hash_content and binding["metadata"] != verifier.metadata_fingerprint(curr_st):
                    raise Conflict(f"目标在生成计划时发生变动，请重新检查：{node.relative_path}")

                total_bytes += sz
                items_to_create.append({
                    "node_id": node.id,
                    "relative_path": node.relative_path,
                    "kind": node.kind.value,
                    "size_bytes": sz,
                    "content_binding": binding,
                    "status": ItemStatus.PENDING.value,
                    "updated_at": now_iso,
                })

            plan_id = f"plan_{uuid4().hex[:12]}"
            expires_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + PLAN_TTL_SECONDS))

            plan = PlanRecord(
                id=plan_id,
                session_id=session_id,
                generation=generation,
                policy_revision=policy_revision,
                authorization=authorization,
                approval_token_hash=None,
                expires_at=expires_at,
                status=PlanStatus.DRAFT,
                total_items=len(items_to_create),
                total_bytes=total_bytes,
                created_at=now_iso,
                updated_at=now_iso,
                content_budget_bytes=budget_bytes,
            )

            if is_cancelled and is_cancelled():
                raise ValidationError("预览任务已被取消")
            verifier.report_progress("saving", force=True)
            return plan, items_to_create

        finally:
            if on_release_lease:
                on_release_lease(session_id, lease_id)

    def approve_plan(self, plan_id: str, request_id: str, expected_revision: int) -> dict:
        plan = self.store.get_plan(plan_id)
        if plan.status != PlanStatus.DRAFT:
            raise Conflict(f"仅 DRAFT 状态计划允许批准，当前状态: {plan.status}")

        # Check TTL
        from datetime import datetime, timezone
        exp_dt = datetime.fromisoformat(plan.expires_at.replace("Z", "+00:00"))
        if datetime.now(timezone.utc) > exp_dt:
            self.store.update_plan_status(plan_id, PlanStatus.FAILED)
            raise Conflict("计划已过期（TTL 30分钟），请重新生成预览")

        # Check policy revision
        policy = self.store.get_policy(plan.session_id)
        if policy.revision != expected_revision or policy.revision != plan.policy_revision:
            raise Conflict("策略已更新，旧计划失效，请重新生成预览")

        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        self.store.update_plan_approval(plan_id, token_hash)

        return {
            "plan_id": plan_id,
            "status": PlanStatus.APPROVED.value,
            "approval_token": token,
            "expires_at": plan.expires_at,
        }

    def execute_plan(
        self,
        plan_id: str,
        request_id: str,
        approval_token: str,
        expected_revision: int,
        simulate_recycler: bool = False,
        is_cancelled: Optional[callable] = None,
    ) -> dict:
        # 1. Acquire global in-process execution lock FIRST before touching token or plan
        if not GLOBAL_EXECUTION_LOCK.acquire(blocking=False):
            raise Conflict("当前已有其他清理任务正在执行中，请等待完成")

        try:
            # 2. Under lock, atomically verify approval, TTL, policy revision, token, and claim status
            from datetime import datetime, timezone
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            token_hash = hashlib.sha256(approval_token.encode("utf-8")).hexdigest()

            with self.store._lock, self.store._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
                if not row:
                    conn.execute("ROLLBACK")
                    raise RecordNotFound(f"计划不存在: {plan_id}")

                if row["status"] != PlanStatus.APPROVED.value:
                    conn.execute("ROLLBACK")
                    raise Conflict(f"仅已批准计划允许执行，当前状态: {row['status']}")

                exp_dt = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
                if datetime.now(timezone.utc) > exp_dt:
                    conn.execute("UPDATE plans SET status = 'FAILED', updated_at = ? WHERE id = ?", (now_iso, plan_id))
                    conn.execute("COMMIT")
                    raise Conflict("计划已过期（TTL 30分钟），拒绝执行已过期计划，请重新生成预览")

                pol_row = conn.execute("SELECT revision FROM policies WHERE session_id = ?", (row["session_id"],)).fetchone()
                curr_pol_rev = pol_row["revision"] if pol_row else row["policy_revision"]
                if curr_pol_rev != expected_revision or curr_pol_rev != row["policy_revision"]:
                    conn.execute("ROLLBACK")
                    raise Conflict("策略已发生变动，旧计划执行拒绝")

                if not secrets.compare_digest(token_hash, row["approval_token_hash"] or ""):
                    conn.execute("ROLLBACK")
                    raise ValidationError("批准 Token 无效或已被使用")

                upd = conn.execute(
                    """UPDATE plans
                       SET status = 'EXECUTING', approval_token_hash = 'REVOKED_AFTER_USE', updated_at = ?
                       WHERE id = ? AND status = 'APPROVED'""",
                    (now_iso, plan_id),
                )
                if upd.rowcount == 0:
                    conn.execute("ROLLBACK")
                    raise Conflict("计划状态已被修改或正在执行中")
                conn.execute("COMMIT")

            plan = self.store.get_plan(plan_id)
            session = self.store.get_session(plan.session_id)
            policy = self.store.get_policy(plan.session_id)
            try:
                root_path = check_root_identity_and_reparse(
                    session.root_path,
                    stored_identity=session.root_identity,
                    stored_volume_identity=session.volume_identity,
                )
            except (ProtectionViolation, ValidationError, OSError):
                self.store.update_plan_status(plan_id, PlanStatus.FAILED)
                raise
            items = self.store.get_plan_items(plan_id)

            vol_before = None
            try:
                vol_before = shutil.disk_usage(str(root_path)).free
            except Exception:
                pass

            verifier = ContentBindingVerifier(max_bytes=plan.content_budget_bytes, is_cancelled=is_cancelled)
            processed_bytes = 0
            moved_trash_bytes = 0
            success_count = 0
            failed_count = 0
            unknown_count = 0
            cancelled_from = None

            for idx, it in enumerate(items):
                if is_cancelled and is_cancelled():
                    cancelled_from = idx
                    break
                target_path = Path(session.root_path) / it.relative_path if it.relative_path else Path(session.root_path)

                # 1. Check protection at execution time
                try:
                    check_protection(Path(session.root_path), target_path, policy.keep, policy.exclude_scan, self.runtime_dirs)
                except (ProtectionViolation, OSError) as e:
                    self.store.update_plan_item_status(it.id, ItemStatus.FAILED, error=f"执行前保护检查失败: {e}")
                    failed_count += 1
                    continue

                # 2. Verify using the format recorded by the plan.
                try:
                    if it.kind == NodeKind.FILE.value:
                        verifier.verify_file(target_path, it.content_binding)
                    elif it.kind == NodeKind.DIR.value:
                        verifier.verify_tree(
                            target_path, it.content_binding, root_path, policy.keep, policy.exclude_scan, self.runtime_dirs
                        )
                    else:
                        raise StaleError("计划条目类型无法核验")
                except BindingCancelled:
                    cancelled_from = idx
                    break
                except StaleError as e:
                    self.store.update_plan_item_status(it.id, ItemStatus.STALE, error=str(e))
                    failed_count += 1
                    continue
                except Exception as e:
                    self.store.update_plan_item_status(it.id, ItemStatus.FAILED, error=f"执行前核验失败: {e}")
                    failed_count += 1
                    continue

                self.store.update_plan_item_status(it.id, ItemStatus.MOVING)
                if is_cancelled and is_cancelled():
                    cancelled_from = idx
                    break
                processed_bytes += it.size_bytes

                # 3. Call recycler
                receipt = None
                try:
                    if simulate_recycler:
                        # Test simulation: rename to temp trash
                        fake_trash = root_path.parent / ".simulated_trash"
                        fake_trash.mkdir(exist_ok=True)
                        dest = fake_trash / f"trash_{uuid4().hex[:8]}_{target_path.name}"
                        target_path.rename(dest)
                        receipt = {
                            "backend": "simulate_recycler",
                            "source": str(target_path),
                            "destination": str(dest),
                            "operation_hresult": 0,
                        }
                    else:
                        receipt = recycle(target_path)

                    # 4. Verify receipt and verify original path no longer exists
                    if not receipt or not receipt.get("destination"):
                        self.store.update_plan_item_status(
                            it.id, ItemStatus.UNKNOWN, error="缺少具体系统回收站回执，标记 UNKNOWN 不自动重试"
                        )
                        unknown_count += 1
                        continue

                    if target_path.exists():
                        self.store.update_plan_item_status(
                            it.id, ItemStatus.UNKNOWN, receipt=receipt, error="回收操作后原对象仍位于原路径，结果不确定标记 UNKNOWN"
                        )
                        unknown_count += 1
                        continue

                    # Success
                    self.store.update_plan_item_status(it.id, ItemStatus.MOVED_TO_TRASH, receipt=receipt)
                    try:
                        self.store.mark_subtree_recycled(plan.session_id, plan.generation, it.node_id)
                    except Exception:
                        pass
                    moved_trash_bytes += it.size_bytes
                    success_count += 1

                except Exception as exc:
                    # Once mutation may have started, uncertain outcomes become UNKNOWN, not safe-to-retry FAILED.
                    self.store.update_plan_item_status(
                        it.id, ItemStatus.UNKNOWN, error=f"系统回收操作异常 ({exc})，结果不确定，标记 UNKNOWN 请人工检查原位置与回收站"
                    )
                    unknown_count += 1

            cancelled_count = 0
            if cancelled_from is not None:
                remaining = items[cancelled_from:]
                for item in remaining:
                    self.store.update_plan_item_status(item.id, ItemStatus.CANCELLED, error="执行已取消，未处理此项")
                cancelled_count = len(remaining)

            vol_after = None
            try:
                vol_after = shutil.disk_usage(str(root_path)).free
            except Exception:
                pass

            final_status = PlanStatus.CANCELLED if cancelled_from is not None else PlanStatus.COMPLETED
            self.store.update_plan_status(plan_id, final_status)

            return {
                "plan_id": plan_id,
                "status": final_status.value,
                "processed_logical_bytes": processed_bytes,
                "moved_to_trash_bytes": moved_trash_bytes,
                "volume_free_before": vol_before,
                "volume_free_after": vol_after,
                "items_success": success_count,
                "items_failed": failed_count,
                "items_unknown": unknown_count,
                "items_cancelled": cancelled_count,
            }

        finally:
            GLOBAL_EXECUTION_LOCK.release()

    def cancel_plan(self, plan_id: str) -> PlanRecord:
        plan = self.store.get_plan(plan_id)
        if plan.status in (PlanStatus.DRAFT, PlanStatus.APPROVED):
            self.store.update_plan_status(plan_id, PlanStatus.CANCELLED)
            plan.status = PlanStatus.CANCELLED
        return plan
