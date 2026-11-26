"""Checkpointed read-only evidence workflow for a single-process local service.

SQLite owns transitions and command receipts. Filesystem/model calls run outside
transactions; a run token fences late completions. Model requests are at-most-
once attempts, never an exactly-once promise about the remote provider.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from uuid import UUID, uuid4

from app.workspace.review import EvidenceTools, cloud_turn, local_tools, review
from app.workspace.grounding import public_report
from app.workspace.scanner import EvidenceError
from app.workspace.service import Conflict

MAX_COMMANDS = 24
TTL_SECONDS = 86400
KIND = 'review_session'
TERMINAL = {'STALE', 'CANCELLED', 'EXPIRED'}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def public(doc):
    result = {k: v for k, v in doc.items() if not k.startswith('_')}
    if 'report' in result:
        result['report'] = public_report(result['report'])
    return result


class ReviewSessions:
    def __init__(self, service):
        self.service = service
        with service.connection() as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS review_commands ('
                         'review_id TEXT NOT NULL, command_id TEXT NOT NULL, payload_hash TEXT NOT NULL, '
                         'result TEXT, PRIMARY KEY(review_id, command_id))')
            conn.execute('BEGIN IMMEDIATE')
            for row in conn.execute("SELECT data FROM documents WHERE kind=?", (KIND,)).fetchall():
                doc = json.loads(row[0])
                if doc['status'] == 'RUNNING':
                    doc.update(status='INTERRUPTED', _run=None)
                    if doc['cloud_status'] == 'IN_FLIGHT':
                        doc['cloud_status'] = 'UNKNOWN'
                        for request in doc['cloud_requests']:
                            if request['status'] == 'STARTED':
                                request['status'] = 'UNKNOWN'
                        self._usage(doc)
                    self._event(doc, 'INTERRUPTED', '服务重启；已保存证据可继续，云端请求不会重发。')
                    service._save(conn, doc)
                    self._settle_pending(conn, doc)

    @staticmethod
    def _event(doc, name, message):
        doc['revision'] += 1
        doc['events'].append({'sequence': len(doc['events']) + 1, 'revision': doc['revision'],
                              'type': name, 'message': message, 'at': time.time()})

    @staticmethod
    def _settle_pending(conn, doc):
        conn.execute('UPDATE review_commands SET result=? WHERE review_id=? AND result IS NULL',
                     (json.dumps(public(doc), ensure_ascii=False), doc['id']))

    def get(self, session_id):
        return public(self.service.get(session_id, KIND))

    def create(self, scan_id, candidate_id, request_id):
        session_id = 'review_' + UUID(str(request_id)).hex
        binding = {'scan_id': scan_id, 'candidate_id': candidate_id}
        with self.service.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT data FROM documents WHERE id=? AND kind=?', (session_id, KIND)).fetchone()
            if row:
                doc = json.loads(row[0])
                if doc['_binding'] != binding:
                    raise Conflict('同一核验请求不能更换候选项')
                return public(doc)
            scan = self.service._load(conn, scan_id, 'scan')
            candidate = next((c for c in scan['candidates'] if c['candidate_id'] == candidate_id), None)
            if candidate is None:
                raise EvidenceError('候选项不属于该扫描记录')
            if candidate.get('size_exact') is False:
                raise EvidenceError('该候选尚未完整检查，请先按需深入检查')
            doc = {'id': session_id, 'kind': KIND, **binding, '_binding': binding,
                   'status': 'READY', 'revision': 0, 'created_at': time.time(),
                   'expires_at': time.time() + TTL_SECONDS, 'context': {'usage': 'unknown', 'manual_changes': 'unknown'},
                   'facts': [], 'tool_trace': [], 'completed_tools': [], 'report': None, 'events': [],
                   'cloud_status': 'NOT_REQUESTED', 'cloud_reserved_requests': 0, 'cloud_calls': 0,
                   'cloud_requests': [],
                   'total_tokens': 0, 'token_receipts_missing': 0, 'execution_authorization': False, '_run': None}
            self._event(doc, 'CREATED', '核验已建立；证据与使用背景会分别保存。')
            self.service._save(conn, doc)
        return public(doc)

    def command(self, session_id, command_id, expected_revision, action, context=None, *, turn=None):
        if action not in {'advance', 'context', 'explain', 'cancel'}:
            raise EvidenceError('不支持的核验操作')
        if action == 'context':
            if (not isinstance(context, dict) or set(context) != {'usage', 'manual_changes'}
                    or context['usage'] not in {'unknown', 'active', 'inactive'}
                    or context['manual_changes'] not in {'unknown', 'yes', 'no'}):
                raise EvidenceError('使用背景参数不允许')
        elif context is not None:
            raise EvidenceError('此操作不接受使用背景')
        command_id = UUID(str(command_id)).hex
        payload_hash = digest({'action': action, 'revision': expected_revision, 'context': context})
        with self.service.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            doc = self.service._load(conn, session_id, KIND)
            receipt = conn.execute('SELECT payload_hash, result FROM review_commands WHERE review_id=? AND command_id=?',
                                   (session_id, command_id)).fetchone()
            if receipt:
                if receipt[0] != payload_hash:
                    raise Conflict('同一操作请求不能更换参数')
                if receipt[1] is None:
                    raise Conflict('该操作仍在进行，请读取已保存的核验状态')
                return public(json.loads(receipt[1]))
            if type(expected_revision) is not int or expected_revision != doc['revision']:
                raise Conflict('核验已更新，请刷新后继续')
            count = conn.execute('SELECT count(*) FROM review_commands WHERE review_id=?', (session_id,)).fetchone()[0]
            if action == 'cancel':
                if doc['status'] in TERMINAL:
                    return public(doc)
                doc.update(status='CANCELLED', _run=None)
                self._event(doc, 'CANCELLED', '核验已结束，进行中的结果不会覆盖本记录。')
                self.service._save(conn, doc)
                self._settle_pending(conn, doc)
                return self._receipt(conn, doc, command_id, payload_hash)
            if count >= MAX_COMMANDS:
                raise Conflict('核验操作次数已达上限，请重新检查工作区')
            if doc['status'] in TERMINAL:
                raise Conflict('本核验已结束，请重新检查工作区')
            if doc['status'] == 'RUNNING':
                raise Conflict('核验操作正在进行，请稍后刷新')
            if time.time() >= doc['expires_at']:
                doc.update(status='EXPIRED', _run=None)
                self._event(doc, 'EXPIRED', '核验已过期，请重新检查工作区。')
                self.service._save(conn, doc)
                return self._receipt(conn, doc, command_id, payload_hash)
            if action == 'explain':
                if doc['report'] is None or doc['report']['decision'] != 'REVIEW':
                    raise Conflict('请先完成本地证据检查')
                if doc['cloud_reserved_requests']:
                    raise Conflict('本核验已使用云端额度；中断或失败的请求不会重发')
                if turn is None:
                    from app.workspace.triage import llm_configuration
                    base, key, model = llm_configuration()
                    if os.getenv('SPACEDELETOR_ENABLE_CLOUD') != '1' or not base or not key or key == 'your_api_key_here' or not model:
                        raise Conflict('云端模型未启用或未配置；可继续使用本地证据')
                doc.update(cloud_reserved_requests=2, cloud_status='IN_FLIGHT')
            if action == 'advance' and doc['status'] not in {'READY', 'INTERRUPTED'}:
                raise Conflict('本地证据已检查，请补充使用背景或查看结果')
            if action == 'context':
                doc['context'] = dict(context)
            doc.update(status='RUNNING', _run=uuid4().hex)
            self._event(doc, 'NODE_STARTED', {'advance': '正在核对下一项本地证据。', 'context': '正在核对使用背景与目录现状。',
                                             'explain': '已预留最多两次云端请求。'}[action])
            self.service._save(conn, doc)
            conn.execute('INSERT INTO review_commands VALUES (?,?,?,NULL)', (session_id, command_id, payload_hash))
        # No database lock is held across filesystem reads or remote transport.
        try:
            result = self._work(doc, action, turn)
        except (EvidenceError, OSError):
            result = {'status': 'STALE', 'report': None, 'message': '目录或项目证据已变化或无法核验，请重新检查工作区。'}
        except Exception:
            result = {'status': 'INTERRUPTED', 'report': None, 'message': '核验步骤未完成；已保存证据可继续。'}
        with self.service.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            latest = self.service._load(conn, session_id, KIND)
            if latest.get('_run') != doc['_run'] or latest['status'] != 'RUNNING':
                # Cancellation won. Discard late prose/facts, keep resource receipts.
                if action == 'explain':
                    self._cloud_receipts(latest, result)
                self._event(latest, 'LATE_RESULT_DISCARDED', '晚到的结果已舍弃。')
                self.service._save(conn, latest)
                return public(latest)
            message = result.pop('message', '核验进度已保存。')
            if action == 'explain':
                self._cloud_receipts(latest, result)
            latest.update(result, _run=None)
            self._event(latest, latest['status'], message)
            self.service._save(conn, latest)
            conn.execute('UPDATE review_commands SET result=? WHERE review_id=? AND command_id=?',
                         (json.dumps(public(latest), ensure_ascii=False), session_id, command_id))
        return public(latest)

    def _receipt(self, conn, doc, command_id, payload_hash):
        result = public(doc)
        conn.execute('INSERT INTO review_commands VALUES (?,?,?,?)',
                     (doc['id'], command_id, payload_hash, json.dumps(result, ensure_ascii=False)))
        return result

    @staticmethod
    def _usage(doc):
        tokens = [r['total_tokens'] for r in doc['cloud_requests']]
        doc.update(cloud_calls=len(tokens), token_receipts_missing=sum(t is None for t in tokens),
                   total_tokens=None if any(t is None for t in tokens) else sum(tokens))

    @classmethod
    def _cloud_receipts(cls, doc, result):
        report = result.pop('_usage', None) or result.get('report')
        if report:
            doc['cloud_status'] = 'FAILED' if report['error'] else 'COMPLETED'
        else:
            doc['cloud_status'] = 'UNKNOWN'
        cls._usage(doc)
        if report:
            for key in ('cloud_calls', 'total_tokens', 'token_receipts_missing'):
                report[key] = doc[key]

    def _model_turn(self, doc, provider, messages, descriptors):
        with self.service.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            latest = self.service._load(conn, doc['id'], KIND)
            if latest['status'] != 'RUNNING' or latest.get('_run') != doc['_run']:
                raise Conflict('核验已结束，不再发送后续模型请求')
            if len(latest['cloud_requests']) >= 2:
                raise Conflict('核验模型请求预算耗尽')
            index = len(latest['cloud_requests'])
            latest['cloud_requests'].append({'attempt': index + 1, 'status': 'STARTED',
                                             'total_tokens': None, 'started_at': time.time()})
            self._usage(latest)
            self._event(latest, 'MODEL_REQUEST_STARTED', '一次模型请求已记账，结果不确定时不会重发。')
            self.service._save(conn, latest)
        try:
            assistant, receipt = provider(messages, descriptors)
        except Exception as exc:
            from app.workspace.triage import CloudFailure
            self._request_receipt(doc['id'], index, 'FAILED', None,
                                  exc.code if isinstance(exc, CloudFailure) else 'REQUEST_FAILED')
            raise
        tokens = receipt.get('total_tokens') if isinstance(receipt, dict) else None
        tokens = tokens if type(tokens) is int and tokens >= 0 else None
        self._request_receipt(doc['id'], index, 'RECEIVED', tokens)
        return assistant, receipt

    def _request_receipt(self, session_id, index, status, tokens, failure_kind=None):
        with self.service.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            latest = self.service._load(conn, session_id, KIND)
            latest['cloud_requests'][index].update(status=status, total_tokens=tokens, finished_at=time.time())
            if failure_kind:
                latest['cloud_requests'][index]['failure_kind'] = failure_kind
            self._usage(latest)
            self._event(latest, 'MODEL_RECEIPT', '模型响应或失败回执已保存。')
            self.service._save(conn, latest)

    def _work(self, doc, action, turn):
        scan = self.service.get(doc['scan_id'], 'scan')
        candidate = next(c for c in scan['candidates'] if c['candidate_id'] == doc['candidate_id'])
        tools = EvidenceTools(scan, candidate, self.service.build_registry)
        # Revalidate before EVERY node, but never replay committed tool calls.
        if doc['facts']:
            tools.facts = list(doc['facts'])
        tools.completed = set(doc['completed_tools'])
        tools.trace = list(doc['tool_trace'])
        context = doc['context']
        retained = context['usage'] == 'active' or context['manual_changes'] == 'yes'
        required = local_tools(candidate['kind']) if not candidate['eligible'] and not retained else []
        if action == 'advance':
            remaining = [name for name in required if name not in tools.completed]
            if remaining:
                tools.call(remaining[0])
        # Context updates invalidate the former explanation. They never spend
        # another cloud allowance or authorize deletion.
        if any(name not in tools.completed for name in required):
            return {'status': 'READY', 'report': None, 'facts': tools.facts, 'tool_trace': tools.trace,
                    'completed_tools': sorted(tools.completed), 'message': '一项证据已保存，可继续核对。'}
        provider = lambda messages, descriptors: self._model_turn(doc, turn or cloud_turn, messages, descriptors)
        output = review(scan, candidate, **context, use_cloud=action == 'explain', turn=provider,
                        registry=self.service.build_registry, evidence_tools=tools)
        # Also reject a directory changed while a remote request was in flight.
        try:
            EvidenceTools(scan, candidate, self.service.build_registry)
        except (EvidenceError, OSError):
            return {'status': 'STALE', 'report': None, '_usage': output if action == 'explain' else None,
                    'message': '分析期间目录证据已变化，请重新检查工作区。'}
        return {'status': 'WAITING_CONTEXT' if output['questions'] else 'COMPLETED', 'report': output,
                'facts': tools.facts, 'tool_trace': tools.trace, 'completed_tools': sorted(tools.completed),
                'message': '需要补充使用背景。' if output['questions'] else '核验已完成；清理资格仍由程序证据决定。'}
