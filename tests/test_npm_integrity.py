"""Artificial archives exercise proof boundaries without installations or network."""
import base64
import gzip
import hashlib
import io
import json
import os
import tarfile

import pytest

from artifact_tools import npm_integrity as npm


def archive(files):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w') as tar:
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            if isinstance(content, tarfile.TarInfo):
                tar.addfile(content)
            else:
                data = content.encode()
                entry.size = len(data)
                tar.addfile(entry, io.BytesIO(data))
    compressed = gzip.compress(stream.getvalue())
    return compressed, 'sha512-' + base64.b64encode(hashlib.sha512(compressed).digest()).decode()


@pytest.fixture
def project(tmp_path):
    root = tmp_path / 'project'
    package = root / 'node_modules/demo'
    package.mkdir(parents=True)
    manifest = '{"name":"demo","version":"1.0.0"}'
    (root / 'package.json').write_text('{"private":true}')
    (package / 'package.json').write_text(manifest)
    (package / 'index.js').write_text('original')
    compressed, integrity = archive({'package/package.json': manifest, 'package/index.js': 'original'})
    lock = {'lockfileVersion': 3, 'packages': {'node_modules/demo': {
        'version': '1.0.0', 'resolved': 'https://registry.example.invalid/demo.tgz', 'integrity': integrity}}}
    (root / 'package-lock.json').write_text(json.dumps(lock))
    return root, package, compressed, integrity


def test_exact_content_match_is_evidence_without_cleanup_authority(project):
    root, package, compressed, _integrity = project
    result = npm.compare_package(root, 'node_modules/demo', fetch=lambda _: compressed)
    assert result['status'] == 'MATCHED_CACHE_ARCHIVE' and not result['cleanup_authorization']
    assert result['filesystem_entries_checked'] <= npm.MAX_FS_ENTRIES
    assert (package / 'index.js').read_text() == 'original'


@pytest.mark.parametrize('change', ['same_size', 'extra', 'missing', 'empty_directory'])
def test_installed_changes_are_observed_even_with_original_mtime(project, change):
    root, package, compressed, _integrity = project
    source = package / 'index.js'
    before = source.stat()
    if change == 'same_size':
        source.write_text('modified')  # Both eight bytes; preserve mtime too.
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
    elif change == 'extra':
        (package / 'manual-note.txt').write_text('keep')
    elif change == 'missing':
        source.unlink()
    else:
        (package / 'manual-directory').mkdir()
    result = npm.compare_package(root, 'node_modules/demo', fetch=lambda _: compressed)
    assert result['status'] == 'INSTALLED_CONTENT_DIFFERS' and not result['cleanup_authorization']
    assert result[{'same_size': 'changed_files', 'extra': 'extra_files', 'missing': 'missing_files',
                   'empty_directory': 'extra_directories'}[change]] == 1


@pytest.mark.parametrize('name', ['package/../escape', '/absolute', 'package/a:stream',
                                  'package/a\\b', 'other/file', 'package/trailing.'])
def test_unsafe_archive_paths_never_reach_installed_tree(name):
    compressed, integrity = archive({name: 'x'})
    with pytest.raises(npm.IntegrityError, match='UNSAFE_ARCHIVE_PATH'):
        npm.archive_files(compressed, integrity)


def test_archive_links_and_case_collisions_are_rejected():
    link = tarfile.TarInfo('package/link')
    link.type = tarfile.SYMTYPE; link.linkname = '../../outside'
    compressed, integrity = archive({'ignored': link})
    with pytest.raises(npm.IntegrityError, match='UNSUPPORTED_ARCHIVE_ENTRY'):
        npm.archive_files(compressed, integrity)
    compressed, integrity = archive({'package/A': 'x', 'package/a': 'y'})
    with pytest.raises(npm.IntegrityError, match='DUPLICATE_ARCHIVE_PATH'):
        npm.archive_files(compressed, integrity)


def test_corrupt_archive_and_expansion_budget_fail_closed(project, monkeypatch):
    _root, _package, compressed, integrity = project
    with pytest.raises(npm.IntegrityError, match='ARCHIVE_INTEGRITY_MISMATCH'):
        npm.archive_files(compressed + b'changed', integrity)
    monkeypatch.setattr(npm, 'MAX_UNCOMPRESSED', 128)
    with pytest.raises(npm.IntegrityError, match='EXPANSION_LIMIT'):
        npm.archive_files(compressed, integrity)


def test_local_link_declarations_are_not_registry_evidence(project):
    root, _package, compressed, _integrity = project
    path = root / 'package-lock.json';lock = json.loads(path.read_text())
    lock['packages']['node_modules/demo']['link'] = True
    path.write_text(json.dumps(lock))
    with pytest.raises(npm.IntegrityError, match='REGISTRY_PACKAGE_REQUIRED'):
        npm.compare_package(root, 'node_modules/demo', fetch=lambda _: pytest.fail('archive should not be read'))


def test_context_changes_during_check_do_not_publish_match(project):
    root, _package, compressed, _integrity = project
    def change_context(_):
        (root / 'package.json').write_text('{"private":false}')
        return compressed
    with pytest.raises(npm.IntegrityError, match='INPUT_CHANGED_DURING_CHECK'):
        npm.compare_package(root, 'node_modules/demo', fetch=change_context)


@pytest.mark.parametrize('path', ['node_modules/..', 'node_modules/.', '../node_modules/demo',
                                  'node_modules/@scope/../demo', 'node_modules/.bin'])
def test_ambiguous_package_paths_are_rejected_before_any_fetch(project, path):
    root, _package, _compressed, _integrity = project
    with pytest.raises(npm.IntegrityError, match='TOP_LEVEL_PACKAGE_REQUIRED'):
        npm.compare_package(root, path, fetch=lambda _: pytest.fail('unexpected cache lookup'))


def test_config_read_checks_limit_without_reading_unbounded_growth(tmp_path, monkeypatch):
    from types import SimpleNamespace
    path = tmp_path / 'manifest.json';path.write_bytes(b'x' * 100)
    monkeypatch.setattr(npm, 'MAX_CONFIG', 32)
    original_stat = type(path).stat
    original_open = type(path).open
    requested_sizes = []
    class ObservedStream(io.BytesIO):
        def read(self, size=-1):
            requested_sizes.append(size)
            return super().read(size)
    def stale_size(candidate, *args, **kwargs):
        if candidate == path:
            return SimpleNamespace(st_size=1)  # File grew after the size observation.
        return original_stat(candidate, *args, **kwargs)
    def observe_read(candidate, *args, **kwargs):
        if candidate == path:
            return ObservedStream(b'x' * 100)
        return original_open(candidate, *args, **kwargs)
    monkeypatch.setattr(type(path), 'stat', stale_size)
    monkeypatch.setattr(type(path), 'open', observe_read)
    with pytest.raises(npm.IntegrityError, match='CONFIG_LIMIT'):
        npm.read_config(path)
    assert requested_sizes and all(0 <= size <= npm.MAX_CONFIG + 1 for size in requested_sizes)
