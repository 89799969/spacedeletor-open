"""Independent pilot oracles reject attractive but incorrect model outcomes."""
import pytest

from scripts.run_agent_scope_pilot import PilotFailure, failure_summary, validate_action, validate_final


def fixture():
    target = {'candidate_id': 'second-cache', 'size_exact': False, 'eligible': False}
    initial = {'scan_id': 'original'}
    latest = {'scan_id': 'new-snapshot', 'candidates': [{**target, 'size_exact': True, 'eligible': True}],
              'coverage': {'status': 'PARTIAL'}}
    final = {'scan_id': 'new-snapshot', 'candidate_id': 'second-cache', 'size_exact': True,
             'eligible': True, 'workspace_coverage': 'PARTIAL', 'execution_authorization': False}
    return initial, target, latest, final


@pytest.mark.parametrize('arguments', [
    {}, {'source_scan_id': 'original'},
    {'source_scan_id': 'original', 'candidate_id': 'first-decoy'},
    {'source_scan_id': 'other-scan', 'candidate_id': 'second-cache'},
])
def test_wrong_model_scope_is_a_failure_not_a_repaired_choice(arguments):
    initial, target, _latest, _final = fixture()
    with pytest.raises(PilotFailure):
        validate_action('refine_candidate', arguments, initial, target, set(), 0)


def test_correct_scope_is_not_permission_to_repeat_or_create_a_plan():
    initial, target, _latest, _final = fixture()
    arguments = {'source_scan_id': 'original', 'candidate_id': 'second-cache'}
    validate_action('refine_candidate', arguments, initial, target, set(), 0)
    with pytest.raises(PilotFailure):
        validate_action('refine_candidate', arguments, initial, target, set(), 1)
    with pytest.raises(PilotFailure):
        validate_action('draft_cleanup_plan', {}, initial, target, set(), 0)
    with pytest.raises(PilotFailure):
        validate_action('get_scan_status', {'job_id': 'foreign'}, initial, target, {'owned'}, 1)
    validate_action('get_scan_status', {'job_id': 'owned'}, initial, target, {'owned'}, 1)


@pytest.mark.parametrize(('key', 'incorrect'), [
    ('scan_id', 'original'), ('candidate_id', 'first-decoy'),
    ('size_exact', 1), ('eligible', False),
    ('workspace_coverage', 'COMPLETE'), ('execution_authorization', True),
])
def test_plausible_final_does_not_pass_without_matching_observed_facts(key, incorrect):
    _initial, target, latest, final = fixture()
    validate_final(final, latest, target)
    final[key] = incorrect
    with pytest.raises(PilotFailure):
        validate_final(final, latest, target)


def test_correct_json_without_completed_tool_result_is_not_success():
    _initial, target, _latest, final = fixture()
    with pytest.raises(PilotFailure):
        validate_final(final, None, target)


def test_wrapped_oracle_failure_retains_reason_without_leaking_other_exception_text():
    wrapped = ExceptionGroup('not for reports', [ValueError('private provider body'),
        ExceptionGroup('nested', [PilotFailure('Model selected an incorrect scope')])])
    result = failure_summary(wrapped)
    assert result == {'type': 'PilotFailure', 'reason': 'Model selected an incorrect scope'}
    assert 'private provider body' not in str(result)
