"""Observe the actual plan executor using an inert recycler and an owned fixture."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.workspace.scanner import inspect_candidate
from app.workspace.service import WorkspaceService


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Use a new output name; preserve previous observations')
    with tempfile.TemporaryDirectory(prefix='plan-content-', dir=ROOT / '.runtime') as temporary:
        base = Path(temporary).resolve()
        assert base.is_relative_to((ROOT / '.runtime').resolve())
        project = base / 'project';project.mkdir()
        (project / 'pyproject.toml').write_text('[project]\nname="plan-content-fixture"')
        cache = project / '.pytest_cache';cache.mkdir()
        (cache / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55')
        data = cache / 'cache-data';data.write_bytes(b'original')
        calls = []
        service = WorkspaceService(base / 'ledger.sqlite', lambda _: calls.append('INERT_RECYCLER_CALLED'))
        try:
            scan = service.scan(project)
            candidate = scan['candidates'][0]
            plan = service.create_plan(scan['id'], [candidate['candidate_id']])
            approval = service.approve(plan['id'], True)
            info = data.stat()
            data.write_bytes(b'modified')
            os.utime(data, ns=(info.st_atime_ns, info.st_mtime_ns))
            live = inspect_candidate(project, cache)
            result = service.execute(plan['id'], approval['approval_token'])
            report = {'origin': 'Actual WorkspaceService executor; artificial files; inert recycler never moves files',
                'metadata_fingerprint_unchanged': candidate['fingerprint'] == live['fingerprint'],
                'plan_item_has_content_binding': bool(plan['items'][0].get('content_binding')),
                'item_status': result['items'][0]['status'], 'inert_recycler_calls': len(calls),
                'cache_preserved': cache.is_dir() and data.read_bytes() == b'modified',
                'real_os_recycle_operations': 0, 'provider_requests': 0,
                'source_sha256': {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in (
                    'scripts/check_plan_content_binding.py', 'app/workspace/service.py', 'app/workspace/scanner.py',
                    'app/workspace/plan_content.py') if (ROOT / name).exists()}}
        finally:
            service.close()
    args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
