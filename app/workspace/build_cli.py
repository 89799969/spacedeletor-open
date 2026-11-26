"""CLI shared by the source checkout and relocated desktop runtime."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess

from app.workspace.builds import BuildRegistry, managed_cargo


def main(default_database=None):
    parser = argparse.ArgumentParser(description='Build a trusted Cargo package with isolated, verified outputs.')
    parser.add_argument('project', type=Path)
    parser.add_argument('--database', type=Path, default=default_database, required=default_database is None,
                        help='Use the same workspace.sqlite as the running desktop or development service')
    parser.add_argument('--cargo', default=shutil.which('cargo'))
    parser.add_argument('--reuse', type=Path)
    parser.add_argument('--release', action='store_true')
    parser.add_argument('--online', action='store_true')
    args = parser.parse_args()
    if not args.cargo:
        parser.error('Cargo is not on PATH; pass --cargo with the installed executable')
    try:
        result = managed_cargo(BuildRegistry(args.database), args.project, args.cargo,
                               reuse=args.reuse, release=args.release, offline=not args.online)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(2, f'Build was not registered: {exc}\n')
    print(json.dumps({'database': str(args.database.absolute()), **result}, ensure_ascii=False, indent=2))
