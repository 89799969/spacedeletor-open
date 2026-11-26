"""Read-only HTTP contract for loopback authority, origin and session checks."""
import argparse
import hashlib
import json
from pathlib import Path
from urllib.parse import urlsplit

import httpx

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', default='http://127.0.0.1:1420')
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    url = urlsplit(args.base_url)
    if (url.scheme != 'http' or url.hostname not in {'127.0.0.1', 'localhost'}
            or url.username or url.password or url.query or url.fragment or url.path not in {'', '/'}):
        parser.error('Use an existing loopback application root URL')
    if args.output.exists():
        parser.error('Use a new report path')
    with httpx.Client(base_url=args.base_url.rstrip('/'), trust_env=False, timeout=5, follow_redirects=False) as client:
        session = client.get('/api/v1/workspace/session')
        session.raise_for_status()
        token = session.json()['session_token']
        headers = {'X-Workspace-Session': token}
        bad_session = client.get('/api/v1/workspace/session', headers={'Host': 'untrusted.invalid'})
        bad_session_data = bad_session.json() if bad_session.headers.get('content-type', '').startswith('application/json') else {}
        statuses = {
            'trusted_session': session.status_code,
            'untrusted_host_session': bad_session.status_code,
            'untrusted_host_authenticated_read': client.get('/api/v1/workspace/plans', headers=headers | {'Host': 'untrusted.invalid'}).status_code,
            'untrusted_host_allowed_origin': client.get('/api/v1/workspace/session', headers={'Host': 'untrusted.invalid', 'Origin': 'http://127.0.0.1:1420'}).status_code,
            'trusted_host_untrusted_origin': client.get('/api/v1/workspace/session', headers={'Origin': 'https://untrusted.invalid'}).status_code,
            'trusted_host_missing_session': client.get('/api/v1/workspace/plans').status_code,
            'trusted_authenticated_read': client.get('/api/v1/workspace/plans', headers=headers).status_code}
    expected = {'trusted_session': 200, 'untrusted_host_session': 400,
        'untrusted_host_authenticated_read': 400, 'untrusted_host_allowed_origin': 400,
        'trusted_host_untrusted_origin': 403, 'trusted_host_missing_session': 403,
        'trusted_authenticated_read': 200}
    checks = {name: value == expected[name] for name, value in statuses.items()}
    checks['untrusted_host_receives_no_session_token'] = 'session_token' not in bad_session_data
    report = {'status': 'PASSED' if all(checks.values()) else 'FAILED', 'checks': checks,
        'http_statuses': statuses, 'expected_http_statuses': expected,
        'untrusted_host_session_token_field_present': 'session_token' in bad_session_data,
        'http_requests': 7, 'http_methods': ['GET'], 'provider_requests': 0,
        'source_sha256': {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in
            ['app/main.py', 'app/workspace/api.py', 'scripts/check_local_http_authority.py']},
        'scope': 'Explicit HTTP Host/Origin/header matrix on an existing loopback app. No DNS/browser exploit, new scan, plan, execution or provider request. Response bodies and session credentials are not saved.'}
    args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({'status': report['status'], 'statuses': statuses,
                      'untrusted_host_token_field_present': report['untrusted_host_session_token_field_present']}))
    return 0 if report['status'] == 'PASSED' else 1


if __name__ == '__main__':
    raise SystemExit(main())
