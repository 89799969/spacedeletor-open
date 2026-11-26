import pytest
from app.workspace.triage import advise


def candidate(eligible=False):
    return {"eligible": eligible, "kind": "node_modules", "size_bytes": 100, "file_count": 1,
            "project": "example", "context": {}, "evidence": []}


def test_rule_evidence_avoids_cloud():
    result = advise(candidate(True), "rules_llm", cloud=lambda _: pytest.fail("unexpected cloud call"))
    assert result["decision"] == "CLEAN"
    assert result["cloud_calls"] == 0


def test_cloud_cannot_grant_execution():
    result = advise(candidate(), "rules_llm", cloud=lambda _: {"decision": "CLEAN"})
    assert result["decision"] == "REVIEW"
    assert result["eligible"] is False
    assert result["route"] == "fallback"


def test_cloud_failure_keeps_review():
    def fail(_):
        raise TimeoutError("simulated timeout")
    result = advise(candidate(), "rules_llm", cloud=fail)
    assert result["decision"] == "REVIEW"
    assert result["cloud_calls"] == 1


def test_ml_keep_bypasses_cloud_without_changing_eligibility():
    class Router:
        def classify(self, _):
            return {"decision": "RETAIN", "review_probability": .01}
    result = advise(candidate(), "cascade", Router(), lambda _: pytest.fail("unexpected cloud call"))
    assert result["route"] == "ml"
    assert result["eligible"] is False


def test_benchmark_missing_models_are_not_fake_scores():
    from scripts.benchmark_workspace import benchmark
    report = benchmark([{"case_id": "unknown-output", "expected": "REVIEW", "candidate": candidate()}])
    assert report["strategies"]["rules_ml"]["status"] == "NOT_RUN"
    assert report["strategies"]["rules_llm"]["status"] == "NOT_RUN"


def test_benchmark_verification_flag_is_boolean_not_truthiness():
    from scripts.benchmark_workspace import benchmark
    report = benchmark([{'case_id': 'unverified', 'expected': 'REVIEW',
                         'human_verified': 'false', 'candidate': candidate()}])
    assert report['source'] == 'synthetic_or_unverified'


def test_benchmark_missing_token_receipt_is_not_zero_cost(monkeypatch):
    import scripts.benchmark_workspace as bench
    monkeypatch.setattr(bench, 'require_cloud_configuration', lambda: None, raising=False)
    def failed(_):
        raise TimeoutError('test-only transport failure')
    monkeypatch.setattr(bench, 'cloud_advice', failed)
    report = bench.benchmark([{'case_id': 'failed-call', 'expected': 'REVIEW',
                              'human_verified': True, 'group_verified': True, 'group': 'test-only',
                              'candidate': candidate()}], use_cloud=True, max_cloud_calls=1)
    score = report['strategies']['rules_llm']
    assert score['cloud_function_invocations'] == 1
    assert score['token_receipts_missing'] == 1
    assert score['total_tokens'] is None
    assert score['cost_comparison_ready'] is False


def test_benchmark_pipeline_latency_counts_each_scan_once():
    from scripts.benchmark_workspace import benchmark
    rows = [{'case_id': f'case-{i}', 'group': group, 'scan_id': group,
             'scan_latency_ms': latency, 'expected': 'REVIEW', 'candidate': candidate()}
            for i, (group, latency) in enumerate([('scan-a', 10)] * 3 + [('scan-b', 90)])]
    score = benchmark(rows)['strategies']['rules']
    latency = score['workspace_batch_latency']
    assert latency['scans'] == 2
    assert 50 <= latency['p50_ms'] < 55
    assert latency['p95_ms'] >= 90


def test_cloud_preflight_rejects_disabled_configuration_before_calls(monkeypatch):
    import scripts.benchmark_workspace as bench
    monkeypatch.delenv('SPACEDELETOR_ENABLE_CLOUD', raising=False)
    monkeypatch.setattr(bench, 'cloud_advice', lambda _: pytest.fail('unconfigured cloud invoked'))
    with pytest.raises(ValueError, match='云端'):
        bench.benchmark([{'case_id': 'disabled', 'expected': 'REVIEW', 'human_verified': True,
                         'group_verified': True, 'group': 'test-only', 'candidate': candidate()}],
                        use_cloud=True, max_cloud_calls=1)


def test_training_rejects_weak_labels(tmp_path):
    pytest.importorskip("lightgbm")
    from scripts.train_workspace_router import train
    with pytest.raises(ValueError, match="人工核验"):
        train([{"expected": "REVIEW", "human_verified": False}] * 30, tmp_path / "model")


def test_training_and_reload_preserve_group_isolation(tmp_path):
    pytest.importorskip("lightgbm")
    from scripts.train_workspace_router import train
    from app.workspace.triage import AdviceRouter
    rows = []
    for group in range(12):
        for index in range(6):
            item = candidate()
            item["size_bytes"] = 100 if index < 3 else 100_000_000
            rows.append({"case_id": f'synthetic-{group}-{index}',
                         "group": f"synthetic-test-project-{group}", "expected": "RETAIN" if index < 3 else "REVIEW",
                         "human_verified": True, "group_verified": True, "candidate": item})
    # These labels verify code paths only; the temporary model is never deployed.
    report = train(rows, tmp_path / "router")
    groups = report["split_groups"]
    assert not set(groups["train"]) & set(groups["calibration"])
    assert not set(groups["test"]) & (set(groups["train"]) | set(groups["calibration"]))
    result = AdviceRouter(tmp_path / "router").classify(candidate())
    assert 0 <= result["review_probability"] <= 1
    assert result["decision"] in {"RETAIN", "REVIEW"}


def test_duplicate_candidate_cannot_inflate_benchmark_or_training(tmp_path, monkeypatch):
    import scripts.benchmark_workspace as bench
    from scripts.train_workspace_router import train
    monkeypatch.setattr(bench, 'cloud_advice', lambda _: pytest.fail('duplicate data must not invoke cloud'))
    rows = [{'case_id': 'one-repeated-candidate', 'group': f'group-{i % 6}',
             'expected': 'REVIEW', 'human_verified': True, 'candidate': candidate()} for i in range(30)]
    with pytest.raises(ValueError, match='case_id'):
        bench.benchmark(rows, use_cloud=True)
    with pytest.raises(ValueError, match='case_id'):
        train(rows, tmp_path / 'rejected-model')
    assert not (tmp_path / 'rejected-model').exists()
