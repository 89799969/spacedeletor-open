"""Data models, status enums, constants, and exceptions for space management."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import threading
from typing import Any, Optional

METADATA_VERSION = "space-meta-v1"
RECOGNITION_VERSION = "space-rec-v1"
CONTENT_BINDING_FILE_V1 = "space-file-sha256-v1"
CONTENT_BINDING_TREE_V1 = "space-tree-sha256-v1"
METADATA_BINDING_FILE_V1 = "space-file-metadata-v1"
METADATA_BINDING_TREE_V1 = "space-tree-metadata-v1"
METADATA_BINDING_TREE_V2 = "space-tree-metadata-v2"

# Shared in-process execution lock across all space and workspace cleanup operations
GLOBAL_EXECUTION_LOCK = threading.Lock()


class JobStatus(str, Enum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    PAUSING = "PAUSING"
    PAUSED = "PAUSED"
    CANCELLING = "CANCELLING"
    CANCELLED = "CANCELLED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    INTERRUPTED = "INTERRUPTED"


class CoverageStatus(str, Enum):
    COMPLETE = "COMPLETE"
    PARTIAL = "PARTIAL"


class NodeKind(str, Enum):
    FILE = "file"
    DIR = "dir"
    SYMLINK = "symlink"
    JUNCTION = "junction"
    OTHER = "other"


class UnitCategory(str, Enum):
    PROJECT = "project"
    DEPENDENCY = "dependency"
    VENV = "venv"
    CACHE = "cache"
    UNKNOWN = "unknown"


class UnitStatus(str, Enum):
    OBSERVED = "OBSERVED"
    HINT = "HINT"
    VERIFIED_IDENTITY = "VERIFIED_IDENTITY"


class PlanStatus(str, Enum):
    DRAFT = "DRAFT"
    APPROVED = "APPROVED"
    EXECUTING = "EXECUTING"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


class ItemStatus(str, Enum):
    PENDING = "PENDING"
    MOVING = "MOVING"
    MOVED_TO_TRASH = "MOVED_TO_TRASH"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    STALE = "STALE"
    CANCELLED = "CANCELLED"


# Base Exceptions
class SpaceError(Exception):
    """Base exception for space domain errors."""


class Conflict(SpaceError):
    """Operation conflicts with current state or concurrent job."""


class RecordNotFound(SpaceError):
    """Target entity does not exist."""


class ValidationError(SpaceError):
    """Input or constraint validation failed."""


class ProtectionViolation(SpaceError):
    """Target is protected and cannot be deleted or bypassed."""


class StaleError(SpaceError):
    """Target object or plan state is stale."""


@dataclass
class Session:
    id: str
    root_path: str
    volume_identity: Optional[str]
    root_identity: dict
    goal_bytes: Optional[int]
    policy_revision: int
    created_at: str
    updated_at: str


@dataclass
class JobRecord:
    id: str
    request_id: str
    session_id: str
    operation: str
    payload_digest: str
    generation: int
    status: JobStatus
    metrics: dict
    timestamps: dict
    error: Optional[dict] = None


@dataclass
class NodeRecord:
    id: int
    session_id: str
    generation: int
    parent_id: Optional[int]
    relative_path: str
    name: str
    kind: NodeKind
    file_identity: Optional[dict]
    size_bytes: int
    mtime: float
    ctime: float
    attributes: dict
    observation_status: str
    error: Optional[str] = None
    allocated_bytes: Optional[int] = None


@dataclass
class AggregateRecord:
    session_id: str
    generation: int
    node_id: int
    file_count: int
    dir_count: int
    logical_bytes: int
    coverage_status: CoverageStatus
    updated_at: str
    allocated_bytes: Optional[int] = None


@dataclass
class UnitRecord:
    id: int
    session_id: str
    generation: int
    node_id: int
    category: UnitCategory
    rule_id: str
    rule_version: str
    evidence: dict
    conflicts: list[dict]
    status: UnitStatus


@dataclass
class PolicyRecord:
    session_id: str
    revision: int
    exclude_scan: list[str]
    keep: list[str]
    updated_at: str


@dataclass
class PlanRecord:
    id: str
    session_id: str
    generation: int
    policy_revision: int
    authorization: str
    approval_token_hash: Optional[str]
    expires_at: str
    status: PlanStatus
    total_items: int
    total_bytes: int
    created_at: str
    updated_at: str
    content_budget_bytes: int = 8 * 1024 * 1024 * 1024

    @property
    def verification_mode(self) -> str:
        return "content_hash" if self.content_budget_bytes else "metadata"


@dataclass
class PlanItemRecord:
    id: int
    plan_id: str
    node_id: int
    relative_path: str
    kind: str
    size_bytes: int
    content_binding: dict
    status: ItemStatus
    error: Optional[str]
    receipt: Optional[dict]
    updated_at: str
