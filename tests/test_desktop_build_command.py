"""Build orchestration contracts; fake tool paths, no compiler or installer."""
from pathlib import Path
import os

import pytest

from scripts import build_desktop as desktop


@pytest.mark.parametrize('missing', ['node', 'npm', 'cargo', 'cli'])
def test_missing_tools_fail_before_mutating_the_staged_runtime(tmp_path, monkeypatch, missing):
    monkeypatch.setattr(desktop, 'ROOT', tmp_path)
    monkeypatch.setattr(desktop.shutil, 'which', lambda name: None if name.startswith(missing) else str(tmp_path / name))
    monkeypatch.setattr(desktop, 'stage', lambda: pytest.fail('Staging must not run before dependency checks'))
    with pytest.raises(RuntimeError, match='before staging|Tauri CLI missing'):
        desktop.build(no_bundle=True)


def test_native_build_uses_direct_argv_and_preserves_explicit_cargo_settings(tmp_path, monkeypatch):
    cli = tmp_path / 'frontend/node_modules/@tauri-apps/cli/tauri.js'
    cli.parent.mkdir(parents=True); cli.write_text('// artificial CLI')
    monkeypatch.setattr(desktop, 'ROOT', tmp_path)
    monkeypatch.setattr(desktop.shutil, 'which', lambda name: str(tmp_path / 'tools with spaces' / name))
    monkeypatch.setenv('CARGO_NET_OFFLINE', 'true')
    monkeypatch.setenv('CARGO_HOME', str(tmp_path / 'cargo home'))
    events = []
    monkeypatch.setattr(desktop, 'stage', lambda: events.append('stage'))
    def run(command, **options):
        assert events == ['stage']
        assert Path(command[1]) == cli and command[2:] == ['build', '--config', 'src-tauri/tauri.bundle.json', '--no-bundle']
        assert options['shell'] is False and options['check'] is True
        assert options['cwd'] == tmp_path / 'frontend'
        environment = options['env']
        assert environment['CARGO_NET_OFFLINE'] == 'true' and environment['CARGO_HOME'] == str(tmp_path / 'cargo home')
        assert [key for key in environment if key.casefold() == 'path'] == ['PATH']
        assert environment['PATH'].split(os.pathsep)[0] == str(tmp_path / 'tools with spaces')
        events.append('native')
    monkeypatch.setattr(desktop.subprocess, 'run', run)
    desktop.build(no_bundle=True)
    assert events == ['stage', 'native']
