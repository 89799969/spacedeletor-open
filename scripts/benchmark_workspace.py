"""Compare the production advice router. No real deletions; no mock model scores."""
import argparse
import json
import hashlib
import math
import os
import statistics
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.workspace.triage import AdviceRouter, advise, cloud_advice, llm_configuration, CLOUD_MAX_OUTPUT_TOKENS
from scripts.dataset_groups import normalize_groups, canonical_group
from scripts.advice_metrics import advice_quality, compare_call_tradeoff
from scripts.workspace_fixtures import run_scenarios


class CloudCallBudget:
    """One allowance for the entire replay, including failures; no retries."""
    def __init__(self, limit, cloud):
        self.limit, self.cloud, self.used = limit, cloud, 0

    def __call__(self, candidate):
        if self.used >= self.limit:
            raise ValueError('整轮云调用上限已达到，未启动新调用')
        self.used += 1
        return self.cloud(candidate)


def require_cloud_configuration():
    if os.getenv('SPACEDELETOR_ENABLE_CLOUD') != '1':
        raise ValueError('云端评测未启用；没有开始模型调用')
    base, key, model = llm_configuration()
    if not base or not key or key == 'your_api_key_here' or not model:
        raise ValueError('云端配置不完整；没有开始模型调用')


def batch_latency(rows, details):
    for row in rows:
        value = row.get('scan_latency_ms')
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
            raise ValueError('扫描耗时必须为有限的非负数')
    if any(not r.get('scan_id') or 'scan_latency_ms' not in r for r in rows):
        return {'status': 'UNAVAILABLE', 'reason': '缺少扫描 ID 或扫描耗时，不能确定独立扫描样本'}
    batches = {}
    for row, result in zip(rows, details):
        scan_id, scan_ms = row['scan_id'], row['scan_latency_ms']
        if not isinstance(scan_ms, (int, float)) or not math.isfinite(scan_ms) or scan_ms < 0:
            raise ValueError('扫描耗时必须为有限的非负数')
        batch = batches.setdefault(scan_id, {'scan_ms': scan_ms, 'advice_ms': 0})
        if batch['scan_ms'] != scan_ms:
            raise ValueError('同一扫描 ID 的耗时不一致')
        batch['advice_ms'] += result['latency_ms']
    samples = [b['scan_ms'] + b['advice_ms'] for b in batches.values()]
    return {'status': 'COMPUTED', 'scans': len(samples), 'p50_ms': statistics.median(samples),
            'p95_ms': sorted(samples)[max(0, math.ceil(len(samples) * .95) - 1)],
            'basis': 'Stored scan time counted once + serial advice replay time; not newly measured UI latency'}


def fixtures(base):
    rows, _ = run_scenarios(base)
    return rows


def benchmark(rows, model_dir=None, use_cloud=False, max_cloud_calls=None):
    if not rows or any(r.get("expected") not in {"CLEAN", "REVIEW", "RETAIN"} for r in rows):
        raise ValueError("评测需要独立标注的期望结果")
    ids = [r.get('case_id') for r in rows]
    if any(not isinstance(value, str) or not value for value in ids) or len(ids) != len(set(ids)):
        raise ValueError('评测 case_id 必须存在且不重复；重复采集的同一候选不能扩充样本数')
    rows = normalize_groups(rows)
    # Validate scan identity before any paid replay starts.
    batch_latency(rows, [{'latency_ms': 0} for _ in rows])
    cloud_upper_bound = sum(not r['candidate']['eligible'] for r in rows) * (2 if model_dir else 1)
    if use_cloud:
        if any(r.get('human_verified') is not True or r.get('group_verified') is not True
               or not isinstance(r.get('group'), str) or not r['group'].strip() for r in rows):
            raise ValueError('真实云评测需要人工标签与人工核验的来源分组；未启动调用')
        if type(max_cloud_calls) is not int or max_cloud_calls < 1:
            raise ValueError('真实云评测需要明确的整轮云调用上限；未启动调用')
        if cloud_upper_bound > max_cloud_calls:
            raise ValueError(f'整轮最坏调用数 {cloud_upper_bound} 超过上限 {max_cloud_calls}，请减少样本；未启动调用')
        require_cloud_configuration()
    bounded_cloud = CloudCallBudget(max_cloud_calls, cloud_advice) if use_cloud else None
    router = AdviceRouter(model_dir)
    if router.config:
        seen_groups = {canonical_group(g) for g in router.config["split_groups"]["train"] + router.config["split_groups"]["calibration"]}
        if any(r.get("group") in seen_groups for r in rows):
            raise ValueError("评测分组与训练或校准分组重叠，拒绝生成成绩")
    report = {"schema_version": 3,
              "source": "human_verified" if all(r.get("human_verified") is True for r in rows) else "synthetic_or_unverified",
              "scope": "扫描与生产建议路由；不包含真实回收站执行", "cases": len(rows), "strategies": {}, "details": {}}
    report["dataset_sha256"] = hashlib.sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    report["model_sha256"] = router.config["model_sha256"] if router.config else None
    report["latency_scope"] = "候选建议耗时单独测量；带扫描 ID 时将存量扫描耗时与串行建议回放归并，不作为真实界面端到端或总体尾延迟"
    report['cloud_budget'] = {'enabled': use_cloud, 'max_function_invocations': max_cloud_calls if use_cloud else None,
                              'preflight_worst_case_invocations': cloud_upper_bound if use_cloud else 0,
                              'max_output_tokens_per_call': CLOUD_MAX_OUTPUT_TOKENS,
                              'scope': 'All strategies combined; attempts include failures; not a currency or total-token budget'}
    for strategy in ("rules", "rules_ml", "rules_llm", "cascade"):
        if strategy in {"rules_ml", "cascade"} and not model_dir:
            report["strategies"][strategy] = {"status": "NOT_RUN", "reason": "缺少人工核验数据训练的目录路由模型"}
            continue
        if strategy in {"rules_llm", "cascade"} and not use_cloud:
            report["strategies"][strategy] = {"status": "NOT_RUN", "reason": "未启用真实模型调用，不生成模拟成绩"}
            continue
        details = []
        for row in rows:
            result = advise(row["candidate"], strategy, router, bounded_cloud)
            latency = result["latency_ms"] + row.get("scan_latency_ms", 0)
            details.append({"case_id": row["case_id"], "expected": row["expected"], **result,
                            "candidate_scan_plus_advice_ms": latency})
        clean = [r for r in details if r["decision"] == "CLEAN"]
        expected_bytes = sum(r["candidate"]["size_bytes"] for r in rows if r["expected"] == "CLEAN")
        correct_bytes = sum(row["candidate"]["size_bytes"] for row, result in zip(rows, details) if result["decision"] == row["expected"] == "CLEAN")
        calls = sum(r['cloud_calls'] for r in details)
        token_receipts = [r['usage']['total_tokens'] for r in details if r['cloud_calls']
                          and isinstance(r.get('usage'), dict)
                          and type(r['usage'].get('total_tokens')) is int and r['usage']['total_tokens'] >= 0]
        missing_receipts = calls - len(token_receipts)
        report["strategies"][strategy] = {"status": "COMPLETED", "accuracy": sum(r["decision"] == r["expected"] for r in details) / len(details),
            "wrong_clean_suggestions": sum(r["expected"] != "CLEAN" for r in clean),
            "clean_precision": sum(r["expected"] == "CLEAN" for r in clean) / len(clean) if clean else None,
            "clean_byte_coverage": correct_bytes / expected_bytes if expected_bytes else None,
            "rule_fraction": sum(r["route"] == "rule" for r in details) / len(details),
            "ml_fraction": sum(r["route"] == "ml" for r in details) / len(details),
            "cloud_function_invocations": calls,
            "call_count_scope": "Advice function invocations; failed preconditions are rejected before replay; not an HTTP request or billing count",
            "recorded_tokens": sum(token_receipts), "token_receipts_present": len(token_receipts),
            "token_receipts_missing": missing_receipts,
            "total_tokens": sum(token_receipts) if missing_receipts == 0 else None,
            "token_comparison_ready": calls > 0 and missing_receipts == 0,
            "cost_comparison_ready": False, "cost_scope": "No price or billing receipts; monetary cost is not estimated",
            "errors": sum("error" in r for r in details),
            "advice_p50_ms": statistics.median(r['latency_ms'] for r in details),
            "advice_p95_ms": sorted(r['latency_ms'] for r in details)[max(0, math.ceil(len(details)*.95)-1)],
            "workspace_batch_latency": batch_latency(rows, details),
            "advice_quality": advice_quality(rows, details)}
        report["details"][strategy] = details
    report['cloud_budget']['function_invocations_used'] = bounded_cloud.used if bounded_cloud else 0
    report['call_quality_tradeoff'] = compare_call_tradeoff(report)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", type=Path)
    parser.add_argument("--model-dir", type=Path)
    parser.add_argument("--cloud", action="store_true", help="Makes paid model calls; disabled by default")
    parser.add_argument('--max-cloud-calls', type=int, help='Required with --cloud; allowance shared by all strategies')
    parser.add_argument("--output", type=Path, default=Path("reports/workspace_benchmark.json"))
    args = parser.parse_args()
    if args.dataset:
        rows = json.loads(args.dataset.read_text(encoding="utf-8"))
        report = benchmark(rows, args.model_dir, args.cloud, args.max_cloud_calls)
    else:
        with tempfile.TemporaryDirectory(prefix="spacedeletor-functional-") as temporary:
            rows, checks = run_scenarios(Path(temporary))
            report = benchmark(rows, args.model_dir, args.cloud, args.max_cloud_calls)
            report['functional_scenarios'] = checks
            report['fixture_scope'] = {'origin': 'synthetic_functional_contract',
                                      'location': 'OS temporary directory, outside the product workspace',
                                      'scenarios': len(checks), 'passed': sum(c['passed'] for c in checks),
                                      'real_ai_effectiveness': 'NOT_MEASURED',
                                      'note': 'Synthetic scenarios are not independent real projects or human training labels.'}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "details"}, ensure_ascii=False, indent=2))
