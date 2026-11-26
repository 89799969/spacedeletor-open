"""Actual request serialization with controlled HTTP; no provider calls."""
import asyncio
import json

import httpx
import pytest

from agent_tools.provider import DeepSeekTurn


@pytest.mark.parametrize('final_only', [False, True])
def test_final_only_omits_tools_instead_of_sending_empty_tool_catalog(final_only):
    report, saved, bodies = {'requests': []}, [], []
    tools = [] if final_only else [{'type': 'function', 'function': {'name': 'start_scan'}}]
    def handler(request):
        bodies.append(json.loads(request.content))
        assert saved == ['IN_FLIGHT']
        return httpx.Response(200, json={'usage': {'total_tokens': 11}, 'choices': [
            {'finish_reason': 'stop', 'message': {'role': 'assistant', 'content': '{}'}}]})
    async def invoke():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            turn = DeepSeekTurn(http, {'base': 'https://api.deepseek.com', 'key': 'artificial',
                'model': 'deepseek-flash'}, report, lambda trace: saved.append(trace['requests'][-1]['status']))
            await turn([{'role': 'user', 'content': 'Inspect'}], tools)
    asyncio.run(invoke())
    body = bodies[0]
    assert report['requests'][0]['tool_mode'] == ('FINAL_ONLY' if final_only else 'AUTO')
    assert saved == ['IN_FLIGHT', 'RESPONSE_RECEIVED']
    assert body['max_tokens'] == 700 and body['thinking'] == {'type': 'disabled'}
    if final_only:
        assert 'tools' not in body and 'tool_choice' not in body
    else:
        assert body['tools'] == tools and body['tool_choice'] == 'auto'
