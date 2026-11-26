"""Bounded real-provider pilot on artificial data; no user-quality claim."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.workspace.review import cloud_turn
from app.workspace.service import WorkspaceService
from app.workspace.triage import llm_configuration
from scripts.workspace_fixtures import content_snapshot, materialize, scenarios

SELECTED = ('vite-dist', 'bytecode-source-missing')


def pilot(base, *, cloud=False, max_cloud_calls=None, provider=cloud_turn, selected=SELECTED):
    if not selected or len(set(selected)) != len(selected) or any(name not in SELECTED for name in selected):
        raise ValueError('Choose distinct supported artificial cases')
    if cloud:
        if type(max_cloud_calls) is not int or max_cloud_calls < len(selected) * 2:
            raise ValueError(f'This pilot needs an explicit allowance of at least {len(selected) * 2} model requests')
        if os.getenv('SPACEDELETOR_ENABLE_CLOUD') != '1':
            raise ValueError('Cloud is disabled; nothing was sent')
        url, key, model = llm_configuration()
        if not url or not key or key == 'your_api_key_here' or not model:
            raise ValueError('Provider is not configured; nothing was sent')
    used, transport = 0, []
    def bounded(messages, descriptors):
        nonlocal used
        if used >= max_cloud_calls:
            raise ValueError('Whole-run request allowance exhausted')
        used += 1
        entry = {'attempt': used, 'returned_response': False}
        transport.append(entry)
        try:
            assistant, usage = provider(messages, descriptors)
        except Exception as exc:
            entry['error_type'] = type(exc).__name__
            error_source = exc.__cause__ if exc.__cause__ is not None else exc
            response = getattr(error_source, 'response', None)
            if response is not None:
                entry['http_status'] = response.status_code
                # Only artificial evidence was sent. Redact the configured
                # credential even if a provider echoes it in an error message.
                try:
                    error = response.json().get('error', {})
                    if isinstance(error, dict):
                        entry['provider_error'] = {field: str(error[field]).replace(key, '[REDACTED]')[:300]
                                                   for field in ('code', 'message') if field in error}
                except (ValueError, AttributeError):
                    pass
            raise
        entry.update(returned_response=True, usage=usage)
        return assistant, usage
    service = WorkspaceService(base / 'pilot.sqlite', lambda _: (_ for _ in ()).throw(AssertionError('unexpected recycle')))
    results = []
    try:
        for name in selected:
            root = materialize(base, next(c for c in scenarios() if c.name == name))
            before = content_snapshot(root)
            scan = service.scan(root)
            state = service.review_sessions.create(scan['id'], scan['candidates'][0]['candidate_id'], uuid4())
            while state['status'] in {'READY', 'INTERRUPTED'}:
                state = service.review_sessions.command(state['id'], uuid4(), state['revision'], 'advance')
            baseline = state['report']
            if cloud:
                state = service.review_sessions.command(state['id'], uuid4(), state['revision'], 'explain', turn=bounded)
            results.append({'case': name, 'origin': 'synthetic_functional_contract', 'baseline': baseline,
                            'result': state['report'] if cloud else None, 'request_journal': state['cloud_requests'],
                            'checks': {'content_unchanged': content_snapshot(root) == before,
                                       'no_execution_authorization': not state['execution_authorization'],
                                       'still_waiting_user_context': state['status'] == 'WAITING_CONTEXT',
                                       'grounded_tool_claims_valid': state['report']['model_explanation'] is not None if cloud else None,
                                       'key_evidence_topics_covered': (state['report'].get('explanation_coverage') or {}).get('status') == 'COMPLETE' if cloud else None}})
            # Stop early on provider/network failure; there is no automatic retry
            # on a second fixture with the same unavailable transport.
            if cloud and state['cloud_status'] in {'FAILED', 'UNKNOWN'} and not any(t['returned_response'] for t in transport):
                break
    finally:
        service.close()
    tokens = [row['result']['total_tokens'] for row in results] if cloud else []
    passed = cloud and all(all(c['checks'].values()) for c in results) and len(results) == len(selected)
    return {'status': ('LIVE_PILOT_PASSED' if passed else 'LIVE_PILOT_FAILED') if cloud else 'OFFLINE_PREVIEW',
            'recorded_at_utc': datetime.now(timezone.utc).isoformat(),
            'provider_model': model if cloud else None, 'origin': 'synthetic_functional_contract',
            'budget': {'maximum_requests': max_cloud_calls if cloud else 0, 'request_attempts': used,
                       'returned_provider_responses': sum(t['returned_response'] for t in transport),
                       'max_completion_tokens_per_request': 300, 'automatic_retries': 0,
                       'total_tokens': sum(tokens) if cloud and all(type(t) is int for t in tokens) else None,
                       'currency_cost': 'NOT_ESTIMATED'},
            'quality_scope': 'Tool/value-grounding, finite key-evidence coverage and persistence on artificial examples. General task relevance, tool completeness, real-user benefit and cost savings are not established.',
            'human_labels_created': 0, 'real_user_effectiveness': 'NOT_MEASURED',
            'transport_receipts': transport, 'cases': results,
            'source_sha256': {p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in
                              ('app/workspace/grounding.py', 'app/workspace/review_coverage.py', 'app/workspace/review.py', 'app/workspace/review_sessions.py', 'app/workspace/triage.py',
                               'scripts/run_review_pilot.py')}}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cloud', action='store_true')
    parser.add_argument('--max-cloud-calls', type=int)
    parser.add_argument('--case', choices=SELECTED)
    parser.add_argument('--output', type=Path, default=ROOT / 'reports/review_sessions_pilot_preview.json')
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Use a new output filename to preserve previous results')
    with tempfile.TemporaryDirectory(prefix='spacedeletor-review-pilot-') as temporary:
        report = pilot(Path(temporary), cloud=args.cloud, max_cloud_calls=args.max_cloud_calls,
                       selected=(args.case,) if args.case else SELECTED)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({k: v for k, v in report.items() if k not in {'cases', 'source_sha256', 'transport_receipts'}}, indent=2))
    raise SystemExit(1 if report['status'] == 'LIVE_PILOT_FAILED' else 0)
