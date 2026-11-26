"""Bounded, read-only manifest discovery; folder roots are not verified groups."""
import argparse
from collections import Counter, deque
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.workspace.scanner import PROJECT_MARKERS, is_link, environment_boundary

EXCLUDED = {
    '$recycle.bin', 'system volume information', 'program files', 'program files (x86)',
    'programdata', 'windows', 'windows kits', 'dockerdata', 'steamlibrary',
    '.git', '.svn', '.hg', '.venv', 'venv', 'env', '.runtime', '.pnpm-store',
    'node_modules', 'target', 'dist', 'build', '__pycache__', '.pytest_cache',
    '.mypy_cache', '.ruff_cache', '.spacedeletor-builds', 'secrets', '.secrets',
    'nodemods', 'deveco studio', 'hispark studio', 'android', 'platform-tools',
    'artifacts', 'resources', 'plugins',
}


def discover(root, *, max_depth=4, max_entries=50_000, timeout=45):
    root = Path(os.path.abspath(root))
    if not root.is_dir() or any(is_link(p) for p in (root, *root.parents)):
        raise ValueError('发现范围必须是存在且不含链接的目录')
    if max_depth < 1 or max_entries < 1 or timeout <= 0:
        raise ValueError('发现上限必须为正数')
    started = time.monotonic()
    queue = deque([(root, 0)])
    projects, errors, skipped = [], [], Counter()
    count, stop = 0, None
    while queue and stop is None:
        directory, depth = queue.popleft()
        files, children = set(), []
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if time.monotonic() - started >= timeout:
                        stop = 'time_limit'
                        break
                    if count >= max_entries:
                        stop = 'entry_limit'
                        break
                    count += 1
                    info = entry.stat(follow_symlinks=False)
                    if is_link(Path(entry.path), info):
                        skipped['link'] += 1
                    elif stat.S_ISREG(info.st_mode):
                        files.add(entry.name)
                    elif stat.S_ISDIR(info.st_mode):
                        if entry.name.startswith('.') or entry.name.lower() in EXCLUDED or environment_boundary(Path(entry.path)):
                            skipped['excluded_directory'] += 1
                        else:
                            children.append(Path(entry.path))
        except OSError as exc:
            if len(errors) < 100:
                errors.append({'path': str(directory), 'error': type(exc).__name__})
            skipped['unreadable'] += 1
        if stop:
            break  # Never claim a partially enumerated directory as a project.
        markers = sorted(files & PROJECT_MARKERS)
        if markers and directory != root:
            projects.append({'root': str(directory), 'markers': markers,
                             'source_independence': 'UNVERIFIED'})
            # Nested manifests belong to this discovered workspace; no extra groups.
            skipped['nested_under_workspace'] += len(children)
        elif depth < max_depth:
            queue.extend((p, depth + 1) for p in sorted(children, key=lambda p: str(p).lower()))
        else:
            skipped['depth_limit'] += len(children)
    return {'schema_version': 1, 'captured_at': datetime.now(timezone.utc).isoformat(),
            'scope': str(root), 'operation': 'read_only_names_and_metadata',
            'status': 'BOUNDED_DISCOVERY', 'stop_reason': stop or 'queue_exhausted',
            'limits': {'depth': max_depth, 'entries': max_entries, 'seconds': timeout},
            'entries_checked': count, 'elapsed_ms': round((time.monotonic() - started) * 1000, 2),
            'excluded_names': sorted(EXCLUDED), 'exclude_hidden_directories': True,
            'skipped_counts': dict(skipped),
            'errors': errors, 'projects': projects,
            'note': '非整盘完整审计。未读取文件内容；发现的文件夹仍需确认项目来源独立。'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--max-depth', type=int, default=4)
    parser.add_argument('--max-entries', type=int, default=50_000)
    parser.add_argument('--timeout', type=float, default=45)
    args = parser.parse_args()
    result = discover(args.root, max_depth=args.max_depth, max_entries=args.max_entries, timeout=args.timeout)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({k: result[k] for k in ('entries_checked', 'elapsed_ms', 'stop_reason')}, ensure_ascii=False))
    print(f'Discovered {len(result["projects"])} possible workspace roots; independence remains unverified.')
