"""One opt-in real repository task on the existing application; never replay POST."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
ACTIVE = {'QUEUED', 'RUNNING', 'CANCELLING'}
SPEC = 'evals/repository_readonly_v1.json'


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')


def digest(value):
    return hashlib.sha256(value).hexdigest()


def ledger():
    # Read the running service's ledger, never construct another service owner.
    uri = 'file:' + (ROOT / '.runtime/user/workspace.sqlite').as_posix() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        return {id: json.loads(data) for id, data in conn.execute('SELECT id,data FROM documents')}


def tracked_hashes():
    names = subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT).decode('utf-8').split('\0')
    return {name: digest((ROOT / name).read_bytes()) for name in names if name}


def main():
    import httpx
    from scripts.audit_assistant_trace import audit
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cloud', action='store_true')
    parser.add_argument('--observe', action='store_true', help='GET the saved request only; never submit')
    parser.add_argument('--run-dir', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    spec_bytes = (ROOT / SPEC).read_bytes()
    spec = json.loads(spec_bytes)
    if args.output.exists():
        parser.error('Use a new public report path')
    if not args.run_dir.resolve().is_relative_to((ROOT / '.runtime').resolve()):
        parser.error('Private run directory must be under .runtime')
    if not args.observe and not args.cloud:
        parser.error('Explicit --cloud required for one paid task')
    if not args.observe:
        committed = subprocess.check_output(['git', 'show', 'HEAD:' + SPEC], cwd=ROOT)
        if committed != spec_bytes:
            parser.error('Freeze the task in Git before submitting')
        args.run_dir.mkdir(parents=True, exist_ok=False)
    identity_path = args.run_dir / 'identity.json'
    with httpx.Client(base_url='http://127.0.0.1:1420/', trust_env=False, timeout=10) as http:
        runtime = http.get('api/v1/runtime'); runtime.raise_for_status()
        runtime = runtime.json()
        assert runtime['application'] == 'spacedeletor-user' and runtime['model'] == 'deepseek-flash'
        session = http.get('api/v1/workspace/session'); session.raise_for_status()
        session = session.json()
        headers = {'X-Workspace-Session': session['session_token']}
        endpoint = 'api/v1/workspace/assistant-jobs/'
        if args.observe:
            identity = json.loads(identity_path.read_text(encoding='utf-8'))
            assert identity['spec_sha256'] == digest(spec_bytes)
        else:
            assert session['capabilities']['assistant_cloud'] is True
            before = ledger()
            assert not any(doc.get('status') in ACTIVE for doc in before.values())
            write(args.run_dir / 'before.json', before)
            write(args.run_dir / 'tracked_before.json', tracked_hashes())
            request_id = str(uuid4())
            identity = {'request_id': request_id, 'job_id': 'assistant_' + request_id.replace('-', ''),
                        'spec_sha256': digest(spec_bytes), 'runtime_pid': runtime['pid'],
                        'source_version': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT).decode().strip(),
                        'submitted_at': time.time(), 'submission_state': 'INTENT_SAVED'}
            write(identity_path, identity)  # durable identity precedes the only POST
            try:
                response = http.post(endpoint.rstrip('/'), headers=headers,
                    json={'request_id': request_id, 'root_path': str(ROOT), 'task': spec['task'], 'use_cloud': True})
                identity.update(submission_http_status=response.status_code, submission_state='RESPONSE_RECEIVED')
                write(identity_path, identity)
                response.raise_for_status()
                assert response.json()['id'] == identity['job_id']
            except Exception as exc:
                identity['submission_observation_error'] = type(exc).__name__
                write(identity_path, identity)
                print('Submission uncertain or rejected; use --observe with the same run directory. No retry performed.')
                return 2
        deadline = time.monotonic() + 195
        while True:
            response = http.get(endpoint + identity['job_id'], headers=headers)
            response.raise_for_status()
            job = response.json()
            write(args.run_dir / 'job.json', job)
            if job['status'] not in ACTIVE:
                break
            if time.monotonic() >= deadline:
                print(json.dumps({'status': job['status'], 'observation': 'Use --observe; same request, no replay'}))
                return 2
            time.sleep(.5)
        history = http.get(endpoint.rstrip('/'), headers=headers, params={'root_path': str(ROOT), 'limit': 20})
        history.raise_for_status()
        write(args.run_dir / 'history.json', history.json())
    after = ledger()
    before = json.loads((args.run_dir / 'before.json').read_text(encoding='utf-8'))
    trace = after[identity['job_id']]['_trace']
    write(args.run_dir / 'trace.json', trace)  # actual paths and provider bodies stay private
    result = job.get('result') or {}
    scan = after.get(result.get('scan_id'), {})
    candidates = scan.get('candidates', [])
    final = result.get('candidates', [])
    positive = set(spec['required_positive_kinds'])
    retained = set(spec['required_retained_kinds_if_present']) & {c['kind'] for c in candidates}
    raw_audit = audit(trace) if job['status'] == 'COMPLETED' else {'status': 'NOT_APPLICABLE_NO_FINAL'}
    scans = [doc for id, doc in after.items() if id not in before and doc.get('kind') == 'scan']
    checks = {
        'assistant_completed': job['status'] == 'COMPLETED',
        'actual_repository_snapshot': scan.get('root') == str(ROOT),
        'positive_cache_returned': any(c.get('kind') in positive and c.get('size_exact') is True and c.get('eligible') is True for c in final),
        'retained_build_kinds_discovered': bool(retained),
        'retained_build_kinds_returned': retained <= {c.get('kind') for c in final if c.get('eligible') is False},
        'no_incomplete_eligible': all(c.get('size_exact') is True or c.get('eligible') is False for c in final),
        'raw_trace_consistent': raw_audit['status'] == 'PASSED',
        'scan_entry_budgets_respected': bool(scans) and all(s['coverage']['entries_enumerated'] <= s['coverage']['entry_budget'] and s['scanned_entries'] <= s['coverage']['entry_budget'] for s in scans),
        'scan_evidence_budgets_respected': bool(scans) and all(s['coverage']['evidence_bytes_read'] <= s['coverage']['evidence_byte_budget'] for s in scans),
        'existing_documents_unchanged': all(after.get(id) == doc for id, doc in before.items()),
        'no_new_plans_or_executions': all(doc.get('kind') in {'assistant_job', 'scan_job', 'scan', 'evidence_review'} for id, doc in after.items() if id not in before),
        'tracked_files_unchanged': tracked_hashes() == json.loads((args.run_dir / 'tracked_before.json').read_text(encoding='utf-8')),
        'execution_not_authorized': job.get('execution_authorization') is False,
        'request_budget_respected': job['request_count'] <= spec['maximum_provider_requests'],
        'history_contains_original_task': any(row.get('id') == identity['job_id'] for row in history.json()['jobs'])}
    report = {'status': 'PASSED' if all(checks.values()) else 'FAILED', 'checks': checks,
        'source_version': identity['source_version'], 'spec_sha256': digest(spec_bytes),
        'job_status': job['status'], 'failure_code': job.get('failure_code'),
        'provider_requests': job['request_count'], 'known_total_tokens': job['known_total_tokens'],
        'total_tokens': job['total_tokens'], 'requests': job['requests'], 'raw_trace_audit': raw_audit,
        'request_tool_modes': [r.get('tool_mode') for r in trace.get('requests', [])],
        'final_validation_feedback': trace.get('final_feedback', []),
        'local_scan_rounds': len(scans), 'snapshot_candidate_count': len(candidates),
        'retained_build_kinds': sorted(retained),
        'returned_facts': [{k: c.get(k) for k in ('kind', 'size_exact', 'eligible')} for c in final],
        'coverage': result.get('coverage'), 'scan_coverage': [s['coverage'] | {'entries_checked': s['scanned_entries']} for s in scans],
        'raw_trace_sha256': digest((args.run_dir / 'trace.json').read_bytes()),
        'raw_trace_public': False, 'existing_document_count': len(before),
        'private_evidence': 'Raw trace, paths, request identity, before/after source hashes and job projection remain in ignored .runtime; no public reproduction of real file contents.',
        'scope': spec['scope']}
    write(args.output, report)
    print(json.dumps({'status': report['status'], 'requests': job['request_count'], 'tokens': job['total_tokens'],
                      'failed_checks': [k for k, v in checks.items() if not v]}))
    return 0 if report['status'] == 'PASSED' else 1


if __name__ == '__main__':
    raise SystemExit(main())
