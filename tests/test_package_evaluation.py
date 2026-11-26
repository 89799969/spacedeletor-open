from copy import deepcopy
from scripts.evaluate_package_analysis import grade


def test_grader_uses_independent_case_truth_and_rejects_authority_or_count_mutations():
    case = {'package': 'node_modules/demo', 'expected_status': 'INSTALLED_CONTENT_DIFFERS', 'expected_counts': {'extra_files': 1}}
    evidence = {'relative_path': case['package'], 'cleanup_authorization': False,
        'result': {'status': 'INSTALLED_CONTENT_DIFFERS', 'extra_files': 1, 'cleanup_authorization': False}}
    assert all(grade(case, evidence).values())
    for field, value in [('status', 'MATCHED_CACHE_ARCHIVE'), ('extra_files', 0), ('cleanup_authorization', True)]:
        mutated = deepcopy(evidence); mutated['result'][field] = value
        assert not all(grade(case, mutated).values())
    assert not all(grade(case, {**evidence, 'relative_path': 'other', 'cleanup_authorization': True}).values())
