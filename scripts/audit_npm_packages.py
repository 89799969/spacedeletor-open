"""Optional read-only npm evidence audit; never registers cleanup eligibility."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from artifact_tools.npm_integrity import IntegrityError, compare_package


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, required=True)
    parser.add_argument('--package', action='append', required=True, help='Top-level path, e.g. node_modules/vue')
    parser.add_argument('--cache', type=Path, required=True, help='Configured npm cache / _cacache')
    parser.add_argument('--node', default=shutil.which('node'))
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if not args.node or args.output.exists() or not 1 <= len(args.package) <= 5 or len(set(args.package)) != len(args.package):
        parser.error('Require Node, 1-5 distinct package paths and a new report filename')
    results = []
    for name in args.package:
        started = time.monotonic()
        try:
            result = compare_package(args.project, name, node=args.node, cache=args.cache)
        except Exception as exc:
            result = {'package_path': name, 'status': 'BLOCKED', 'cleanup_authorization': False,
                      'code': str(exc) if isinstance(exc, IntegrityError) else 'IO_FORMAT_OR_BUDGET_FAILURE'}
        result['elapsed_seconds'] = round(time.monotonic() - started, 4)
        results.append(result)
    report = {'status': 'READ_ONLY_AUDIT_COMPLETED', 'recorded_at_utc': datetime.now(timezone.utc).isoformat(),
              'origin': 'Real installed packages and existing local npm cache; no registry calls',
              'project_label': args.project.name, 'packages': results,
              'matched_packages': sum(r['status'] == 'MATCHED_CACHE_ARCHIVE' for r in results),
              'differing_packages': sum(r['status'] == 'INSTALLED_CONTENT_DIFFERS' for r in results),
              'blocked_packages': sum(r['status'] == 'BLOCKED' for r in results),
              'package_installs': 0, 'package_scripts_executed': 0, 'cleanup_authorization': False,
              'source_sha256': {p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in (
                  'artifact_tools/npm_integrity.py', 'scripts/read_npm_cache.mjs', 'scripts/audit_npm_packages.py')},
              'scope': 'Up to five selected packages, not whole node_modules coverage or publisher authentication. '
                       'A match does not change product eligibility or prove future reinstall availability.'}
    args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({k: report[k] for k in ('status', 'matched_packages', 'differing_packages', 'blocked_packages')}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
