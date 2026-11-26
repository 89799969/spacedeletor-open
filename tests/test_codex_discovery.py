"""Bounded cleanup behavior for the observed Windows probe-directory failure."""
import json
from pathlib import Path

import pytest

from scripts import check_codex_discovery as probe


def test_probe_retries_transient_occupancy_without_losing_result(tmp_path, monkeypatch):
    (tmp_path / '.runtime').mkdir()
    monkeypatch.setattr(probe, 'ROOT', tmp_path)
    remove = probe.shutil.rmtree
    attempts, waits = [], []
    def temporarily_busy(path):
        attempts.append(path)
        if len(attempts) < 3:
            raise PermissionError('synthetic occupancy')
        remove(path)
    monkeypatch.setattr(probe.shutil, 'rmtree', temporarily_busy)
    monkeypatch.setattr(probe.time, 'sleep', waits.append)
    output = tmp_path / 'report.json'
    with probe.owned_probe_directory(output) as directory:
        assert Path(directory).is_relative_to(tmp_path / '.runtime')
        output.write_text(json.dumps({'status': 'PASSED_DISCOVERY_ONLY', 'checks': {}}))
    result = json.loads(output.read_text())
    assert result['cleanup_attempts'] == 3 and result['checks']['temporary_directory_removed']
    assert waits == [.25, .25] and not Path(directory).exists()


def test_busy_probe_is_preserved_and_overall_result_fails(tmp_path, monkeypatch):
    (tmp_path / '.runtime').mkdir()
    monkeypatch.setattr(probe, 'ROOT', tmp_path)
    attempts = []
    def always_busy(path):
        attempts.append(path)
        raise PermissionError('synthetic persistent occupancy')
    monkeypatch.setattr(probe.shutil, 'rmtree', always_busy)
    monkeypatch.setattr(probe.time, 'sleep', lambda _seconds: None)
    output = tmp_path / 'report.json'
    with pytest.raises(RuntimeError, match='preserved'):
        with probe.owned_probe_directory(output) as directory:
            output.write_text(json.dumps({'status': 'PASSED_DISCOVERY_ONLY', 'checks': {}}))
    result = json.loads(output.read_text())
    assert result['status'] == 'FAILED_CLEANUP' and result['cleanup_attempts'] == 5
    assert not result['checks']['temporary_directory_removed'] and Path(directory).exists()
    assert len(attempts) == 5
