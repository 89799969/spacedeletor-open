"""Owned Cargo outputs; workspace-local receipt files never grant eligibility.

Only the explicit local build helper creates records, in the service ledger.
Build/recycle leases contend in SQLite. Contents are hashed before reuse,
scanning and recycling. This does not sandbox build scripts or promise that
future dependencies/toolchains will remain available.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import time
import tomllib
from uuid import uuid4

from app.workspace.scanner import (EvidenceError, MAX_ENTRIES, checked_path, directory_entries,
                                   is_link, snapshot, validate_root)
from app.workspace.evidence_io import EvidenceReader, EvidenceReadLimit, EvidenceChanged

MAX_CONTENT_BYTES = 2 * 1024 ** 3


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def path_key(path):
    return os.path.normcase(os.path.abspath(path))


class BuildRegistry:
    def __init__(self, database):
        self.database = str(database)
        Path(database).parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as conn:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute("CREATE TABLE IF NOT EXISTS owned_builds (id TEXT PRIMARY KEY, project TEXT NOT NULL, "
                         "target TEXT NOT NULL, target_key TEXT UNIQUE NOT NULL, status TEXT NOT NULL, "
                         "receipt TEXT, digest TEXT, updated REAL NOT NULL)")

    @contextmanager
    def connection(self):
        conn = sqlite3.connect(self.database, timeout=20)
        conn.execute('PRAGMA synchronous=NORMAL')
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _get(conn, target):
        row = conn.execute("SELECT id,project,target,status,receipt,digest FROM owned_builds WHERE target_key=?",
                           (path_key(target),)).fetchone()
        if row is None:
            return None
        return dict(zip(('id', 'project', 'target', 'status', 'receipt', 'digest'), row))

    def get(self, target):
        with self.connection() as conn:
            return self._get(conn, target)

    def inputs(self, project, control=None):
        try:
            return self._inputs(project,control)
        except (EvidenceReadLimit,EvidenceChanged,RecursionError) as exc:
            raise EvidenceError(str(exc)) from None

    def _inputs(self, project, control=None):
        """Conservative first adapter: one package with sources under src.

        Build scripts are trusted by the explicit caller. Their external inputs
        are outside this receipt's reconstruction assurance.
        """
        manifest = checked_path(project, project / 'Cargo.toml')
        reader=EvidenceReader(getattr(control,'evidence_budget',None),control)
        data = tomllib.loads(reader.read_bytes(manifest).decode('utf-8'))
        if 'workspace' in data or 'package' not in data:
            raise EvidenceError('当前仅支持单个 Cargo package，不接管 workspace')
        for group in ('dependencies', 'dev-dependencies', 'build-dependencies'):
            declarations = list(data.get(group, {}).values())
            for platform in data.get('target', {}).values():
                declarations.extend(platform.get(group, {}).values())
            if any(isinstance(value, dict) and 'path' in value for value in declarations):
                raise EvidenceError('存在本地路径依赖，当前无法完整记录重建输入')
        for entry in [data.get('lib', {}), *data.get('bin', []), *data.get('example', []),
                      *data.get('test', []), *data.get('bench', [])]:
            if 'path' in entry:
                source = checked_path(project, project / entry['path'])
                if not source.is_relative_to(project / 'src'):
                    raise EvidenceError('自定义 Rust 源码须位于 src 内；当前适配不接管外部输入')
        if data['package'].get('build', 'build.rs') not in (False, 'build.rs'):
            raise EvidenceError('当前仅支持项目根目录的 build.rs')
        for name in ('examples', 'tests', 'benches'):
            if (project / name).exists():
                raise EvidenceError('当前适配未记录额外 Cargo target 目录，保留')
        source_dir = project / 'src'
        if not source_dir.is_dir():
            raise EvidenceError('Rust 源码目录缺失，无法证明可以重新构建')
        before = snapshot(project, source_dir, control, count_entries=False)
        sources = self._hash_outputs(project, source_dir, before, control)
        if not any(name.endswith('.rs') for name in sources) or snapshot(
                project, source_dir, control, count_entries=False) != before:
            raise EvidenceError('Rust 源码缺失或记录期间变化')
        inputs = {str(source_dir / name): value for name, value in sources.items()}
        for name in ('Cargo.toml', 'Cargo.lock', 'build.rs'):
            path = project / name
            if path.exists():
                inputs[str(path)] = reader.hash_file(checked_path(project,path))
        return inputs

    def allocate(self, project):
        project = validate_root(project)
        if not (project / 'Cargo.toml').is_file() or not (project / 'Cargo.lock').is_file():
            raise EvidenceError('受管理构建需要 Cargo.toml 和已有 Cargo.lock')
        build_id = uuid4().hex
        target = project / '.spacedeletor-builds' / build_id / 'target'
        # Check existing ancestors before creating a new, never-adopted output.
        for path in [project / '.spacedeletor-builds', target.parent, target]:
            if path.exists() or path.is_symlink():
                checked_path(project, path)
        for name in ('Cargo.toml', 'Cargo.lock'):
            checked_path(project, project / name)
        target.mkdir(parents=True, exist_ok=False)
        checked_path(project, target)
        with self.connection() as conn:
            conn.execute("INSERT INTO owned_builds VALUES (?,?,?,?,?,?,?,?)",
                         (build_id, str(project), str(target), path_key(target), 'BUILDING', None, None, time.time()))
        return target

    @staticmethod
    def _validate_record(record):
        project, target = Path(record['project']), Path(record['target'])
        if target != project / '.spacedeletor-builds' / record['id'] / 'target':
            raise EvidenceError('构建记录目标与受管理输出范围不一致')
        checked_path(validate_root(project), target)

    @staticmethod
    def _hash_outputs(project, target, snap, control=None):
        if snap['size_bytes'] > MAX_CONTENT_BYTES:
            raise EvidenceError('受管理缓存超过 2 GiB 内容核验预算，保留待核验')
        if control:
            control.phase('content', target)
        files, total_read = {}, 0
        # The metadata snapshot already rejects links, Git and special files.
        # Fresh checks during hashing still reject ordinary concurrent changes.
        stack, entries = [target], 0
        while stack:
            path = stack.pop()
            entries += 1
            if entries > MAX_ENTRIES:
                raise EvidenceError('内容核验超过文件条目预算，保留')
            if control:
                control.checkpoint()
            info = path.lstat()
            if is_link(path, info):
                raise EvidenceError('内容核验发现链接，保留')
            if stat.S_ISDIR(info.st_mode):
                if path.name == '.git':
                    raise EvidenceError('内容核验发现 Git 仓库，保留')
                for child in directory_entries(path, control):
                    stack.append(child)
                    if len(stack) + entries > MAX_ENTRIES:
                        raise EvidenceError('内容核验超过文件条目预算，保留')
            elif stat.S_ISREG(info.st_mode):
                checked_path(project, path)
                digest = hashlib.sha256()
                if control:
                    control.phase('content', path)
                with path.open('rb') as source:
                    while chunk := source.read(1024 * 1024):
                        total_read += len(chunk)
                        if total_read > MAX_CONTENT_BYTES:
                            raise EvidenceError('受管理缓存超过 2 GiB 内容核验预算，保留待核验')
                        if control:
                            control.checkpoint()
                            if control.progress.get('bytes_hashed', 0) + len(chunk) > MAX_CONTENT_BYTES:
                                raise EvidenceError('本次工作区内容核验已达 2 GiB 读盘预算，剩余目录保留')
                            control.progress['bytes_hashed'] = control.progress.get('bytes_hashed', 0) + len(chunk)
                            control.emit()
                        digest.update(chunk)
                files[path.relative_to(target).as_posix()] = digest.hexdigest()
            else:
                raise EvidenceError('内容核验发现非普通文件，保留')
        return files

    def seal(self, target, command, tool_version, *, expected_inputs=None):
        record = self.get(target)
        if not record or record['status'] != 'BUILDING':
            raise EvidenceError('构建未持有产出记录')
        self._validate_record(record)
        project, target = Path(record['project']), Path(record['target'])
        before = snapshot(project, target)
        files = self._hash_outputs(project, target, before)
        after = snapshot(project, target)
        if before != after:
            raise EvidenceError('记录过程中输出发生变化，不能发布清理资格')
        inputs = self.inputs(project)
        if expected_inputs is not None and inputs != expected_inputs:
            raise EvidenceError('构建期间项目清单或锁文件变化，拒绝发布记录')
        receipt = {'version': 1, 'producer': 'managed_cargo', 'build_id': record['id'],
                   'project': str(project), 'target': str(target), 'command': command,
                   'tool_version': tool_version, 'finished_at': time.time(),
                   'snapshot': after, 'files': files, 'inputs': inputs}
        raw = encode(receipt)
        digest = hashlib.sha256(raw.encode()).hexdigest()
        with self.connection() as conn:
            changed = conn.execute("UPDATE owned_builds SET status='READY',receipt=?,digest=?,updated=? "
                                   "WHERE id=? AND status='BUILDING'", (raw, digest, time.time(), record['id'])).rowcount
            if changed != 1:
                raise EvidenceError('构建产出状态已变化')
        return receipt

    def verify(self, target, snap=None, control=None, *, check_inputs=True):
        record = self.get(target)
        if not record or record['status'] != 'READY' or not record['receipt']:
            raise EvidenceError('没有可用的受管理构建成功记录')
        self._validate_record(record)
        raw = record['receipt']
        if hashlib.sha256(raw.encode()).hexdigest() != record['digest']:
            raise EvidenceError('构建记录校验失败')
        receipt = json.loads(raw)
        project, target = Path(record['project']), Path(record['target'])
        if (receipt['target'] != str(target) or receipt['build_id'] != record['id']
                or receipt['project'] != str(project) or receipt['producer'] != 'managed_cargo'
                or receipt['version'] != 1):
            raise EvidenceError('构建记录身份不一致')
        snap = snap or snapshot(project, target, control)
        if snap != receipt['snapshot']:
            raise EvidenceError('构建产物已新增、删除或修改，保留')
        if self._hash_outputs(project, target, snap, control) != receipt['files']:
            raise EvidenceError('构建产物内容哈希已变化，保留')
        if control:
            control.checkpoint()
        if snapshot(project, target, control, count_entries=False) != snap:
            raise EvidenceError('内容核验期间目录发生变化，保留')
        if check_inputs:
            if self.inputs(project, control) != receipt['inputs']:
                raise EvidenceError('源码、构建清单或锁文件已变化，保留')
        fresh = self.get(target)
        if not fresh or fresh['status'] != 'READY' or fresh['digest'] != record['digest']:
            raise EvidenceError('构建或清理已领取该目录，请重新检查')
        return record['digest'], receipt

    def reuse(self, target):
        # Claim first so a cooperating cleanup cannot start during verification.
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            record = self._get(conn, target)
            if not record or record['status'] != 'READY':
                raise EvidenceError('该输出不能复用，请选择新的受管理构建')
            conn.execute("UPDATE owned_builds SET status='VERIFYING',updated=? WHERE id=?", (time.time(), record['id']))
        try:
            self._validate_record(record)
            if hashlib.sha256(record['receipt'].encode()).hexdigest() != record['digest']:
                raise EvidenceError('构建记录校验失败，拒绝复用')
            receipt = json.loads(record['receipt'])
            project, target = Path(record['project']), Path(record['target'])
            snap = snapshot(project, target)
            if snap != receipt['snapshot'] or self._hash_outputs(project, target, snap) != receipt['files']:
                raise EvidenceError('现有输出被修改，拒绝重新登记；请另建缓存')
            if snapshot(project, target) != snap:
                raise EvidenceError('复用核验期间输出变化，保留')
            with self.connection() as conn:
                changed = conn.execute("UPDATE owned_builds SET status='BUILDING',updated=? WHERE id=? AND status='VERIFYING'",
                                       (time.time(), record['id'])).rowcount
                if changed != 1:
                    raise EvidenceError('复用记录已变化')
        except BaseException:
            self.finish(target, 'STALE')
            raise
        return target

    @staticmethod
    def claim_cleanup(conn, target, digest):
        record = BuildRegistry._get(conn, target)
        if not record or record['status'] != 'READY' or record['digest'] != digest:
            raise EvidenceError('构建记录已变化或目录正在使用，请重新检查')
        conn.execute("UPDATE owned_builds SET status='CLEANING',updated=? WHERE id=?", (time.time(), record['id']))

    @staticmethod
    def finish_in(conn, target, status):
        if status not in {'FAILED', 'STALE', 'MOVED', 'UNKNOWN'}:
            raise ValueError('Invalid managed build terminal state')
        previous = {'FAILED': ('BUILDING', 'VERIFYING'), 'STALE': ('VERIFYING',),
                    'MOVED': ('CLEANING',), 'UNKNOWN': ('CLEANING',)}[status]
        conn.execute("UPDATE owned_builds SET status=?,updated=? WHERE target_key=? AND status IN ("
                     + ','.join('?' for _ in previous) + ')',
                     (status, time.time(), path_key(target), *previous))

    def finish(self, target, status):
        with self.connection() as conn:
            self.finish_in(conn, target, status)

    def recover_cleanup(self, conn):
        conn.execute("UPDATE owned_builds SET status='UNKNOWN',updated=? WHERE status='CLEANING'", (time.time(),))


def managed_cargo(registry, project, cargo, *, reuse=None, release=False, offline=True):
    preparing = time.perf_counter()
    project = validate_root(project)
    # Reject unsupported inputs before starting a tool, creating an output or
    # claiming an existing READY record. Sealing still checks for later changes.
    for name in ('Cargo.toml', 'Cargo.lock'):
        path = project / name
        if not path.is_file():
            raise EvidenceError('受管理构建需要 Cargo.toml 和已有 Cargo.lock')
        checked_path(project, path)
    inputs = registry.inputs(project)
    # Rustup dispatches by executable name; resolving cargo.exe to rustup.exe
    # changes the command semantics. Preserve the installed Cargo entry point.
    cargo = os.path.abspath(cargo)
    version = subprocess.run([cargo, '--version'], capture_output=True, text=True, check=True, timeout=10).stdout.strip()
    if reuse:
        previous = registry.get(reuse)
        if not previous or Path(previous['project']) != project:
            raise EvidenceError('复用目标不属于该项目')
    target = registry.reuse(reuse) if reuse else registry.allocate(project)
    record = registry.get(target)
    if Path(record['project']) != project:
        registry.finish(target, 'FAILED')
        raise EvidenceError('复用目标不属于该项目')
    command = [cargo, 'build', '--manifest-path', str(project / 'Cargo.toml'),
               '--target-dir', str(target), '--locked', '--jobs', '2']
    if offline:
        command.append('--offline')
    if release:
        command.append('--release')
    env = dict(os.environ, CARGO_TARGET_DIR=str(target), CARGO_BUILD_BUILD_DIR=str(target))
    started = time.perf_counter()
    try:
        subprocess.run(command, cwd=project, env=env, check=True)
        built = time.perf_counter()
        receipt = registry.seal(target, command, version, expected_inputs=inputs)
        return {'target': str(target), 'prepare_ms': round((started - preparing) * 1000, 2),
                'build_ms': round((built - started) * 1000, 2),
                'seal_ms': round((time.perf_counter() - built) * 1000, 2),
                'bytes': receipt['snapshot']['size_bytes'], 'files': receipt['snapshot']['file_count']}
    except BaseException:
        registry.finish(target, 'FAILED')
        raise
