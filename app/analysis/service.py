"""AnalysisService orchestrates bounded content extraction and explanation."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Callable, Optional

_RELATIVE_TIME_RE = re.compile(r'（(?:24 小时内修改过|距今约 \d+ 天未修改)）')

from app.analysis.models import NodeAnalysisDetail
from app.space.analysis import explain, inspect_node
from app.space.models import RecordNotFound, ValidationError


class AnalysisService:
    def __init__(self, store, runtime_dirs=()):
        self.store = store
        self.runtime_dirs = runtime_dirs

    @staticmethod
    def _compute_evidence_fingerprint(detail: dict) -> str:
        parts = [
            str(detail.get('size_bytes', 0)),
            str(detail.get('mtime', 0)),
            json.dumps(detail.get('identity', {}), sort_keys=True),
        ]
        for p in detail.get('previews', []):
            parts.append(str(p.get('name', '')))
            parts.append(str(p.get('text', '')))
        for f in detail.get('facts', []):
            # Strip wall-clock relative-age suffixes so advancing the clock alone
            # never marks an unchanged file's persisted explanation as stale.
            text = _RELATIVE_TIME_RE.sub('', str(f.get('text', '')))
            parts.append(text)
        return hashlib.sha256('|'.join(parts).encode('utf-8')).hexdigest()

    def get_details(self, session_id: str, node_id: int) -> dict:
        """Fetch local inspection facts, composition, previews, and merge with persisted AI analysis."""
        node = self.store.get_node(node_id)
        if node.session_id != session_id:
            raise ValidationError(f"节点 {node_id} 不属于当前会话")

        detail = inspect_node(self.store, session_id, node_id, self.runtime_dirs)
        persisted = self.store.get_analysis_result(session_id, detail['generation'], node_id)
        if persisted:
            # Check observation freshness / staleness
            is_stale = False
            if persisted.get('generation') != detail['generation']:
                is_stale = True

            curr_fp = self._compute_evidence_fingerprint(detail)
            cloud_meta = persisted.get('cloud') or {}
            saved_fp = cloud_meta.get('evidence_fingerprint')
            saved_mtime = cloud_meta.get('observed_mtime')
            saved_size = cloud_meta.get('observed_size')
            saved_ident = cloud_meta.get('observed_identity')

            if saved_fp and saved_fp != curr_fp:
                is_stale = True
            elif saved_mtime is not None and saved_mtime != detail.get('mtime'):
                is_stale = True
            elif saved_size is not None and saved_size != detail.get('size_bytes'):
                is_stale = True
            elif saved_ident and saved_ident != detail.get('identity'):
                is_stale = True
            elif any('对象在扫描后修改过' in w for w in detail.get('warnings', [])):
                is_stale = True

            detail['cloud'] = persisted.get('cloud')
            detail['analysis_stale'] = is_stale
            if is_stale:
                detail['warnings'] = detail.get('warnings', []) + [
                    '此项在上次分析后处于不同代际或已有变动，历史解释已标记为过期。建议重新发起分析。'
                ]
                detail['summary'] = f"[历史解释-待复核] {persisted.get('summary', detail.get('summary', ''))}"
                detail['recommendation'] = 'NEEDS_REVIEW'
                if persisted.get('recommendation'):
                    detail['historical_recommendation'] = persisted['recommendation']
            else:
                if persisted.get('summary'):
                    detail['summary'] = persisted['summary']
                if persisted.get('origin'):
                    detail['origin'] = persisted['origin']
                if persisted.get('cleanup_impact'):
                    detail['cleanup_impact'] = persisted['cleanup_impact']
                if persisted.get('recovery'):
                    detail['recovery'] = persisted['recovery']
                if persisted.get('recommendation'):
                    detail['recommendation'] = persisted['recommendation']
                if 'unknowns' in persisted and isinstance(persisted['unknowns'], list):
                    detail['unknowns'] = persisted['unknowns']
                if persisted.get('evidence_refs'):
                    detail['evidence_refs'] = persisted['evidence_refs']
        return detail

    def run_explanation(
        self,
        session_id: str,
        node_id: int,
        question: str = '',
        cloud_authorized: bool = False,
        turn: Optional[Callable] = None,
    ) -> dict:
        """Run bounded explanation for node.

        Strips raw samples before returning to job runner so durable job metrics
        store summary, status, and usage only. Local previews are retrieved
        on demand via the separate get_details endpoint.
        """
        node = self.store.get_node(node_id)
        if node.session_id != session_id:
            raise ValidationError(f"节点 {node_id} 不属于当前会话")

        detail = inspect_node(self.store, session_id, node_id, self.runtime_dirs)
        res = explain(detail, question=question, cloud_authorized=cloud_authorized, turn=turn)
        if res.get('status') == 'COMPLETED' and 'explanation' in res:
            expl = res['explanation']
            obs_fingerprint = self._compute_evidence_fingerprint(detail)
            detail.update(
                summary=expl.get('summary', detail.get('summary', '')),
                origin=expl.get('origin', detail.get('origin', '')),
                cleanup_impact=expl.get('cleanup_impact', detail.get('cleanup_impact', '')),
                recovery=expl.get('recovery', detail.get('recovery', '')),
                recommendation=expl.get('recommendation', detail.get('recommendation', 'NEEDS_REVIEW')),
                unknowns=expl.get('unknowns', detail.get('unknowns', [])),
                evidence_refs=expl.get('evidence_refs', detail.get('evidence_refs', [])),
                cloud={
                    'status': 'COMPLETED',
                    'model': res.get('model'),
                    'total_tokens': res.get('total_tokens'),
                    'requests': res.get('requests', 1),
                    'http_status': res.get('http_status'),
                    'error': res.get('error'),
                    'latency_ms': res.get('latency_ms'),
                    'observed_mtime': detail.get('mtime'),
                    'observed_size': detail.get('size_bytes'),
                    'observed_identity': detail.get('identity'),
                    'evidence_fingerprint': obs_fingerprint,
                }
            )
            self.store.save_analysis_result(session_id, detail['generation'], node_id, detail)

        # Strip raw samples before returning to durable job manager
        sanitized_analysis = {
            'node_id': node_id,
            'relative_path': detail.get('relative_path'),
            'category': detail.get('category'),
            'summary': detail.get('summary'),
            'origin': detail.get('origin'),
            'cleanup_impact': detail.get('cleanup_impact'),
            'recovery': detail.get('recovery'),
            'recommendation': detail.get('recommendation'),
            'unknowns': detail.get('unknowns', []),
            'evidence_refs': detail.get('evidence_refs', []),
        }
        cloud_info = {
            'status': res.get('status'),
            'model': res.get('model'),
            'total_tokens': res.get('total_tokens'),
            'requests': res.get('requests', 0),
            'http_status': res.get('http_status'),
            'error': res.get('error'),
            'latency_ms': res.get('latency_ms'),
        }
        return {
            'node_id': node_id,
            'status': res.get('status'),
            'analysis': sanitized_analysis,
            'cloud': cloud_info,
        }
