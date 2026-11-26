"""Prepare an offline, label-blind request preview; never makes model calls."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.workspace.triage import cloud_evidence, CLOUD_TIMEOUT_SECONDS, CLOUD_MAX_OUTPUT_TOKENS
from scripts.review_workspace_labels import load_source
from scripts.dataset_groups import normalize_groups


def select_rows(rows, limit):
    if type(limit) is not int or limit < 1:
        raise ValueError('试跑样本上限必须为正整数')
    remaining = sorted((r for r in normalize_groups(rows) if not r['candidate']['eligible']), key=lambda r: r['case_id'])
    selected, groups, kinds = [], set(), set()
    while remaining and len(selected) < limit:
        # Labels and correctness are intentionally absent from selection.
        def novelty(row):
            group = row.get('group') or row.get('scan_root')
            return (int(group not in groups) + int(row['candidate']['kind'] not in kinds), int(group not in groups))
        row = max(remaining, key=novelty)
        remaining.remove(row)
        selected.append(row)
        groups.add(row.get('group') or row.get('scan_root'))
        kinds.add(row['candidate']['kind'])
    return selected


def prepare(source, *, limit=12):
    rows, source_hash = load_source(source)
    selected = select_rows(rows, limit)
    if not selected:
        raise ValueError('没有需要建议复核的候选')
    previews = []
    for row in selected:
        body = cloud_evidence(row['candidate'])
        body_hash = hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        previews.append({'case_id': row['case_id'], 'body': body, 'body_sha256': body_hash})
    labeled = sum(r.get('human_verified') is True and r.get('group_verified') is True
                  and r.get('expected') in {'RETAIN', 'REVIEW'} for r in selected)
    plan = {'schema_version': 1, 'operation': 'offline_preview_only',
            'status': 'PREVIEW_READY_LABELS_PENDING' if labeled < len(selected) else 'PREVIEW_READY_AUTHORIZATION_PENDING',
            'source_dataset_sha256': source_hash,
            'selection': {'policy': 'Prefer new source group and kind; ties by case_id; no labels used',
                          'case_ids': [r['case_id'] for r in selected], 'cases': len(selected),
                          'provisional_groups': len({r.get('group') or r.get('scan_root') for r in selected}),
                          'kinds': dict(Counter(r['candidate']['kind'] for r in selected)),
                          'verified_labels_and_groups': labeled,
                          'note': '来源尚未核验时分组只用于覆盖目录，不证明项目独立性；标签导入后重新准备预览。'},
            'proposed_budget': {'max_function_invocations': len(selected), 'strategies': ['rules', 'rules_llm'],
                                'automatic_retries': 0, 'timeout_seconds_per_call': CLOUD_TIMEOUT_SECONDS,
                                'max_output_tokens_per_call': CLOUD_MAX_OUTPUT_TOKENS,
                                'provider_and_currency_budget': 'NOT_APPROVED',
                                'note': '函数调用数和输出 Token 上限不是货币预算或总 Token 消耗。'},
            'actual_cloud_calls': 0, 'training': 'NOT_RUN', 'request_previews': previews}
    return plan, selected


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--limit', type=int, default=12)
    args = parser.parse_args()
    plan, selected = prepare(args.source, limit=args.limit)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for name, value in [('preview.json', plan), ('selected.json', selected)]:
        output = args.output_dir / name
        if output.exists() or output.resolve() == args.source.resolve():
            parser.error('预览输出已存在或覆盖源文件，请使用新目录保留历史')
    for name, value in [('preview.json', plan), ('selected.json', selected)]:
        (args.output_dir / name).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({k: plan[k] for k in ('status', 'selection', 'actual_cloud_calls')}, ensure_ascii=False))
