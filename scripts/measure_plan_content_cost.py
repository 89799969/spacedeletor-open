"""Same immutable fixture, alternating preview cost; no recycle or model calls."""
import argparse
import hashlib
import json
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
import types

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.workspace.service import WorkspaceService


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Use a new output filename')
    previous = subprocess.check_output(['git', 'show', '54fbd48:app/workspace/service.py'])
    module = types.ModuleType('historical_preview_service')
    exec(compile(previous, 'historical-preview-service', 'exec'), module.__dict__)
    observations = {'metadata_only': [], 'content_bound': []}
    with tempfile.TemporaryDirectory(prefix='plan-cost-', dir=ROOT / '.runtime') as temporary:
        base = Path(temporary).resolve();assert base.is_relative_to((ROOT / '.runtime').resolve())
        project = base / 'project';project.mkdir()
        (project / 'pyproject.toml').write_text('[project]\nname="preview-cost"')
        cache = project / '.pytest_cache';cache.mkdir()
        (cache / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55')
        payload = cache / 'payload';payload.write_bytes(b'x' * (16 * 1024 ** 2))
        before = hashlib.sha256(payload.read_bytes()).hexdigest()
        services = {'metadata_only': module.WorkspaceService(base / 'old.sqlite'),
                    'content_bound': WorkspaceService(base / 'new.sqlite')}
        scans = {name: service.scan(project) for name, service in services.items()}
        try:
            def one(name):
                scan = scans[name]
                start = time.perf_counter()
                plan = services[name].create_plan(scan['id'], [scan['candidates'][0]['candidate_id']])
                elapsed = (time.perf_counter() - start) * 1000
                assert len(plan['items']) == 1 and plan['items'][0]['size_bytes'] == payload.stat().st_size + (cache / 'CACHEDIR.TAG').stat().st_size
                assert bool(plan['items'][0].get('content_binding')) == (name == 'content_bound')
                return elapsed
            for name in services:
                one(name)  # Warmup outside timed observations.
            for index in range(4):
                for name in (('metadata_only', 'content_bound') if index % 2 == 0 else ('content_bound', 'metadata_only')):
                    observations[name].append(one(name))
            assert hashlib.sha256(payload.read_bytes()).hexdigest() == before
        finally:
            for service in services.values():
                service.close()
    report = {'origin': '16 MiB immutable artificial cache; four alternating rounds after one warmup each',
              'before_commit': '54fbd48', 'before_service_sha256': hashlib.sha256(previous).hexdigest(),
              'preview_ms': observations, 'median_preview_ms': {name: statistics.median(values) for name, values in observations.items()},
              'correctness': 'Same selected directory, eligibility and byte count; new version intentionally adds a content commitment; fixture bytes unchanged',
              'source_sha256': {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in (
                  'scripts/measure_plan_content_cost.py', 'app/workspace/service.py', 'app/workspace/plan_content.py')},
              'scope': 'Preview only, not execution; local single fixture, not workload latency or throughput. No speedup claim.',
              'recycle_operations': 0, 'provider_requests': 0}
    args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps(report['median_preview_ms']))


if __name__ == '__main__':
    main()
