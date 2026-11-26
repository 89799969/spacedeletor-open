"""Metadata sources abstraction and native Windows/POSIX filesystem adapter."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator, Optional, Protocol

from app.space.paths import (
    get_allocated_bytes,
    get_file_or_root_identity,
    get_volume_identity,
    is_reparse_point,
)


class MetadataSource(Protocol):
    """Protocol for lightweight filesystem metadata observation."""

    def get_volume_identity(self, path: Path) -> Optional[str]:
        ...

    def get_root_identity(self, path: Path) -> dict:
        ...

    def scandir(self, path: Path) -> Iterator[os.DirEntry]:
        ...

    def stat(self, path: Path) -> os.stat_result:
        ...


class NativeDirectorySource:
    """Default local directory metadata source using os.scandir and follow_symlinks=False.
    Never opens or reads file contents during metadata traversal.
    """

    def __init__(self):
        self.scandir_count = 0
        self.stat_count = 0
        self.content_bytes_read = 0  # Strictly 0 for metadata enumeration

    def get_volume_identity(self, path: Path) -> Optional[str]:
        return get_volume_identity(path)

    def get_root_identity(self, path: Path) -> dict:
        return get_file_or_root_identity(path)

    def scandir(self, path: Path) -> Iterator[os.DirEntry]:
        self.scandir_count += 1
        return os.scandir(path)

    def stat(self, path: Path) -> os.stat_result:
        self.stat_count += 1
        return path.stat(follow_symlinks=False)

    def get_allocated_bytes(
        self,
        path: Path,
        st_attrs: Optional[int] = None,
        logical_size: Optional[int] = None,
    ) -> Optional[int]:
        return get_allocated_bytes(path, st_attrs=st_attrs, logical_size=logical_size)
