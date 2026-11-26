"""Real cached package plus disposable-copy counterexamples; never change originals."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from artifact_tools.npm_integrity import compare_package
from app.workspace.scanner import snapshot


def content_map(folder):
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in folder.rglob('*') if p.is_file()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cache', type=Path, required=True)
    parser.add_argument('--node', default=shutil.which('node'))
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists() or not args.node:
        parser.error('Require Node and a new report filename')
    original = ROOT / 'frontend'
    package_path = 'node_modules/esbuild'
    original_package = original / package_path
    before_original = content_map(original_package)
    before_context = {name: (original / name).read_bytes() for name in ('package.json', 'package-lock.json')}
    cases = []
    with tempfile.TemporaryDirectory(prefix='npm-evidence-', dir=ROOT / '.runtime') as temporary:
        base = Path(temporary).resolve()
        assert base.is_relative_to((ROOT / '.runtime').resolve())
        project = base / 'project'
        target = project / package_path
        target.parent.mkdir(parents=True)
        shutil.copytree(original_package, target)
        for name, raw in before_context.items():
            (project / name).write_bytes(raw)
        pristine = compare_package(project, package_path, node=args.node, cache=args.cache)
        assert pristine['status'] == 'MATCHED_CACHE_ARCHIVE'
        cases.append({'case': 'real-package-copy', 'result': pristine})
        source = next(p for p in target.rglob('*.js') if p.stat().st_size)
        original_bytes, info = source.read_bytes(), source.stat()
        metadata_before = snapshot(project, target)
        source.write_bytes(bytes([original_bytes[0] ^ 1]) + original_bytes[1:])
        os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns))
        metadata_after = snapshot(project, target)
        modified = compare_package(project, package_path, node=args.node, cache=args.cache)
        assert modified['status'] == 'INSTALLED_CONTENT_DIFFERS' and modified['changed_files'] == 1
        cases.append({'case': 'same-size-modification-restored-mtime',
                      'metadata_fingerprint_unchanged': metadata_before == metadata_after,
                      'result': modified})
        source.write_bytes(original_bytes)
        os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns))
        (target / 'artificial-manual-note.txt').write_text('keep this artificial note')
        extra = compare_package(project, package_path, node=args.node, cache=args.cache)
        assert extra['status'] == 'INSTALLED_CONTENT_DIFFERS' and extra['extra_files'] == 1
        assert (target / 'artificial-manual-note.txt').is_file()
        cases.append({'case': 'artificial-extra-file-preserved', 'result': extra})
    original_unchanged = before_original == content_map(original_package)
    context_unchanged = all((original / name).read_bytes() == raw for name, raw in before_context.items())
    assert original_unchanged and context_unchanged
    report = {'status': 'PASSED_DISPOSABLE_COUNTEREXAMPLES',
              'origin': 'Existing esbuild package/cache; modifications only in an owned temporary copy',
              'cases': cases, 'original_package_content_unchanged': original_unchanged,
              'original_manifests_unchanged': context_unchanged,
              'archive_read_attempts': 3, 'package_installs': 0, 'package_scripts_executed': 0,
              'cleanup_authorization': False,
              'source_sha256': {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in (
                  'scripts/validate_npm_integrity.py', 'artifact_tools/npm_integrity.py', 'scripts/read_npm_cache.mjs')},
              'scope': 'Functional evidence on one real package copied into an artificial project. '
                       'Metadata comparison is this machine/version only; no global miss-rate or cleanup coverage claim.'}
    args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({'status': report['status'], 'cases': len(cases),
                      'metadata_baseline_missed_modification': cases[1]['metadata_fingerprint_unchanged'],
                      'original_unchanged': original_unchanged and context_unchanged}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
