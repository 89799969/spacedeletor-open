"""Discover this adapter with a real Codex host, without a thread or model turn."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
EXPECTED = {'scan_workspace', 'start_scan', 'continue_scan', 'refine_candidate', 'get_scan_status',
            'list_candidates', 'inspect_candidate', 'draft_cleanup_plan'}


@contextmanager
def owned_probe_directory(output):
    folder = Path(tempfile.mkdtemp(prefix='codex-discovery-', dir=ROOT / '.runtime')).resolve()
    assert folder.is_relative_to((ROOT / '.runtime').resolve())
    try:
        yield str(folder)
    finally:
        removed = False
        for attempt in range(5):
            try:
                # Native subprocess resources may release just after wait().
                # Never target a directory outside this probe's owned root.
                if folder.exists():
                    shutil.rmtree(folder)
                removed = True
                break
            except PermissionError:
                if attempt < 4:
                    time.sleep(.25)
        if output.exists():
            report = json.loads(output.read_text(encoding='utf-8'))
            report['checks']['temporary_directory_removed'] = removed
            report['cleanup_attempts'] = attempt + 1
            if not removed:
                report['status'] = 'FAILED_CLEANUP'
            output.write_text(json.dumps(report, indent=2), encoding='utf-8')
            print(json.dumps(report, indent=2))
        if not removed:
            raise RuntimeError('Owned probe directory is still busy; preserved for inspection')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--codex', default=shutil.which('codex.exe') or shutil.which('codex'))
    parser.add_argument('--output', type=Path, default=ROOT / 'reports/codex_discovery_20261020.json')
    args = parser.parse_args()
    if not args.codex or args.output.exists():
        parser.error('Require an installed Codex executable and a new report filename')
    with owned_probe_directory(args.output) as temporary:
        folder = Path(temporary).resolve()
        assert folder.is_relative_to((ROOT / '.runtime').resolve())
        home, project = folder / 'host', folder / 'project'
        home.mkdir()
        project.mkdir()
        # No credentials, external provider, global configuration or real workspace.
        config = ('model = "deepseek-flash"\nmodel_provider = "local_probe"\n'
            '[model_providers.local_probe]\nname = "Protocol probe only"\n'
            'base_url = "http://127.0.0.1:9/v1"\nwire_api = "responses"\nrequires_openai_auth = false\n'
            '[analytics]\nenabled = false\n'
            '[mcp_servers.spacedeletor]\n'
            f'command = {json.dumps(str(ROOT / ".venv-agent/Scripts/python.exe"))}\n'
            f'args = {json.dumps([str(ROOT / "agent_entry.py"), "--backend-url", "http://127.0.0.1:9/api/v1/workspace", "--workspace", str(project)])}\n'
            'startup_timeout_sec = 20\n')
        (home / 'config.toml').write_text(config, encoding='utf-8')
        env = {name: os.environ[name] for name in ('PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP',
               'COMSPEC', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'PATHEXT') if name in os.environ}
        env['CODEX_HOME'] = str(home)
        version = subprocess.run([args.codex, '--version'], env=env, capture_output=True,
                                 text=True, timeout=10).stdout.strip()
        process = subprocess.Popen([args.codex, 'app-server', '--listen', 'stdio://'], env=env,
            cwd=project, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding='utf-8', creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        incoming, errors = queue.Queue(), []
        def read_stdout():
            for line in process.stdout:
                incoming.put(json.loads(line))
            incoming.put(None)
        def read_stderr():
            for line in process.stderr:
                if len(errors) < 100:
                    errors.append(line)
        threading.Thread(target=read_stdout, daemon=True).start()
        threading.Thread(target=read_stderr, daemon=True).start()
        methods, notifications = [], []
        def request(method, params, timeout=30):
            if method not in {'initialize', 'mcpServerStatus/list'}:
                raise ValueError('This probe must never create a thread, call a tool or start a model turn')
            request_id = len(methods) + 1
            methods.append(method)
            process.stdin.write(json.dumps({'id': request_id, 'method': method, 'params': params}) + '\n')
            process.stdin.flush()
            deadline = time.monotonic() + timeout
            while True:
                message = incoming.get(timeout=max(.01, deadline - time.monotonic()))
                if message is None:
                    raise RuntimeError('Host exited before responding')
                if message.get('id') == request_id:
                    return message
                if 'method' in message:
                    notifications.append(message['method'])
        failure = None
        result = {}
        try:
            initialized = request('initialize', {'clientInfo': {'name': 'spacedeletor_compatibility_probe',
                'version': '0.1.0'}, 'capabilities': {'experimentalApi': True}})
            if 'error' in initialized:
                raise RuntimeError('Host initialization was rejected')
            process.stdin.write(json.dumps({'method': 'initialized', 'params': {}}) + '\n')
            process.stdin.flush()
            result = request('mcpServerStatus/list', {'serverName': 'spacedeletor', 'detail': 'toolsAndAuthOnly'})
        except (RuntimeError, queue.Empty) as exc:
            failure = type(exc).__name__
        finally:
            process.stdin.close()
            try:
                code = process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.terminate()
                code = process.wait(timeout=5)
        data = result.get('result', {}).get('data', [])
        server = next((s for s in data if s.get('name') == 'spacedeletor'), {})
        tools = server.get('tools', {})
        names = {t['name'] for t in tools.values()} if isinstance(tools, dict) else {t['name'] for t in tools}
        checks = {'host_initialized': 'initialize' in methods and failure is None,
                  'exact_four_tools_discovered': names == EXPECTED,
                  'no_threads_or_turns_created': methods == ['initialize', 'mcpServerStatus/list'],
                  'host_stopped_cleanly': code == 0}
        def redact(value):
            return str(value).replace(str(folder), '<PROBE>').replace(str(ROOT), '<WORKSPACE>').replace(str(Path.home()), '<USER>')
        report = {'recorded_at_utc': datetime.now(timezone.utc).isoformat(),
            'status': 'PASSED_DISCOVERY_ONLY' if all(checks.values()) else 'FAILED_DISCOVERY',
            'checks': checks, 'codex_version': version, 'host_binary_sha256': hashlib.sha256(Path(args.codex).read_bytes()).hexdigest(),
            'tools': sorted(names), 'server_info': server.get('serverInfo'),
            'connection_status': server.get('status'), 'methods_sent': methods,
            'model_turns_started': 0, 'tool_calls_requested': 0,
            'actual_codex_model_behavior': 'NOT_MEASURED', 'global_config_modified': False,
            'user_backend_or_ledger_accessed': False, 'failure_type': failure,
            'rpc_error': redact(result.get('error')) if 'error' in result else None,
            'stderr_present': bool(errors), 'notifications': sorted(set(notifications)),
            'source_sha256': {p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in
                ('agent_entry.py', 'agent_tools/bridge.py', 'agent_tools/mcp_server.py', 'scripts/check_codex_discovery.py')}}
        args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
        return 0 if report['status'] == 'PASSED_DISCOVERY_ONLY' else 1


if __name__ == '__main__':
    raise SystemExit(main())
