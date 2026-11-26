"""Create explicitly artificial review examples in a new OS temporary folder."""
import argparse
import json
import py_compile
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.workspace.scanner import scan_workspace
from scripts.workspace_fixtures import Scenario, materialize


def create_demo(root):
    cases = [
        Scenario('frontend', {'package.json': '{"name":"demo","scripts":{"build":"vite build"}}',
                             'package-lock.json': '{}', 'dist/index.html': '<p>artificial demo output</p>',
                             'node_modules/example/index.js': '// artificial dependency'}, 'dist', 'REVIEW'),
        Scenario('python', {'pyproject.toml': '[project]\nname="demo"', 'main.py': '# artificial source',
                           '__pycache__/main.pyc': 'fake bytecode', '__pycache__/old.pyc': 'fake orphan'}, '__pycache__', 'REVIEW'),
        Scenario('rust', {'Cargo.toml': '[package]\nname="demo"\nversion="0.0.0"', 'Cargo.lock': '# artificial lock',
                         'src/main.rs': 'fn main() {}', 'target/release/notes.txt': 'artificial output; not a real build'}, 'target', 'REVIEW'),
        Scenario('maven', {'pom.xml': '<project><build><directory>custom-output</directory></build></project>',
                          'target/notes.txt': 'artificial output; not a real build'}, 'target', 'REVIEW'),
    ]
    for case in cases:
        materialize(root, case)
    (root / 'README-DEMO.txt').write_text('Artificial evidence-review examples only. No user data, real builds or installed dependencies. Do not run build/install commands in these examples.', encoding='utf-8')
    scan = scan_workspace(root)
    assert len(scan['candidates']) == 5 and not any(c['eligible'] for c in scan['candidates'])
    return {'root': str(root), 'origin': 'synthetic_demo_only', 'candidates': len(scan['candidates']),
            'kinds': [c['kind'] for c in scan['candidates']], 'cloud_calls': 0, 'human_labels': 0,
            'note': 'This newly created temporary folder is preserved for manual use; it is not a real evaluation dataset.'}


def create_workflow_demo(root):
    """Same domain scanner, with previewable and partial artificial candidates."""
    if root.exists() and any(root.iterdir()):
        raise ValueError('Workflow fixture requires a new empty directory')
    root.mkdir(parents=True,exist_ok=True)
    create_demo(root)
    python = root / 'cache-positive'
    python.mkdir()
    (python / 'pyproject.toml').write_text('[project]\nname="demo-cache"\n', encoding='utf-8')
    (python / 'main.py').write_text('value = 1\n', encoding='utf-8')
    py_compile.compile(str(python / 'main.py'), doraise=True)
    tag = 'Signature: 8a477f597d28d172789f06886806bc55d\n'
    for name, kind in [('pytest-valid','.pytest_cache'),('large-cache','.ruff_cache')]:
        project = root / name
        (project / kind).mkdir(parents=True)
        (project / 'pyproject.toml').write_text('[project]\nname="demo-fixture"\n', encoding='utf-8')
        (project / kind / 'CACHEDIR.TAG').write_text(tag, encoding='utf-8')
        for i in range(10020 if name=='large-cache' else 1):
            (project / kind / f'value-{i:05d}').write_bytes(b'x')
    scan = scan_workspace(root)
    assert len(scan['candidates'])==8
    assert sum(c['eligible'] is True for c in scan['candidates'])==2
    assert sum(c['size_exact'] is False for c in scan['candidates'])==1
    return {'origin':'synthetic_demo_only','candidates':8,'initial_eligible':2,'initial_partial':1,
            'cloud_calls':0,'note':'Artificial files; real scanner and budgets; no source or dependency builds performed'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--record', type=Path, default=Path('reports/evidence_review_demo.json'))
    args = parser.parse_args()
    root = Path(tempfile.mkdtemp(prefix='SpaceDeletor-evidence-demo-')).resolve()
    if root.is_relative_to(Path.cwd().resolve()):
        raise ValueError('Demo must be outside the product workspace')
    report = create_demo(root)
    args.record.parent.mkdir(parents=True, exist_ok=True)
    args.record.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=True, indent=2))
