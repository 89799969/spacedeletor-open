"""Explicit import root for Windows embeddable Python and relocated installs."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.desktop import main

if __name__ == "__main__":
    main()
