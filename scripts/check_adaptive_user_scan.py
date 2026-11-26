"""Read-only HTTP regression of a previously selected workspace; never creates plans."""
import json
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[1]


def main():
    baseline = json.loads((ROOT / 'reports/adaptive_scan_previous_user_failure_20261020.json').read_text())
    database = (ROOT / '.runtime/user/workspace.sqlite').resolve()
    with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True) as connection:
        row = connection.execute("SELECT data FROM documents WHERE id=? AND kind='scan_job'",
                                 (baseline['job_id'],)).fetchone()
        selected_root = json.loads(row[0])['root']
    with httpx.Client(base_url='http://127.0.0.1:1420', trust_env=False, timeout=15) as client:
        runtime = client.get('/api/v1/runtime').json()
        assert runtime['cloud_configured'], 'Configured provider was not loaded'
        token = client.get('/api/v1/workspace/session').json()['session_token']
        client.headers['X-Workspace-Session'] = token
        response = client.post('/api/v1/workspace/scans', json={
            'root_path': selected_root, 'request_id': str(uuid4())})
        response.raise_for_status()
        job_id = response.json()['id']
        started = time.monotonic()
        while True:
            response = client.get('/api/v1/workspace/scans/' + job_id)
            response.raise_for_status()
            job = response.json()
            if job['status'] not in {'QUEUED', 'RUNNING', 'CANCELLING'}:
                break
            if time.monotonic() - started > 180:
                raise TimeoutError('Observation timed out; job ID: ' + job_id)
            time.sleep(1)
        assert job['status'] == 'COMPLETED', job.get('error')
        response = client.get('/api/v1/workspace/scans/' + job_id + '/result')
        response.raise_for_status()
        result = response.json()
        coverage = result['coverage']
        assert result['scanned_entries'] <= coverage['entry_budget']
        assert coverage['entries_enumerated'] <= coverage['entry_budget']
        assert all(not c['eligible'] for c in result['candidates'] if not c['size_exact'])
        report = {'status': 'PASSED_READ_ONLY', 'root_label': baseline['root_label'],
                  'job_id': job_id, 'result_id': result['id'], 'job_status': job['status'],
                  'coverage': coverage, 'entries_checked': result['scanned_entries'],
                  'candidate_count': len(result['candidates']),
                  'eligible_candidates': sum(c['eligible'] for c in result['candidates']),
                  'elapsed_seconds': round(time.monotonic() - started, 3),
                  'runtime': runtime, 'plans_created': 0, 'model_requests': 0,
                  'scope': 'Previously selected real workspace; no file content saved or cleanup. '
                           'Historical failure is not a controlled performance benchmark.'}
        (ROOT / 'reports/adaptive_scan_user_acceptance_20261020.json').write_text(
            json.dumps(report, indent=2), encoding='utf-8')
        print(json.dumps(report), flush=True)


if __name__ == '__main__':
    main()
