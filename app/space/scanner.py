"""High-throughput streaming filesystem metadata scanner with bottom-up aggregation."""
from __future__ import annotations

import json
import os
from pathlib import Path
import time
from typing import Callable, Optional

from app.space.models import (
    AggregateRecord,
    CoverageStatus,
    JobStatus,
    NodeKind,
    NodeRecord,
)
from app.space.paths import is_reparse_point, normalize_rel_key
from app.space.sources import MetadataSource, NativeDirectorySource
from app.space.store import SpaceStore

BATCH_SIZE_LIMIT = 2000
BATCH_TIME_LIMIT_SEC = 0.350

DEFAULT_SYSTEM_EXCLUDES = {
    "$recycle.bin",
    "system volume information",
    "pagefile.sys",
    "swapfile.sys",
    "hiberfil.sys",
    "dumpstack.log",
}


class ScannerInterrupted(Exception):
    """Raised when scanner job is cancelled or interrupted."""


class SpaceScanner:
    """Stream-based metadata scanner that never reads file contents."""

    def __init__(
        self,
        store: SpaceStore,
        source: Optional[MetadataSource] = None,
        runtime_dirs: list[Path] = (),
    ):
        self.store = store
        self.source = source or NativeDirectorySource()
        self.runtime_dirs = [d.resolve() for d in runtime_dirs]

    def scan(
        self,
        session_id: str,
        generation: int,
        root_path: Path,
        mode: str = "full_metadata",
        exclude_scan: list[str] = (),
        keep_paths: list[str] = (),
        is_cancelled: Optional[Callable[[], bool]] = None,
        is_paused: Optional[Callable[[], bool]] = None,
        on_progress: Optional[Callable[[dict], None]] = None,
        estimate: Optional[dict] = None,
    ) -> dict:
        began_time = time.monotonic()
        root_res = root_path.resolve()

        exclude_norm = {normalize_rel_key(p) for p in exclude_scan if normalize_rel_key(p)}
        for rd in self.runtime_dirs:
            try:
                rel = rd.relative_to(root_res).as_posix()
                exclude_norm.add(normalize_rel_key(rel))
            except ValueError:
                pass

        est_basis = estimate.get("basis") if isinstance(estimate, dict) else None
        est_entries = estimate.get("estimated_entries") if isinstance(estimate, dict) else None
        est_bytes = (
            estimate.get("estimated_allocated_bytes")
            if isinstance(estimate, dict) and estimate.get("estimated_allocated_bytes") is not None
            else (estimate.get("estimated_logical_bytes") if isinstance(estimate, dict) else None)
        )

        # Metrics
        metrics = {
            "mode": mode,
            "scandir_calls": 0,
            "entries_enumerated": 0,
            "files_count": 0,
            "dirs_count": 0,
            "logical_bytes": 0,
            "allocated_bytes": 0,
            "metadata_errors": 0,
            "reparse_points_skipped": 0,
            "content_bytes_read": 0,
            "db_commit_count": 0,
            "duration_seconds": 0.0,
            "coverage": CoverageStatus.COMPLETE.value,
            "estimate_basis": est_basis,
            "estimated_entries": est_entries,
            "estimated_bytes": est_bytes,
            "top_level_dirs_total": 0,
            "top_level_dirs_done": 0,
            "progress_percent": 0 if est_basis else None,
        }

        def update_progress_estimate() -> None:
            pct: Optional[int] = None
            if est_basis in ("history", "history_parent") and est_entries and est_entries > 0:
                pct = int(round((metrics["entries_enumerated"] / est_entries) * 100))
            elif est_basis == "volume_used" and est_bytes and est_bytes > 0:
                observed = metrics["allocated_bytes"] or metrics["logical_bytes"]
                pct = int(round((observed / est_bytes) * 100))
            elif metrics["top_level_dirs_total"] > 0:
                metrics["estimate_basis"] = "top_level_dirs"
                pct = int(round((metrics["top_level_dirs_done"] / metrics["top_level_dirs_total"]) * 100))
            if pct is not None:
                metrics["progress_percent"] = min(98, max(0, pct))

        # 1. Insert Root Node
        root_st = root_res.stat()
        root_node = NodeRecord(
            id=0,
            session_id=session_id,
            generation=generation,
            parent_id=None,
            relative_path="",
            name=root_res.name or str(root_res),
            kind=NodeKind.DIR,
            file_identity={"st_dev": root_st.st_dev, "st_ino": root_st.st_ino},
            size_bytes=0,
            mtime=root_st.st_mtime,
            ctime=root_st.st_ctime,
            attributes={},
            observation_status="OBSERVED",
            error=None,
            allocated_bytes=0,
        )
        root_id = self.store.insert_node(root_node)
        current_node_id = max(root_id, self.store.get_max_node_id())

        # Work queue: stack of (node_id, abs_path, rel_path, top_branch_id)
        # Using explicit stack/list for deterministic depth-first traversal without recursion
        stack: list[tuple[int, Path, str, Optional[int]]] = [(root_id, root_res, "", None)]
        branch_pending: dict[int, int] = {}

        # For bottom-up tree aggregation
        # dir_id -> {'parent_id': id, 'direct_files': count, 'direct_dirs': count, 'direct_bytes': bytes, 'direct_allocated': bytes, 'sub_dirs': [ids]}
        dir_tree = {
            root_id: {
                "parent_id": None,
                "direct_files": 0,
                "direct_dirs": 0,
                "direct_bytes": 0,
                "direct_allocated": 0,
                "alloc_complete": True,
                "sub_dirs": [],
            }
        }

        pending_batch: list[dict] = []
        directory_errors: dict[int, str] = {}
        last_commit_time = time.monotonic()

        def record_directory_error(node_id: int, error: OSError) -> None:
            metrics["metadata_errors"] += 1
            metrics["coverage"] = CoverageStatus.PARTIAL.value
            directory_errors[node_id] = str(error)

        def read_entries(entries, node_id: int):
            try:
                yield from entries
            except OSError as exc:
                record_directory_error(node_id, exc)

        def flush_batch():
            nonlocal pending_batch, last_commit_time
            if pending_batch:
                self.store.insert_nodes_batch(pending_batch)
                metrics["db_commit_count"] += 1
                pending_batch = []
                last_commit_time = time.monotonic()
                update_progress_estimate()
                if on_progress:
                    on_progress(metrics)

        def finish_branch_node(branch_id: Optional[int]) -> None:
            if branch_id is not None and branch_id in branch_pending:
                branch_pending[branch_id] -= 1
                if branch_pending[branch_id] <= 0:
                    del branch_pending[branch_id]
                    metrics["top_level_dirs_done"] += 1

        cancelled = False
        try:
            while stack:
                if is_cancelled and is_cancelled():
                    metrics["coverage"] = CoverageStatus.PARTIAL.value
                    raise ScannerInterrupted("扫描被用户或系统取消")

                if is_paused and is_paused():
                    while is_paused():
                        if is_cancelled and is_cancelled():
                            metrics["coverage"] = CoverageStatus.PARTIAL.value
                            raise ScannerInterrupted("扫描在暂停期间被取消")
                        time.sleep(0.05)

                curr_id, curr_abs, curr_rel, curr_branch = stack.pop()
                metrics["current_path"] = str(curr_abs)

                # Check exclusion
                curr_norm = normalize_rel_key(curr_rel)
                if curr_norm and (
                    curr_norm in exclude_norm
                    or any(curr_norm.startswith(ex + "/") for ex in exclude_norm)
                    or curr_norm in DEFAULT_SYSTEM_EXCLUDES
                    or any(curr_norm.startswith(ex + "/") for ex in DEFAULT_SYSTEM_EXCLUDES)
                ):
                    finish_branch_node(curr_branch)
                    continue

                metrics["scandir_calls"] += 1
                try:
                    entries_iter = self.source.scandir(curr_abs)
                except OSError as exc:
                    record_directory_error(curr_id, exc)
                    finish_branch_node(curr_branch)
                    continue

                with entries_iter as it:
                    for entry in read_entries(it, curr_id):
                        metrics["entries_enumerated"] += 1
                        if metrics["entries_enumerated"] % 50 == 0 and is_cancelled and is_cancelled():
                            metrics["coverage"] = CoverageStatus.PARTIAL.value
                            raise ScannerInterrupted("扫描被用户或系统取消")
                        if metrics["entries_enumerated"] % 500 == 0 and on_progress:
                            update_progress_estimate()
                            on_progress(metrics)
                        name = entry.name
                        sub_rel = f"{curr_rel}/{name}" if curr_rel else name
                        sub_abs = curr_abs / name

                        # Optimization 3: Fast-skip Windows system-reserved files/dirs
                        name_lower = name.lower()
                        if name_lower in DEFAULT_SYSTEM_EXCLUDES:
                            continue

                        # Optimization 2: Single stat syscall with attribute extraction (zero ctypes overhead)
                        is_dir = False
                        try:
                            is_dir = entry.is_dir(follow_symlinks=False)
                        except OSError:
                            is_dir = False

                        is_link = False
                        st_attrs = 0
                        try:
                            st = entry.stat(follow_symlinks=False)
                            sz = st.st_size if not is_dir else 0
                            mtime = st.st_mtime
                            ctime = st.st_ctime
                            ino = st.st_ino
                            dev = st.st_dev
                            err = None
                            st_attrs = getattr(st, "st_file_attributes", 0)
                            if entry.is_symlink() or (st_attrs & 0x400):
                                is_link = True
                        except OSError as e:
                            sz = 0
                            mtime = 0.0
                            ctime = 0.0
                            ino = 0
                            dev = 0
                            err = str(e)
                            metrics["metadata_errors"] += 1
                            metrics["coverage"] = CoverageStatus.PARTIAL.value

                        if is_link:
                            metrics["reparse_points_skipped"] += 1
                            kind = NodeKind.JUNCTION if is_dir else NodeKind.SYMLINK
                        elif is_dir:
                            kind = NodeKind.DIR
                        else:
                            kind = NodeKind.FILE

                        alloc_sz: Optional[int] = None
                        if kind == NodeKind.FILE and not err:
                            alloc_fn = getattr(self.source, "get_allocated_bytes", None)
                            if alloc_fn is not None:
                                alloc_sz = alloc_fn(sub_abs, st_attrs, sz)
                        elif kind == NodeKind.DIR and not err:
                            alloc_sz = 0

                        # Optimization 1: Assign memory node_id directly without database roundtrip
                        current_node_id += 1
                        node_id = current_node_id

                        node_dict = {
                            "id": node_id,
                            "session_id": session_id,
                            "generation": generation,
                            "parent_id": curr_id,
                            "relative_path": sub_rel,
                            "norm_path_key": normalize_rel_key(sub_rel),
                            "name": name,
                            "kind": kind.value,
                            "file_identity": json.dumps({"st_dev": dev, "st_ino": ino}),
                            "size_bytes": sz,
                            "allocated_bytes": alloc_sz,
                            "mtime": mtime,
                            "ctime": ctime,
                            "attributes": json.dumps({"sparse": True} if (st_attrs & 0x0200) else {}),
                            "observation_status": "OBSERVED" if not err else "ERROR",
                            "error": err,
                        }
                        pending_batch.append(node_dict)

                        if kind == NodeKind.FILE:
                            metrics["files_count"] += 1
                            metrics["logical_bytes"] += sz
                            dir_tree[curr_id]["direct_files"] += 1
                            dir_tree[curr_id]["direct_bytes"] += sz
                            if alloc_sz is not None:
                                metrics["allocated_bytes"] += alloc_sz
                                dir_tree[curr_id]["direct_allocated"] += alloc_sz
                            else:
                                dir_tree[curr_id]["alloc_complete"] = False
                        elif kind == NodeKind.DIR:
                            metrics["dirs_count"] += 1
                            dir_tree[curr_id]["direct_dirs"] += 1

                            # An entry without metadata has not passed the link check.
                            if err:
                                continue

                            # For experiment_pruned (R3): if directory matches known boundary (e.g. node_modules, .cache), can prune
                            if mode == "experiment_pruned" and name_lower in ("node_modules", ".git", ".cache"):
                                metrics["coverage"] = CoverageStatus.PARTIAL.value
                                # Skip pushing to stack
                                continue

                            # Link in-memory hierarchy directly with zero database flush
                            dir_tree[curr_id]["sub_dirs"].append(node_id)
                            dir_tree[node_id] = {
                                "parent_id": curr_id,
                                "direct_files": 0,
                                "direct_dirs": 0,
                                "direct_bytes": 0,
                                "direct_allocated": 0,
                                "alloc_complete": True,
                                "sub_dirs": [],
                            }
                            if curr_id == root_id:
                                next_branch = node_id
                                branch_pending[next_branch] = 1
                                metrics["top_level_dirs_total"] += 1
                            else:
                                next_branch = curr_branch
                                if next_branch is not None and next_branch in branch_pending:
                                    branch_pending[next_branch] += 1
                            stack.append((node_id, sub_abs, sub_rel, next_branch))

                        if (
                            len(pending_batch) >= BATCH_SIZE_LIMIT
                            or (time.monotonic() - last_commit_time) >= BATCH_TIME_LIMIT_SEC
                        ):
                            flush_batch()

                finish_branch_node(curr_branch)

            flush_batch()

        except ScannerInterrupted:
            cancelled = True
            raise
        finally:
            if cancelled:
                pending_batch = []
                try:
                    self.store.cleanup_unaggregated_generation(session_id, generation)
                except Exception:
                    pass
            else:
                flush_batch()
                self.store.record_directory_errors(directory_errors)

        # 2. Bottom-up Directory Aggregation
        # Post-order traversal of dir_tree to compute full subtree size
        agg_results: list[AggregateRecord] = []
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        # Topo sort / post-order traversal
        has_alloc_source = hasattr(self.source, "get_allocated_bytes")

        def compute_dir_agg(d_id: int) -> tuple[int, int, int, int, bool]:
            info = dir_tree[d_id]
            total_files = info["direct_files"]
            total_dirs = info["direct_dirs"]
            total_bytes = info["direct_bytes"]
            total_alloc = info["direct_allocated"]
            alloc_ok = has_alloc_source and info["alloc_complete"]

            for sub_id in info["sub_dirs"]:
                sf, sd, sb, sa, sok = compute_dir_agg(sub_id)
                total_files += sf
                total_dirs += sd
                total_bytes += sb
                total_alloc += sa
                if not sok:
                    alloc_ok = False

            agg_results.append(
                AggregateRecord(
                    session_id=session_id,
                    generation=generation,
                    node_id=d_id,
                    file_count=total_files,
                    dir_count=total_dirs,
                    logical_bytes=total_bytes,
                    coverage_status=CoverageStatus(metrics["coverage"]),
                    updated_at=now_iso,
                    allocated_bytes=total_alloc if (has_alloc_source and (alloc_ok or total_files > 0)) else None,
                )
            )
            return total_files, total_dirs, total_bytes, total_alloc, alloc_ok

        compute_dir_agg(root_id)
        self.store.save_aggregates_batch(agg_results)

        metrics["progress_percent"] = 100
        metrics["duration_seconds"] = time.monotonic() - began_time
        metrics["content_bytes_read"] = self.source.content_bytes_read
        return metrics
