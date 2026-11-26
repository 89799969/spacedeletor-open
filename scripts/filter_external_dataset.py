"""Exclude this product's workspace from real-project evaluation snapshots."""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

PRODUCT_ROOT = Path(__file__).resolve().parents[1]


def overlaps_workspace(raw, workspace):
    path = Path(os.path.abspath(raw))
    workspace = Path(os.path.abspath(workspace))
    return path == workspace or path.is_relative_to(workspace) or workspace.is_relative_to(path)


def external_rows(rows, workspace=PRODUCT_ROOT):
    kept, excluded = [], []
    for row in rows:
        root = row.get('scan_root')
        target = row.get('candidate', {}).get('path')
        if not isinstance(root, str) or not root or not isinstance(target, str) or not target:
            raise ValueError('Every real row needs a scan_root and candidate path')
        if overlaps_workspace(root, workspace) or overlaps_workspace(target, workspace):
            excluded.append(row)
        else:
            kept.append(row)
    return kept, excluded


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args()
    if args.output_dir.exists():
        parser.error('Use a new output directory; previous snapshots stay untouched')
    raw = args.source.read_bytes()
    kept, excluded = external_rows(json.loads(raw))
    data = json.dumps(kept, ensure_ascii=False, indent=2).encode('utf-8')
    report = {'operation': 'filter_existing_read_only_snapshot',
              'source_sha256': hashlib.sha256(raw).hexdigest(), 'dataset_sha256': hashlib.sha256(data).hexdigest(),
              'excluded_workspace': str(PRODUCT_ROOT), 'excluded_cases': len(excluded),
              'remaining_candidates': len(kept), 'advice_candidates': sum(not r['candidate']['eligible'] for r in kept),
              'advice_roots': len({r['scan_root'] for r in kept if not r['candidate']['eligible']}),
              'advice_kinds': dict(Counter(r['candidate']['kind'] for r in kept if not r['candidate']['eligible'])),
              'labels_created': 0, 'cloud_calls': 0, 'training': 'NOT_RUN',
              'limitations': 'Other directories are provisional sources, not verified independent projects. No file rescanning.'}
    args.output_dir.mkdir(parents=True)
    (args.output_dir / 'unlabeled.json').write_bytes(data)
    (args.output_dir / 'selection.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
