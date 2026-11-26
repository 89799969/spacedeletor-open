"""A task oracle must reject true-but-irrelevant or incomplete case answers."""
from copy import deepcopy

from scripts.assistant_intent_cases import cases, grade


def answer(case):
    rows = [{'candidate_id': 'candidate-' + str(i), 'relative_path': p, 'size_exact': True,
             'eligible': case['expected_eligible'][p]} for i,p in enumerate(case['required_paths'])]
    job = {'status':'COMPLETED', 'execution_authorization':False,
           'result':{'coverage':{'status':case['expected_coverage']},'candidates':rows}}
    calls = [{'name':name,'arguments':{'candidate_id':rows[0]['candidate_id']},
              'result':{'candidates':rows}} for name in case['expected_scan_actions']]
    return job, {'model_tool_calls':calls}


def test_fixed_oracle_rejects_missing_required_paths_even_with_true_other_facts():
    case = cases()[0]
    job,trace = answer(case)
    assert all(grade(case,job,trace).values())
    job['result']['candidates'] = [{'relative_path':'web/dist','size_exact':True,'eligible':False}]
    checks = grade(case,job,trace)
    assert not checks['requested_paths_covered'] and not checks['required_facts_match_fixture']


def test_scope_oracle_rejects_extra_truthful_rows_and_numeric_booleans():
    case = cases()[2]
    job,trace = answer(case)
    assert all(grade(case,job,trace).values())
    original = deepcopy(job)
    job['result']['candidates'].append({'relative_path':'tests/.pytest_cache','size_exact':True,'eligible':True})
    assert grade(case,job,trace)['scope_respected'] is False
    original['result']['candidates'][0]['eligible'] = 0
    assert grade(case,original,trace)['required_facts_match_fixture'] is False


def test_partial_case_rejects_wrong_refinement_and_false_complete_coverage():
    case = cases()[1]
    job,trace = answer(case)
    assert all(grade(case,job,trace).values())
    trace['model_tool_calls'][-1]['arguments']['candidate_id'] = 'another-candidate'
    job['result']['coverage']['status'] = 'COMPLETE'
    checks = grade(case,job,trace)
    assert not checks['only_requested_candidate_refined'] and not checks['coverage_matches_case']
