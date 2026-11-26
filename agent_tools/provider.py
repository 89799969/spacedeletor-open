"""Shared bounded DeepSeek turn; persistence callback precedes every request."""
import json
from urllib.parse import urlsplit

from agent_tools.assistant import AssistantFailure


def validated_config(base, key, model):
    url = urlsplit(base)
    if (url.scheme != 'https' or url.hostname != 'api.deepseek.com' or url.port not in (None, 443)
            or url.username or url.password or url.query or url.fragment or url.path.rstrip('/') not in ('', '/v1')
            or model != 'deepseek-flash' or not key or key == 'your_api_key_here'):
        raise AssistantFailure('DEEPSEEK_NOT_CONFIGURED')
    return {'base': base, 'key': key, 'model': model}


class DeepSeekTurn:
    def __init__(self, http, config, report, save):
        self.http, self.config, self.report, self.save = http, config, report, save

    async def __call__(self, messages, tools):
        request = {'attempt': len(self.report['requests']) + 1, 'status': 'IN_FLIGHT', 'usage': None,
                   'tool_mode': 'AUTO' if tools else 'FINAL_ONLY'}
        self.report['requests'].append(request)
        try:
            self.save(self.report)
        except BaseException:
            request['status'] = 'NOT_SENT'
            raise
        try:
            body = {'model': self.config['model'], 'thinking': {'type': 'disabled'}, 'temperature': 0,
                    'max_tokens': 700, 'messages': messages}
            if tools:
                body.update(tools=tools, tool_choice='auto')
            async with self.http.stream('POST', self.config['base'].rstrip('/') + '/chat/completions',
                    headers={'Authorization': 'Bearer ' + self.config['key']},
                    json=body) as response:
                request['http_status'] = response.status_code
                response.raise_for_status()
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(content) + len(chunk) > 131072:
                        raise AssistantFailure('PROVIDER_RESPONSE_TOO_LARGE')
                    content.extend(chunk)
            value = json.loads(content)
            choice = value['choices'][0]
            raw = choice['message']
            assistant = {k: raw[k] for k in ('role', 'content', 'tool_calls') if k in raw}
            request.update(status='RESPONSE_RECEIVED', usage=value.get('usage'),
                           finish_reason=choice.get('finish_reason'), assistant=assistant)
            self.save(self.report)
            if choice.get('finish_reason') == 'length':
                raise AssistantFailure('MODEL_OUTPUT_TRUNCATED')
            return assistant
        except BaseException:
            if request['status'] == 'IN_FLIGHT':
                request['status'] = 'FAILED_OR_UNKNOWN'
            self.save(self.report)
            raise


def usage_totals(report):
    totals = [r.get('usage', {}).get('total_tokens') if isinstance(r.get('usage'), dict) else None
              for r in report.get('requests', []) if r.get('status') != 'NOT_SENT']
    known = sum(t for t in totals if type(t) is int and t >= 0)
    total = sum(totals) if all(type(t) is int and t >= 0 for t in totals) else None
    return known, total
