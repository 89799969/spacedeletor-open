"""Host/origin/session boundaries; in-process HTTP only, no user ledger."""
import pytest
from fastapi.testclient import TestClient

from app.main import app
import app.workspace.api as api


@pytest.mark.parametrize('host', ['untrusted.invalid', 'localhost.untrusted.invalid',
    '127.0.0.1.untrusted.invalid', 'www.localhost', 'localhost@untrusted.invalid', '', '127.0.0.1:invalid'])
def test_untrusted_authority_cannot_get_session_or_reach_workspace_dependencies(host):
    app.dependency_overrides[api.get_service] = lambda: pytest.fail('Rejected host reached workspace service')
    try:
        with TestClient(app, base_url='http://127.0.0.1') as client:
            for method, route in [('GET', '/api/v1/workspace/session'), ('GET', '/api/v1/workspace/plans'),
                                  ('POST', '/api/v1/workspace/plans'), ('GET', '/health')]:
                response = client.request(method, route, headers={'Host': host,
                    'X-Workspace-Session': api.SESSION_TOKEN, 'Origin': 'http://127.0.0.1:1420'})
                assert response.status_code == 400
                assert 'session_token' not in response.text
                assert 'location' not in response.headers
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize('host', ['127.0.0.1', 'localhost', 'localhost:1420', '127.0.0.1:49152', 'LOCALHOST', 'LoCaLhOsT:1420', 'LOCALHOST:49152'])
def test_expected_loopback_hostnames_keep_dynamic_ports_and_origin_session_guards(host):
    app.dependency_overrides[api.get_service] = lambda: pytest.fail('Unauthorized request reached workspace service')
    try:
        with TestClient(app, base_url='http://127.0.0.1') as client:
            assert client.get('/health', headers={'Host': host}).status_code == 200
            assert client.get('/api/v1/workspace/session', headers={'Host': host}).status_code == 200
            assert client.get('/api/v1/workspace/session', headers={'Host': host, 'Origin': 'https://untrusted.invalid'}).status_code == 403
            assert client.get('/api/v1/workspace/plans', headers={'Host': host}).status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_authority_check_precedes_cors_preflight():
    with TestClient(app, base_url='http://127.0.0.1') as client:
        headers = {'Origin': 'http://localhost:1420', 'Access-Control-Request-Method': 'GET',
                   'Access-Control-Request-Headers': 'X-Workspace-Session'}
        assert client.options('/api/v1/workspace/session', headers=headers).status_code == 200
        response = client.options('/api/v1/workspace/session', headers=headers | {'Host': 'untrusted.invalid'})
        assert response.status_code == 400 and 'access-control-allow-origin' not in response.headers
