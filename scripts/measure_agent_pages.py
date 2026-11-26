"""Paired bridge-only page navigation over a real owned HTTP backend; no model."""
import argparse
import hashlib
import json
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import time
import types

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
BASELINE = '7304a86'


def main():
    from agent_tools.bridge import WorkspaceBridge, PAGE_CACHE_BYTES, PAGE_CACHE_ENTRIES
    from scripts.assistant_fixture import fixture
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Use a fresh report path')
    source = subprocess.check_output(['git', 'show', BASELINE + ':agent_tools/bridge.py'], cwd=ROOT)
    baseline = types.ModuleType('frozen_page_baseline')
    exec(compile(source, '<frozen-git-bridge>', 'exec'), baseline.__dict__)

    def materialize(root, _kind):
        root.mkdir()
        (root / 'pyproject.toml').write_text('[project]\nname="artificial-pages"\n', encoding='utf-8')
        for index in range(300):
            cache = root / f'module-{index:03d}' / '.pytest_cache'
            cache.mkdir(parents=True)
            (cache / 'CACHEDIR.TAG').write_bytes(b'Signature: 8a477f597d28d172789f06886806bc55d\n')

    samples = []
    with fixture(materializer=materialize) as state:
        seed = WorkspaceBridge(state['backend_url'], state['workspace'])
        try:
            initial = seed.scan_workspace()
            snapshot = seed._snapshot(initial['scan_id'])
            assert len(snapshot['candidates']) == 300
            expected = {offset: baseline.WorkspaceBridge._page(seed, snapshot, offset, 50)
                        for offset in range(0, 300, 50)}
        finally:
            seed.close()
        for scenario, offsets in [('one_pass', list(range(0, 300, 50))),
                                  ('two_passes', list(range(0, 300, 50)) * 2)]:
            for repeat in range(3):
                for variant in (['before', 'after'] if repeat % 2 == 0 else ['after', 'before']):
                    cls = baseline.WorkspaceBridge if variant == 'before' else WorkspaceBridge
                    bridge = cls(state['backend_url'], state['workspace'])
                    try:
                        bridge._request('GET', 'session')
                        bridge._remember_scan(snapshot)
                        received = {'snapshot_gets': 0, 'snapshot_response_bytes': 0}

                        def count(response):
                            response.read()
                            if '/snapshots/' in response.request.url.path:
                                received['snapshot_gets'] += 1
                                received['snapshot_response_bytes'] += len(response.content)

                        bridge.client.event_hooks['response'].append(count)
                        started = time.perf_counter()
                        assert bridge._page(snapshot, 0, 50) == expected[0]
                        for offset in offsets:
                            page = bridge.list_candidates(snapshot['id'], offset, 50)
                            assert page == expected[offset]
                        seconds = time.perf_counter() - started
                        cache = getattr(bridge, 'page_cache', {})
                        cache_bytes = sum(map(len, cache.values()))
                        assert cache_bytes <= PAGE_CACHE_BYTES and len(cache) <= PAGE_CACHE_ENTRIES
                        samples.append({'scenario': scenario, 'repeat': repeat + 1, 'variant': variant,
                            'seconds': seconds, **received, 'cache_payload_bytes': cache_bytes,
                            'returned_pages': len(offsets), 'all_pages_equal': True})
                    finally:
                        bridge.close()
    checks = {'fixture_unchanged': state['fixture_hashes_unchanged'],
              'backend_stopped': state['backend_exit_code'] == 0,
              'all_pages_equal': all(s['all_pages_equal'] for s in samples)}
    summary = {}
    for scenario in ('one_pass', 'two_passes'):
        summary[scenario] = {}
        for variant in ('before', 'after'):
            rows = [s for s in samples if s['scenario'] == scenario and s['variant'] == variant]
            summary[scenario][variant] = {'median_seconds': statistics.median(s['seconds'] for s in rows),
                **{key: rows[0][key] for key in ('snapshot_gets', 'snapshot_response_bytes', 'cache_payload_bytes')}}
    report = {'status': 'PASSED' if all(checks.values()) else 'FAILED', 'checks': checks,
        'baseline_commit': BASELINE, 'baseline_bridge_sha256': hashlib.sha256(source).hexdigest(),
        'source_sha256': {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in
                          ('agent_tools/bridge.py', 'agent_tools/local_client.py', 'scripts/measure_agent_pages.py')},
        'python': platform.python_version(), 'platform': platform.system(), 'candidates': 300,
        'repetitions': 3, 'ordering': 'alternating before/after, same snapshot and HTTP backend',
        'cache_limits': {'pages': PAGE_CACHE_ENTRIES, 'serialized_payload_bytes': PAGE_CACHE_BYTES},
        'samples': samples, 'summary': summary,
        'scope': 'Artificial workspace, real child backend and loopback HTTP; bridge navigation including initial page projection; scan creation excluded. No real model, Codex control, file moves, UI latency or currency measurement. Cache bytes exclude Python object overhead. One-pass includes rereading the initial published page. Unique uncached pages still fetch the full snapshot.'}
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'status': report['status'], 'summary': summary}))
    return 0 if report['status'] == 'PASSED' else 1


if __name__ == '__main__':
    raise SystemExit(main())
