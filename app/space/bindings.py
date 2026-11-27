"""Content binding generation and re-verification before deletion."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import time
from typing import Callable, Optional

from app.space.models import (
    CONTENT_BINDING_FILE_V1,
    CONTENT_BINDING_TREE_V1,
    METADATA_BINDING_FILE_V1,
    METADATA_BINDING_TREE_V1,
    METADATA_BINDING_TREE_V2,
    ProtectionViolation,
    StaleError,
    ValidationError,
)
from app.space.paths import (
    check_lexical_link_descendant_protection,
    check_protection,
    get_file_or_root_identity,
    is_reparse_point,
)

MAX_PLAN_ITEMS = 100
MAX_CONTENT_BUDGET_BYTES = 8 * 1024 * 1024 * 1024  # 8 GiB shared content reading quota
MAX_ENTRIES_BUDGET = 100000                        # 100,000 entries
SOFT_TIMEOUT_SECONDS = 300.0                       # 300 seconds soft limit
READ_BUFFER_SIZE = 1024 * 1024                     # 1 MiB buffer


class BindingBudgetExceeded(ValidationError):
    """Raised when plan content reading exceeds shared budget."""


class BindingByteBudgetExceeded(BindingBudgetExceeded):
    def __init__(self, limit_bytes: int, minimum_bytes: int):
        self.limit_bytes = limit_bytes
        self.minimum_bytes = minimum_bytes
        super().__init__(
            f"超出共享内容读取预算（至少需要 {minimum_bytes:,} 字节，"
            f"上限 {limit_bytes / (1024 ** 3):g} GiB），请缩小选择范围或提高核验预算"
        )


class BindingCancelled(ValidationError):
    """The caller requested cancellation before filesystem mutation."""


class ContentBindingVerifier:
    """Builds metadata snapshots and verifies both snapshot and content-hash formats."""

    def __init__(
        self,
        max_bytes: int = MAX_CONTENT_BUDGET_BYTES,
        max_entries: int = MAX_ENTRIES_BUDGET,
        timeout: float = SOFT_TIMEOUT_SECONDS,
        is_cancelled: Optional[Callable[[], bool]] = None,
        on_progress: Optional[Callable[[dict], None]] = None,
    ):
        self.max_bytes = max_bytes
        self.max_entries = max_entries
        self.timeout = timeout
        self.is_cancelled = is_cancelled
        self.on_progress = on_progress
        self.total_bytes_read = 0
        self.total_entries_checked = 0
        self.started_at = time.monotonic()
        self._last_progress_at = 0.0

    def report_progress(self, stage: str, *, force: bool = False, **metrics) -> None:
        if self.on_progress is None:
            return
        now = time.monotonic()
        if force or now - self._last_progress_at >= 0.25:
            self._last_progress_at = now
            self.on_progress({
                "stage": stage,
                "entries_checked": self.total_entries_checked,
                "bytes_read": self.total_bytes_read,
                **metrics,
            })

    def _check_budget(self, additional_bytes: int = 0, additional_entries: int = 0) -> None:
        if self.is_cancelled and self.is_cancelled():
            raise BindingCancelled("核验任务已被取消")
        if (time.monotonic() - self.started_at) > self.timeout:
            raise BindingBudgetExceeded(f"内容核验超时（>{self.timeout}秒），请缩小选择范围")
        if self.total_entries_checked + additional_entries > self.max_entries:
            raise BindingBudgetExceeded(f"超出条目预算（>{self.max_entries}），请缩小选择范围")
        if (self.total_bytes_read + additional_bytes) > self.max_bytes:
            raise BindingByteBudgetExceeded(self.max_bytes, self.total_bytes_read + additional_bytes)

    @staticmethod
    def metadata_fingerprint(st: os.stat_result, *, include_directory_size: bool = False) -> list[int]:
        if not st.st_ino:
            raise StaleError("无法确认文件系统对象的身份，请检查后重试")
        # Windows can report different st_size values for the same unchanged directory.
        # The directory's children establish its logical size and structure.
        directory = stat.S_ISDIR(st.st_mode) and not ContentBindingVerifier._metadata_is_link(st)
        size = 0 if directory and not include_directory_size else st.st_size
        return [
            st.st_dev, st.st_ino, st.st_mode, size, st.st_mtime_ns, st.st_ctime_ns,
            getattr(st, "st_file_attributes", 0), getattr(st, "st_reparse_tag", 0),
        ]

    @staticmethod
    def _metadata_stat(path: Path) -> os.stat_result:
        try:
            return path.stat(follow_symlinks=False)
        except OSError as exc:
            raise StaleError(f"对象已不存在或无法读取元数据: {exc}") from exc

    @staticmethod
    def _metadata_is_link(st: os.stat_result) -> bool:
        return stat.S_ISLNK(st.st_mode) or bool(
            getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        )

    def bind_file_metadata(self, file_path: Path) -> dict:
        self._check_budget(additional_entries=1)
        st = self._metadata_stat(file_path)
        if self._metadata_is_link(st) or not stat.S_ISREG(st.st_mode):
            raise StaleError("目标已不是普通文件")
        metadata = self.metadata_fingerprint(st)
        self.total_entries_checked += 1
        self.report_progress("metadata")
        return {"format": METADATA_BINDING_FILE_V1, "size_bytes": st.st_size, "metadata": metadata}

    def bind_tree_metadata(
        self,
        tree_path: Path,
        session_root: Path,
        keep_paths: list[str],
        exclude_paths: list[str],
        runtime_dirs: list[Path] = (),
        *,
        include_directory_size: bool = False,
    ) -> dict:
        """Fingerprint the entries' identities and metadata without reading file bodies."""
        self._check_budget()
        # Containment, keep paths and runtime protection cover the whole selected subtree.
        check_protection(session_root, tree_path, keep_paths, exclude_paths, runtime_dirs)
        root_st = self._metadata_stat(tree_path)
        if self._metadata_is_link(root_st) or not stat.S_ISDIR(root_st.st_mode):
            raise StaleError("目标已不是普通目录")
        def fingerprint(st: os.stat_result) -> list[int]:
            return self.metadata_fingerprint(st, include_directory_size=include_directory_size)

        def require_unchanged_directory(directory: Path, expected: list[int]) -> None:
            if fingerprint(self._metadata_stat(directory)) != expected:
                rel = directory.relative_to(tree_path).as_posix()
                raise StaleError(f"目录在核验期间已发生变动：{rel}")

        root_metadata = fingerprint(root_st)
        pending = [(tree_path, root_metadata)]
        manifest = hashlib.sha256()
        total_size = 0

        while pending:
            self._check_budget()
            directory, expected = pending.pop()
            if directory != tree_path:
                check_protection(session_root, directory, keep_paths, exclude_paths, runtime_dirs)
            require_unchanged_directory(directory, expected)
            entries = []
            subdirectories = []
            with os.scandir(directory) as children:
                for child in children:
                    self._check_budget(additional_entries=1)
                    path = directory / child.name
                    # Windows DirEntry.stat may omit the file ID. A path-based lstat returns it.
                    st = self._metadata_stat(path)
                    metadata = fingerprint(st)
                    link_target = None
                    if self._metadata_is_link(st):
                        check_lexical_link_descendant_protection(
                            session_root, directory, child.name, keep_paths, runtime_dirs
                        )
                        try:
                            link_target = os.readlink(path)
                        except OSError as exc:
                            raise StaleError(f"无法确认目录内链接的目标: {exc}") from exc
                    elif stat.S_ISDIR(st.st_mode):
                        subdirectories.append((path, metadata))
                    elif stat.S_ISREG(st.st_mode):
                        total_size += st.st_size
                    else:
                        raise StaleError("目录内包含无法核验的特殊文件")
                    entries.append((child.name, metadata, link_target))
                    self.total_entries_checked += 1
                    self.report_progress("metadata")
            require_unchanged_directory(directory, expected)
            manifest.update(json.dumps(directory.relative_to(tree_path).as_posix()).encode("ascii") + b"\n")
            for entry in sorted(entries):
                manifest.update(json.dumps(entry, separators=(",", ":")).encode("ascii") + b"\n")
            # scandir order is filesystem-dependent. Traverse directories in stable name order.
            pending.extend(sorted(subdirectories, key=lambda item: item[0].name, reverse=True))

        require_unchanged_directory(tree_path, root_metadata)
        return {
            "format": METADATA_BINDING_TREE_V1 if include_directory_size else METADATA_BINDING_TREE_V2,
            "total_size_bytes": total_size,
            "metadata": root_metadata,
            "manifest_digest": manifest.hexdigest(),
        }

    def preflight_tree(self, tree_path: Path) -> None:
        """Reject oversized trees using live metadata before opening any file for hashing."""
        entries = size = 0
        pending = [tree_path]
        self.report_progress("estimating", force=True, entries_estimated=0, estimated_bytes=0)
        while pending:
            self._check_budget(size, entries)
            directory = pending.pop()
            if is_reparse_point(directory):
                raise StaleError("目录在核验期间变为重解析点，请重新扫描")
            with os.scandir(directory) as children:
                for entry in children:
                    self._check_budget(size, entries)
                    entries += 1
                    if not is_reparse_point(Path(entry.path), entry):
                        st = entry.stat(follow_symlinks=False)
                        if stat.S_ISDIR(st.st_mode):
                            pending.append(Path(entry.path))
                        elif stat.S_ISREG(st.st_mode):
                            size += st.st_size
                        else:
                            raise ValidationError("目录内包含无法核验的特殊文件")
                    self._check_budget(size, entries)
                    self.report_progress("estimating", entries_estimated=entries, estimated_bytes=size)

    def _hash_file_into(self, file_path: Path, hasher) -> None:
        self._check_budget()
        with open(file_path, "rb") as f:
            while True:
                self._check_budget()
                chunk = f.read(READ_BUFFER_SIZE)
                if not chunk:
                    break
                hasher.update(chunk)
                self.total_bytes_read += len(chunk)
                self._check_budget()
                self.report_progress("hashing")

    def bind_file(self, file_path: Path) -> dict:
        """Create space-file-sha256-v1 content binding for a single file."""
        self._check_budget()
        st = file_path.stat(follow_symlinks=False)
        sz = st.st_size

        self._check_budget(sz, 1)
        hasher = hashlib.sha256()
        self._hash_file_into(file_path, hasher)

        # Check stat after hashing to detect changing file during binding
        st_after = file_path.stat(follow_symlinks=False)
        if st_after.st_size != st.st_size or st_after.st_mtime != st.st_mtime or (st.st_ino != 0 and st_after.st_ino != st.st_ino):
            raise StaleError("文件在内容绑定计算期间发生变动，拒绝生成过时快照")

        self.total_entries_checked += 1
        return {
            "format": CONTENT_BINDING_FILE_V1,
            "size_bytes": sz,
            "mtime": st.st_mtime,
            "ctime": st.st_ctime,
            "sha256": hasher.hexdigest(),
            "identity": {"st_dev": st.st_dev, "st_ino": st.st_ino},
        }

    def verify_file(self, file_path: Path, binding: dict) -> None:
        """Verify a file using the exact verification mode recorded by its plan."""
        if binding.get("format") == METADATA_BINDING_FILE_V1:
            if self.bind_file_metadata(file_path) != binding:
                raise StaleError("文件身份或元数据已在预览后发生变动")
            return
        if binding.get("format") != CONTENT_BINDING_FILE_V1:
            raise StaleError("不支持的内容绑定格式")

        try:
            st = file_path.stat(follow_symlinks=False)
        except OSError as e:
            raise StaleError(f"文件已被移除或无法访问: {e}")

        # Check file identity (st_dev, st_ino) to detect file replacement even with identical content
        ident = binding.get("identity")
        if ident and ident.get("st_ino") and ident.get("st_ino") != 0:
            if st.st_dev != ident.get("st_dev") or st.st_ino != ident.get("st_ino"):
                raise StaleError("原文件已被另一个相同或不同内容的对象替换，身份核验失败")

        # Check size first
        if st.st_size != binding["size_bytes"]:
            raise StaleError(f"文件大小已变动: 原 {binding['size_bytes']}，现 {st.st_size}")

        # Full SHA-256 verification (critical for detecting same-length rewrite with restored mtime)
        hasher = hashlib.sha256()
        with open(file_path, "rb") as f:
            while True:
                self._check_budget()
                chunk = f.read(READ_BUFFER_SIZE)
                if not chunk:
                    break
                hasher.update(chunk)

        current_hash = hasher.hexdigest()
        if current_hash != binding["sha256"]:
            raise StaleError("文件内容已被篡改或改写（SHA-256 不一致），核验失败")

    @staticmethod
    def _safe_readlink_token(link_path: Path) -> str:
        try:
            return os.readlink(link_path)
        except OSError:
            return "<unreadable-reparse-target>"

    def bind_tree(
        self,
        tree_path: Path,
        session_root: Path,
        keep_paths: list[str],
        exclude_paths: list[str],
        runtime_dirs: list[Path] = (),
    ) -> dict:
        """Create space-tree-sha256-v1 content binding for a directory subtree.
        Verifies lexical root/target non-reparse status, protected descendants, and hashes regular files.
        Internal symlinks/junctions inside the subtree are recorded as non-followed link entries
        (never traversed or opened) so pnpm/venv/build trees can be safely recycled as a container.
        """
        self._check_budget()
        # Check protection on lexical tree_path BEFORE resolving so a Junction at tree_path is rejected
        check_protection(session_root, tree_path, keep_paths, exclude_paths, runtime_dirs)
        tree_res = tree_path.resolve()
        try:
            tree_st = tree_res.stat(follow_symlinks=False)
        except OSError:
            tree_st = None

        hasher = hashlib.sha256()
        file_count = 0
        dir_count = 0
        link_count = 0
        total_size = 0

        def raise_walk_error(error: OSError) -> None:
            raise error

        # Keep the same traversal order and binding digest for existing plans.
        for dirpath, dirnames, filenames in os.walk(tree_res, onerror=raise_walk_error, followlinks=False):
            self._check_budget()
            dirnames.sort()
            filenames.sort()
            dp = Path(dirpath)

            for dname in list(dirnames):
                self._check_budget(additional_entries=1)
                self.report_progress("hashing")
                sub_d = dp / dname
                if is_reparse_point(sub_d):
                    check_lexical_link_descendant_protection(
                        session_root, dp, dname, keep_paths, runtime_dirs
                    )
                    # Strictly prevent os.walk from descending into Windows Junctions or directory symlinks
                    dirnames.remove(dname)
                    lst = sub_d.lstat()
                    target_tok = self._safe_readlink_token(sub_d)
                    rel_d = (dp.relative_to(tree_res) / dname).as_posix() if dp != tree_res else dname
                    link_count += 1
                    self.total_entries_checked += 1
                    self._check_budget()
                    hasher.update(f"LINK_DIR:{rel_d}:{lst.st_mtime_ns}:{target_tok}".encode("utf-8", errors="surrogateescape"))
                    continue

                # Check protection on non-reparse descendant directory
                check_protection(session_root, sub_d, keep_paths, exclude_paths, runtime_dirs)
                dir_count += 1
                self.total_entries_checked += 1
                self._check_budget()
                hasher.update(f"DIR:{sub_d.relative_to(tree_res).as_posix()}".encode("utf-8"))

            for fname in filenames:
                self._check_budget(additional_entries=1)
                self.report_progress("hashing")
                fp = dp / fname
                if is_reparse_point(fp):
                    check_lexical_link_descendant_protection(
                        session_root, dp, fname, keep_paths, runtime_dirs
                    )
                    lst = fp.lstat()
                    target_tok = self._safe_readlink_token(fp)
                    rel_fp = (dp.relative_to(tree_res) / fname).as_posix() if dp != tree_res else fname
                    link_count += 1
                    self.total_entries_checked += 1
                    self._check_budget()
                    hasher.update(f"LINK_FILE:{rel_fp}:{lst.st_mtime_ns}:{target_tok}".encode("utf-8", errors="surrogateescape"))
                    continue

                check_protection(session_root, fp, keep_paths, exclude_paths, runtime_dirs)
                st = fp.stat(follow_symlinks=False)
                sz = st.st_size
                total_size += sz
                file_count += 1
                self.total_entries_checked += 1
                self._check_budget(sz)

                rel_fp = fp.relative_to(tree_res).as_posix()
                hasher.update(f"FILE:{rel_fp}:{sz}:".encode("utf-8"))

                if not stat.S_ISREG(st.st_mode):
                    raise ValidationError("目录内包含无法核验的特殊文件")
                self._hash_file_into(fp, hasher)

        return {
            "format": CONTENT_BINDING_TREE_V1,
            "file_count": file_count,
            "dir_count": dir_count,
            "link_count": link_count,
            "total_size_bytes": total_size,
            "sha256": hasher.hexdigest(),
            "identity": {"st_dev": tree_st.st_dev, "st_ino": tree_st.st_ino} if tree_st else None,
        }

    def verify_tree(
        self,
        tree_path: Path,
        binding: dict,
        session_root: Path,
        keep_paths: list[str],
        exclude_paths: list[str],
        runtime_dirs: list[Path] = (),
    ) -> None:
        """Verify directory tree against binding before execution."""
        binding_format = binding.get("format")
        if binding_format in (METADATA_BINDING_TREE_V1, METADATA_BINDING_TREE_V2):
            current = self.bind_tree_metadata(
                tree_path, session_root, keep_paths, exclude_paths, runtime_dirs,
                include_directory_size=binding_format == METADATA_BINDING_TREE_V1,
            )
            if current != binding:
                raise StaleError("目录子项或元数据已在预览后发生变动")
            return
        if binding_format != CONTENT_BINDING_TREE_V1:
            raise StaleError("不支持的目录内容绑定格式")

        ident = binding.get("identity")
        try:
            st = tree_path.lstat()
            if ident and ident.get("st_ino") and ident.get("st_ino") != 0:
                if st.st_dev != ident.get("st_dev") or st.st_ino != ident.get("st_ino"):
                    raise StaleError("目录子树已被另一个同名对象替换，身份核验失败")
        except OSError as e:
            raise StaleError(f"目录已无法访问: {e}")

        new_binding = self.bind_tree(tree_path, session_root, keep_paths, exclude_paths, runtime_dirs)
        if (
            new_binding["file_count"] != binding["file_count"]
            or new_binding["dir_count"] != binding["dir_count"]
            or new_binding["link_count"] != binding.get("link_count", 0)
            or new_binding["total_size_bytes"] != binding["total_size_bytes"]
            or new_binding["sha256"] != binding["sha256"]
        ):
            raise StaleError("目录子树结构或内容已在预览后发生变动，拒绝执行")
