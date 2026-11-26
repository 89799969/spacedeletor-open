"""Offline human review and strict joining of annotations to scan evidence."""
import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.dataset_groups import normalize_groups, canonical_group


def load_source(path):
    raw = path.read_bytes()
    rows = json.loads(raw)
    if not isinstance(rows, list) or not rows:
        raise ValueError('需要非空候选数组')
    ids = [row.get('case_id') for row in rows]
    if any(not isinstance(i, str) or not i for i in ids) or len(ids) != len(set(ids)):
        raise ValueError('case_id 必须存在且唯一')
    if any(type(r.get('candidate', {}).get('eligible')) is not bool for r in rows):
        raise ValueError('候选资格必须是布尔值')
    return rows, hashlib.sha256(raw).hexdigest()


def render(source, output):
    rows, digest = load_source(source)
    payload = {'dataset_sha256': digest, 'rule_candidates': sum(r['candidate']['eligible'] for r in rows),
               'rows': [r for r in rows if not r['candidate']['eligible']]}
    # Prevent local paths or rule evidence from closing the inert JSON script.
    encoded = json.dumps(payload, ensure_ascii=False).replace('&', '\\u0026').replace('<', '\\u003c').replace('>', '\\u003e')
    template = (Path(__file__).parent / 'assets' / 'label_review.html').read_text(encoding='utf-8')
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(template.replace('__PAYLOAD__', encoded), encoding='utf-8')
    return len(payload['rows'])


def join_annotations(source, annotations):
    rows, digest = load_source(source)
    if annotations.get('schema_version') != 1 or annotations.get('dataset_sha256') != digest:
        raise ValueError('标注与候选快照版本不匹配')
    source_by_id = {row['case_id']: row for row in rows}
    labels, seen = [], set()
    values = annotations.get('annotations')
    if not isinstance(values, list) or not values:
        raise ValueError('没有完成核验的标注')
    for note in values:
        case_id = note.get('case_id')
        if case_id not in source_by_id or case_id in seen:
            raise ValueError('未知或重复 case_id')
        seen.add(case_id)
        row = source_by_id[case_id]
        if row['candidate']['eligible']:
            raise ValueError('已有规则资格的候选不能混入建议路由标签')
        if note.get('decision') not in {'RETAIN', 'REVIEW'}:
            raise ValueError('建议标签只能是 RETAIN 或 REVIEW')
        if note.get('human_verified') is not True or note.get('group_verified') is not True:
            raise ValueError('标签和来源分组必须由人工明确核验')
        for field in ('reason', 'reviewer', 'source_family'):
            if not isinstance(note.get(field), str) or not note[field].strip():
                raise ValueError(f'缺少人工标注字段：{field}')
        family = canonical_group(note['source_family'])
        if len(family) > 120 or any(ord(c) < 32 for c in family):
            raise ValueError('来源名称过长或包含控制字符')
        try:
            stamp = datetime.fromisoformat(note['reviewed_at'].replace('Z', '+00:00'))
            if stamp.tzinfo is None:
                raise ValueError()
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ValueError('人工标注时间需要有效时区') from None
        labels.append({**row, 'original_group': row['group'], 'group': 'human-source:' + family,
                       'expected': note['decision'], 'human_verified': True, 'group_verified': True,
                       'label_origin': 'human_offline_review', 'label_reason': note['reason'].strip(),
                       'reviewer': note['reviewer'].strip(), 'reviewed_at': note['reviewed_at'],
                       'source_dataset_sha256': digest})
    return normalize_groups(labels)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    page = actions.add_parser('render')
    page.add_argument('source', type=Path)
    page.add_argument('--output', required=True, type=Path)
    merge = actions.add_parser('import')
    merge.add_argument('source', type=Path)
    merge.add_argument('annotations', type=Path)
    merge.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    if args.output.resolve() == args.source.resolve():
        parser.error('不能覆盖原始候选快照')
    if args.action == 'render':
        print(f'{render(args.source, args.output)} unresolved candidates in offline review page.')
    else:
        if args.output.exists():
            parser.error('标注输出已存在，请使用新文件名保留历史')
        labels = join_annotations(args.source, json.loads(args.annotations.read_text(encoding='utf-8')))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(labels, ensure_ascii=False, indent=2), encoding='utf-8')
        print(f'Imported {len(labels)} human labels; no training or cloud calls performed.')
