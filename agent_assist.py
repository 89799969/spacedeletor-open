"""Run the optional DeepSeek assistant against an already running local backend."""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))


def save(path, value):
    partial = path.with_suffix(path.suffix + '.partial')
    partial.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    partial.replace(path)


async def worker(args):
    import httpx
    from mcp import Client, StdioServerParameters
    from agent_tools.assistant import AssistantFailure, Limits, run_agent

    config = {name: os.environ.pop('SPACEDELETOR_ASSIST_' + name.upper())
              for name in ('base', 'key', 'model')}
    for name in list(os.environ):
        if name.endswith('API_KEY'):
            os.environ.pop(name)
    report = json.loads(args.output.read_text(encoding='utf-8'))
    report['provider'] = {'model': config['model'], 'thinking': 'disabled', 'max_output_tokens': 700}
    report['source_sha256'] = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
        for name in ('agent_assist.py', 'agent_tools/assistant.py', 'agent_tools/bridge.py', 'agent_tools/mcp_server.py')}
    deadline = asyncio.get_running_loop().time() + 180
    async with httpx.AsyncClient(timeout=25, trust_env=False, follow_redirects=False) as http:
        from agent_tools.provider import DeepSeekTurn
        complete = DeepSeekTurn(http, config, report, lambda value: save(args.output, value))

        parameters = StdioServerParameters(command=sys.executable,
            args=[str(ROOT / 'agent_entry.py'), '--backend-url', args.backend_url, '--workspace', args.workspace])
        try:
            async with asyncio.timeout_at(deadline):
                async with Client(parameters) as client:
                    await run_agent(client, complete, args.task, report, lambda value: save(args.output, value),
                                    limits=Limits(requests=args.max_cloud_calls))
        except BaseException as exc:
            def reason(error):
                if isinstance(error, AssistantFailure):
                    return str(error)
                for child in getattr(error, 'exceptions', ()):
                    found = reason(child)
                    if found != 'RUNTIME_OR_PROVIDER_FAILURE':
                        return found
                return 'RUNTIME_OR_PROVIDER_FAILURE'
            report.update(status='INCOMPLETE', failure=reason(exc), error_type=type(exc).__name__)
    totals = [r.get('usage', {}).get('total_tokens') if isinstance(r.get('usage'), dict) else None
              for r in report['requests']]
    report['known_total_tokens'] = sum(t for t in totals if type(t) is int and t >= 0)
    report['total_tokens'] = sum(totals) if all(type(t) is int and t >= 0 for t in totals) else None
    save(args.output, report)
    print(json.dumps({k: report.get(k) for k in ('status', 'failure', 'total_tokens', 'verified_result')},
                     ensure_ascii=False, indent=2))
    return 0 if report['status'] == 'VERIFIED_OBSERVED_CLAIMS' else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', required=True)
    parser.add_argument('--task', required=True)
    parser.add_argument('--backend-url', default='http://127.0.0.1:1420/api/v1/workspace')
    parser.add_argument('--cloud', action='store_true', help='Permit bounded DeepSeek requests; sends task and relative candidate metadata')
    parser.add_argument('--output', type=Path, required=True, help='New private trace filename; existing files are never resumed or overwritten')
    parser.add_argument('--max-cloud-calls', type=int, default=6)
    parser.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.output = args.output.resolve()
    if args.worker:
        return asyncio.run(worker(args))
    if not args.cloud or not 1 <= args.max_cloud_calls <= 8 or not 1 <= len(args.task.strip()) <= 2000:
        parser.error('Require --cloud, 1..8 requests and a task of 1..2000 characters')
    from agent_tools.bridge import WorkspaceBridge
    # Validate the local scope/address without contacting either backend or provider.
    bridge = WorkspaceBridge(args.backend_url, args.workspace)
    bridge.close()
    from app.workspace.triage import llm_configuration
    base, key, model = llm_configuration()
    url = urlsplit(base)
    if (url.scheme != 'https' or url.hostname != 'api.deepseek.com' or url.port not in (None, 443)
            or url.username or url.password or url.query or url.fragment or url.path.rstrip('/') not in ('', '/v1')
            or model != 'deepseek-flash' or not key or key == 'your_api_key_here'):
        parser.error('Require the configured official DeepSeek Flash endpoint and key; nothing sent')
    python = ROOT / '.venv-agent/Scripts/python.exe'
    if not python.is_file():
        parser.error('Install the optional agent environment described in docs/AGENT_TOOLS.md')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    initial = {'status': 'CREATED', 'recorded_at_utc': datetime.now(timezone.utc).isoformat(),
               'origin': 'bounded_assistant_from_blank_history', 'requests': [],
               'execution_authorization': False, 'known_total_tokens': 0, 'total_tokens': None}
    with args.output.open('x', encoding='utf-8') as output:
        output.write(json.dumps(initial, indent=2))
    env = dict(os.environ)
    for name, value in {'base': base, 'key': key, 'model': model}.items():
        env['SPACEDELETOR_ASSIST_' + name.upper()] = value
    command = [str(python), '-B', str(Path(__file__).resolve()), '--worker', '--cloud',
               '--workspace', args.workspace, '--task', args.task, '--backend-url', args.backend_url,
               '--output', str(args.output), '--max-cloud-calls', str(args.max_cloud_calls)]
    return subprocess.run(command, env=env).returncode


if __name__ == '__main__':
    raise SystemExit(main())
