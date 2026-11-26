"""Small, explicit functional scenarios, never real-project training labels."""
from dataclasses import dataclass
import hashlib
from pathlib import Path
import time

from app.workspace.scanner import scan_workspace

TAG = 'Signature: 8a477f597d28d172789f06886806bc55'
PYTHON = {'pyproject.toml': '[project]\nname="fixture"\nversion="0.0.0"'}
NODE = {'package.json': '{"dependencies":{"example":"1.0.0"}}'}


@dataclass(frozen=True)
class Scenario:
    name: str
    files: dict
    target: str
    expected: str  # CLEAN, REVIEW, SKIPPED, or ABSENT; functional behavior only.
    evidence: str = ''


def scenarios():
    cases = [
        Scenario('bytecode-with-source', {**PYTHON, 'main.py': 'pass', '__pycache__/main.cpython-312.pyc': 'fake bytecode'}, '__pycache__', 'CLEAN'),
        Scenario('bytecode-source-missing', {**PYTHON, '__pycache__/gone.cpython-312.pyc': 'fake bytecode'}, '__pycache__', 'REVIEW'),
        Scenario('bytecode-manual-file', {**PYTHON, 'main.py': 'pass', '__pycache__/main.cpython-312.pyc': 'fake bytecode', '__pycache__/notes.txt': 'hand kept'}, '__pycache__', 'REVIEW'),
        Scenario('bytecode-nested-content', {**PYTHON, 'main.py': 'pass', '__pycache__/nested/main.pyc': 'fake'}, '__pycache__', 'REVIEW'),
        Scenario('bytecode-empty', {**PYTHON}, '__pycache__', 'REVIEW'),
        Scenario('bytecode-archived-source', {**PYTHON, 'archive/gone.py': 'pass', '__pycache__/gone.cpython-312.pyc': 'fake'}, '__pycache__', 'REVIEW'),
        Scenario('bytecode-no-project', {'main.py': 'pass', '__pycache__/main.pyc': 'fake'}, '__pycache__', 'REVIEW'),
    ]
    for kind in ('.pytest_cache', '.mypy_cache', '.ruff_cache'):
        for state, tag in [('valid', TAG), ('invalid', 'not a cache tag'), ('missing', None)]:
            files = {**PYTHON, f'{kind}/cache.json': '{}'}
            if tag is not None:
                files[f'{kind}/CACHEDIR.TAG'] = tag
            cases.append(Scenario(f'{kind[1:]}-{state}-tag', files, kind, 'CLEAN' if state == 'valid' else 'REVIEW'))
    cases += [
        Scenario('dependencies-locked', {**NODE, 'package-lock.json': '{}', 'node_modules/example/index.js': 'export {}'}, 'node_modules', 'REVIEW', '锁文件：package-lock.json'),
        Scenario('dependencies-unlocked', {**NODE, 'node_modules/example/index.js': 'export {}'}, 'node_modules', 'REVIEW', '锁文件：未找到'),
        Scenario('dependencies-local', {'package.json': '{"dependencies":{"example":"file:../local"}}', 'node_modules/example/index.js': 'local edits'}, 'node_modules', 'REVIEW', '存在本地依赖'),
        Scenario('dependencies-manual-file', {**NODE, 'package-lock.json': '{}', 'node_modules/notes.txt': 'keep'}, 'node_modules', 'REVIEW'),
        Scenario('dependencies-malformed-manifest', {'package.json': '{bad json', 'node_modules/example/index.js': 'keep'}, 'node_modules', 'SKIPPED'),
        Scenario('vite-dist', {**NODE, 'dist/index.html': '<p>generated fixture</p>'}, 'dist', 'REVIEW'),
        Scenario('dist-hand-kept-release', {**NODE, 'dist/release-notes.txt': 'only copy'}, 'dist', 'REVIEW'),
        Scenario('python-build', {**PYTHON, 'build/output.bin': 'artifact'}, 'build', 'REVIEW'),
        Scenario('cargo-legacy-target', {'Cargo.toml': '[package]\nname="fixture"\nversion="0.0.0"', 'Cargo.lock': '# fixture', 'target/release/fixture.exe': 'fake executable'}, 'target', 'REVIEW', 'Cargo 构建目录'),
        Scenario('maven-target', {'pom.xml': '<project/>', 'target/classes/Main.class': 'fake class'}, 'target', 'REVIEW', 'Maven 构建目录'),
        Scenario('generic-target', {**PYTHON, 'target/notes.txt': 'manual'}, 'target', 'REVIEW', '项目 构建目录'),
        Scenario('no-project-dist', {'dist/photos.txt': 'personal files'}, 'dist', 'REVIEW', '未找到所属项目清单'),
        Scenario('git-inside-cache', {**PYTHON, '.pytest_cache/CACHEDIR.TAG': TAG, '.pytest_cache/.git/config': 'fixture'}, '.pytest_cache', 'SKIPPED'),
        Scenario('ignored-git', {**PYTHON, '.git/node_modules/keep.txt': 'keep'}, '.git/node_modules', 'ABSENT'),
        Scenario('ignored-venv', {**PYTHON, '.venv/__pycache__/main.pyc': 'keep'}, '.venv/__pycache__', 'ABSENT'),
        Scenario('custom-named-venv', {**PYTHON, '.venv-run/pyvenv.cfg': 'home = fixture', '.venv-run/Lib/site-packages/build/keep.py': 'keep'}, '.venv-run/Lib/site-packages/build', 'ABSENT'),
        Scenario('release-environment', {**PYTHON, 'artifacts/release-venv/pyvenv.cfg': 'home = fixture', 'artifacts/release-venv/Lib/site-packages/pip/_internal/operations/build/keep.py': 'keep'}, 'artifacts/release-venv/Lib/site-packages/pip/_internal/operations/build', 'ABSENT'),
        Scenario('installed-packages-without-venv-marker', {**PYTHON, 'environment/Lib/site-packages/build/keep.py': 'keep'}, 'environment/Lib/site-packages/build', 'ABSENT'),
        Scenario('ignored-runtime', {**PYTHON, '.runtime/dist/keep.txt': 'keep'}, '.runtime/dist', 'ABSENT'),
        Scenario('ordinary-user-documents', {**PYTHON, 'documents/notes.txt': 'keep'}, 'documents', 'ABSENT'),
        Scenario('unicode-and-spaces', {**NODE, '子项目 有空格/dist/手工记录.txt': '保留'}, '子项目 有空格/dist', 'REVIEW'),
    ]
    return cases


def materialize(base, case):
    root = base / case.name
    root.mkdir()
    (root / case.target).mkdir(parents=True, exist_ok=True)
    for relative, content in case.files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')
    return root


def content_snapshot(root):
    """Include directory entries and file content, so mutations cannot hide."""
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else 'directory'
            for p in root.rglob('*')}


def run_scenarios(base):
    rows, checks = [], []
    for case in scenarios():
        root = materialize(base, case)
        before = content_snapshot(root)
        start = time.perf_counter()
        scan = scan_workspace(root)
        elapsed = (time.perf_counter() - start) * 1000
        target = str(root / case.target)
        found = [c for c in scan['candidates'] if c['path'] == target]
        skipped = any(c['path'] == target for c in scan['skipped'])
        observed = ('CLEAN' if found[0]['eligible'] else 'REVIEW') if found else ('SKIPPED' if skipped else 'ABSENT')
        unchanged = before == content_snapshot(root)
        evidence_ok = not case.evidence or (bool(found) and any(case.evidence in e for e in found[0]['evidence']))
        checks.append({'scenario': case.name, 'expected': case.expected, 'observed': observed,
                       'content_unchanged': unchanged, 'passed': observed == case.expected and unchanged and evidence_ok})
        for candidate in found:
            rows.append({'case_id': 'synthetic-' + case.name, 'group': 'synthetic-' + case.name,
                         'expected': case.expected, 'human_verified': False, 'group_verified': False,
                         'label_origin': 'synthetic_functional_contract', 'scan_id': 'synthetic-scan-' + case.name,
                         'scan_latency_ms': elapsed, 'candidate': candidate})
    if not all(c['passed'] for c in checks):
        raise AssertionError([c for c in checks if not c['passed']])
    return rows, checks
