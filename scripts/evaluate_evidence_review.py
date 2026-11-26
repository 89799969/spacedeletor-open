"""Offline evidence coverage comparison; never scores a simulated model as AI."""
import argparse
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.workspace.review import review
from scripts.workspace_fixtures import content_snapshot, run_scenarios


def evaluate(base):
    rows, checks = run_scenarios(base)
    cases = []
    for row in rows:
        if row['candidate']['eligible']:
            continue
        root = base / row['case_id'].removeprefix('synthetic-')
        before = content_snapshot(root)
        output = review({'root': str(root)}, row['candidate'])
        assert before == content_snapshot(root)
        assert output['cloud_calls'] == 0 and output['eligible'] is False
        facts = [f for f in output['facts'] if f['tool'] != 'scan']
        cases.append({'case_id': row['case_id'], 'kind': row['candidate']['kind'],
                      'baseline_decision': 'REVIEW', 'evidence_review_decision': output['decision'],
                      'baseline_unknown_user_questions': ['usage', 'manual_changes'],
                      'review_unknown_user_questions': [q['id'] for q in output['questions']],
                      'tool_observations': facts, 'content_unchanged': True})
    # Same observed metadata, same context for both baselines. Known user intent
    # is not attributed to either tool use or a model's intelligence.
    sample = next(r for r in rows if r['case_id'] == 'synthetic-dependencies-locked')
    root = base / 'dependencies-locked'
    active = review({'root': str(root)}, sample['candidate'], usage='active')
    assert active['decision'] == 'RETAIN' and active['cloud_calls'] == 0 and not active['questions']
    return {'scope': 'Synthetic functional scenarios; rule-only baseline and deterministic evidence tools; no real model',
            'origin': 'synthetic_functional_contract', 'functional_scenarios': len(checks),
            'uncertain_cases': len(cases), 'cases': cases,
            'summary': {'baseline_user_questions': sum(len(c['baseline_unknown_user_questions']) for c in cases),
                        'review_user_questions': sum(len(c['review_unknown_user_questions']) for c in cases),
                        'user_question_reduction': 0,
                        'tool_observations': sum(len(c['tool_observations']) for c in cases),
                        'observation_scope': 'Includes lockfile information already present in scans; this count is not a benefit or new-fact count.',
                        'all_candidate_contents_unchanged': True,
                        'known_active_context': {'baseline': 'RETAIN', 'review': active['decision'],
                                                 'model_calls': 0, 'attribution': 'Same explicit user context for both; no AI benefit claimed'}},
            'real_ai_quality': 'NOT_MEASURED', 'real_model_requests': 0,
            'label_origin': 'not human verified; never used as real-project training labels',
            'next_comparison': 'Use the same facts and context for rule baseline and real agent; measure useful tool requests, fact citations, unresolved evidence, latency and actual usage receipts.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=Path('reports/evidence_review_offline_evaluation.json'))
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='spacedeletor-evidence-eval-') as temporary:
        report = evaluate(Path(temporary))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({k: v for k, v in report.items() if k != 'cases'}, ensure_ascii=True, indent=2))
