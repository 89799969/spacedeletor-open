"""Synthetic arithmetic cases only; these are not actual AI performance data."""
import pytest

from scripts.advice_metrics import advice_quality, compare_call_tradeoff


def pair(case_id, group, expected, decision, *, eligible=False):
    row = {'case_id': case_id, 'group': group, 'expected': expected, 'candidate': {'eligible': eligible}}
    result = {'case_id': case_id, 'decision': decision, 'route': 'llm'}
    return row, result


def quality(pairs):
    return advice_quality([p[0] for p in pairs], [p[1] for p in pairs])


def test_large_project_cannot_hide_total_failure_on_small_project():
    pairs = [pair(f'large-{i}', 'large', 'REVIEW', 'REVIEW') for i in range(100)]
    pairs.append(pair('small-0', 'small', 'REVIEW', 'RETAIN'))
    # Rule-eligible examples do not inflate the advice score.
    pairs += [pair(f'clean-{i}', 'large', 'CLEAN', 'CLEAN', eligible=True) for i in range(100)]
    score = quality(pairs)
    assert score['review_recall'] == pytest.approx(100 / 101)
    assert score['macro_by_source']['review_recall'] == .5
    assert score['per_source']['small']['review_recall'] == 0
    assert score['uncertain_labeled_cases'] == 101
    assert score['review_missed_case_ids'] == ['small-0']


def test_missing_labels_and_missing_groups_are_explicit():
    pairs = [pair('known', 'known', 'REVIEW', 'REVIEW'), pair('missing', 'other', 'RETAIN', 'RETAIN'),
             pair('unlabeled', 'known', None, 'REVIEW')]
    pairs[1][0].pop('group')
    score = quality(pairs)
    assert score['uncertain_labeled_cases'] == 2
    assert score['macro_by_source']['status'] == 'PARTIAL'
    assert score['macro_by_source']['cases_without_group'] == 1
    assert score['macro_by_source']['retain_precision'] is None
    assert score['macro_by_source']['retain_precision_groups'] == 0


def test_single_class_does_not_look_like_balanced_quality():
    score = quality([pair('one', 'one', 'REVIEW', 'REVIEW')])
    assert score['accuracy'] == 1
    assert score['balanced_accuracy'] is None
    assert score['both_label_classes_present'] is False


def test_results_must_match_case_ids_before_scoring():
    row, result = pair('first', 'one', 'REVIEW', 'REVIEW')
    result['case_id'] = 'second'
    with pytest.raises(ValueError, match='case_id'):
        advice_quality([row], [result])


def comparison(baseline_pairs, cascade_pairs):
    return {'source': 'human_verified', 'strategies': {
        'rules_llm': {'status': 'COMPLETED', 'cloud_function_invocations': len(baseline_pairs),
                      'total_tokens': len(baseline_pairs) * 10, 'token_receipts_missing': 0, 'advice_quality': quality(baseline_pairs)},
        'cascade': {'status': 'COMPLETED', 'cloud_function_invocations': len(cascade_pairs) // 2,
                    'total_tokens': len(cascade_pairs) // 2 * 10, 'token_receipts_missing': 0, 'advice_quality': quality(cascade_pairs)}}}


def test_saving_calls_cannot_hide_new_review_misses_even_when_counts_match():
    base = [pair('a', 'one', 'REVIEW', 'RETAIN'), pair('b', 'two', 'REVIEW', 'REVIEW'),
            pair('c', 'one', 'RETAIN', 'RETAIN'), pair('d', 'two', 'RETAIN', 'RETAIN')]
    cascade = [pair('a', 'one', 'REVIEW', 'REVIEW'), pair('b', 'two', 'REVIEW', 'RETAIN'),
               pair('c', 'one', 'RETAIN', 'RETAIN'), pair('d', 'two', 'RETAIN', 'RETAIN')]
    result = compare_call_tradeoff(comparison(base, cascade))
    assert result['function_invocations_saved'] == 2
    assert result['baseline_review_missed'] == result['cascade_review_missed'] == 1
    assert result['new_review_miss_case_ids'] == ['b']
    assert result['status'] == 'REQUIRES_QUALITY_REVIEW'


def test_incomplete_token_receipts_never_become_zero_tokens_saved():
    pairs = [pair('a', 'one', 'REVIEW', 'REVIEW'), pair('b', 'one', 'RETAIN', 'RETAIN')]
    report = comparison(pairs, pairs)
    report['strategies']['cascade'].update(total_tokens=None, token_receipts_missing=1)
    result = compare_call_tradeoff(report)
    assert result['status'] == 'CANDIDATE_FUNCTION_CALL_REDUCTION'
    assert result['tokens_saved'] is None
    assert result['currency_cost_comparison_ready'] is False


def test_unverified_or_single_class_samples_cannot_establish_tradeoff():
    pairs = [pair('a', 'one', 'REVIEW', 'REVIEW')]
    report = comparison(pairs, pairs)
    assert compare_call_tradeoff(report)['status'] == 'INSUFFICIENT_LABEL_COVERAGE'
    report['source'] = 'synthetic_or_unverified'
    assert compare_call_tradeoff(report)['status'] == 'UNVERIFIED_DATA'


def test_zero_cloud_invocations_has_known_zero_tokens_not_missing_receipt():
    pairs = [pair('a', 'one', 'REVIEW', 'REVIEW'), pair('b', 'one', 'RETAIN', 'RETAIN')]
    local = [pair('a', 'one', 'REVIEW', 'RETAIN'), pair('b', 'one', 'RETAIN', 'RETAIN')]
    for _, result in local:
        result['route'] = 'ml'
    report = comparison(pairs, local)
    report['strategies']['cascade'].update(cloud_function_invocations=0, total_tokens=0)
    result = compare_call_tradeoff(report)
    assert result['tokens_saved'] == 20
    assert result['function_invocations_saved'] == 2
    assert result['status'] == 'REQUIRES_QUALITY_REVIEW'
