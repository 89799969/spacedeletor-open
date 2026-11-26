"""Collect a bounded diverse subset from a previously authorized discovery."""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.collect_workspace_dataset import collect
from app.workspace.progress import ScanCancelled
from scripts.filter_external_dataset import PRODUCT_ROOT, overlaps_workspace


def choose_roots(discovery, maximum, *, excluded_workspace=PRODUCT_ROOT):
    scope = Path(os.path.abspath(discovery['scope']))
    roots, seen = [], set()
    for project in discovery['projects']:
        root = Path(os.path.abspath(project['root']))
        if root == scope or not root.is_relative_to(scope):
            raise ValueError('发现清单中的项目超出授权范围')
        if overlaps_workspace(root, excluded_workspace):
            continue
        if root not in seen:
            roots.append(root)
            seen.add(root)
    first, remaining, buckets = [], [], set()
    for root in roots:
        bucket = root.relative_to(scope).parts[0].lower()
        if bucket not in buckets:
            first.append(root)
            buckets.add(bucket)
        else:
            remaining.append(root)
    return (first + remaining)[:maximum]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('discovery', type=Path)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--max-projects', type=int, default=32)
    parser.add_argument('--per-project-seconds', type=float, default=20)
    parser.add_argument('--total-seconds', type=float, default=180)
    args = parser.parse_args()
    if args.max_projects < 1 or args.per_project_seconds <= 0 or args.total_seconds <= 0:
        parser.error('采集上限必须为正数')
    discovery = json.loads(args.discovery.read_text(encoding='utf-8'))
    selected = choose_roots(discovery, args.max_projects)
    rows, scans, failures = [], [], []
    started = time.perf_counter()
    stop = 'selected_roots_finished'
    for index, root in enumerate(selected):
        remaining = args.total_seconds - (time.perf_counter() - started)
        if remaining <= 0:
            stop = 'total_time_limit'
            break
        try:
            captured, audit = collect(root, timeout=min(args.per_project_seconds, remaining))
            rows.extend(captured)
            scans.append(audit)
            print(f'{index + 1}/{len(selected)}: {len(captured)} candidates; {audit["scanned_entries"]} entries', flush=True)
        except (OSError, ValueError, ScanCancelled) as exc:
            # A failed scan contributes no partial dataset or successful scan ID.
            failures.append({'root': str(root), 'error_type': type(exc).__name__, 'reason': str(exc)})
            print(f'{index + 1}/{len(selected)}: skipped {type(exc).__name__}', flush=True)
    ids = [r['case_id'] for r in rows]
    if len(ids) != len(set(ids)):
        raise ValueError('发现的根目录重叠，拒绝生成重复候选数据')
    args.output_dir.mkdir(parents=True, exist_ok=True)
    data = json.dumps(rows, ensure_ascii=False, indent=2).encode('utf-8')
    (args.output_dir / 'unlabeled.json').write_bytes(data)
    report = {'schema_version': 1, 'operation': 'read_only_collection',
              'discovery_sha256': hashlib.sha256(args.discovery.read_bytes()).hexdigest(),
              'dataset_sha256': hashlib.sha256(data).hexdigest(),
              'selection_policy': 'Exclude product workspace and overlapping roots; one root per top-level directory first, then remaining discovery order',
              'excluded_workspace': str(PRODUCT_ROOT),
              'limits': {'projects': args.max_projects, 'per_project_seconds': args.per_project_seconds,
                         'total_seconds': args.total_seconds, 'per_scan_entries': 100_000},
              'stop_reason': stop, 'scans': scans, 'failures': failures,
              'summary': {'selected_roots': len(selected), 'successful_scans': len(scans),
                          'candidate_roots': len({r['scan_root'] for r in rows}),
                          'candidates': len(rows), 'advice_candidates': sum(not r['candidate']['eligible'] for r in rows),
                          'kinds': dict(Counter(r['candidate']['kind'] for r in rows)),
                          'human_labels': 0, 'verified_independent_groups': 0,
                          'cloud_calls': 0, 'training': 'NOT_RUN'},
              'note': '独立来源和标签尚未核验；目录数量不是独立项目数量。失败项目不保留部分候选。'}
    (args.output_dir / 'collection.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report['summary'], ensure_ascii=True))


if __name__ == '__main__':
    main()
