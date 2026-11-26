"""Measure real offline Cargo output receipts on a disposable, controlled project."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.workspace.builds import BuildRegistry, managed_cargo
from app.workspace.scanner import scan_workspace
from app.workspace.service import WorkspaceService


def timed(call):
    start = time.perf_counter()
    value = call()
    return value, round((time.perf_counter() - start) * 1000, 2)


def main(cargo):
    report = {'scope': 'controlled real offline Cargo compilation; not existing project adoption',
              'trials': 4, 'output_verification': 'full SHA-256 on every managed scan',
              'real_os_recycle': 'NOT_RUN', 'legacy_project_outputs_adopted': False}
    report['cargo_version'] = subprocess.run([cargo, '--version'], capture_output=True, text=True, check=True).stdout.strip()
    report['python_version'] = sys.version.split()[0]
    report['code_sha256'] = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in
                             ['app/workspace/builds.py', 'app/workspace/scanner.py', 'app/workspace/service.py',
                              'scripts/evaluate_managed_builds.py']}
    with tempfile.TemporaryDirectory(prefix='managed-build-eval-', dir=ROOT / '.runtime') as raw:
        base = Path(raw)
        project = base / 'project'
        (project / 'src').mkdir(parents=True)
        (project / 'Cargo.toml').write_text(
            '[package]\nname="receipt_eval"\nversion="0.1.0"\nedition="2021"\n', encoding='utf-8')
        (project / 'src/main.rs').write_text('fn main() { println!("receipt evaluation"); }', encoding='utf-8')
        # A real build script produces 64 MiB; all output bytes are genuine build output.
        (project / 'build.rs').write_text('''use std::{env, fs::File, io::Write, path::PathBuf};
fn main() {
    let path = PathBuf::from(env::var_os("OUT_DIR").unwrap()).join("generated.bin");
    let mut out = File::create(path).unwrap();
    let block = vec![42u8; 1024 * 1024];
    for _ in 0..64 { out.write_all(&block).unwrap(); }
    println!("cargo:rerun-if-changed=build.rs");
}''', encoding='utf-8')
        subprocess.run([cargo, 'generate-lockfile', '--offline', '--manifest-path', str(project / 'Cargo.toml')],
                       cwd=project, check=True)
        legacy = project / 'target'
        legacy.mkdir()
        (legacy / 'keep.txt').write_text('hand-maintained legacy output; retain', encoding='utf-8')
        registry = BuildRegistry(base / 'state.sqlite')
        report['initial_build'] = managed_cargo(registry, project, cargo)
        target = Path(report['initial_build']['target'])
        _, report['first_managed_scan_ms'] = timed(lambda: scan_workspace(project, registry=registry))
        timings = {'metadata_only_without_receipt': [], 'full_content_with_receipt': []}
        for index in range(report['trials']):
            order = list(timings) if index % 2 == 0 else list(reversed(timings))
            results = {}
            for name in order:
                result, elapsed = timed(lambda: scan_workspace(project, registry=registry if name ==
                                                               'full_content_with_receipt' else None))
                timings[name].append(elapsed)
                results[name] = result
            baseline = results['metadata_only_without_receipt']
            current = results['full_content_with_receipt']
            assert baseline['eligible_bytes'] == 0
            assert current['eligible_bytes'] == report['initial_build']['bytes']
            assert not next(c for c in current['candidates'] if c['path'] == str(legacy))['eligible']
        report['scans'] = {name: {'runs_ms': values, 'median_ms': round(statistics.median(values), 2)}
                           for name, values in timings.items()}
        report['coverage'] = {'without_receipt_bytes': 0, 'with_receipt_bytes': current['eligible_bytes'],
                              'total_candidate_bytes': sum(c['size_bytes'] for c in current['candidates']),
                              'legacy_retained': True}
        report['incremental_build'], report['incremental_total_ms'] = timed(
            lambda: managed_cargo(registry, project, cargo, reuse=target))
        service = WorkspaceService(base / 'state.sqlite')
        try:
            scan = service.scan(project)
            plan = service.create_plan(scan['id'], [c['candidate_id'] for c in scan['candidates'] if c['eligible']])
            token = service.approve(plan['id'], True)['approval_token']
            path = target / 'debug' / ('receipt_eval.exe' if os.name == 'nt' else 'receipt_eval')
            stamp = path.stat()
            with path.open('r+b') as file:
                file.write(b'XX')
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            calls = []
            service.recycler = calls.append
            outcome, elapsed = timed(lambda: service.execute(plan['id'], token))
            assert outcome['items'][0]['status'] == 'STALE' and not calls
            candidate = next(c for c in service.scan(project)['candidates'] if c['path'] == str(target))
            assert not candidate['eligible']
            report['same_length_tamper'] = {'status': 'STALE', 'execute_ms': elapsed, 'recycler_calls': 0,
                                             'output_retained': target.exists(), 'evidence': candidate['evidence']}
        finally:
            service.close()
        assert (legacy / 'keep.txt').read_text(encoding='utf-8').startswith('hand-maintained')
    report['temporary_fixture_removed'] = not base.exists()
    output = ROOT / 'reports/managed_build_tradeoff.json'
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cargo', default=shutil.which('cargo'))
    args = parser.parse_args()
    if not args.cargo:
        parser.error('Pass --cargo with the installed Cargo executable')
    main(args.cargo)
