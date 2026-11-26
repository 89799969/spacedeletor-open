import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_relocated_helper_requires_an_explicit_ledger_and_does_not_create_one(tmp_path):
    entry = ROOT / 'managed_cargo_entry.py'
    help_result = subprocess.run([sys.executable, '-B', str(entry), '--help'], cwd=tmp_path,
                                 capture_output=True, text=True, timeout=10)
    assert help_result.returncode == 0
    assert 'workspace.sqlite' in help_result.stdout
    missing = subprocess.run([sys.executable, '-B', str(entry), str(tmp_path)], cwd=tmp_path,
                             capture_output=True, text=True, timeout=10)
    assert missing.returncode == 2 and '--database' in missing.stderr
    assert not list(tmp_path.iterdir())
