import pytest

from app.workspace.scanner import EvidenceError, scan_workspace
from scripts.discover_workspace_projects import discover


@pytest.mark.parametrize('name', ['.venv-run', 'release-venv', 'custom-python-runtime'])
def test_custom_named_environment_is_not_scanned_as_project_outputs(tmp_path, name):
    root = tmp_path / 'project'
    root.mkdir()
    (root / 'pyproject.toml').write_text('[project]\nname="fixture"')
    environment = root / name
    package = environment / 'Lib' / 'site-packages' / 'build'
    package.mkdir(parents=True)
    (environment / 'pyvenv.cfg').write_text('home = disposable-fixture')
    canary = package / 'keep.py'
    canary.write_text('installed package code')
    (root / 'build').mkdir()
    (root / 'build' / 'output.txt').write_text('real project output')
    scan = scan_workspace(root)
    assert [c['path'] for c in scan['candidates']] == [str(root / 'build')]
    assert any(s['path'] == str(environment) for s in scan['skipped'])
    assert scan['scanned_entries'] == 4  # Three root entries plus real build file; no environment contents.
    for raw in (environment, package):
        with pytest.raises(EvidenceError, match='site-packages'):
            scan_workspace(raw)
    assert canary.read_text() == 'installed package code'


def test_installed_packages_boundary_without_environment_config(tmp_path):
    root = tmp_path / 'project'
    package = root / 'runtime' / 'Lib' / 'site-packages' / 'build'
    package.mkdir(parents=True)
    (root / 'pyproject.toml').write_text('[project]\nname="fixture"')
    (package / 'keep.py').write_text('keep')
    assert scan_workspace(root)['candidates'] == []
    with pytest.raises(EvidenceError, match='site-packages'):
        scan_workspace(package)


def test_discovery_does_not_offer_custom_runtime_as_a_project(tmp_path):
    drive = tmp_path / 'drive'
    environment = drive / 'unusual-python-runtime'
    (environment / 'installed-project').mkdir(parents=True)
    (environment / 'pyvenv.cfg').write_text('home = fixture')
    (environment / 'installed-project' / 'package.json').write_text('{}')
    project = drive / 'real-project'
    project.mkdir()
    (project / 'package.json').write_text('{}')
    result = discover(drive)
    assert [p['root'] for p in result['projects']] == [str(project)]
