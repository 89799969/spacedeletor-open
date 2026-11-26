"""Relocatable entry point for the desktop runtime; no checkout is required."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app.workspace.build_cli import main

if __name__ == '__main__':
    main()
