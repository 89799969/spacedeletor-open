"""Content commitments for previewed plans; metadata alone is not byte identity."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from app.workspace.progress import ScanControl
from app.workspace.scanner import EvidenceError, checked_path, directory_entries, is_link, snapshot

MAX_BINDING_BYTES = 2 * 1024 ** 3
MAX_BINDING_ENTRIES = 100_000
DIRECTORY_FORMAT = 'directory-sha256-v1'
CARGO_FORMAT = 'managed-cargo-receipt-v1'


class ContentBudget:
    def __init__(self):
        self.bytes_read = 0
        self.control = ScanControl(max_entries=MAX_BINDING_ENTRIES)


def valid_binding(value):
    if (not isinstance(value, dict) or value.get('format') not in {DIRECTORY_FORMAT, CARGO_FORMAT}
            or not isinstance(value.get('digest'), str) or re.fullmatch('[0-9a-f]{64}', value['digest']) is None):
        return False
    if value['format'] == CARGO_FORMAT:
        return True
    return all(type(value.get(k)) is int and value[k] >= 0 for k in ('files', 'bytes', 'entries'))


def managed_binding(digest):
    result = {'format': CARGO_FORMAT, 'digest': digest}
    if not valid_binding(result):
        raise EvidenceError('受管理构建缺少有效的完整内容记录，请重新检查')
    return result


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _identity(info):
    # Path and descriptor APIs can report different ctime values on Windows.
    # Compare object identity across APIs, and stability within each API.
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size)


def bind_directory(root, target, expected_fingerprint, budget):
    """Hash all ordinary files, with one shared byte/entry budget per operation.

    Read exactly the opened file's observed length and check its identity/size
    afterward. Never perform an unbounded read after an optimistic size check.
    This is not an atomic filesystem snapshot or an exclusive writer lock.
    """
    target = checked_path(root, target)
    control = budget.control
    before = snapshot(root, target, control)
    if before['fingerprint'] != expected_fingerprint:
        raise EvidenceError('文件已变化，请重新检查并生成计划')
    stack = [iter([target])]
    rows, files, byte_count = [], 0, 0
    try:
        while stack:
            try:
                path = next(stack[-1])
            except StopIteration:
                stack.pop()
                continue
            checked_path(root, path)
            info = path.lstat()
            if is_link(path, info):
                raise EvidenceError('内容核验发现链接，请重新检查')
            control.visit(path)
            relative = path.relative_to(target).as_posix()
            if stat.S_ISDIR(info.st_mode):
                if path.name == '.git':
                    raise EvidenceError('内容核验发现 Git 仓库，保留')
                rows.append(['directory', relative])
                stack.append(directory_entries(path, control))
                continue
            if not stat.S_ISREG(info.st_mode):
                raise EvidenceError('内容核验发现非普通文件，保留')
            digest = hashlib.sha256()
            with path.open('rb') as source:
                opened = os.fstat(source.fileno())
                if _identity(opened) != _identity(info):
                    raise EvidenceError('文件在打开时已变化，请重新检查')
                if budget.bytes_read + opened.st_size > MAX_BINDING_BYTES:
                    raise EvidenceError('本次计划内容核验超过 2 GiB 预算，请减少选择或拆分计划')
                remaining = opened.st_size
                while remaining:
                    control.checkpoint()
                    chunk = source.read(min(1024 * 1024, remaining))
                    if not chunk:
                        raise EvidenceError('文件在内容核验时被截断，请重新检查')
                    budget.bytes_read += len(chunk)
                    byte_count += len(chunk)
                    remaining -= len(chunk)
                    digest.update(chunk)
                if _signature(os.fstat(source.fileno())) != _signature(opened):
                    raise EvidenceError('文件在内容核验时已变化，请重新检查')
            if _signature(path.lstat()) != _signature(info):
                raise EvidenceError('文件在内容核验后已变化，请重新检查')
            files += 1
            rows.append(['file', relative, opened.st_size, digest.hexdigest()])
    finally:
        for iterator in stack:
            if hasattr(iterator, 'close'):
                iterator.close()
    if snapshot(root, target, control) != before:
        raise EvidenceError('目录在内容核验时已变化，请重新检查')
    encoded = json.dumps(sorted(rows), ensure_ascii=False, separators=(',', ':')).encode()
    return {'format': DIRECTORY_FORMAT, 'digest': hashlib.sha256(encoded).hexdigest(),
            'files': files, 'bytes': byte_count, 'entries': len(rows)}
