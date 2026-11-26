"""Data models for content understanding and analysis."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, List, Optional


class AnalysisAction(str, Enum):
    CONSIDER_CLEANUP = "CONSIDER_CLEANUP"
    ARCHIVE_FIRST = "ARCHIVE_FIRST"
    KEEP = "KEEP"
    NEEDS_REVIEW = "NEEDS_REVIEW"


class CloudAnalysisStatus(str, Enum):
    IDLE = "IDLE"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    UNAVAILABLE = "UNAVAILABLE"
    DISABLED = "DISABLED"


@dataclass
class ContentPreview:
    name: str
    text: str
    scope: str
    bytes_read: int
    truncated: bool = False

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "text": self.text,
            "scope": self.scope,
            "bytes_read": self.bytes_read,
            "truncated": self.truncated,
        }


@dataclass
class ObservedFact:
    id: str
    text: str

    def to_dict(self) -> dict:
        return {"id": self.id, "text": self.text}


@dataclass
class NodeAnalysisDetail:
    session_id: str
    generation: int
    node_id: int
    relative_path: str
    name: str
    kind: str
    size_bytes: int
    observed_at: str
    category: str
    summary: str
    origin: str
    cleanup_impact: str
    recovery: str
    recommendation: str
    unknowns: List[str] = field(default_factory=list)
    evidence_refs: List[str] = field(default_factory=list)
    facts: List[dict] = field(default_factory=list)
    previews: List[dict] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    blockers: List[str] = field(default_factory=list)
    children: List[dict] = field(default_factory=list)
    archive_entries: Optional[List[dict]] = None
    project: Optional[dict] = None
    cloud: Optional[dict] = None
    bytes_read: int = 0

    def to_dict(self) -> dict:
        data = {
            "session_id": self.session_id,
            "generation": self.generation,
            "node_id": self.node_id,
            "relative_path": self.relative_path,
            "name": self.name,
            "kind": self.kind,
            "size_bytes": self.size_bytes,
            "observed_at": self.observed_at,
            "category": self.category,
            "summary": self.summary,
            "origin": self.origin,
            "cleanup_impact": self.cleanup_impact,
            "recovery": self.recovery,
            "recommendation": self.recommendation,
            "unknowns": self.unknowns,
            "evidence_refs": self.evidence_refs,
            "facts": self.facts,
            "previews": self.previews,
            "warnings": self.warnings,
            "blockers": self.blockers,
            "children": self.children,
            "bytes_read": self.bytes_read,
            "cloud": self.cloud,
        }
        if self.archive_entries is not None:
            data["archive_entries"] = self.archive_entries
        if self.project is not None:
            data["project"] = self.project
        return data
