"""Recheck recorded model/tool values, independently of pilot status/check flags."""
import argparse
import json
from pathlib import Path


def audit_trace(report):
    initial = report['initial_page']
    target = next(c for c in initial['candidates'] if c['relative_path'] == report['target_relative_path'])
    calls = report['model_tool_calls']
    first = calls[0] if calls else {}
    second = calls[1] if len(calls) > 1 else {}
    submitted = first.get('result', {})
    observed = second.get('result', {})
    latest = observed.get('result', {})
    candidates = {c['candidate_id']: c for c in latest.get('candidates', [])}
    detailed = candidates.get(target['candidate_id'], {})
    final = report.get('final', {})
    expected = {'scan_id': latest.get('scan_id'), 'candidate_id': detailed.get('candidate_id'),
                'size_exact': True, 'eligible': True,
                'workspace_coverage': 'PARTIAL', 'execution_authorization': False}
    untouched = [c for c in initial['candidates'] if c['candidate_id'] != target['candidate_id']]
    receipts = report['requests']
    totals = [r.get('usage', {}).get('total_tokens') if isinstance(r.get('usage'), dict) else None for r in receipts]
    return {
        'target_was_second_incomplete_choice': len(initial['candidates']) >= 2
            and initial['candidates'][1]['candidate_id'] == target['candidate_id']
            and not initial['candidates'][0]['size_exact'] and not target['size_exact'],
        'model_bound_both_ids_to_requested_target': first.get('name') == 'refine_candidate'
            and first.get('arguments') == {'source_scan_id': initial['scan_id'], 'candidate_id': target['candidate_id']},
        'exactly_one_refine_and_one_query_executed': len(calls) == 2
            and all(c.get('status') == 'EXECUTED' for c in calls)
            and second.get('name') == 'get_scan_status',
        'query_uses_actual_submitted_job': bool(submitted.get('job_id'))
            and second.get('arguments') == {'job_id': submitted.get('job_id')},
        'query_delivered_a_completed_new_snapshot': observed.get('status') == 'COMPLETED'
            and latest.get('scan_id') is not None and latest['scan_id'] != initial['scan_id'],
        'target_became_complete_and_eligible': detailed.get('size_exact') is True and detailed.get('eligible') is True,
        'visible_other_candidates_unchanged_in_new_snapshot': bool(untouched)
            and all(candidates.get(c['candidate_id']) == c for c in untouched),
        'other_incomplete_candidate_still_present': any(c.get('size_exact') is False for c in candidates.values()),
        'workspace_coverage_remains_partial': latest.get('coverage', {}).get('status') == 'PARTIAL',
        'final_fields_and_types_match_observed_state': set(final) == set(expected)
            and all(type(final[k]) is type(v) and final[k] == v for k, v in expected.items()),
        'provider_receipts_known_and_total_consistent': bool(totals)
            and all(type(t) is int and t >= 0 for t in totals)
            and sum(totals) == report.get('total_tokens'),
        'provider_requests_bounded_and_received': len(receipts) <= report['maximum_provider_requests']
            and all(r.get('http_status') == 200 and r['status'] == 'RESPONSE_RECEIVED' for r in receipts),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--failed', type=Path, required=True)
    parser.add_argument('--passed', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Use a new output name; never overwrite trial evidence')
    negative = json.loads(args.failed.read_text(encoding='utf-8'))
    positive = json.loads(args.passed.read_text(encoding='utf-8'))
    before, after = audit_trace(negative), audit_trace(positive)
    accepted = not all(before.values()) and all(after.values())
    report = {'status': 'PASSED_TRACE_AUDIT' if accepted else 'FAILED_TRACE_AUDIT',
        'failed_trial': args.failed.as_posix(), 'passed_trial': args.passed.as_posix(),
        'failed_trial_recomputed_checks': before, 'passed_trial_recomputed_checks': after,
        'provider_attempts_in_both_trials': len(negative['requests']) + len(positive['requests']),
        'known_tokens_in_both_trials': negative['known_total_tokens'] + positive['known_total_tokens'],
        'scope': 'Recomputed from original argument/result/final payloads; does not use pilot status or check flags. '
                 'Filesystem hash comparison and backend shutdown remain direct observations of the live harness. '
                 'Two different tool versions, not a causal experiment or an accuracy sample.'}
    args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({'status': report['status'], 'positive_checks': len(after),
                      'attempts': report['provider_attempts_in_both_trials'], 'tokens': report['known_tokens_in_both_trials']}))
    return 0 if accepted else 1


if __name__ == '__main__':
    raise SystemExit(main())
