"""Compare preserved scanner and current scanner on identical disposable trees.

This is a local synthetic engineering experiment, not a real-user safety or
model benchmark. Setup and teardown are excluded from scan timings. Both
implementations warm up; timed runs alternate order to reduce cache bias.
"""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.workspace import scanner
from app.workspace.progress import ScanCancelled, ScanControl


def load_baseline():
    path = ROOT / "reports/baselines/scanner_before_metadata.py"
    spec = importlib.util.spec_from_file_location("scanner_baseline", path)
    baseline = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(baseline)
    return baseline


def signature(result):
    # Candidate identifiers, eligibility, evidence, context and snapshot must all
    # agree. Traversal order alone need not be part of the API contract.
    return {"candidates": sorted(result["candidates"], key=lambda row: row["path"]),
            "skipped": sorted(result["skipped"], key=lambda row: row["path"]),
            "scanned_entries": result["scanned_entries"], "eligible_bytes": result["eligible_bytes"]}


def fixture(parent, name, files):
    root = parent / name
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname='benchmark'\nversion='0.1.0'\n")
    (root / "main.py").write_text("pass\n")
    target = root / "target"
    target.mkdir()
    for index in range(files):
        (target / f"{index}.bin").write_bytes(b"synthetic")
    cache = root / "__pycache__"
    cache.mkdir()
    for index in range(32):
        (cache / f"main.cpython-312.opt-{index}.pyc").write_bytes(b"synthetic bytecode")
    return root


def measure(module, root, *, count_calls=False):
    calls = 0
    original = Path.stat
    def counted(path, *args, **kwargs):
        nonlocal calls
        calls += 1
        return original(path, *args, **kwargs)
    start = time.perf_counter()
    if count_calls:
        with patch.object(Path, "stat", counted):
            result = module.scan_workspace(root)
    else:
        result = module.scan_workspace(root)
    return result, (time.perf_counter() - start) * 1000, calls


def evaluate(root, baseline, repeats):
    expected = signature(baseline.scan_workspace(root))
    actual = signature(scanner.scan_workspace(root))
    if actual != expected:
        old = {row['path']: row for row in expected['candidates']}
        new = {row['path']: row for row in actual['candidates']}
        differences = [{'path': path, 'changed_fields': [key for key in set(old.get(path, {})) | set(new.get(path, {}))
                        if old.get(path, {}).get(key) != new.get(path, {}).get(key)]}
                       for path in set(old) | set(new) if old.get(path) != new.get(path)]
        raise AssertionError(json.dumps({'candidate_changes': differences,
                                         'entries': [expected['scanned_entries'], actual['scanned_entries']],
                                         'skipped_equal': expected['skipped'] == actual['skipped']}))
    times = {"baseline": [], "current": []}
    for index in range(repeats):
        order = [("baseline", baseline), ("current", scanner)]
        if index % 2:
            order.reverse()
        for name, module in order:
            result, elapsed, _ = measure(module, root)
            assert signature(result) == expected, f"Behavior changed in {name}"
            times[name].append(round(elapsed, 2))
    summary = {}
    for name, module in [("baseline", baseline), ("current", scanner)]:
        result, _, count = measure(module, root, count_calls=True)
        assert signature(result) == expected
        summary[name] = {"runs_ms": times[name], "median_ms": round(statistics.median(times[name]), 2),
                         "metadata_calls": count}
    baseline_ms, current_ms = summary["baseline"]["median_ms"], summary["current"]["median_ms"]
    return {"entries": expected["scanned_entries"], "candidates": len(expected["candidates"]),
            "eligible": sum(row["eligible"] for row in expected["candidates"]),
            "eligible_bytes": expected["eligible_bytes"],
            "candidate_bytes": sum(row["size_bytes"] for row in expected["candidates"]),
            "full_candidate_contract_equal": True, **summary,
            "median_reduction_percent": round(100 * (baseline_ms - current_ms) / baseline_ms, 2)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=4)
    parser.add_argument("--stress-files", type=int, default=95_000)
    parser.add_argument("--resume-real", action="store_true", help="Keep captured fixture runs and recheck the live project")
    args = parser.parse_args()
    if not 2 <= args.repeats <= 10 or not 1000 <= args.stress_files <= 99_900:
        parser.error("Use 2..10 repeats and 1000..99900 stress files")
    baseline = load_baseline()
    path = ROOT / "reports/scan_metadata_tradeoff.json"
    def save():
        path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    report = {"synthetic": True, "timing_excludes_fixture_setup": True,
              "warmup_and_alternating_order": True, "repeats": args.repeats,
              "baseline_sha256": hashlib.sha256((ROOT / "reports/baselines/scanner_before_metadata.py").read_bytes()).hexdigest(),
              "current_sha256": hashlib.sha256((ROOT / "app/workspace/scanner.py").read_bytes()).hexdigest(),
              "python": sys.version.split()[0], "cases": {}}
    if args.resume_real:
        previous = json.loads(path.read_text(encoding="utf-8"))
        assert previous['baseline_sha256'] == report['baseline_sha256']
        assert previous['current_sha256'] == report['current_sha256']
        report = previous
        print("Rechecking actual project, read-only", flush=True)
        try:
            report['real_project'] = evaluate(ROOT, baseline, args.repeats)
        except AssertionError as exc:
            report['real_project_recheck'] = {'status': 'INCONSISTENT', 'detail': str(exc)}
            save()
            raise
        report['real_project_recheck'] = {'status': 'COMPLETED'}
        save()
        print(json.dumps(report['real_project']), flush=True)
        return
    with tempfile.TemporaryDirectory(prefix="scan-tradeoff-", dir=ROOT / ".runtime") as raw:
        parent = Path(raw).resolve()
        assert parent.is_relative_to((ROOT / ".runtime").resolve())
        for name, files in [("medium", 10_000), ("near_limit", args.stress_files)]:
            print(f"Preparing {name}: {files} files", flush=True)
            root = fixture(parent, name, files)
            print(f"Measuring {name}", flush=True)
            report["cases"][name] = evaluate(root, baseline, args.repeats)
            save()
            print(json.dumps({name: report["cases"][name]}), flush=True)
            if name == "medium":
                requested = []
                control = ScanControl(callback=lambda progress: (
                    requested.append(time.perf_counter()), control.cancelled.set()
                ) if progress["entries_checked"] >= 100 else None)
                try:
                    scanner.scan_workspace(root, control)
                    raise AssertionError("Cancellation was ignored")
                except ScanCancelled:
                    report["cancellation_checkpoint_ms"] = round((time.perf_counter() - requested[0]) * 1000, 3)
                for module in [baseline, scanner]:
                    try:
                        module.scan_workspace(root, ScanControl(max_entries=500))
                        raise AssertionError("Budget was ignored")
                    except scanner.ScanLimitExceeded:
                        pass
                report["budget_enforced_both"] = True
                save()
        print("Measuring actual project, read-only", flush=True)
        try:
            report["real_project"] = evaluate(ROOT, baseline, args.repeats)
        except AssertionError as exc:
            report['real_project'] = {'status': 'INCONSISTENT', 'detail': str(exc)}
            save()
            raise
    save()
    print(f"Report: {path}", flush=True)


if __name__ == "__main__":
    main()
