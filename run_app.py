"""Run the built local application without Node, Rust, or demo fixtures."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import webbrowser

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))


def existing_app(port):
    import httpx
    try:
        with httpx.Client(trust_env=False, timeout=2) as client:
            response = client.get(f'http://127.0.0.1:{port}/api/v1/runtime')
            response.raise_for_status()
            value = response.json()
            return value if value.get('application') == 'spacedeletor-user' else None
    except (httpx.HTTPError, ValueError):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=1420)
    parser.add_argument('--data-dir', type=Path, default=ROOT / '.runtime/user')
    parser.add_argument('--no-browser', action='store_true')
    parser.add_argument('--stop', action='store_true')
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error('Port must be between 0 and 65535')
    url = f'http://127.0.0.1:{args.port}'
    current = existing_app(args.port) if args.port else None
    if args.stop:
        if not current:
            print('SpaceDeletor is not running on this port.')
            return 0
        import httpx
        with httpx.Client(trust_env=False, timeout=5) as client:
            token = client.get(url + '/api/v1/workspace/session').json()['session_token']
            response = client.post(url + '/api/v1/runtime/shutdown', headers={'X-Workspace-Session': token})
            response.raise_for_status()
        print('SpaceDeletor is stopping; in-flight operations will drain.')
        return 0
    if current:
        if not args.no_browser:
            webbrowser.open(url + '/')
        print(json.dumps({'url': url + '/', 'reused_existing_app': True}))
        return 0
    dist = ROOT / 'frontend/dist'
    if not (dist / 'index.html').is_file():
        parser.error('Built frontend missing. Run npm.cmd ci and npm.cmd run build in frontend first.')
    # Load the local user configuration before importing provider settings.
    from dotenv import load_dotenv
    load_dotenv(ROOT / '.env', override=False)
    from app.workspace.triage import llm_configuration
    _base, key, model = llm_configuration()
    # The model is called only after the user chooses cloud explanation.
    os.environ.setdefault('SPACEDELETOR_ENABLE_CLOUD', '1' if key and key != 'your_api_key_here' else '0')
    data = args.data_dir.resolve()
    data.mkdir(parents=True, exist_ok=True)
    os.environ['SPACEDELETOR_DATA_DIR'] = str(data)
    from app.desktop import own_data_directory
    from app.main import app
    from app.workspace.api import ALLOWED_ORIGINS, guard
    from fastapi import Depends
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles
    import uvicorn

    info = {'application': 'spacedeletor-user', 'version': '0.2.0', 'pid': os.getpid(),
            'model': model, 'cloud_configured': bool(key and key != 'your_api_key_here')}
    app.mount('/assets', StaticFiles(directory=dist / 'assets'), name='product-assets')

    @app.get('/', include_in_schema=False)
    def index():
        return FileResponse(dist / 'index.html')

    @app.get('/api/v1/runtime', include_in_schema=False)
    def runtime_info():
        return info

    @app.post('/api/v1/runtime/shutdown', dependencies=[Depends(guard)], include_in_schema=False)
    def shutdown():
        server.should_exit = True
        return {'status': 'stopping'}

    class UserServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets)
            if self.started:
                actual_port = self.servers[0].sockets[0].getsockname()[1]
                actual_url = f'http://127.0.0.1:{actual_port}'
                ALLOWED_ORIGINS.add(actual_url)
                print(json.dumps({'url': actual_url + '/', **info}), flush=True)
                if not args.no_browser:
                    webbrowser.open(actual_url + '/')

    with own_data_directory(data):
        server = UserServer(uvicorn.Config(app, host='127.0.0.1', port=args.port,
                                           access_log=False, log_level='warning'))
        server.run()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
