"""In-process app client: same scope bridge and SDK-exported schemas, no SDK runtime."""
import asyncio
from collections import OrderedDict
import json
from pathlib import Path
import threading
from types import SimpleNamespace
from uuid import uuid4

from agent_tools.assistant import ALLOWED
from agent_tools.bridge import BridgeError, WorkspaceBridge, workspace_path
from app.workspace.scanner import EvidenceError
from app.workspace.service import RecordNotFound, Conflict


class ServiceBridge(WorkspaceBridge):
    def __init__(self, service, workspace):
        self.service, self.workspace = service, workspace_path(workspace)
        self.capabilities = {}
        self.scans, self.jobs = OrderedDict(), OrderedDict()
        self.page_cache = OrderedDict()
        self.lock = threading.RLock()

    def close(self):
        self.page_cache.clear()
        # Cancel only scans submitted by this exact assistant client.
        for job_id in self.jobs:
            try:
                if self.service.scan_jobs.get(job_id)['status'] in {'QUEUED', 'RUNNING', 'CANCELLING'}:
                    self.service.scan_jobs.cancel(job_id)
            except RecordNotFound:
                pass

    def _request(self, method, endpoint, body=None):
        try:
            if (method, endpoint) == ('GET', 'session'):
                self.capabilities = {'adaptive_scan': True, 'content_bound_plans': True}
                return {'capabilities': self.capabilities}
            if (method, endpoint) == ('POST', 'scans'):
                return self.service.scan_jobs.start(body['root_path'], body['request_id'],
                    source_scan_id=body.get('source_scan_id'), candidate_id=body.get('candidate_id'))
            parts = endpoint.split('/')
            if method == 'GET' and len(parts) == 2 and parts[0] == 'snapshots':
                return self.service.get(parts[1], 'scan')
            if method == 'GET' and len(parts) in (2, 3) and parts[0] == 'scans':
                if len(parts) == 2:
                    return self.service.scan_jobs.get(parts[1])
                if parts[2] == 'result':
                    return self.service.scan_jobs.result(parts[1])
            if (method, endpoint) == ('POST', 'review') and body.get('use_cloud') is False:
                from app.workspace.review import review
                scan = self.service.get(body['scan_id'], 'scan')
                candidate = next((c for c in scan['candidates'] if c['candidate_id'] == body['candidate_id']), None)
                if candidate is None:
                    raise BridgeError('Candidate not found')
                doc = {'id': uuid4().hex, 'kind': 'evidence_review', 'scan_id': scan['id'],
                       'candidate_id': candidate['candidate_id'],
                       **review(scan, candidate, use_cloud=False, registry=self.service.build_registry)}
                with self.service.connection() as conn:
                    self.service._save(conn, doc)
                return doc
            raise BridgeError('Operation not offered by the app assistant')
        except RecordNotFound:
            raise BridgeError('Record not found', http_status=404) from None
        except Conflict:
            raise BridgeError('Local operation conflicts with current state', http_status=409) from None
        except EvidenceError:
            raise BridgeError('Local evidence validation failed', http_status=400) from None


class LocalClient:
    def __init__(self, service, workspace):
        self.bridge = ServiceBridge(service, workspace)
        self.tools = json.loads(Path(__file__).with_name('assistant_tools.json').read_text(encoding='utf-8'))
        if {tool['name'] for tool in self.tools} != ALLOWED:
            raise BridgeError('App tool catalog mismatch')

    async def list_tools(self):
        return SimpleNamespace(tools=[SimpleNamespace(**tool) for tool in self.tools])

    async def call_tool(self, name, arguments):
        tool = next((tool for tool in self.tools if tool['name'] == name), None)
        schema = tool['input_schema'] if tool else {}
        properties = schema.get('properties', {})
        valid = (tool is not None and isinstance(arguments, dict) and not set(arguments) - set(properties)
                 and not set(schema.get('required', [])) - set(arguments))
        if valid:
            for field, value in arguments.items():
                spec = properties[field]
                if spec.get('type') == 'string':
                    valid = valid and type(value) is str
                elif spec.get('type') == 'integer':
                    valid = valid and type(value) is int and spec.get('minimum', 0) <= value <= spec.get('maximum', 2**63-1)
                else:
                    valid = False
        if not valid:
            return SimpleNamespace(is_error=True, structured_content=None)
        try:
            result = await asyncio.to_thread(getattr(self.bridge, name), **arguments)
            return SimpleNamespace(is_error=False, structured_content=result)
        except BridgeError:
            return SimpleNamespace(is_error=True, structured_content=None)

    def close(self):
        self.bridge.close()
