"""Cooperative scan cancellation and throttled, measured progress."""
import threading
import time
from app.workspace.evidence_io import EvidenceReadBudget, ContextHashObservations


class ScanCancelled(Exception):
    pass


class ScanControl:
    def __init__(self, callback=None, cancelled=None, max_entries=100_000):
        self.callback = callback
        self.cancelled = cancelled if cancelled is not None else threading.Event()
        self.max_entries = max_entries
        self.evidence_budget = EvidenceReadBudget()
        self.context_hashes = ContextHashObservations()
        self.last_emit = 0
        self.progress = {"entries_checked": 0, "files_checked": 0, "bytes_checked": 0,
                         "entries_enumerated": 0, "candidate_count": 0, "current_path": "", "phase": "waiting",
                         "evidence_bytes_read":0,"evidence_byte_budget":self.evidence_budget.limit,
                         "context_hash_cache_hits":0,"context_hash_cache_misses":0}

    def checkpoint(self):
        if self.cancelled.is_set():
            raise ScanCancelled("检查已取消")

    def emit(self, force=False):
        self.checkpoint()
        current = time.monotonic()
        if self.callback and (force or current - self.last_emit >= 0.25):
            self.callback(dict(self.progress))
            self.last_emit = current
            self.checkpoint()

    def phase(self, name, path):
        self.checkpoint()
        self.progress.update(phase=name, current_path=str(path))
        self.emit()

    def visit(self, path, *, file_size=None):
        self.checkpoint()
        if self.progress['entries_checked'] >= self.max_entries:
            from app.workspace.scanner import ScanLimitExceeded
            raise ScanLimitExceeded('本轮条目预算已用完')
        self.progress["entries_checked"] += 1
        if file_size is not None:
            self.progress["files_checked"] += 1
            self.progress["bytes_checked"] += file_size
        self.progress["current_path"] = str(path)
        self.emit()

    def enumerate(self):
        self.checkpoint()
        if self.progress['entries_enumerated'] >= self.max_entries:
            from app.workspace.scanner import ScanLimitExceeded
            raise ScanLimitExceeded('本轮目录枚举预算已用完')
        self.progress['entries_enumerated'] += 1
