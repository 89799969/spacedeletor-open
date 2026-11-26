"""Bounded, read-only comparison of one installed npm package and cached tarball.

MATCHED is evidence of observed content equality, never cleanup authorization.
No archive extraction, network access, dependency installation or package scripts.
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import tarfile
from urllib.parse import urlsplit

from app.workspace.progress import ScanControl
from app.workspace.scanner import checked_path, directory_entries, is_link, snapshot, validate_root

MAX_COMPRESSED = 32 * 1024 ** 2
MAX_UNCOMPRESSED = 64 * 1024 ** 2
MAX_CONFIG = 8 * 1024 ** 2
MAX_MEMBERS = 10_000
MAX_FS_ENTRIES = 20_000  # Shared by initial snapshot, hashing and final snapshot.
PACKAGE_PATH = re.compile(r'node_modules/(?:@[a-z0-9][a-z0-9_.-]*/)?[a-z0-9][a-z0-9_.-]*\Z')


class IntegrityError(ValueError):
    """Closed, path-free failure codes suitable for a saved report."""


def read_config(path):
    if path.stat().st_size > MAX_CONFIG:
        raise IntegrityError('CONFIG_LIMIT')
    with path.open('rb') as stream:
        raw = stream.read(MAX_CONFIG + 1)
    if len(raw) > MAX_CONFIG:
        raise IntegrityError('CONFIG_LIMIT')
    return raw


def sha512_digest(integrity):
    if not isinstance(integrity, str) or not integrity.startswith('sha512-'):
        raise IntegrityError('SINGLE_SHA512_REQUIRED')
    try:
        value = base64.b64decode(integrity[7:], validate=True)
    except (ValueError, TypeError):
        raise IntegrityError('INVALID_INTEGRITY') from None
    if len(value) != 64:
        raise IntegrityError('INVALID_INTEGRITY')
    return value


def cached_tarball(node, cache, integrity):
    helper = Path(__file__).resolve().parents[1] / 'scripts/read_npm_cache.mjs'
    result = subprocess.run([str(node), str(helper)],
        input=json.dumps({'cache': str(cache), 'integrity': integrity}).encode(),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    if result.returncode or len(result.stdout) > MAX_COMPRESSED:
        code = result.stderr.decode(errors='replace').strip()
        allowed = {'CACHE_MISS', 'CACHE_CORRUPT', 'CACHE_READER_UNAVAILABLE',
                   'CACHE_CONTENT_LIMIT', 'CACHE_INPUT_LIMIT', 'CACHE_READ_UNSUPPORTED'}
        raise IntegrityError(code if code in allowed else 'CACHE_READ_UNSUPPORTED')
    return result.stdout


def archive_files(compressed, integrity, control=None):
    expected_digest = sha512_digest(integrity)
    if len(compressed) > MAX_COMPRESSED:
        raise IntegrityError('COMPRESSED_LIMIT')
    if hashlib.sha512(compressed).digest() != expected_digest:
        raise IntegrityError('ARCHIVE_INTEGRITY_MISMATCH')
    with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as stream:
        raw = stream.read(MAX_UNCOMPRESSED + 1)
    if len(raw) > MAX_UNCOMPRESSED:
        raise IntegrityError('EXPANSION_LIMIT')
    expected, seen = {}, set()
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r:') as archive:
        for index, member in enumerate(archive):
            if control:
                control.checkpoint()
            if index >= MAX_MEMBERS:
                raise IntegrityError('ARCHIVE_ENTRY_LIMIT')
            # Reject Windows separators/ADS as well as POSIX traversal. Do not
            # normalize an unsafe spelling into an apparently safe target.
            name = member.name.rstrip('/')
            parts = name.split('/')
            if ('\\' in name or ':' in name or not parts or parts[0] != 'package'
                    or any(p in {'', '.', '..'} or p.endswith((' ', '.')) for p in parts)):
                raise IntegrityError('UNSAFE_ARCHIVE_PATH')
            relative = '/'.join(parts[1:])
            key = relative.casefold()
            if key in seen:
                raise IntegrityError('DUPLICATE_ARCHIVE_PATH')
            seen.add(key)
            if member.isdir():
                continue
            if not member.isfile() or not relative or member.size > MAX_UNCOMPRESSED or member.size < 0:
                raise IntegrityError('UNSUPPORTED_ARCHIVE_ENTRY')
            source = archive.extractfile(member)
            if source is None:
                raise IntegrityError('UNREADABLE_ARCHIVE_ENTRY')
            with source:
                content = source.read(MAX_UNCOMPRESSED + 1)
            if len(content) != member.size or len(content) > MAX_UNCOMPRESSED:
                raise IntegrityError('ARCHIVE_FILE_LIMIT')
            expected[relative] = hashlib.sha256(content).hexdigest()
    if 'package.json' not in expected:
        raise IntegrityError('MISSING_PACKAGE_MANIFEST')
    return expected


def installed_files(project, target, control):
    stack = [iter([target])]
    observed, directories, read_bytes = {}, set(), 0
    try:
        while stack:
            try:
                path = next(stack[-1])
            except StopIteration:
                stack.pop()
                continue
            checked_path(project, path)
            info = path.lstat()
            if is_link(path, info):
                raise IntegrityError('INSTALLED_LINK_OR_JUNCTION')
            control.visit(path)
            relative = path.relative_to(target).as_posix()
            if stat.S_ISDIR(info.st_mode):
                if path != target:
                    directories.add(relative)
                stack.append(directory_entries(path, control))
            elif stat.S_ISREG(info.st_mode):
                digest = hashlib.sha256()
                with path.open('rb') as source:
                    while chunk := source.read(1024 * 1024):
                        control.checkpoint()
                        read_bytes += len(chunk)
                        if read_bytes > MAX_UNCOMPRESSED:
                            raise IntegrityError('INSTALLED_CONTENT_LIMIT')
                        digest.update(chunk)
                observed[relative] = digest.hexdigest()
            else:
                raise IntegrityError('UNSUPPORTED_INSTALLED_ENTRY')
    finally:
        for iterator in stack:
            if hasattr(iterator, 'close'):
                iterator.close()
    return observed, directories, read_bytes


def compare_package(project, package_path, *, node=None, cache=None, fetch=None, control=None):
    """Only top-level, SHA512-locked registry packages; no cleanup capability."""
    if not isinstance(package_path, str) or not PACKAGE_PATH.fullmatch(package_path):
        raise IntegrityError('TOP_LEVEL_PACKAGE_REQUIRED')
    control = control or ScanControl(max_entries=MAX_FS_ENTRIES)
    control.checkpoint()
    project = validate_root(project)
    target = checked_path(project, project / package_path)
    if os.path.lexists(project / 'npm-shrinkwrap.json'):
        raise IntegrityError('SHRINKWRAP_UNSUPPORTED')
    context = {name: read_config(checked_path(project, project / name))
               for name in ('package.json', 'package-lock.json')}
    lock = json.loads(context['package-lock.json'])
    if lock.get('lockfileVersion') not in (2, 3):
        raise IntegrityError('LOCKFILE_V2_OR_V3_REQUIRED')
    entry = lock.get('packages', {}).get(package_path)
    resolved = urlsplit(entry.get('resolved', '')) if isinstance(entry, dict) else None
    if (not isinstance(entry, dict) or entry.get('link') or resolved.scheme != 'https' or not resolved.hostname):
        raise IntegrityError('REGISTRY_PACKAGE_REQUIRED')
    integrity = entry.get('integrity')
    sha512_digest(integrity)
    # Injection is for artificial tests; the real CLI uses the public cacache API.
    compressed = fetch(integrity) if fetch is not None else cached_tarball(node, cache, integrity)
    control.checkpoint()
    expected = archive_files(compressed, integrity, control)
    identity = json.loads(read_config(checked_path(project, target / 'package.json')))
    if identity.get('name') != package_path[len('node_modules/'):] or identity.get('version') != entry.get('version'):
        raise IntegrityError('PACKAGE_IDENTITY_MISMATCH')
    before = snapshot(project, target, control)
    observed, directories, read_bytes = installed_files(project, target, control)
    after = snapshot(project, target, control)
    if before != after or any(read_config(checked_path(project, project / name)) != raw for name, raw in context.items()):
        raise IntegrityError('INPUT_CHANGED_DURING_CHECK')
    expected_directories = {str(parent) for name in expected for parent in PurePosixPath(name).parents
                            if str(parent) != '.'}
    missing = set(expected) - set(observed)
    extra = set(observed) - set(expected)
    changed = {name for name in expected.keys() & observed.keys() if expected[name] != observed[name]}
    extra_directories = directories - expected_directories
    matched = not (missing or extra or changed or extra_directories)
    return {'status': 'MATCHED_CACHE_ARCHIVE' if matched else 'INSTALLED_CONTENT_DIFFERS',
            'package_path': package_path, 'version': entry.get('version'),
            'archive_sha512_verified': True, 'expected_files': len(expected), 'installed_files': len(observed),
            'missing_files': len(missing), 'extra_files': len(extra), 'changed_files': len(changed),
            'extra_directories': len(extra_directories), 'installed_bytes_hashed': read_bytes,
            'filesystem_entries_checked': control.progress['entries_checked'],
            'filesystem_entries_enumerated': control.progress['entries_enumerated'],
            'context_sha256': {name: hashlib.sha256(raw).hexdigest() for name, raw in context.items()},
            'installed_inventory_sha256': hashlib.sha256(json.dumps(observed, sort_keys=True).encode()).hexdigest(),
            'cleanup_authorization': False,
            'scope': 'Observed file equality to one local SHA512-locked tarball; not publisher authentication, '
                     'whole node_modules verification, runtime safety, future reinstall proof or cleanup permission.'}
