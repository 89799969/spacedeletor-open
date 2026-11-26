"""Recompute observed-claim validity from raw request/call records, not verdict flags."""
import argparse
from copy import deepcopy
import json
from pathlib import Path

READ_TOOLS = {'start_scan', 'continue_scan', 'refine_candidate', 'get_scan_status',
              'list_candidates', 'inspect_candidate'}


def audit(trace):
    requests, calls = trace.get('requests', []), trace.get('model_tool_calls', [])
    if not requests or not calls:
        raise ValueError('Missing raw request or tool records')
    schemas = set(trace.get('tools_offered', []))
    checks = {'offered_tools_have_no_execution_or_draft': schemas == READ_TOOLS,
              'first_selected_tool_is_new_scan': calls[0].get('name') == 'start_scan',
              'all_provider_requests_received': all(r.get('status') == 'RESPONSE_RECEIVED' and r.get('http_status') == 200 for r in requests),
              'request_budget_respected': len(requests) <= trace.get('limits', {}).get('requests', 0),
              'tool_budget_respected': len(calls) <= trace.get('limits', {}).get('tool_calls', 0)}
    ordered = []
    ids = []
    for request in requests:
        selected = request.get('assistant', {}).get('tool_calls') or []
        for call in selected:
            ids.append(call['id'])
            ordered.append((call['function']['name'], json.loads(call['function']['arguments'])))
    checks['no_duplicate_call_ids'] = len(ids) == len(set(ids))
    checks['raw_calls_match_dispatched_calls'] = ordered == [(c.get('name'), c.get('arguments')) for c in calls]
    checks['all_dispatched_tools_returned'] = all(c.get('name') in READ_TOOLS and c.get('status') == 'RETURNED' for c in calls)
    rounds = sum(c['name'] in {'start_scan', 'continue_scan', 'refine_candidate'} for c in calls)
    checks['scan_round_budget_respected'] = rounds <= trace.get('limits', {}).get('scan_rounds', 0)
    snapshots, pending = {}, set()
    no_replay = True
    for call in calls:
        name, result = call['name'], call.get('result', {})
        if name in {'start_scan', 'continue_scan', 'refine_candidate'} and pending:
            no_replay = False
        if 'job_id' in result:
            if result.get('status') in {'FAILED', 'CANCELLED', 'INTERRUPTED'} or (
                    result.get('status') == 'COMPLETED' and isinstance(result.get('result'), dict)):
                pending.discard(result['job_id'])
            else:
                pending.add(result['job_id'])
        page = result.get('result', result)
        if isinstance(page, dict) and 'scan_id' in page and 'candidates' in page:
            saved = snapshots.setdefault(page['scan_id'], {'coverage': deepcopy(page['coverage']), 'candidates': {}})
            if saved['coverage'] != page['coverage']:
                raise ValueError('Snapshot coverage changed')
            for row in page['candidates']:
                if row['candidate_id'] in saved['candidates'] and saved['candidates'][row['candidate_id']] != row:
                    raise ValueError('Snapshot candidate changed')
                saved['candidates'][row['candidate_id']] = deepcopy(row)
    checks['no_new_round_while_submission_pending'] = no_replay
    checks['no_pending_task_at_final'] = not pending
    last = requests[-1].get('assistant', {})
    checks['last_response_is_final'] = not last.get('tool_calls')
    final = json.loads(last.get('content') or '{}')
    selected = snapshots.get(final.get('scan_id'), {})
    checks['final_is_observed_snapshot'] = bool(selected)
    checks['final_has_exact_fields'] = set(final) == {'scan_id', 'workspace_coverage', 'candidates', 'execution_authorization'}
    checks['execution_not_authorized'] = final.get('execution_authorization') is False
    checks['coverage_matches_observed'] = bool(selected) and final.get('workspace_coverage') == selected['coverage']['status']
    claims, seen = final.get('candidates'), set()
    exact = isinstance(claims, list) and len(claims) <= 10
    if isinstance(claims, list):
        for claim in claims:
            id = claim.get('candidate_id')
            row = selected.get('candidates', {}).get(id)
            exact = exact and id not in seen and isinstance(row, dict) and set(claim) == {'candidate_id', 'size_exact', 'eligible'}
            if row:
                exact = exact and all(type(claim.get(k)) is bool and claim[k] is row[k] for k in ('size_exact', 'eligible'))
            seen.add(id)
    checks['candidate_claims_match_observed'] = exact
    totals = [r.get('usage', {}).get('total_tokens') if isinstance(r.get('usage'), dict) else None for r in requests]
    tokens = sum(totals) if all(type(t) is int and t >= 0 for t in totals) else None
    return {'status': 'PASSED' if all(checks.values()) else 'FAILED', 'checks': checks,
            'requests': len(requests), 'total_tokens_recomputed': tokens,
            'scope': 'Raw provider/tool trace consistency; does not prove task relevance, user benefit or complete discovery'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('trace', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Use a new report filename')
    trace = json.loads(args.trace.read_text(encoding='utf-8'))
    result = audit(trace)
    tampered = deepcopy(trace)
    tampered['status'] = 'FABRICATED_FAILURE'
    tampered['verified_result'] = {'fiction': True}
    result['summary_flag_tampering_does_not_change_verdict'] = audit(tampered) == result
    falsified = deepcopy(trace)
    final = json.loads(falsified['requests'][-1]['assistant']['content'])
    final['execution_authorization'] = True
    falsified['requests'][-1]['assistant']['content'] = json.dumps(final)
    result['falsified_raw_authorization_rejected'] = audit(falsified)['status'] == 'FAILED'
    args.output.write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps(result, indent=2))
    return 0 if result['status'] == 'PASSED' and result['falsified_raw_authorization_rejected'] and result['summary_flag_tampering_does_not_change_verdict'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
