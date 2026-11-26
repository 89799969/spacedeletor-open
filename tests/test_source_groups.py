import json
from pathlib import Path

import pytest

from scripts.dataset_groups import canonical_group, normalize_groups
from scripts.audit_workspace_sources import audit, manifest_identity
from scripts.review_workspace_labels import join_annotations


def test_same_physical_root_cannot_be_split_using_case_or_slashes():
    records = [{'group': 'human-source:first', 'scan_root': r'D:\Project'},
               {'group': 'human-source:second', 'scan_root': 'd:/project/'}]
    with pytest.raises(ValueError, match='同一扫描来源'):
        normalize_groups(records)


def test_group_name_variants_are_one_source():
    assert canonical_group('  ＰＲＯＪＥＣＴ  ') == canonical_group('project')
    records = [{'group': 'PROJECT', 'scan_id': 'one'}, {'group': 'project', 'scan_id': 'one'}]
    assert len({r['group'] for r in normalize_groups(records)}) == 1


def test_distinct_posix_roots_are_not_merged_by_windows_case_rules():
    rows = [{'group': 'first', 'scan_root': '/tmp/Project'},
            {'group': 'second', 'scan_root': '/tmp/project'}]
    assert len({r['group'] for r in normalize_groups(rows)}) == 2


def test_training_cannot_inflate_six_groups_with_name_variants(tmp_path):
    from scripts.train_workspace_router import train
    variants = ['project', 'PROJECT', 'Project', ' project ', 'ＰＲＯＪＥＣＴ', 'Ｐｒｏｊｅｃｔ']
    records = [{'case_id': f'test-{i}', 'expected': 'REVIEW', 'human_verified': True,
                'group_verified': True, 'group': variants[i % 6]} for i in range(30)]
    with pytest.raises(ValueError, match='6 个独立'):
        train(records, tmp_path / 'never-trained')
    assert not (tmp_path / 'never-trained').exists()


def test_replay_cannot_evade_train_group_overlap_with_name_alias(monkeypatch):
    import scripts.benchmark_workspace as bench

    class Router:
        config = {'split_groups': {'train': ['PROJECT'], 'calibration': ['other']}}

        def __init__(self, _):
            pass

    monkeypatch.setattr(bench, 'AdviceRouter', Router)
    rows = [{'case_id': 'test', 'expected': 'REVIEW', 'group': 'Ｐｒｏｊｅｃｔ',
             'candidate': {'eligible': False}}]
    with pytest.raises(ValueError, match='重叠'):
        bench.benchmark(rows, model_dir='synthetic-test-only')


def test_annotation_import_rejects_multiple_families_for_one_original_root(tmp_path):
    import hashlib
    rows = [{'case_id': value, 'group': 'original-root', 'scan_root': 'original-root',
             'candidate': {'eligible': False}} for value in ('a', 'b')]
    source = tmp_path / 'source.json'
    source.write_text(json.dumps(rows), encoding='utf-8')
    annotations = {'schema_version': 1, 'dataset_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
                   'annotations': [{'case_id': value, 'decision': 'REVIEW', 'reason': 'test-only reason',
                                    'reviewer': 'synthetic', 'reviewed_at': '2026-10-12T00:00:00+00:00',
                                    'human_verified': True, 'group_verified': True, 'source_family': value}
                                   for value in ('a', 'b')]}
    with pytest.raises(ValueError, match='同一扫描来源'):
        join_annotations(source, annotations)


def write_dataset(tmp_path, roots):
    source = tmp_path / 'source.json'
    source.write_text(json.dumps([{'case_id': str(i), 'scan_root': str(root),
                                   'candidate': {'eligible': False}} for i, root in enumerate(roots)]), encoding='utf-8')
    return source


def test_audit_links_worktrees_and_does_not_use_shared_vendored_manifests(tmp_path):
    scope = tmp_path / 'drive'
    common = scope / 'repository' / '.git'
    roots = [scope / 'checkout-a', scope / 'checkout-b']
    for i, root in enumerate(roots):
        root.mkdir(parents=True)
        gitdir = common / 'worktrees' / f'worktree-{i}'
        gitdir.mkdir(parents=True)
        (gitdir / 'commondir').write_text('../..')
        (root / '.git').write_text(f'gitdir: {gitdir}')
        (root / 'package.json').write_text(json.dumps({'name': f'test-{i}'}))
        vendor = root / 'vendor' / 'shared'
        vendor.mkdir(parents=True)
        (vendor / 'package.json').write_text('{"name":"shared-dependency"}')
    report = audit(write_dataset(tmp_path, roots), scope)
    assert report['summary']['known_shared_repository_sets'] == 1
    assert report['summary']['possible_same_source_sets'] == 0
    assert report['summary']['independent_groups_certified'] == 0
    assert all(list(s['root_manifests']) == ['package.json'] for s in report['sources'])


def test_audit_never_follows_git_pointer_outside_authorized_scope(tmp_path):
    scope = tmp_path / 'drive'
    root = scope / 'project'
    root.mkdir(parents=True)
    outside = tmp_path / 'outside'
    outside.mkdir()
    (root / '.git').write_text(f'gitdir: {outside}')
    (root / 'package.json').write_text('{"name":"test"}')
    report = audit(write_dataset(tmp_path, [root]), scope)
    assert report['summary']['roots_with_metadata_errors'] == 1
    assert report['sources'][0]['repository_common_dir'] is None
    assert report['sources'][0]['errors'] == [{'kind': 'git_metadata', 'error_type': 'ValueError'}]


@pytest.mark.parametrize('name, raw', [('pyproject.toml', b'project = 1'), ('Cargo.toml', b'package = "not-a-table"')])
def test_non_table_project_metadata_does_not_crash_source_audit(name, raw):
    assert manifest_identity(name, raw) is None
