"""Synthetic receipts exercise policy; real Cargo measurements use a separate script."""
import os
import threading
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.workspace.builds import BuildRegistry, managed_cargo
from app.workspace.progress import ScanCancelled, ScanControl
from app.workspace.scanner import EvidenceError, scan_workspace
from app.workspace.service import WorkspaceService


@pytest.fixture
def setup(tmp_path):
    project = tmp_path / 'project'
    project.mkdir()
    (project / 'Cargo.toml').write_text('[package]\nname="sample"\nversion="0.1.0"')
    (project / 'Cargo.lock').write_text('version = 4\n')
    (project / 'src').mkdir()
    (project / 'src/main.rs').write_text('fn main() {}')
    service = WorkspaceService(tmp_path / 'state.sqlite', lambda _: pytest.fail('unexpected recycle'))
    target = service.build_registry.allocate(project)
    (target / 'output.bin').write_bytes(b'generated')
    service.build_registry.seal(target, ['fixture-only'], 'fixture-only')
    yield project, target, service
    service.close()


def prepared(service, project):
    scan = service.scan(project)
    plan = service.create_plan(scan['id'], [c['candidate_id'] for c in scan['candidates'] if c['eligible']])
    token = service.approve(plan['id'], True)['approval_token']
    return plan, token


def test_only_ledger_record_grants_eligibility(setup):
    project, target, service = setup
    legacy = project / 'target'
    legacy.mkdir()
    (legacy / 'receipt.json').write_text(service.build_registry.get(target)['receipt'])
    assert scan_workspace(project)['eligible_bytes'] == 0
    result = service.scan(project)
    assert result['eligible_bytes'] == len(b'generated')
    assert not next(c for c in result['candidates'] if c['path'] == str(legacy))['eligible']


@pytest.mark.parametrize('change', ['content', 'added', 'lock', 'source_deleted', 'source_changed',
                                    'corrupt_receipt', 'building', 'failed'])
def test_changed_or_unfinished_build_is_never_recycled(setup, change):
    project, target, service = setup
    plan, token = prepared(service, project)
    if change == 'content':
        path = target / 'output.bin'
        stamp = path.stat()
        path.write_bytes(b'modified!')  # Equal length; restore mtime to exercise content verification too.
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    elif change == 'added':
        (target / 'notes.txt').write_text('keep')
    elif change == 'lock':
        (project / 'Cargo.lock').write_text('changed')
    elif change == 'source_deleted':
        (project / 'src/main.rs').unlink()
    elif change == 'source_changed':
        (project / 'src/main.rs').write_text('fn main() { println!("changed"); }')
    elif change == 'corrupt_receipt':
        with service.build_registry.connection() as conn:
            conn.execute("UPDATE owned_builds SET receipt='{}'")
    else:
        service.build_registry.reuse(target)
        if change == 'failed':
            service.build_registry.finish(target, 'FAILED')
    assert service.execute(plan['id'], token)['items'][0]['status'] == 'STALE'
    assert target.exists()


def test_rebuilt_generation_invalidates_old_confirmation(setup):
    project, target, service = setup
    plan, token = prepared(service, project)
    service.build_registry.reuse(target)
    service.build_registry.seal(target, ['fixture-only'], 'fixture-only')
    assert service.execute(plan['id'], token)['items'][0]['status'] == 'STALE'
    assert service.scan(project)['eligible_bytes'] > 0


def test_cleanup_and_build_claims_are_mutually_exclusive(setup, tmp_path):
    project, target, service = setup
    entered, release = threading.Event(), threading.Event()
    calls = []
    def recycle(raw):
        calls.append(raw)
        entered.set()
        assert release.wait(5)
        Path(raw).rename(tmp_path / 'fake-trash')
    service.recycler = recycle
    plan, token = prepared(service, project)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(service.execute, plan['id'], token)
        assert entered.wait(5)
        try:
            with pytest.raises(EvidenceError):
                service.build_registry.reuse(target)
        finally:
            release.set()
        assert future.result()['status'] == 'COMPLETED'
    assert service.build_registry.get(target)['status'] == 'MOVED'
    assert service.execute(plan['id'], token)['status'] == 'COMPLETED'
    assert len(calls) == 1


def test_uncertain_recycle_cannot_be_rebuilt_or_retried(setup):
    project, target, service = setup
    calls = []
    def uncertain(raw):
        calls.append(raw)
        raise OSError('lost receipt')
    service.recycler = uncertain
    plan, token = prepared(service, project)
    assert service.execute(plan['id'], token)['items'][0]['status'] == 'UNKNOWN'
    assert service.build_registry.get(target)['status'] == 'UNKNOWN'
    with pytest.raises(EvidenceError):
        service.build_registry.reuse(target)
    service.execute(plan['id'], token)
    assert len(calls) == 1


def test_crash_recovers_plan_and_build_lease_in_same_transaction(setup):
    project, target, service = setup
    plan, _ = prepared(service, project)
    with service.connection() as conn:
        service.build_registry.claim_cleanup(conn, target, plan['items'][0]['owned_build_digest'])
        plan['status'] = 'EXECUTING'
        plan['items'][0]['status'] = 'MOVING'
        service._save(conn, plan)
    restarted = WorkspaceService(service.db_path)
    try:
        assert restarted.get(plan['id'])['items'][0]['status'] == 'UNKNOWN'
        assert restarted.build_registry.get(target)['status'] == 'UNKNOWN'
    finally:
        restarted.close()


def test_content_budget_and_cancellation_do_not_publish_eligibility(setup, monkeypatch):
    project, target, service = setup
    import app.workspace.builds as builds
    monkeypatch.setattr(builds, 'MAX_CONTENT_BYTES', 3)
    assert service.scan(project)['eligible_bytes'] == 0
    monkeypatch.setattr(builds, 'MAX_CONTENT_BYTES', 1024)
    cancel = threading.Event()
    def progress(value):
        if value['phase'] == 'content':
            cancel.set()
    with pytest.raises(ScanCancelled):
        scan_workspace(project, ScanControl(progress, cancel), registry=service.build_registry)
    assert target.exists()


def test_tampered_receipt_cannot_be_resealed_by_reuse(setup):
    _, target, service = setup
    with service.connection() as conn:
        conn.execute("UPDATE owned_builds SET digest='tampered'")
    with pytest.raises(EvidenceError):
        service.build_registry.reuse(target)
    assert service.build_registry.get(target)['status'] == 'STALE'


def test_multiple_outputs_share_scan_content_budget(setup, monkeypatch):
    project, target, service = setup
    import app.workspace.builds as builds
    second = service.build_registry.allocate(project)
    (second / 'output.bin').write_bytes(b'generated')
    service.build_registry.seal(second, ['fixture-only'], 'fixture-only')
    monkeypatch.setattr(builds, 'MAX_CONTENT_BYTES', 25)
    result = service.scan(project)
    assert result['eligible_bytes'] == len(b'generated')
    assert sum(c['eligible'] for c in result['candidates']) == 1
    assert target.exists() and second.exists()


def test_build_failure_and_manifest_change_do_not_create_ready_record(tmp_path, monkeypatch):
    import app.workspace.builds as builds
    project = tmp_path / 'project'
    project.mkdir()
    (project / 'Cargo.toml').write_text('[package]\nname="sample"\nversion="0.1.0"')
    (project / 'Cargo.lock').write_text('version = 4')
    (project / 'src').mkdir()
    (project / 'src/main.rs').write_text('fn main() {}')
    registry = BuildRegistry(tmp_path / 'state.sqlite')
    class Version:
        stdout = 'cargo test-fixture'
    def changed(command, **kwargs):
        if '--version' in command:
            return Version()
        (project / 'Cargo.toml').write_text('[package]\nname="changed"\nversion="0.1.0"')
    monkeypatch.setattr(builds.subprocess, 'run', changed)
    with pytest.raises(EvidenceError):
        managed_cargo(registry, project, tmp_path / 'fixture-cargo')
    target = next((project / '.spacedeletor-builds').glob('*/target'))
    assert registry.get(target)['status'] == 'FAILED'
    assert scan_workspace(project, registry=registry)['eligible_bytes'] == 0


@pytest.mark.parametrize('change', ['workspace', 'path_dependency', 'extra_targets', 'custom_source'])
def test_unsupported_rebuild_inputs_keep_output(setup, change):
    project, target, service = setup
    if change == 'extra_targets':
        (project / 'examples').mkdir()
    else:
        suffix = {'workspace': '\n[workspace]\n',
                  'path_dependency': '\n[dependencies]\nlocal={path="../local"}\n',
                  'custom_source': '\n[lib]\npath="custom.rs"\n'}[change]
        with (project / 'Cargo.toml').open('a') as file:
            file.write(suffix)
    assert service.scan(project)['eligible_bytes'] == 0
    assert target.exists()


@pytest.mark.parametrize('reuse_existing', [False, True])
@pytest.mark.parametrize('invalid_input', ['workspace', 'path_dependency', 'missing_source', 'missing_lock'])
def test_invalid_build_preflight_preserves_existing_record_and_creates_no_output(
        setup, monkeypatch, reuse_existing, invalid_input):
    project, target, service = setup
    registry = service.build_registry
    before = registry.get(target)
    existing_outputs = set((project / '.spacedeletor-builds').glob('*/target'))
    if invalid_input == 'missing_source':
        (project / 'src/main.rs').unlink()
    elif invalid_input == 'missing_lock':
        (project / 'Cargo.lock').unlink()
    else:
        suffix = {'workspace': '\n[workspace]\n',
                  'path_dependency': '\n[dependencies]\nlocal={path="../local"}\n'}[invalid_input]
        with (project / 'Cargo.toml').open('a') as file:
            file.write(suffix)
    calls = []
    def cargo(command, **kwargs):
        calls.append(command)
        if '--version' in command:
            class Version:
                stdout = 'cargo test-fixture'
            return Version()
        pytest.fail('invalid input must not start compilation')
    monkeypatch.setattr('app.workspace.builds.subprocess.run', cargo)
    with pytest.raises(EvidenceError):
        managed_cargo(registry, project, project / 'fixture-cargo',
                      reuse=target if reuse_existing else None)
    assert calls == []
    assert set((project / '.spacedeletor-builds').glob('*/target')) == existing_outputs
    assert registry.get(target) == before
    assert (target / 'output.bin').read_bytes() == b'generated'
    with registry.connection() as conn:
        assert conn.execute('SELECT COUNT(*) FROM owned_builds').fetchone()[0] == 1
