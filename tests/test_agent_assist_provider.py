"""Actual worker persistence and HTTP handling with provider/SDK doubles."""
import asyncio
import json
from types import SimpleNamespace as NS
import sys

import httpx
import pytest

import agent_assist
from agent_tools.assistant import ALLOWED


@pytest.mark.parametrize('scenario', ['http_402', 'lost_response', 'missing_usage'])
def test_provider_attempt_is_saved_before_send_and_never_retried(tmp_path, monkeypatch, scenario, capsys):
    path = tmp_path / 'trace.json'
    path.write_text(json.dumps({'status': 'CREATED', 'requests': []}), encoding='utf-8')
    secret = 'artificial-private-provider-key'
    for name, value in {'BASE': 'https://api.deepseek.com', 'KEY': secret, 'MODEL': 'deepseek-flash'}.items():
        monkeypatch.setenv('SPACEDELETOR_ASSIST_' + name, value)
    monkeypatch.setenv('DEEPSEEK_API_KEY', secret)
    attempts = []

    def handler(request):
        saved = json.loads(path.read_text(encoding='utf-8'))
        assert saved['requests'][-1]['status'] == 'IN_FLIGHT'
        assert saved['requests'][-1]['usage'] is None
        assert request.headers['authorization'] == 'Bearer ' + secret
        attempts.append(request)
        if scenario == 'http_402':
            return httpx.Response(402, json={'error': {'message': 'artificial billing error'}})
        if scenario == 'lost_response':
            raise httpx.ReadTimeout('Artificial lost response', request=request)
        return httpx.Response(200, json={'choices': [{'finish_reason': 'stop', 'message': {
            'role': 'assistant', 'content': '{"scan_id":"unobserved"}'}}]})

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: original(**kwargs,
                        transport=httpx.MockTransport(handler)))

    class Client:
        def __init__(self, _parameters):
            assert 'DEEPSEEK_API_KEY' not in __import__('os').environ

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def list_tools(self):
            return NS(tools=[NS(name=name, description='', input_schema={'type': 'object', 'properties': {}})
                             for name in ALLOWED])

        async def call_tool(self, *_args):
            pytest.fail('Unexpected tool call')

    monkeypatch.setitem(sys.modules, 'mcp', NS(Client=Client, StdioServerParameters=lambda **kw: kw))
    code = asyncio.run(agent_assist.worker(NS(output=path, workspace='artificial-workspace',
        backend_url='http://127.0.0.1:1/api/v1/workspace', task='Inspect caches', max_cloud_calls=6)))
    observed = json.loads(path.read_text(encoding='utf-8'))
    assert code == 1 and observed['status'] == 'INCOMPLETE'
    assert len(attempts) == len(observed['requests']) == 1
    assert observed['total_tokens'] is None and observed['known_total_tokens'] == 0
    assert observed['requests'][0]['status'] == ('RESPONSE_RECEIVED' if scenario == 'missing_usage' else 'FAILED_OR_UNKNOWN')
    if scenario == 'http_402':
        assert observed['requests'][0]['http_status'] == 402
    assert secret not in path.read_text(encoding='utf-8')
    assert secret not in capsys.readouterr().out
