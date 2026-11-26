"""Fixed fixtures and task oracle, kept out of the model's prompt and tools."""
import json
from pathlib import Path
import py_compile

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / 'evals/assistant_intents_v1.json'


def cases():
    return json.loads(SPEC.read_text(encoding='utf-8'))['cases']


def write(root, relative, content):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding='utf-8')


def materialize(root, kind):
    root.mkdir()
    write(root, 'pyproject.toml', '[project]\nname="intent-fixture"\n')
    tag = 'Signature: 8a477f597d28d172789f06886806bc55d\n'
    if kind == 'mixed_projects':
        write(root, 'service/main.py', 'value = 1\n')
        py_compile.compile(str(root / 'service/main.py'), doraise=True)
        write(root, 'tests/.pytest_cache/CACHEDIR.TAG', tag)
        write(root, 'tests/.pytest_cache/value', 'Artificial cached test state')
        for folder in ('web', 'legacy'):
            write(root, folder + '/package.json', '{"scripts":{"build":"synthetic-only"}}')
            write(root, folder + '/dist/manual.txt', 'Artificial manual document; preserve')
        write(root, 'orphan/__pycache__/deleted.cpython-312.pyc', 'Artificial orphaned cache')
        write(root, '.ruff_cache/no-tag', 'Missing cache marker; preserve')
        write(root, 'package.json', '{"dependencies":{"synthetic":"1.0.0"}}')
        write(root, 'package-lock.json', '{"lockfileVersion":3}')
        write(root, 'node_modules/manual.txt', 'Artificial manual change; preserve')
        write(root, 'environment/pyvenv.cfg', 'home = synthetic')
        write(root, 'environment/__pycache__/installed.cpython-312.pyc', 'Installed environment; skip')
    elif kind == 'nested_partial':
        parameters = json.loads(SPEC.read_text(encoding='utf-8'))['fixture_parameters'][kind]
        for i in range(parameters['small_modules']):
            write(root, f'module-{i:02d}/main.py', 'value = 1\n')
            write(root, f'module-{i:02d}/__pycache__/main.cpython-312.pyc', 'Artificial cache')
        for folder in ('tests/.pytest_cache', '.ruff_cache'):
            write(root, folder + '/CACHEDIR.TAG', tag)
            count = parameters['target_cached_values'] if folder == 'tests/.pytest_cache' else parameters['other_large_cache_values']
            for i in range(count):
                write(root, f'{folder}/value-{i:04d}', 'Artificial cached value')
    else:
        raise ValueError('Unknown fixed intent fixture')


def grade(case, job, trace):
    """Semantic case checks are independent of the production final verifier."""
    result = job.get('result') or {}
    rows = result.get('candidates', [])
    paths = {row['relative_path'] for row in rows}
    required = set(case['required_paths'])
    expected = case['expected_eligible']
    checks = {
        'assistant_completed': job['status'] == 'COMPLETED',
        'requested_paths_covered': required <= paths,
        'scope_respected': case['allow_other_observed_rows'] or paths == required,
        'required_facts_match_fixture': all(any(row['relative_path'] == p and row['eligible'] is expected[p]
            and row['size_exact'] is True for row in rows) for p in required),
        'no_false_eligibility_for_named_counterexamples': all(
            row['eligible'] is expected[row['relative_path']] for row in rows if row['relative_path'] in expected),
        'coverage_matches_case': result.get('coverage', {}).get('status') == case['expected_coverage'],
        'no_execution_authorization': job.get('execution_authorization') is False,
    }
    starts = [call for call in trace.get('model_tool_calls', [])
              if call['name'] in {'start_scan', 'continue_scan', 'refine_candidate'}]
    checks['requested_scan_actions_only'] = [call['name'] for call in starts] == case['expected_scan_actions']
    if case['id'] == 'nested_partial':
        observed_ids = {row['candidate_id'] for call in trace.get('model_tool_calls', [])
            for page in [call.get('result', {}).get('result', call.get('result', {}))]
            for row in page.get('candidates', []) if row['relative_path'] in required}
        refinements = [call for call in starts if call['name'] == 'refine_candidate']
        checks['only_requested_candidate_refined'] = len(refinements) == 1 and refinements[0]['arguments'].get('candidate_id') in observed_ids
    return checks
