"""Directory advice quality and source-balanced summaries, separate from cleanup."""
from collections import defaultdict
import statistics


def summarize(pairs):
    expected_review = sum(r['expected'] == 'REVIEW' for r, _ in pairs)
    expected_retain = len(pairs) - expected_review
    predicted_review = sum(p['decision'] == 'REVIEW' for _, p in pairs)
    predicted_retain = sum(p['decision'] == 'RETAIN' for _, p in pairs)
    correct_review = sum(r['expected'] == p['decision'] == 'REVIEW' for r, p in pairs)
    correct_retain = sum(r['expected'] == p['decision'] == 'RETAIN' for r, p in pairs)
    missed = [r['case_id'] for r, p in pairs if r['expected'] == 'REVIEW' and p['decision'] != 'REVIEW']
    review_recall = correct_review / expected_review if expected_review else None
    retain_recall = correct_retain / expected_retain if expected_retain else None
    return {'uncertain_labeled_cases': len(pairs), 'expected_review': expected_review, 'expected_retain': expected_retain,
            'predicted_review': predicted_review, 'predicted_retain': predicted_retain,
            'accuracy': (correct_review + correct_retain) / len(pairs) if pairs else None,
            'review_recall': review_recall, 'retain_recall': retain_recall,
            'retain_precision': correct_retain / predicted_retain if predicted_retain else None,
            'balanced_accuracy': (review_recall + retain_recall) / 2 if expected_review and expected_retain else None,
            'review_missed': len(missed), 'review_missed_case_ids': missed,
            'retain_as_review': sum(r['expected'] == 'RETAIN' and p['decision'] == 'REVIEW' for r, p in pairs),
            'unexpected_decisions': sum(p['decision'] not in {'REVIEW', 'RETAIN'} for _, p in pairs),
            'local_ml_retain_fraction': sum(p.get('route') == 'ml' and p['decision'] == 'RETAIN' for _, p in pairs) / len(pairs) if pairs else None,
            'both_label_classes_present': bool(expected_review and expected_retain)}


def advice_quality(rows, details):
    if len(rows) != len(details) or any(row['case_id'] != detail['case_id'] for row, detail in zip(rows, details)):
        raise ValueError('建议回放结果与候选必须按 case_id 一一对应')
    pairs = [(row, detail) for row, detail in zip(rows, details)
             if not row['candidate']['eligible'] and row['expected'] in {'RETAIN', 'REVIEW'}]
    quality = summarize(pairs)
    groups, missing = defaultdict(list), 0
    for row, result in pairs:
        if isinstance(row.get('group'), str) and row['group']:
            groups[row['group']].append((row, result))
        else:
            missing += 1
    per_group = {group: summarize(group_pairs) for group, group_pairs in sorted(groups.items())}
    macro = {'status': 'UNAVAILABLE' if not groups else 'PARTIAL' if missing else 'COMPUTED',
             'groups': len(groups), 'cases_without_group': missing,
             'scope': 'Each source group has equal weight; undefined class metrics excluded with denominator reported'}
    for metric in ('accuracy', 'review_recall', 'retain_precision', 'balanced_accuracy'):
        values = [score[metric] for score in per_group.values() if score[metric] is not None]
        macro[metric] = statistics.mean(values) if values else None
        macro[metric + '_groups'] = len(values)
    quality['macro_by_source'] = macro
    quality['per_source'] = per_group
    return quality


def compare_call_tradeoff(report):
    baseline = report['strategies'].get('rules_llm', {})
    cascade = report['strategies'].get('cascade', {})
    if any(score.get('status') != 'COMPLETED' for score in (baseline, cascade)):
        return {'status': 'NOT_RUN', 'reason': '真实云基线与级联未同时完成'}
    if report.get('source') != 'human_verified':
        return {'status': 'UNVERIFIED_DATA', 'reason': '未全部人工核验，不能据此判断真实收益'}
    base_quality, quality = baseline['advice_quality'], cascade['advice_quality']
    if not base_quality['both_label_classes_present'] or not quality['both_label_classes_present']:
        return {'status': 'INSUFFICIENT_LABEL_COVERAGE', 'reason': '待判断子集缺少 REVIEW 或 RETAIN 标签'}
    if any(q['macro_by_source']['status'] != 'COMPUTED' for q in (base_quality, quality)):
        return {'status': 'INCOMPLETE_SOURCE_GROUPS', 'reason': '来源分组不足，不能完整比较项目间表现'}
    saved = baseline['cloud_function_invocations'] - cascade['cloud_function_invocations']
    new_misses = sorted(set(quality['review_missed_case_ids']) - set(base_quality['review_missed_case_ids']))
    lower = lambda name: (quality[name] is not None and base_quality[name] is not None
                          and quality[name] < base_quality[name])
    macro_lower = (quality['macro_by_source']['review_recall'] < base_quality['macro_by_source']['review_recall'])
    tokens_known = all(type(score.get('total_tokens')) is int and score['token_receipts_missing'] == 0
                       for score in (baseline, cascade))
    status = ('REQUIRES_QUALITY_REVIEW' if new_misses or lower('review_recall') or lower('retain_precision') or macro_lower
              else 'CANDIDATE_FUNCTION_CALL_REDUCTION' if saved > 0 else 'NO_FUNCTION_CALL_REDUCTION')
    return {'status': status, 'function_invocations_saved': saved,
            'invocation_reduction_fraction': saved / baseline['cloud_function_invocations'] if baseline['cloud_function_invocations'] else None,
            'new_review_miss_case_ids': new_misses,
            'baseline_review_missed': base_quality['review_missed'], 'cascade_review_missed': quality['review_missed'],
            'review_recall_change': quality['review_recall'] - base_quality['review_recall'],
            'macro_source_review_recall_change': quality['macro_by_source']['review_recall'] - base_quality['macro_by_source']['review_recall'],
            'tokens_saved': baseline['total_tokens'] - cascade['total_tokens'] if tokens_known else None,
            'currency_cost_comparison_ready': False,
            'scope': 'Observed labeled sample only; function attempts are not HTTP/billing counts; no deployment or generalization approval'}
