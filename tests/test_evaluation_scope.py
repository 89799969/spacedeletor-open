import json
import threading

import pytest

from app.workspace.progress import ScanCancelled, ScanControl
from app.workspace.scanner import ScanLimitExceeded, scan_workspace
from scripts.collect_discovered_workspaces import choose_roots
from scripts.filter_external_dataset import external_rows
from scripts.workspace_fixtures import content_snapshot, materialize, run_scenarios, scenarios


def test_synthetic_scenarios_cover_common_artifacts_without_modifying_files(tmp_path):
    rows, checks = run_scenarios(tmp_path)
    assert all(c['passed'] and c['content_unchanged'] for c in checks)
    assert {r['candidate']['kind'] for r in rows} == {
        '__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache', 'node_modules', 'dist', 'build', 'target'}
    assert all(r['human_verified'] is False and r['group_verified'] is False for r in rows)
    assert all(r['label_origin'] == 'synthetic_functional_contract' for r in rows)


@pytest.mark.parametrize('cancelled', [False, True])
def test_synthetic_scan_boundaries_preserve_fixture(tmp_path, cancelled):
    root = materialize(tmp_path, scenarios()[0])
    before = content_snapshot(root)
    flag = threading.Event()
    if cancelled:
        flag.set()
    if cancelled:
        with pytest.raises(ScanCancelled):
            scan_workspace(root, ScanControl(cancelled=flag, max_entries=1))
    else:
        result = scan_workspace(root, ScanControl(cancelled=flag, max_entries=1))
        assert result['coverage']['status'] == 'PARTIAL'
        assert result['scanned_entries'] <= 1
    assert content_snapshot(root) == before


def test_external_snapshot_excludes_product_and_overlap_without_relabeling(tmp_path):
    product = tmp_path / 'product'
    roots = [product, product / 'frontend', tmp_path, tmp_path / 'other']
    rows = [{'case_id': str(i), 'scan_root': str(root), 'expected': None, 'human_verified': False,
             'candidate': {'path': str(root / 'dist'), 'eligible': False}} for i, root in enumerate(roots)]
    before = json.dumps(rows)
    kept, excluded = external_rows(rows, product)
    assert kept == [rows[3]]
    assert len(excluded) == 3
    assert json.dumps(rows) == before
    assert kept[0]['expected'] is None and kept[0]['human_verified'] is False
    selected = choose_roots({'scope': str(tmp_path), 'projects': [{'root': str(r)} for r in roots if r != tmp_path]},
                            10, excluded_workspace=product)
    assert selected == [tmp_path / 'other']


def test_missing_real_paths_cannot_enter_external_snapshot():
    with pytest.raises(ValueError):
        external_rows([{'candidate': {'path': '/example/dist'}}])
