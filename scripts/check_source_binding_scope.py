"""Mutate artificial inputs to check what the verification digest actually covers."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    if args.output.exists(): parser.error('Use a new report path')
    entry = ROOT / 'scripts/verify_project.py'
    spec = importlib.util.spec_from_file_location('source_binding_probe', entry)
    verifier = importlib.util.module_from_spec(spec); spec.loader.exec_module(verifier)
    sources = ['app/sentinel.py', 'scripts/sentinel.mjs', 'frontend/src-tauri/src/sentinel.rs',
        'frontend/src-tauri/Cargo.toml', 'frontend/src-tauri/Cargo.lock', 'frontend/vite.config.js',
        'frontend/src/sentinel.css', 'frontend/index.html', 'launch.cmd',
        'frontend/src-tauri/capabilities/sentinel.json']
    ignored = ['.env', '.runtime/receipt.json', 'frontend/dist/index.html',
        'frontend/node_modules/package/index.js', 'frontend/src-tauri/target/receipt.json',
        'frontend/src-tauri/desktop-runtime/app/main.py']
    (ROOT / '.runtime').mkdir(exist_ok=True)
    detected, excluded = {}, {}
    with tempfile.TemporaryDirectory(prefix='source-binding-scope-', dir=ROOT / '.runtime') as raw:
        temporary = Path(raw).resolve()
        assert temporary.is_relative_to((ROOT / '.runtime').resolve())
        verifier.ROOT = temporary
        for name in sources + ignored:
            path = temporary / name; path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('ARTIFICIAL CONTROL VERSION ONE\n', encoding='utf-8')
        for name in sources + ignored:
            before = verifier.source_hashes()
            (temporary / name).write_text('ARTIFICIAL CONTROL VERSION TWO\n', encoding='utf-8')
            after = verifier.source_hashes()
            changed = name in before and before.get(name) != after.get(name)
            if name in sources: detected[name] = changed
            else: excluded[name] = name not in before and name not in after
    report = {'status': 'PASSED' if all(detected.values()) and all(excluded.values()) else 'FAILED',
        'artificial_source_mutations_detected': detected, 'private_generated_and_dependency_controls_excluded': excluded,
        'verifier_sha256': hashlib.sha256(entry.read_bytes()).hexdigest(),
        'probe_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'scope': 'Artificial byte mutations and digest selection, not execution correctness, native compilation, clean-machine or provider validation.'}
    args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({'status': report['status'], 'source_mutations_detected': sum(detected.values()),
                      'source_controls': len(sources), 'ignored_controls': len(ignored)}))
    return 0 if report['status'] == 'PASSED' else 1


if __name__ == '__main__': raise SystemExit(main())
