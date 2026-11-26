"""Benchmarking script for SpaceDeletor comparison test arms (R0, R1, R2, R3, OLD).

Follows SPACE_COMPARISON_TEST_PLAN.md:
- R0: Full streaming metadata enumeration and aggregation, no purpose recognition.
- R1: Full metadata + per-directory recognition check.
- R2: Full metadata + semantic boundary aggregation (default candidate).
- R3: Physical pruning when boundary encountered (experimental).
- OLD: Legacy workspace scanner (only within supported project fixtures).

Records wall-clock time, memory peak RSS, scandir calls, entries, recognizer calls, marker reads, content reads.
Outputs comparison-raw.jsonl and comparison-summary.json.
"""
import argparse
import json
import os
from pathlib import Path
import random
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.space.scanner import SpaceScanner
from app.space.recognizers import PurposeRecognizer
from app.space.sources import NativeDirectorySource
from app.space.store import SpaceStore
from app.space.models import Session, PolicyRecord
from app.workspace.scanner import scan_workspace


def get_peak_rss_bytes() -> int:
    """Get peak working set memory in bytes."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        kernel32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

        counters = PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        handle = kernel32.GetCurrentProcess()
        if psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return counters.PeakWorkingSetSize
    return 0


def run_benchmark_arm(
    run_id: str,
    fixture_name: str,
    fixture_dir: Path,
    mode: str,
    iteration: int,
    db_dir: Path,
) -> dict:
    db_file = db_dir / f"bench_{fixture_name}_{mode}_{iteration}.sqlite"
    if db_file.exists():
        db_file.unlink()

    store = SpaceStore(db_file)
    source = NativeDirectorySource()
    scanner = SpaceScanner(store, source)

    sess_id = f"bench_sess_{fixture_name}_{mode}_{iteration}"
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    sess = Session(sess_id, str(fixture_dir), "bench_vol", {}, None, 1, now_iso, now_iso)
    pol = PolicyRecord(sess_id, 1, [], [], now_iso)
    store.create_session(sess, pol)

    t0 = time.perf_counter()

    if mode == "OLD":
        # Legacy scanner
        res = scan_workspace(fixture_dir)
        total_time = time.perf_counter() - t0
        peak_rss = get_peak_rss_bytes()
        return {
            "run_id": run_id,
            "fixture": fixture_name,
            "mode": mode,
            "iteration": iteration,
            "duration_seconds": total_time,
            "peak_rss_bytes": peak_rss,
            "files_count": len(res.candidates),
            "logical_bytes": sum(c.size_bytes for c in res.candidates if c.size_bytes),
            "entries_enumerated": len(res.candidates),
            "scandir_calls": None,
            "recognizer_calls": None,
            "marker_bytes_read": None,
            "content_bytes_read": 0,
            "coverage": res.coverage.status,
            "db_size_bytes": None,
        }

    # Space Scanner modes: R0, R1, R2, R3
    scan_mode = "experiment_pruned" if mode == "R3" else "full_metadata"
    scan_metrics = scanner.scan(sess_id, 1, fixture_dir, mode=scan_mode)

    rec_metrics = {"recognizer_calls": 0, "marker_bytes_read": 0, "units_found": 0}
    if mode == "R1":
        rec = PurposeRecognizer(store)
        rec_metrics = rec.run_recognition(sess_id, 1, mode="full_recognition")
    elif mode == "R2":
        rec = PurposeRecognizer(store)
        rec_metrics = rec.run_recognition(sess_id, 1, mode="semantic_boundary")

    total_time = time.perf_counter() - t0
    peak_rss = get_peak_rss_bytes()
    db_size = db_file.stat().st_size if db_file.exists() else 0

    return {
        "run_id": run_id,
        "fixture": fixture_name,
        "mode": mode,
        "iteration": iteration,
        "duration_seconds": total_time,
        "peak_rss_bytes": peak_rss,
        "files_count": scan_metrics["files_count"],
        "dirs_count": scan_metrics["dirs_count"],
        "logical_bytes": scan_metrics["logical_bytes"],
        "entries_enumerated": scan_metrics["entries_enumerated"],
        "scandir_calls": scan_metrics["scandir_calls"],
        "recognizer_calls": rec_metrics.get("recognizer_calls", 0),
        "marker_bytes_read": rec_metrics.get("marker_bytes_read", 0),
        "units_found": rec_metrics.get("units_found", 0),
        "content_bytes_read": scan_metrics["content_bytes_read"],
        "coverage": scan_metrics["coverage"],
        "db_size_bytes": db_size,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True, help="Run ID matching fixture run")
    parser.add_argument("--profiles", default="F1,F2", help="Fixtures to test e.g. F1,F2")
    parser.add_argument("--modes", default="R0,R1,R2,R3", help="Modes: R0,R1,R2,R3,OLD")
    parser.add_argument("--warmups", type=int, default=1, help="Number of unmeasured warmups")
    parser.add_argument("--repeats", type=int, default=5, help="Number of measured repeats")
    parser.add_argument("--seed", type=int, default=20261114, help="Random seed for execution order shuffle")
    args = parser.parse_args()

    base_dir = ROOT / ".runtime/space-acceptance" / args.run_id
    fixtures_dir = base_dir / "fixtures"
    if not fixtures_dir.exists():
        parser.error(f"Fixtures directory does not exist: {fixtures_dir}. Run create_space_fixtures.py first.")

    raw_file = base_dir / "comparison-raw.jsonl"
    summary_file = base_dir / "comparison-summary.json"

    profiles = [p.strip() for p in args.profiles.split(",") if p.strip()]
    modes = [m.strip() for m in args.modes.split(",") if m.strip()]

    bench_db_dir = base_dir / "bench_dbs"
    bench_db_dir.mkdir(parents=True, exist_ok=True)

    rng = random.Random(args.seed)

    print(f"Starting SpaceDeletor benchmark for run {args.run_id}...")
    print(f"  Profiles: {profiles}, Modes: {modes}, Warmups: {args.warmups}, Repeats: {args.repeats}")

    # Build matrix of (profile, mode)
    tasks = []
    for prof in profiles:
        for mode in modes:
            tasks.append((prof, mode))

    # Warmups
    print("\n--- Running Warmups ---")
    for prof, mode in tasks:
        p_dir = fixtures_dir / prof
        if not p_dir.exists():
            continue
        print(f"  Warmup: {prof} [{mode}]...", flush=True)
        run_benchmark_arm(args.run_id, prof, p_dir, mode, iteration=-1, db_dir=bench_db_dir)

    # Measured runs
    print("\n--- Running Measured Repeats ---")
    runs_matrix = []
    for it in range(args.repeats):
        shuffled = list(tasks)
        rng.shuffle(shuffled)
        for prof, mode in shuffled:
            runs_matrix.append((prof, mode, it))

    raw_records = []
    with open(raw_file, "w", encoding="utf-8") as raw_out:
        for prof, mode, it in runs_matrix:
            p_dir = fixtures_dir / prof
            if not p_dir.exists():
                continue
            print(f"  Measuring {prof} [{mode}] (repeat {it+1}/{args.repeats})...", flush=True)
            rec = run_benchmark_arm(args.run_id, prof, p_dir, mode, iteration=it, db_dir=bench_db_dir)
            raw_records.append(rec)
            raw_out.write(json.dumps(rec, ensure_ascii=False) + "\n")
            raw_out.flush()

    # Summarize
    summary = {
        "run_id": args.run_id,
        "profiles": profiles,
        "modes": modes,
        "repeats": args.repeats,
        "seed": args.seed,
        "results": {},
    }

    from statistics import median, mean

    for prof in profiles:
        summary["results"][prof] = {}
        for mode in modes:
            matched = [r for r in raw_records if r["fixture"] == prof and r["mode"] == mode]
            if not matched:
                continue
            durations = [r["duration_seconds"] for r in matched]
            peak_rss = [r["peak_rss_bytes"] for r in matched]
            rec_calls = [r.get("recognizer_calls") or 0 for r in matched]
            marker_bytes = [r.get("marker_bytes_read") or 0 for r in matched]
            logical_bytes = matched[0]["logical_bytes"]
            files_count = matched[0]["files_count"]
            coverage = matched[0]["coverage"]
            content_read = matched[0]["content_bytes_read"]

            summary["results"][prof][mode] = {
                "samples": len(matched),
                "duration_median_sec": median(durations),
                "duration_min_sec": min(durations),
                "duration_max_sec": max(durations),
                "duration_mean_sec": mean(durations),
                "peak_rss_median_bytes": median(peak_rss),
                "peak_rss_max_bytes": max(peak_rss),
                "files_count": files_count,
                "logical_bytes": logical_bytes,
                "coverage": coverage,
                "content_bytes_read": content_read,
                "recognizer_calls_median": median(rec_calls),
                "marker_bytes_read_median": median(marker_bytes),
            }

    # Decision ratios
    if "F2" in summary["results"]:
        f2_res = summary["results"]["F2"]
        if "R0" in f2_res and "R2" in f2_res and f2_res["R0"]["duration_median_sec"] > 0:
            summary["f2_r2_over_r0_ratio"] = f2_res["R2"]["duration_median_sec"] / f2_res["R0"]["duration_median_sec"]
        if "R1" in f2_res and "R2" in f2_res and f2_res["R1"]["duration_median_sec"] > 0:
            summary["f2_r2_over_r1_ratio"] = f2_res["R2"]["duration_median_sec"] / f2_res["R1"]["duration_median_sec"]

    summary_file.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nBenchmark completed successfully! Summary written to {summary_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
