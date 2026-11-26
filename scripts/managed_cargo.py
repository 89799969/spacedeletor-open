"""Explicitly build a trusted Cargo project with recorded, isolated outputs."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.workspace.build_cli import main

if __name__ == '__main__':
    main(default_database=ROOT / '.runtime/workspace.sqlite')
