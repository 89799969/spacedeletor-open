"""Content binding generation and re-verification before deletion."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import time
from typing import Optional

from app.space.models import (
    CONTENT_BINDING_FILE_V1,
    CONTENT_BINDING_TREE_V1,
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


class ContentBindingVerifier:
    """Computes SHA-256 bindings for normal files and directory subtrees with strict resource limits."""

    def __init__(
        self,
        max_bytes: int = MAX_CONTENT_BUDGET_BYTES,
        max_entries: int = MAX_ENTRIES_BUDGET,
        timeout: float = SOFT_TIMEOUT_SECONDS,
        is_cancelled: Optional[Callable[[], bool]] = None,
    ):
        self.max_bytes = max_bytes
        self.max_entries = max_entries
        self.timeout = timeout
        self.is_cancelled = is_cancelled
        self.total_bytes_read = 0
        self.total_entries_checked = 0
        self.started_at = time.monotonic()

    def _check_budget(self, additional_bytes: int = 0) -> None:
        if self.is_cancelled and self.is_cancelled():
            raise ValidationError("核验任务已被取消")
        if (time.monotonic() - self.started_at) > self.timeout:
            raise BindingBudgetExceeded(f"内容核验超时（>{self.timeout}秒），请缩小选择范围")
        if self.total_entries_checked > self.max_entries:
            raise BindingBudgetExceeded(f"超出条目预算（>{self.max_entries}），请缩小选择范围")
        if (self.total_bytes_read + additional_bytes) > self.max_bytes:
            gib = max(1, self.max_bytes // (1024 * 1024 * 1024))
            raise BindingBudgetExceeded(
                f"超出共享内容读取预算（已读 {self.total_bytes_read + additional_bytes} 字节 > {gib} GiB），请缩小选择范围或提高核验预算"
            )

    def bind_file(self, file_path: Path) -> dict:
        """Create space-file-sha256-v1 content binding for a single file."""
        self._check_budget()
        st = file_path.stat(follow_symlinks=False)
        sz = st.st_size

        self._check_budget(sz)
        hasher = hashlib.sha256()

        with open(file_path, "rb") as f:
            while True:
                self._check_budget()
                chunk = f.read(READ_BUFFER_SIZE)
                if not chunk:
                    break
                hasher.update(chunk)
                self.total_bytes_read += len(chunk)
                self._check_budget()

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
        """Verify single file against binding. Catches same-length rewrite with restored mtime and file replacement."""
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

        # Deterministic sorted walk; explicitly prune any reparse directory from dirnames
        for dirpath, dirnames, filenames in os.walk(tree_res, followlinks=False):
            dirnames.sort()
            filenames.sort()
            dp = Path(dirpath)

            for dname in list(dirnames):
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

                with open(fp, "rb") as f:
                    while True:
                        chunk = f.read(READ_BUFFER_SIZE)
                        if not chunk:
                            break
                        hasher.update(chunk)
                        self.total_bytes_read += len(chunk)
                        self._check_budget()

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
        if binding.get("format") != CONTENT_BINDING_TREE_V1:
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
