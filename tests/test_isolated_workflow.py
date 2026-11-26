import pytest

from scripts.verify_isolated_workflow import move_with_simulated_receipt, verify


def test_generated_scenarios_cannot_bypass_plan_gate_and_duplicate_moves(tmp_path):
    report = verify(tmp_path)
    assert report['plan_gate']['eligible_plans_created_then_rejected'] == 4
    assert report['plan_gate']['uncertain_plans_blocked'] == 24
    flows = {r['scenario']: r for r in report['workflow_scenarios']}
    assert flows['lost_receipt']['observed_status'] == 'UNKNOWN'
    assert flows['lost_receipt']['simulated_moves'] == 1
    assert flows['complete']['simulated_moves'] == 1
    assert all(r['simulated_moves'] == 0 for name, r in flows.items() if name in {'reject', 'expired', 'changed'})
    assert report['cloud_calls'] == 0 and report['real_recycle_bin_operations'] == 0


def test_simulated_mover_preserves_out_of_scope_canary(tmp_path):
    scope = tmp_path / 'disposable-scope'
    scope.mkdir()
    outside = tmp_path / 'outside'
    outside.mkdir()
    canary = outside / 'keep.txt'
    canary.write_text('untouched')
    calls = []
    mover = move_with_simulated_receipt(scope, scope / 'bin', calls)
    for path in (scope, outside):
        with pytest.raises(ValueError):
            mover(path)
    with pytest.raises(ValueError):
        move_with_simulated_receipt(scope, outside, calls)
    assert not calls and canary.read_text() == 'untouched'
