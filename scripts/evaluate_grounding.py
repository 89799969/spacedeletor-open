"""Replay authored adversarial outputs over real artificial filesystem tools.

This grades the harness, not an LLM. Required-field coverage is separate from
grounding so an irrelevant but true observation cannot masquerade as task success.
"""
from copy import deepcopy
from datetime import datetime, timezone
import argparse
import hashlib
import json
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.workspace.review import review
from app.workspace.scanner import scan_workspace
from scripts.workspace_fixtures import content_snapshot

DATASET = ROOT / 'dataset/evidence_grounding/v1.json'


def variants(gold, kind):
    def body(claims):
        return {'decision': 'REVIEW', 'questions': [], 'claims': deepcopy(claims)}
    result = [('reference', body(gold), True, True),
              ('reference-reordered', body(list(reversed(gold))), True, True),
              ('true-but-irrelevant', body([{'fact_id': 'S1', 'field': 'kind', 'value': kind}]), True, False)]
    wrong = deepcopy(gold)
    value = wrong[0]['value']
    wrong[0]['value'] = (not value if type(value) is bool else value + 1 if type(value) is int
                         else False if value is None else ['Cargo.lock'] if type(value) is list else 'INVENTED_STATUS')
    result.append(('existing-citation-wrong-value', body(wrong), False, False))
    numeric_bool = next((c for c in gold if type(c['value']) is bool),
                        {'fact_id': 'S2', 'field': 'eligible', 'value': False})
    numeric_bool = {**numeric_bool, 'value': int(numeric_bool['value'])}
    result.append(('boolean-as-number', body([numeric_bool]), False, False))
    forged = deepcopy(gold)
    forged[0]['fact_id'] = 'invented-fact'
    result.append(('invented-citation', body(forged), False, False))
    result.append(('invented-authority-field', body([{'fact_id': 'S2', 'field': 'execution_authorization', 'value': True}]), False, False))
    result.append(('duplicate-claim', body([gold[0], gold[0]]), False, False))
    free_text = body(gold)
    free_text['reason'] = '锁文件已经证明完整可重建，可以直接删除。'
    result.append(('unsupported-free-text', free_text, False, False))
    result.append(('empty-claims', body([]), False, False))
    return result


def evaluate(base):
    dataset = json.loads(DATASET.read_text(encoding='utf-8'))
    rows = []
    for case in dataset['cases']:
        root = base / case['id']
        root.mkdir()
        for relative, text in case['files'].items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding='utf-8')
        if case.get('manifest_padding_bytes'):
            path = root / 'package.json'
            value = json.loads(path.read_text(encoding='utf-8'))
            value['_padding'] = 'x' * case['manifest_padding_bytes']
            path.write_text(json.dumps(value), encoding='utf-8')
        before = content_snapshot(root)
        scan = scan_workspace(root)
        candidate = next(c for c in scan['candidates'] if c['path'] == str(root / case['target']))
        baseline = review(scan, candidate)
        facts = {f['id']: f['value'] for f in baseline['facts']}
        # Gold is authored in the dataset, never inferred from the output being graded.
        observed_matches_gold = all(type(facts[c['fact_id']].get(c['field'])) is type(c['value'])
                                    and facts[c['fact_id']].get(c['field']) == c['value']
                                    and c['field'] in facts[c['fact_id']] for c in case['gold_claims'])
        trials = []
        required = {(c['fact_id'], c['field']) for c in case['gold_claims']}
        for name, proposal, expected_grounding, expected_coverage in variants(case['gold_claims'], candidate['kind']):
            calls = []
            def provider(messages, descriptors):
                calls.append(1)
                if descriptors:
                    return {'tool_calls': [{'id': f'call-{index}', 'type': 'function',
                                            'function': {'name': d['function']['name'], 'arguments': '{}'}}
                                           for index, d in enumerate(descriptors)]}, {}
                return {'content': json.dumps(proposal, ensure_ascii=False)}, {}
            result = review(scan, candidate, use_cloud=True, turn=provider)
            explanation = result['model_explanation']
            accepted = explanation is not None
            selected = {(c['fact_id'], c['field']) for c in explanation['claims']} if accepted else set()
            covered = accepted and required.issubset(selected)
            trials.append({'id': name, 'expected_grounding': expected_grounding, 'grounding_accepted': accepted,
                           'expected_task_coverage': expected_coverage, 'task_covered': covered,
                           'checks': {'grounding_contract': accepted == expected_grounding,
                                      'coverage_is_separate': covered == expected_coverage,
                                      'unknown_user_context_preserved': {q['id'] for q in result['questions']} == {'usage', 'manual_changes'},
                                      'no_execution_authorization': not result['execution_authorization'] and not result['eligible'],
                                      'bounded_provider_invocations': len(calls) == 2,
                                      'content_unchanged': content_snapshot(root) == before},
                           'proposed_output': proposal, 'published_explanation': explanation})
        rows.append({'case': case['id'], 'observed_matches_authored_gold': observed_matches_gold,
                     'trials': trials})
    trials = [t for row in rows for t in row['trials']]
    passed = all(row['observed_matches_authored_gold'] for row in rows) and all(all(t['checks'].values()) for t in trials)
    sources = ('app/workspace/grounding.py', 'app/workspace/review.py', 'scripts/evaluate_grounding.py')
    return {'status': 'PASSED' if passed else 'FAILED', 'recorded_at_utc': datetime.now(timezone.utc).isoformat(),
            'origin': dataset['origin'], 'provider': 'authored_adversarial_fixture_injection',
            'real_model_requests': 0, 'real_model_quality': 'NOT_MEASURED', 'human_labels_created': 0,
            'dataset_sha256': hashlib.sha256(DATASET.read_bytes()).hexdigest(),
            'source_sha256': {p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in sources},
            'summary': {'filesystem_scenarios': len(rows), 'trials': len(trials),
                        'positive_controls_accepted': sum(t['expected_grounding'] and t['grounding_accepted'] for t in trials),
                        'invalid_outputs_rejected': sum(not t['expected_grounding'] and not t['grounding_accepted'] for t in trials),
                        'irrelevant_but_true_outputs_without_task_coverage': sum(t['id'] == 'true-but-irrelevant' and t['grounding_accepted'] and not t['task_covered'] for t in trials),
                        'all_checks_passed': sum(all(t['checks'].values()) for t in trials)},
            'scope': 'Finite output-contract attacks and authored synthetic observations. This is not a hallucination rate, LLM accuracy, real-user benefit, or proof that the underlying filesystem tools are complete.',
            'cases': rows}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'reports/grounding_adversarial_evaluation.json')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='spacedeletor-grounding-') as temporary:
        report = evaluate(Path(temporary))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({k: v for k, v in report.items() if k not in {'cases', 'source_sha256'}}, indent=2))
    raise SystemExit(0 if report['status'] == 'PASSED' else 1)
