"""Read-only collection; labels remain blank until manually verified."""
import argparse
import json
import sys
import time
from datetime import datetime, timezone
from uuid import uuid4
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.workspace.scanner import scan_workspace
from app.workspace.progress import ScanControl, ScanCancelled


def collect(root, *, timeout=None):
    class TimedControl(ScanControl):
        def checkpoint(self):
            super().checkpoint()
            if timeout is not None and time.perf_counter() - started > timeout:
                raise ScanCancelled('数据采集超过单项目时间上限；不保留部分结果')

    started = time.perf_counter()
    scan = scan_workspace(root, TimedControl())
    latency_ms = (time.perf_counter() - started) * 1000
    scan_id = uuid4().hex
    captured_at = datetime.now(timezone.utc).isoformat()
    rows = [{'case_id': c['candidate_id'], 'group': scan['root'], 'expected': None,
             'human_verified': False, 'group_verified': False, 'label_origin': 'unlabeled_scan',
             'scan_id': scan_id, 'scan_root': scan['root'], 'captured_at': captured_at,
             'scan_latency_ms': latency_ms, 'candidate': c} for c in scan['candidates']]
    return rows, {'root': scan['root'], 'scan_id': scan_id, 'captured_at': captured_at,
                  'scan_latency_ms': latency_ms, 'scanned_entries': scan['scanned_entries'],
                  'candidates': len(rows), 'eligible': sum(c['eligible'] for c in scan['candidates']),
                  'skipped': scan['skipped'], 'source_independence': 'UNVERIFIED'}

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    # One root is one provisional group; nested manifests are not independent.
    rows, _ = collect(args.root)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Collected {len(rows)} directory candidates. Labels require manual verification.")
