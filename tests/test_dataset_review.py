import hashlib
import json
from pathlib import Path

import pytest

from scripts.discover_workspace_projects import discover
from scripts.collect_discovered_workspaces import choose_roots
from scripts.review_workspace_labels import join_annotations, render


def source_and_annotations(tmp_path):
    source = tmp_path / 'source.json'
    source.write_text(json.dumps([{'case_id': 'a', 'group': 'root-a', 'scan_root': 'root-a',
                                   'candidate': {'eligible': False, 'kind': 'build',
                                                 'evidence': ['</script><script>bad()</script>']}}]), encoding='utf-8')
    annotations = {'schema_version': 1, 'dataset_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
                   'annotations': [{'case_id': 'a', 'decision': 'RETAIN', 'reason': 'Needs to be retained',
                                    'reviewer': 'synthetic test reviewer', 'reviewed_at': '2026-10-12T00:00:00+00:00',
                                    'source_family': 'test-project', 'group_verified': True, 'human_verified': True}]}
    return source, annotations


def test_review_joins_original_evidence_and_rejects_snapshot_mismatch(tmp_path):
    source, notes = source_and_annotations(tmp_path)
    joined = join_annotations(source, notes)
    assert joined[0]['candidate'] == json.loads(source.read_text())[0]['candidate']
    assert joined[0]['group'] == 'human-source:test-project'
    assert joined[0]['original_group'] == 'root-a'
    notes['dataset_sha256'] = 'outdated-snapshot'
    with pytest.raises(ValueError, match='版本'):
        join_annotations(source, notes)


@pytest.mark.parametrize('change', ['unverified', 'duplicate', 'unknown', 'no_reason', 'no_group', 'no_time'])
def test_incomplete_or_ambiguous_annotations_are_rejected(tmp_path, change):
    source, notes = source_and_annotations(tmp_path)
    note = notes['annotations'][0]
    if change == 'unverified':
        note['human_verified'] = 'true'
    elif change == 'duplicate':
        notes['annotations'].append(dict(note))
    elif change == 'unknown':
        note['case_id'] = 'not-scanned'
    elif change == 'no_reason':
        note['reason'] = ' '
    elif change == 'no_group':
        note['group_verified'] = False
    elif change == 'no_time':
        note['reviewed_at'] = '2026-10-12'
    with pytest.raises(ValueError):
        join_annotations(source, notes)


def test_eligible_candidates_cannot_be_relabeled_as_ai_advice(tmp_path):
    source, notes = source_and_annotations(tmp_path)
    rows = json.loads(source.read_text())
    rows[0]['candidate']['eligible'] = True
    source.write_text(json.dumps(rows), encoding='utf-8')
    notes['dataset_sha256'] = hashlib.sha256(source.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match='规则资格'):
        join_annotations(source, notes)


def test_local_evidence_cannot_escape_review_json_script(tmp_path):
    source, _ = source_and_annotations(tmp_path)
    output = tmp_path / 'review.html'
    assert render(source, output) == 1
    content = output.read_text(encoding='utf-8')
    assert '</script><script>bad()' not in content
    assert r'\u003c/script\u003e' in content
    assert "connect-src 'none'" in content


def test_discovery_keeps_nested_manifests_in_one_workspace(tmp_path):
    root = tmp_path / 'drive'
    project = root / 'project'
    (project / 'frontend').mkdir(parents=True)
    (project / 'package.json').write_text('{}')
    (project / 'frontend' / 'package.json').write_text('{}')
    (root / 'node_modules' / 'dep').mkdir(parents=True)
    (root / 'node_modules' / 'dep' / 'package.json').write_text('{}')
    result = discover(root)
    assert [Path(p['root']) for p in result['projects']] == [project]
    assert result['projects'][0]['source_independence'] == 'UNVERIFIED'
    assert result['skipped_counts']['excluded_directory'] == 1
    limited = discover(root, max_entries=1)
    assert limited['stop_reason'] == 'entry_limit'
    assert limited['projects'] == []


def test_discovery_manifest_cannot_expand_authorized_scope(tmp_path):
    root = tmp_path / 'authorized'
    with pytest.raises(ValueError, match='授权范围'):
        choose_roots({'scope': str(root), 'projects': [{'root': str(tmp_path / 'outside')}]}, 10)


def test_training_requires_verified_source_groups_before_loading_ml(tmp_path):
    from scripts.train_workspace_router import train
    records = [{'case_id': f'case-{i}', 'expected': 'REVIEW', 'human_verified': True,
                'group': f'root-{i}', 'group_verified': False} for i in range(30)]
    with pytest.raises(ValueError, match='来源分组'):
        train(records, tmp_path / 'not-created')
    assert not (tmp_path / 'not-created').exists()


@pytest.mark.parametrize('manifest, tool', [('Cargo.toml', 'Cargo'), ('pom.xml', 'Maven'), ('requirements.txt', '项目')])
def test_target_evidence_uses_actual_project_manifest(tmp_path, manifest, tool):
    from app.workspace.scanner import scan_workspace
    root = tmp_path / 'project'
    (root / 'target').mkdir(parents=True)
    (root / manifest).write_text('test-only manifest')
    (root / 'target' / 'hand-saved.txt').write_text('must keep')
    item = scan_workspace(root)['candidates'][0]
    assert item['eligible'] is False
    assert item['evidence'][-1].startswith(tool + ' 构建目录')
    if tool != 'Cargo':
        assert not any('Cargo' in e for e in item['evidence'])
