"""SQLite persistence store for space sessions, nodes, aggregates, units, and plans."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterator, Optional

from app.space.paths import normalize_rel_key

from app.space.models import (
    AggregateRecord,
    Conflict,
    CoverageStatus,
    ItemStatus,
    JobRecord,
    JobStatus,
    NodeKind,
    NodeRecord,
    PlanItemRecord,
    PlanRecord,
    PlanStatus,
    PolicyRecord,
    RecordNotFound,
    Session,
    UnitCategory,
    UnitRecord,
    UnitStatus,
)


class SpaceStore:
    """Thread-safe SQLite storage for space management."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._local = threading.local()
        self._conns_lock = threading.Lock()
        self._tracked_conns: set[sqlite3.Connection] = set()
        self._init_db()

    def _open_raw_connection(self, *, foreign_keys: bool = True, wal: bool = False) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            check_same_thread=False,
            isolation_level=None,  # autocommit mode, explicit transactions
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")
        if wal:
            conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA cache_size = -16000")
        conn.execute("PRAGMA temp_store = MEMORY")
        try:
            conn.execute("PRAGMA mmap_size = 134217728")
        except Exception:
            pass
        conn.execute("PRAGMA foreign_keys = ON" if foreign_keys else "PRAGMA foreign_keys = OFF")
        return conn

    def close(self) -> None:
        """Close all thread-local cached SQLite read connections."""
        with self._conns_lock:
            conns = list(self._tracked_conns)
            self._tracked_conns.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass
        self._local = threading.local()

    @contextmanager
    def _connect(self, *, foreign_keys: bool = True, wal: bool = False, readonly: bool = False) -> Iterator[sqlite3.Connection]:
        if readonly and foreign_keys and not wal:
            conn = getattr(self._local, "read_conn", None)
            if conn is None:
                conn = self._open_raw_connection(foreign_keys=True, wal=False)
                self._local.read_conn = conn
                with self._conns_lock:
                    self._tracked_conns.add(conn)
            yield conn
            return

        conn = self._open_raw_connection(foreign_keys=foreign_keys, wal=wal)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._connect(wal=True) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    root_path TEXT NOT NULL,
                    volume_identity TEXT,
                    root_identity TEXT NOT NULL,
                    goal_bytes INTEGER,
                    policy_revision INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    payload_digest TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    metrics TEXT NOT NULL,
                    timestamps TEXT NOT NULL,
                    error TEXT,
                    created_at REAL NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_jobs_req ON jobs(session_id, request_id);
                CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(session_id, status);

                CREATE TABLE IF NOT EXISTS nodes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    parent_id INTEGER,
                    relative_path TEXT NOT NULL,
                    norm_path_key TEXT NOT NULL,
                    name TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    file_identity TEXT,
                    size_bytes INTEGER NOT NULL,
                    allocated_bytes INTEGER,
                    mtime REAL NOT NULL,
                    ctime REAL NOT NULL,
                    attributes TEXT NOT NULL,
                    observation_status TEXT NOT NULL,
                    error TEXT,
                    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE,
                    FOREIGN KEY (parent_id) REFERENCES nodes(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_nodes_lookup ON nodes(session_id, generation, parent_id);
                CREATE INDEX IF NOT EXISTS idx_nodes_size ON nodes(session_id, generation, size_bytes DESC, id);
                CREATE INDEX IF NOT EXISTS idx_nodes_path ON nodes(session_id, generation, norm_path_key);

                CREATE TABLE IF NOT EXISTS aggregates (
                    session_id TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    node_id INTEGER NOT NULL PRIMARY KEY,
                    file_count INTEGER NOT NULL,
                    dir_count INTEGER NOT NULL,
                    logical_bytes INTEGER NOT NULL,
                    allocated_bytes INTEGER,
                    coverage_status TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE,
                    FOREIGN KEY (node_id) REFERENCES nodes(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_agg_lookup ON aggregates(session_id, generation, node_id);

                CREATE TABLE IF NOT EXISTS units (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    node_id INTEGER NOT NULL,
                    category TEXT NOT NULL,
                    rule_id TEXT NOT NULL,
                    rule_version TEXT NOT NULL,
                    evidence TEXT NOT NULL,
                    conflicts TEXT NOT NULL,
                    status TEXT NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE,
                    FOREIGN KEY (node_id) REFERENCES nodes(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_units_lookup ON units(session_id, generation, node_id);

                CREATE TABLE IF NOT EXISTS policies (
                    session_id TEXT PRIMARY KEY,
                    revision INTEGER NOT NULL,
                    exclude_scan TEXT NOT NULL,
                    keep TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS plans (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    policy_revision INTEGER NOT NULL,
                    authorization TEXT NOT NULL,
                    approval_token_hash TEXT,
                    expires_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    total_items INTEGER NOT NULL,
                    total_bytes INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    content_budget_bytes INTEGER DEFAULT 8589934592,
                    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS plan_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    plan_id TEXT NOT NULL,
                    node_id INTEGER NOT NULL,
                    relative_path TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    content_binding TEXT NOT NULL,
                    status TEXT NOT NULL,
                    error TEXT,
                    receipt TEXT,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (plan_id) REFERENCES plans(id) ON DELETE CASCADE,
                    FOREIGN KEY (node_id) REFERENCES nodes(id)
                );
                CREATE INDEX IF NOT EXISTS idx_plan_items_plan ON plan_items(plan_id);
                CREATE TABLE IF NOT EXISTS session_drafts (
                    session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
                    generation INTEGER NOT NULL,
                    node_ids TEXT NOT NULL,
                    items_json TEXT DEFAULT '[]',
                    updated_at TEXT DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS analysis_results (
                    session_id TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    node_id INTEGER NOT NULL,
                    relative_path TEXT NOT NULL,
                    category TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    origin TEXT,
                    cleanup_impact TEXT,
                    recovery TEXT,
                    recommendation TEXT NOT NULL,
                    unknowns_json TEXT NOT NULL,
                    evidence_refs_json TEXT NOT NULL,
                    facts_json TEXT NOT NULL,
                    cloud_status TEXT,
                    cloud_model TEXT,
                    cloud_tokens INTEGER,
                    cloud_meta_json TEXT DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (session_id, generation, node_id),
                    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS user_decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    node_id INTEGER NOT NULL,
                    relative_path TEXT NOT NULL,
                    decision_type TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );
            """)
            # Safe additive migrations for existing databases
            for ddl in (
                "ALTER TABLE sessions ADD COLUMN deleted_at TEXT",
                "ALTER TABLE nodes ADD COLUMN allocated_bytes INTEGER",
                "ALTER TABLE aggregates ADD COLUMN allocated_bytes INTEGER",
                "CREATE INDEX IF NOT EXISTS idx_units_cat ON units(session_id, generation, category, node_id)",
                "CREATE INDEX IF NOT EXISTS idx_nodes_errors ON nodes(session_id, generation) WHERE error IS NOT NULL",
                "CREATE INDEX IF NOT EXISTS idx_nodes_file_mtime ON nodes(session_id, generation, mtime ASC, id ASC) WHERE kind = 'file'",
                "CREATE INDEX IF NOT EXISTS idx_nodes_file_size ON nodes(session_id, generation, size_bytes DESC, id ASC) WHERE kind = 'file'",
                "DROP INDEX IF EXISTS idx_nodes_parent_id",
                "CREATE INDEX IF NOT EXISTS idx_units_node_id ON units(node_id)",
                "CREATE INDEX IF NOT EXISTS idx_plan_items_node_id ON plan_items(node_id)",
                "CREATE INDEX IF NOT EXISTS idx_user_decisions_session ON user_decisions(session_id)",
            ):
                try:
                    conn.execute(ddl)
                except Exception:
                    pass

    # Session operations
    def save_draft(self, session_id: str, generation: int, node_ids: list[int], items: list[dict] | None = None) -> None:
        with self._lock, self._connect() as conn:
            # Safe migration if table exists without items_json
            try:
                conn.execute('ALTER TABLE session_drafts ADD COLUMN items_json TEXT DEFAULT "[]"')
            except Exception:
                pass
            try:
                conn.execute('ALTER TABLE session_drafts ADD COLUMN updated_at TEXT DEFAULT ""')
            except Exception:
                pass
            now_iso = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
            conn.execute(
                'INSERT INTO session_drafts (session_id, generation, node_ids, items_json, updated_at) '
                'VALUES (?, ?, ?, ?, ?) ON CONFLICT(session_id) '
                'DO UPDATE SET generation=excluded.generation, node_ids=excluded.node_ids, '
                'items_json=excluded.items_json, updated_at=excluded.updated_at',
                (session_id, generation, json.dumps(node_ids), json.dumps(items or []), now_iso)
            )

    def get_draft(self, session_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute('SELECT * FROM session_drafts WHERE session_id=?', (session_id,)).fetchone()
            if not row:
                return None
            items = []
            if 'items_json' in row.keys() and row['items_json']:
                try:
                    items = json.loads(row['items_json'])
                except Exception:
                    items = []
            return {
                'generation': row['generation'],
                'node_ids': json.loads(row['node_ids']),
                'items': items,
                'updated_at': row['updated_at'] if 'updated_at' in row.keys() else '',
            }

    def save_analysis_result(self, session_id: str, generation: int, node_id: int, result: dict) -> None:
        with self._lock, self._connect() as conn:
            try:
                conn.execute("ALTER TABLE analysis_results ADD COLUMN cloud_meta_json TEXT DEFAULT '{}'")
            except Exception:
                pass
            cloud = result.get('cloud') or {}
            now_iso = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
            rel_path = result.get('relative_path')
            if not rel_path:
                node_row = conn.execute('SELECT relative_path FROM nodes WHERE id=?', (node_id,)).fetchone()
                rel_path = node_row['relative_path'] if node_row else ''

            conn.execute('''
                INSERT INTO analysis_results (
                    session_id, generation, node_id, relative_path, category,
                    summary, origin, cleanup_impact, recovery, recommendation,
                    unknowns_json, evidence_refs_json, facts_json,
                    cloud_status, cloud_model, cloud_tokens, cloud_meta_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, generation, node_id) DO UPDATE SET
                    category=excluded.category,
                    summary=excluded.summary,
                    origin=excluded.origin,
                    cleanup_impact=excluded.cleanup_impact,
                    recovery=excluded.recovery,
                    recommendation=excluded.recommendation,
                    unknowns_json=excluded.unknowns_json,
                    evidence_refs_json=excluded.evidence_refs_json,
                    facts_json=excluded.facts_json,
                    cloud_status=excluded.cloud_status,
                    cloud_model=excluded.cloud_model,
                    cloud_tokens=excluded.cloud_tokens,
                    cloud_meta_json=excluded.cloud_meta_json,
                    created_at=excluded.created_at
            ''', (
                session_id, generation, node_id,
                rel_path,
                result.get('category', 'unknown'),
                result.get('summary', ''),
                result.get('origin', ''),
                result.get('cleanup_impact', ''),
                result.get('recovery', ''),
                result.get('recommendation', 'NEEDS_REVIEW'),
                json.dumps(result.get('unknowns', [])),
                json.dumps(result.get('evidence_refs', [])),
                json.dumps(result.get('facts', [])),
                cloud.get('status'),
                cloud.get('model'),
                cloud.get('total_tokens'),
                json.dumps(cloud),
                now_iso,
            ))

    def get_analysis_result(self, session_id: str, generation: int, node_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                'SELECT * FROM analysis_results WHERE session_id=? AND generation=? AND node_id=?',
                (session_id, generation, node_id)
            ).fetchone()
            if not row:
                row = conn.execute(
                    'SELECT * FROM analysis_results WHERE session_id=? AND node_id=? ORDER BY generation DESC LIMIT 1',
                    (session_id, node_id)
                ).fetchone()
            if not row:
                node = conn.execute('SELECT relative_path FROM nodes WHERE id=?', (node_id,)).fetchone()
                if node:
                    row = conn.execute(
                        'SELECT * FROM analysis_results WHERE session_id=? AND relative_path=? ORDER BY generation DESC LIMIT 1',
                        (session_id, node['relative_path'])
                    ).fetchone()
            if not row:
                return None
            cloud = None
            if row['cloud_status']:
                cloud = {
                    'status': row['cloud_status'],
                    'model': row['cloud_model'],
                    'total_tokens': row['cloud_tokens'],
                }
                try:
                    if 'cloud_meta_json' in row.keys() and row['cloud_meta_json']:
                        meta = json.loads(row['cloud_meta_json'])
                        if isinstance(meta, dict):
                            cloud.update(meta)
                except Exception:
                    pass
            return {
                'session_id': row['session_id'],
                'generation': row['generation'],
                'node_id': row['node_id'],
                'relative_path': row['relative_path'],
                'category': row['category'],
                'summary': row['summary'],
                'origin': row['origin'],
                'cleanup_impact': row['cleanup_impact'],
                'recovery': row['recovery'],
                'recommendation': row['recommendation'],
                'unknowns': json.loads(row['unknowns_json']),
                'evidence_refs': json.loads(row['evidence_refs_json']),
                'facts': json.loads(row['facts_json']),
                'cloud': cloud,
                'created_at': row['created_at'],
            }

    def save_user_decision(self, session_id: str, generation: int, node_id: int, relative_path: str, decision_type: str) -> None:
        with self._lock, self._connect() as conn:
            now_iso = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
            conn.execute('''
                INSERT INTO user_decisions (session_id, generation, node_id, relative_path, decision_type, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
            ''', (session_id, generation, node_id, relative_path, decision_type, now_iso))

    def get_user_decisions(self, session_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                'SELECT * FROM user_decisions WHERE session_id=? ORDER BY id DESC',
                (session_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    def create_session(self, session: Session, policy: PolicyRecord) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """INSERT INTO sessions (id, root_path, volume_identity, root_identity, goal_bytes, policy_revision, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    session.id,
                    session.root_path,
                    session.volume_identity,
                    json.dumps(session.root_identity),
                    session.goal_bytes,
                    session.policy_revision,
                    session.created_at,
                    session.updated_at,
                )
            )
            conn.execute(
                """INSERT INTO policies (session_id, revision, exclude_scan, keep, updated_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    policy.session_id,
                    policy.revision,
                    json.dumps(policy.exclude_scan),
                    json.dumps(policy.keep),
                    policy.updated_at,
                )
            )
            conn.execute("COMMIT")

    def get_session(self, session_id: str) -> Session:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE id = ? AND deleted_at IS NULL",
                (session_id,),
            ).fetchone()
            if not row:
                raise RecordNotFound(f"会话不存在: {session_id}")
            return Session(
                id=row["id"],
                root_path=row["root_path"],
                volume_identity=row["volume_identity"],
                root_identity=json.loads(row["root_identity"]),
                goal_bytes=row["goal_bytes"],
                policy_revision=row["policy_revision"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )

    def list_sessions(self) -> list[Session]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sessions WHERE deleted_at IS NULL ORDER BY created_at DESC"
            ).fetchall()
            return [
                Session(
                    id=row["id"],
                    root_path=row["root_path"],
                    volume_identity=row["volume_identity"],
                    root_identity=json.loads(row["root_identity"]),
                    goal_bytes=row["goal_bytes"],
                    policy_revision=row["policy_revision"],
                    created_at=row["created_at"],
                    updated_at=row["updated_at"],
                )
                for row in rows
            ]

    def mark_session_deleted(self, session_id: str) -> None:
        """Instant O(1) soft-delete so HTTP DELETE returns in milliseconds; background worker purges rows."""
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "UPDATE sessions SET deleted_at = ?, updated_at = ? WHERE id = ? AND deleted_at IS NULL",
                (now_iso, now_iso, session_id),
            )
            conn.execute("COMMIT")
            if cur.rowcount == 0:
                raise RecordNotFound(f"会话不存在: {session_id}")

    def has_pending_deleted_sessions(self) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM sessions WHERE deleted_at IS NOT NULL LIMIT 1"
            ).fetchone()
            return row is not None

    def purge_deleted_session_chunk(self, batch_size: int = 15000) -> bool:
        """Delete one bounded chunk of a soft-deleted session. Returns True if more work remains."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id FROM sessions WHERE deleted_at IS NOT NULL ORDER BY deleted_at ASC LIMIT 1"
            ).fetchone()
        if not row:
            return False
        session_id = row["id"]
        with self._lock, self._connect(foreign_keys=False) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                # 1. Small metadata tables (fast)
                conn.execute("DELETE FROM plan_items WHERE plan_id IN (SELECT id FROM plans WHERE session_id = ?)", (session_id,))
                conn.execute("DELETE FROM plans WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM policies WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM units WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM session_drafts WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM analysis_results WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM user_decisions WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM jobs WHERE session_id = ?", (session_id,))

                # 2. Chunked delete of aggregates
                agg_cur = conn.execute(
                    "DELETE FROM aggregates WHERE node_id IN (SELECT node_id FROM aggregates WHERE session_id = ? LIMIT ?)",
                    (session_id, batch_size),
                )
                if agg_cur.rowcount >= batch_size:
                    conn.execute("COMMIT")
                    return True

                # 3. Chunked delete of nodes (avoids giant WAL transactions on 1.8M+ row sessions)
                node_cur = conn.execute(
                    "DELETE FROM nodes WHERE id IN (SELECT id FROM nodes WHERE session_id = ? LIMIT ?)",
                    (session_id, batch_size),
                )
                if node_cur.rowcount >= batch_size:
                    conn.execute("COMMIT")
                    return True

                # 4. Finalize session row once all children are gone
                conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        more = self.has_pending_deleted_sessions()
        if not more:
            try:
                with self._lock, self._connect() as ck_conn:
                    ck_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                pass
        return more

    def delete_session(self, session_id: str) -> None:
        # Disable per-row FK cascade scans during full-session drop; we explicitly
        # delete every child table inside one atomic transaction.
        with self._lock, self._connect(foreign_keys=False) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("DELETE FROM plan_items WHERE plan_id IN (SELECT id FROM plans WHERE session_id = ?)", (session_id,))
                conn.execute("DELETE FROM plans WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM policies WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM units WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM aggregates WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM session_drafts WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM analysis_results WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM user_decisions WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM nodes WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM jobs WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    # Policy operations
    def get_policy(self, session_id: str) -> PolicyRecord:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM policies WHERE session_id = ?", (session_id,)).fetchone()
            if not row:
                raise RecordNotFound(f"策略不存在: {session_id}")
            return PolicyRecord(
                session_id=row["session_id"],
                revision=row["revision"],
                exclude_scan=json.loads(row["exclude_scan"]),
                keep=json.loads(row["keep"]),
                updated_at=row["updated_at"],
            )

    def update_policy(self, session_id: str, expected_revision: int, new_exclude: list[str], new_keep: list[str]) -> PolicyRecord:
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            curr = conn.execute("SELECT revision FROM policies WHERE session_id = ?", (session_id,)).fetchone()
            if not curr:
                conn.execute("ROLLBACK")
                raise RecordNotFound(f"策略不存在: {session_id}")
            if curr["revision"] != expected_revision:
                conn.execute("ROLLBACK")
                raise Conflict(f"策略版本冲突: 预期 {expected_revision}, 当前 {curr['revision']}")

            new_rev = expected_revision + 1
            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            conn.execute(
                """UPDATE policies SET revision = ?, exclude_scan = ?, keep = ?, updated_at = ?
                   WHERE session_id = ?""",
                (new_rev, json.dumps(new_exclude), json.dumps(new_keep), now, session_id)
            )
            conn.execute(
                "UPDATE sessions SET policy_revision = ?, updated_at = ? WHERE id = ?",
                (new_rev, now, session_id)
            )
            conn.execute("COMMIT")
            return PolicyRecord(session_id, new_rev, new_exclude, new_keep, now)

    # Job operations
    def save_job(self, job: JobRecord) -> None:
        with self._lock, self._connect() as conn:
            self._write_job(conn, job)

    @staticmethod
    def _write_job(conn: sqlite3.Connection, job: JobRecord) -> None:
        conn.execute(
            """INSERT OR REPLACE INTO jobs (id, request_id, session_id, operation, payload_digest, generation, status, metrics, timestamps, error, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                job.id,
                job.request_id,
                job.session_id,
                job.operation,
                job.payload_digest,
                job.generation,
                job.status.value,
                json.dumps(job.metrics),
                json.dumps(job.timestamps),
                json.dumps(job.error) if job.error else None,
                time.time(),
            )
        )

    def get_job(self, job_id: str) -> JobRecord:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not row:
                raise RecordNotFound(f"任务不存在: {job_id}")
            return JobRecord(
                id=row["id"],
                request_id=row["request_id"],
                session_id=row["session_id"],
                operation=row["operation"],
                payload_digest=row["payload_digest"],
                generation=row["generation"],
                status=JobStatus(row["status"]),
                metrics=json.loads(row["metrics"]),
                timestamps=json.loads(row["timestamps"]),
                error=json.loads(row["error"]) if row["error"] else None,
            )

    def update_job_metrics(self, job_id: str, metrics: dict) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE jobs SET metrics = ? WHERE id = ?", (json.dumps(metrics), job_id))

    def find_job_by_request(self, session_id: str, request_id: str) -> Optional[JobRecord]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE session_id = ? AND request_id = ? ORDER BY rowid DESC", (session_id, request_id)).fetchone()
            if not row:
                return None
            return JobRecord(
                id=row["id"],
                request_id=row["request_id"],
                session_id=row["session_id"],
                operation=row["operation"],
                payload_digest=row["payload_digest"],
                generation=row["generation"],
                status=JobStatus(row["status"]),
                metrics=json.loads(row["metrics"]),
                timestamps=json.loads(row["timestamps"]),
                error=json.loads(row["error"]) if row["error"] else None,
            )

    def get_latest_generation(self, session_id: str) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT MAX(generation) as max_gen FROM jobs WHERE session_id = ?", (session_id,)).fetchone()
            if row and row["max_gen"] is not None:
                return row["max_gen"]
            row = conn.execute("SELECT MAX(generation) as max_gen FROM nodes WHERE session_id = ?", (session_id,)).fetchone()
            return row["max_gen"] if row and row["max_gen"] is not None else 0

    # Nodes and batch insertion
    def insert_node(self, node: NodeRecord) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO nodes (session_id, generation, parent_id, relative_path, norm_path_key, name, kind, file_identity, size_bytes, allocated_bytes, mtime, ctime, attributes, observation_status, error)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    node.session_id,
                    node.generation,
                    node.parent_id,
                    node.relative_path,
                    node.relative_path.lower().replace("\\", "/"),
                    node.name,
                    node.kind.value,
                    json.dumps(node.file_identity) if node.file_identity else None,
                    node.size_bytes,
                    node.allocated_bytes,
                    node.mtime,
                    node.ctime,
                    json.dumps(node.attributes),
                    node.observation_status,
                    node.error,
                )
            )
            return cur.lastrowid

    def get_max_node_id(self) -> int:
        """Get current maximum node ID in database for thread-safe memory ID assignment."""
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT coalesce(max(id), 0) as m FROM nodes").fetchone()
            return int(row["m"]) if row else 0

    def insert_nodes_batch(self, nodes: list[dict]) -> None:
        """Batch insert raw node dictionaries for streaming high-throughput scanning."""
        if not nodes:
            return
        normalized = (
            nodes
            if "allocated_bytes" in nodes[0]
            else [{**n, "allocated_bytes": None} for n in nodes]
        )
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if "id" in normalized[0]:
                conn.executemany(
                    """INSERT INTO nodes (id, session_id, generation, parent_id, relative_path, norm_path_key, name, kind, file_identity, size_bytes, allocated_bytes, mtime, ctime, attributes, observation_status, error)
                       VALUES (:id, :session_id, :generation, :parent_id, :relative_path, :norm_path_key, :name, :kind, :file_identity, :size_bytes, :allocated_bytes, :mtime, :ctime, :attributes, :observation_status, :error)""",
                    normalized
                )
            else:
                conn.executemany(
                    """INSERT INTO nodes (session_id, generation, parent_id, relative_path, norm_path_key, name, kind, file_identity, size_bytes, allocated_bytes, mtime, ctime, attributes, observation_status, error)
                       VALUES (:session_id, :generation, :parent_id, :relative_path, :norm_path_key, :name, :kind, :file_identity, :size_bytes, :allocated_bytes, :mtime, :ctime, :attributes, :observation_status, :error)""",
                    normalized
                )
            conn.execute("COMMIT")

    def get_nodes_with_aggregates_by_ids(self, node_ids: list[int]) -> dict[int, dict]:
        """Batch fetch nodes and their directory aggregates in a single query."""
        if not node_ids:
            return {}
        out: dict[int, dict] = {}
        with self._connect(readonly=True) as conn:
            for i in range(0, len(node_ids), 500):
                chunk = node_ids[i : i + 500]
                ph = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""SELECT n.*, a.logical_bytes AS agg_logical_bytes
                        FROM nodes n
                        LEFT JOIN aggregates a ON n.id = a.node_id
                        WHERE n.id IN ({ph})""",
                    chunk,
                ).fetchall()
                for r in rows:
                    node = self._row_to_node(r)
                    size_bytes = node.size_bytes
                    if node.kind == NodeKind.DIR and r["agg_logical_bytes"] is not None:
                        size_bytes = int(r["agg_logical_bytes"])
                    out[node.id] = {
                        "node": node,
                        "size_bytes": size_bytes,
                    }
        return out

    def get_node(self, node_id: int) -> NodeRecord:
        with self._connect(readonly=True) as conn:
            row = conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone()
            if not row:
                raise RecordNotFound(f"节点不存在: {node_id}")
            return self._row_to_node(row)

    def get_node_by_path(self, session_id: str, generation: int, relative_path: str) -> Optional[NodeRecord]:
        norm_key = relative_path.lower().replace("\\", "/").rstrip("/")
        if norm_key == ".":
            norm_key = ""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM nodes WHERE session_id = ? AND generation = ? AND norm_path_key = ?",
                (session_id, generation, norm_key)
            ).fetchone()
            return self._row_to_node(row) if row else None

    def get_root_node(self, session_id: str, generation: int) -> Optional[NodeRecord]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM nodes WHERE session_id = ? AND generation = ? AND parent_id IS NULL",
                (session_id, generation)
            ).fetchone()
            return self._row_to_node(row) if row else None

    def get_child_nodes(self, session_id: str, generation: int, parent_id: Optional[int]) -> list[NodeRecord]:
        with self._connect() as conn:
            if parent_id is None:
                rows = conn.execute(
                    "SELECT * FROM nodes WHERE session_id = ? AND generation = ? AND parent_id IS NULL",
                    (session_id, generation)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM nodes WHERE session_id = ? AND generation = ? AND parent_id = ?",
                    (session_id, generation, parent_id)
                ).fetchall()
            return [self._row_to_node(r) for r in rows]

    def _row_to_node(self, row: sqlite3.Row) -> NodeRecord:
        keys = row.keys()
        return NodeRecord(
            id=row["id"],
            session_id=row["session_id"],
            generation=row["generation"],
            parent_id=row["parent_id"],
            relative_path=row["relative_path"],
            name=row["name"],
            kind=NodeKind(row["kind"]),
            file_identity=json.loads(row["file_identity"]) if row["file_identity"] else None,
            size_bytes=row["size_bytes"],
            mtime=row["mtime"],
            ctime=row["ctime"],
            attributes=json.loads(row["attributes"]),
            observation_status=row["observation_status"],
            error=row["error"],
            allocated_bytes=row["allocated_bytes"] if "allocated_bytes" in keys else None,
        )

    # Aggregates
    def save_aggregates_batch(self, agg_list: list[AggregateRecord]) -> None:
        if not agg_list:
            return
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany(
                """INSERT OR REPLACE INTO aggregates (session_id, generation, node_id, file_count, dir_count, logical_bytes, allocated_bytes, coverage_status, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        a.session_id,
                        a.generation,
                        a.node_id,
                        a.file_count,
                        a.dir_count,
                        a.logical_bytes,
                        a.allocated_bytes,
                        a.coverage_status.value,
                        a.updated_at,
                    )
                    for a in agg_list
                ]
            )
            conn.execute("COMMIT")

    def get_aggregate(self, node_id: int) -> Optional[AggregateRecord]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM aggregates WHERE node_id = ?", (node_id,)).fetchone()
            if not row:
                return None
            keys = row.keys()
            return AggregateRecord(
                session_id=row["session_id"],
                generation=row["generation"],
                node_id=row["node_id"],
                file_count=row["file_count"],
                dir_count=row["dir_count"],
                logical_bytes=row["logical_bytes"],
                coverage_status=CoverageStatus(row["coverage_status"]),
                updated_at=row["updated_at"],
                allocated_bytes=row["allocated_bytes"] if "allocated_bytes" in keys else None,
            )

    # Units
    def save_units_batch(
        self,
        unit_list: list[UnitRecord],
        session_id: Optional[str] = None,
        generation: Optional[int] = None,
    ) -> None:
        target_session = session_id or (unit_list[0].session_id if unit_list else None)
        target_gen = generation if generation is not None else (unit_list[0].generation if unit_list else None)
        if not unit_list and (target_session is None or target_gen is None):
            return
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if target_session is not None and target_gen is not None:
                conn.execute(
                    "DELETE FROM units WHERE session_id = ? AND generation = ?",
                    (target_session, target_gen),
                )
            if unit_list:
                conn.executemany(
                    """INSERT INTO units (session_id, generation, node_id, category, rule_id, rule_version, evidence, conflicts, status)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    [
                        (
                            u.session_id,
                            u.generation,
                            u.node_id,
                            u.category.value,
                            u.rule_id,
                            u.rule_version,
                            json.dumps(u.evidence),
                            json.dumps(u.conflicts),
                            u.status.value,
                        )
                        for u in unit_list
                    ]
                )
            conn.execute("COMMIT")

    def list_units(self, session_id: str, generation: int, offset: int = 0, limit: int = 50) -> list[UnitRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT u.*
                   FROM units u
                   JOIN nodes n ON u.node_id = n.id
                   LEFT JOIN aggregates a ON u.node_id = a.node_id
                   WHERE u.session_id = ? AND u.generation = ?
                     AND n.observation_status != 'RECYCLED'
                   ORDER BY COALESCE(a.logical_bytes, n.size_bytes, 0) DESC, u.id ASC
                   LIMIT ? OFFSET ?""",
                (session_id, generation, limit, offset)
            ).fetchall()
            return [
                UnitRecord(
                    id=r["id"],
                    session_id=r["session_id"],
                    generation=r["generation"],
                    node_id=r["node_id"],
                    category=UnitCategory(r["category"]),
                    rule_id=r["rule_id"],
                    rule_version=r["rule_version"],
                    evidence=json.loads(r["evidence"]),
                    conflicts=json.loads(r["conflicts"]),
                    status=UnitStatus(r["status"]),
                )
                for r in rows
            ]

    def query_flat_units(
        self,
        session_id: str,
        generation: int,
        *,
        offset: int = 0,
        limit: int = 50,
        category: Optional[str] = None,
        query_text: Optional[str] = None,
    ) -> dict:
        """SQL-pushed flat unit pagination, filtering, sorting, and category counts."""
        limit = min(max(1, limit), 100)
        offset = max(0, offset)
        base_from = (
            "FROM units u "
            "JOIN nodes n ON u.node_id = n.id "
            "LEFT JOIN aggregates a ON u.node_id = a.node_id "
            "WHERE u.session_id = ? AND u.generation = ? "
            "AND n.observation_status != 'RECYCLED'"
        )
        base_params: list[Any] = [session_id, generation]

        filter_clauses: list[str] = []
        filter_params: list[Any] = []
        if category:
            filter_clauses.append("AND u.category = ?")
            filter_params.append(category)

        clean_q = query_text.strip().lower() if query_text else ""
        if clean_q:
            escaped = clean_q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like_pat = f"%{escaped}%"
            filter_clauses.append(
                "AND (n.norm_path_key LIKE ? ESCAPE '\\' OR LOWER(n.name) LIKE ? ESCAPE '\\' OR LOWER(u.rule_id) LIKE ? ESCAPE '\\')"
            )
            filter_params.extend([like_pat, like_pat, like_pat])

        where_extra = (" " + " ".join(filter_clauses)) if filter_clauses else ""

        with self._connect() as conn:
            cat_rows = conn.execute(
                f"SELECT u.category, COUNT(*) AS c {base_from} GROUP BY u.category",
                base_params,
            ).fetchall()
            category_counts = {r["category"]: int(r["c"]) for r in cat_rows}
            raw_units_count = sum(category_counts.values())

            if not filter_clauses:
                total_count = raw_units_count
            else:
                total_count = int(
                    conn.execute(
                        f"SELECT COUNT(*) AS c {base_from}{where_extra}",
                        base_params + filter_params,
                    ).fetchone()["c"]
                )

            rows = conn.execute(
                f"""SELECT u.id, u.node_id, u.category, u.rule_id, u.rule_version,
                           u.evidence, u.conflicts, u.status,
                           n.relative_path, n.name, n.size_bytes AS node_size_bytes,
                           a.logical_bytes AS agg_logical_bytes,
                           a.allocated_bytes AS agg_allocated_bytes,
                           a.file_count AS agg_file_count,
                           a.dir_count AS agg_dir_count
                    {base_from}{where_extra}
                    ORDER BY COALESCE(a.logical_bytes, n.size_bytes, 0) DESC, u.id ASC
                    LIMIT ? OFFSET ?""",
                base_params + filter_params + [limit, offset],
            ).fetchall()

        units = []
        for r in rows:
            logical = r["agg_logical_bytes"] if r["agg_logical_bytes"] is not None else r["node_size_bytes"]
            units.append({
                "id": r["id"],
                "node_id": r["node_id"],
                "name": r["name"],
                "relative_path": r["relative_path"],
                "category": r["category"],
                "rule_id": r["rule_id"],
                "rule_version": r["rule_version"],
                "evidence": json.loads(r["evidence"]),
                "conflicts": json.loads(r["conflicts"]),
                "status": r["status"],
                "logical_bytes": logical or 0,
                "allocated_bytes": r["agg_allocated_bytes"],
                "file_count": r["agg_file_count"],
                "dir_count": r["agg_dir_count"],
            })

        return {
            "units": units,
            "total_count": total_count,
            "raw_units_count": raw_units_count,
            "category_counts": category_counts,
        }

    def list_enriched_units(self, session_id: str, generation: int) -> list[dict]:
        """Return all active units for (session_id, generation) joined with node paths and aggregates,
        ordered by aggregate logical bytes descending then unit id ascending.
        """
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT u.id, u.node_id, u.category, u.rule_id, u.rule_version,
                          u.evidence, u.conflicts, u.status,
                          n.relative_path, n.norm_path_key, n.name, n.size_bytes AS node_size_bytes,
                          a.logical_bytes AS agg_logical_bytes,
                          a.allocated_bytes AS agg_allocated_bytes,
                          a.file_count AS agg_file_count,
                          a.dir_count AS agg_dir_count
                   FROM units u
                   JOIN nodes n ON u.node_id = n.id
                   LEFT JOIN aggregates a ON u.node_id = a.node_id
                   WHERE u.session_id = ? AND u.generation = ?
                     AND n.observation_status != 'RECYCLED'
                   ORDER BY COALESCE(a.logical_bytes, n.size_bytes, 0) DESC, u.id ASC""",
                (session_id, generation),
            ).fetchall()
            results = []
            for r in rows:
                logical = r["agg_logical_bytes"] if r["agg_logical_bytes"] is not None else r["node_size_bytes"]
                results.append({
                    "id": r["id"],
                    "node_id": r["node_id"],
                    "name": r["name"],
                    "relative_path": r["relative_path"],
                    "norm_path_key": r["norm_path_key"],
                    "category": r["category"],
                    "rule_id": r["rule_id"],
                    "rule_version": r["rule_version"],
                    "evidence": json.loads(r["evidence"]),
                    "conflicts": json.loads(r["conflicts"]),
                    "status": r["status"],
                    "logical_bytes": logical or 0,
                    "allocated_bytes": r["agg_allocated_bytes"],
                    "file_count": r["agg_file_count"],
                    "dir_count": r["agg_dir_count"],
                })
            return results

    def get_unit_context_for_node(
        self,
        session_id: str,
        generation: int,
        node_id: int,
        relative_path: str = "",
    ) -> Optional[dict]:
        """Return recognized unit metadata for node_id (exact) or its nearest recognized ancestor."""
        with self._connect() as conn:
            exact = conn.execute(
                """SELECT u.category, u.rule_id, u.evidence, u.status, n.relative_path
                   FROM units u
                   JOIN nodes n ON u.node_id = n.id
                   WHERE u.session_id = ? AND u.generation = ? AND u.node_id = ?
                   LIMIT 1""",
                (session_id, generation, node_id),
            ).fetchone()
            if exact:
                return {
                    "match_scope": "exact",
                    "category": exact["category"],
                    "rule_id": exact["rule_id"],
                    "status": exact["status"],
                    "unit_path": exact["relative_path"],
                    "evidence": json.loads(exact["evidence"] or "{}"),
                }

            norm = normalize_rel_key(relative_path)
            if not norm:
                return None
            parts = norm.split("/")
            ancestor_keys = ["/".join(parts[:i]) for i in range(1, len(parts))]
            if not ancestor_keys:
                return None
            placeholders = ",".join("?" for _ in ancestor_keys)
            anc = conn.execute(
                f"""SELECT u.category, u.rule_id, u.evidence, u.status, n.relative_path, n.norm_path_key
                    FROM units u
                    JOIN nodes n ON u.node_id = n.id
                    WHERE u.session_id = ? AND u.generation = ?
                      AND n.norm_path_key IN ({placeholders})
                    ORDER BY length(n.norm_path_key) DESC
                    LIMIT 1""",
                (session_id, generation, *ancestor_keys),
            ).fetchone()
            if anc:
                return {
                    "match_scope": "ancestor",
                    "category": anc["category"],
                    "rule_id": anc["rule_id"],
                    "status": anc["status"],
                    "unit_path": anc["relative_path"],
                    "evidence": json.loads(anc["evidence"] or "{}"),
                }
            return None

    # Overview & Pagination
    def record_directory_errors(self, errors: dict[int, str]) -> None:
        if not errors:
            return
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany(
                "UPDATE nodes SET observation_status = 'ERROR', error = ? WHERE id = ?",
                ((message, node_id) for node_id, message in errors.items()),
            )
            conn.execute("COMMIT")

    def mark_subtree_recycled(self, session_id: str, generation: int, node_id: int) -> dict:
        """Atomically mark a confirmed MOVED_TO_TRASH node (and its active descendants) as RECYCLED,
        remove units inside that subtree, and subtract exact file/dir/byte deltas from all ancestor aggregates.
        Preserves node rows so plan_items foreign keys and audit receipts remain intact.
        """
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            target = conn.execute(
                """SELECT id, parent_id, norm_path_key, kind, size_bytes, allocated_bytes, observation_status
                   FROM nodes
                   WHERE id = ? AND session_id = ? AND generation = ?""",
                (node_id, session_id, generation),
            ).fetchone()
            if not target or target["observation_status"] == "RECYCLED":
                conn.execute("COMMIT")
                return {"files_removed": 0, "dirs_removed": 0, "logical_removed": 0, "allocated_removed": 0}

            if target["kind"] == "dir":
                key = target["norm_path_key"]
                if key:
                    pfx = key + "/"
                    upper = key + "0"  # chr(ord('/') + 1) == '0' for exact index range scan without LIKE wildcards
                    cand_rows = conn.execute(
                        """SELECT id, kind, size_bytes, allocated_bytes, norm_path_key
                           FROM nodes
                           WHERE session_id = ? AND generation = ?
                             AND observation_status != 'RECYCLED'
                             AND (id = ? OR (norm_path_key >= ? AND norm_path_key < ?))""",
                        (session_id, generation, node_id, pfx, upper),
                    ).fetchall()
                    active_rows = [
                        r for r in cand_rows
                        if r["id"] == node_id or r["norm_path_key"].startswith(pfx)
                    ]
                else:
                    active_rows = conn.execute(
                        """SELECT id, kind, size_bytes, allocated_bytes, norm_path_key
                           FROM nodes
                           WHERE session_id = ? AND generation = ?
                             AND observation_status != 'RECYCLED'""",
                        (session_id, generation),
                    ).fetchall()
            else:
                active_rows = [target]

            if not active_rows:
                conn.execute("COMMIT")
                return {"files_removed": 0, "dirs_removed": 0, "logical_removed": 0, "allocated_removed": 0}

            files_removed = sum(1 for r in active_rows if r["kind"] == "file")
            dirs_removed = sum(1 for r in active_rows if r["kind"] == "dir")
            logical_removed = sum((r["size_bytes"] or 0) for r in active_rows if r["kind"] == "file")
            allocated_removed = sum(
                (r["allocated_bytes"] or 0)
                for r in active_rows
                if r["kind"] == "file" and r["allocated_bytes"] is not None
            )

            active_ids = [r["id"] for r in active_rows]
            active_dir_ids = [r["id"] for r in active_rows if r["kind"] == "dir"]

            for i in range(0, len(active_ids), 500):
                chunk = active_ids[i : i + 500]
                ph = ",".join("?" for _ in chunk)
                conn.execute(f"UPDATE nodes SET observation_status = 'RECYCLED' WHERE id IN ({ph})", chunk)
                conn.execute(f"DELETE FROM units WHERE node_id IN ({ph})", chunk)

            for i in range(0, len(active_dir_ids), 500):
                chunk = active_dir_ids[i : i + 500]
                ph = ",".join("?" for _ in chunk)
                conn.execute(f"DELETE FROM aggregates WHERE node_id IN ({ph})", chunk)

            curr_parent = target["parent_id"]
            visited_ancestors: set[int] = set()
            while curr_parent is not None and curr_parent not in visited_ancestors:
                visited_ancestors.add(curr_parent)
                conn.execute(
                    """UPDATE aggregates
                       SET file_count = MAX(0, file_count - ?),
                           dir_count = MAX(0, dir_count - ?),
                           logical_bytes = MAX(0, logical_bytes - ?),
                           allocated_bytes = CASE
                               WHEN allocated_bytes IS NULL THEN NULL
                               ELSE MAX(0, allocated_bytes - ?)
                           END,
                           updated_at = ?
                       WHERE node_id = ?""",
                    (files_removed, dirs_removed, logical_removed, allocated_removed, now_iso, curr_parent),
                )
                p_row = conn.execute("SELECT parent_id FROM nodes WHERE id = ?", (curr_parent,)).fetchone()
                curr_parent = p_row["parent_id"] if p_row else None

            conn.execute("COMMIT")
            return {
                "files_removed": files_removed,
                "dirs_removed": dirs_removed,
                "logical_removed": logical_removed,
                "allocated_removed": allocated_removed,
            }

    def get_overview(self, session_id: str, generation: int) -> dict:
        with self._connect() as conn:
            root_node = conn.execute(
                "SELECT * FROM nodes WHERE session_id = ? AND generation = ? AND parent_id IS NULL",
                (session_id, generation)
            ).fetchone()

            if not root_node:
                return {
                    "generation": generation,
                    "coverage_status": "PARTIAL",
                    "total_files": 0,
                    "total_dirs": 0,
                    "logical_bytes": 0,
                    "allocated_bytes": None,
                    "units_count": 0,
                    "unit_counts_by_category": {},
                    "metadata_errors_count": 0,
                }

            agg = conn.execute("SELECT * FROM aggregates WHERE node_id = ?", (root_node["id"],)).fetchone()
            err_count = conn.execute(
                """SELECT COUNT(*) as c FROM nodes
                   WHERE session_id = ? AND generation = ?
                     AND observation_status != 'RECYCLED'
                     AND error IS NOT NULL""",
                (session_id, generation)
            ).fetchone()["c"]
            cat_rows = conn.execute(
                """SELECT u.category, COUNT(*) as c
                   FROM units u
                   JOIN nodes n ON u.node_id = n.id
                   WHERE u.session_id = ? AND u.generation = ?
                     AND n.observation_status != 'RECYCLED'
                   GROUP BY u.category""",
                (session_id, generation),
            ).fetchall()
            cat_counts = {r["category"]: r["c"] for r in cat_rows}
            unit_count = sum(cat_counts.values())
            rec_done = conn.execute(
                """SELECT 1 FROM jobs
                   WHERE session_id = ? AND generation = ?
                     AND operation = 'recognition' AND status = 'COMPLETED'
                   LIMIT 1""",
                (session_id, generation),
            ).fetchone() is not None
            agg_alloc = agg["allocated_bytes"] if (agg and "allocated_bytes" in agg.keys()) else None

            return {
                "generation": generation,
                "root_node_id": root_node["id"],
                "relative_path": root_node["relative_path"],
                "coverage_status": agg["coverage_status"] if agg and not err_count else "PARTIAL",
                "total_files": agg["file_count"] if agg else 0,
                "total_dirs": agg["dir_count"] if agg else 0,
                "logical_bytes": agg["logical_bytes"] if agg else 0,
                "allocated_bytes": agg_alloc,
                "units_count": unit_count,
                "unit_counts_by_category": cat_counts,
                "metadata_errors_count": err_count,
                "recognition_completed": rec_done,
            }

    def get_latest_keep_paths_for_root(self, root_path: str) -> list[str]:
        """Return persisted keep paths from the most recent session with the same normalized root_path."""
        try:
            target_norm = os.path.normcase(os.path.normpath(str(Path(root_path).resolve())))
        except Exception:
            target_norm = os.path.normcase(os.path.normpath(root_path))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT s.id, s.root_path, p.keep FROM sessions s JOIN policies p ON s.id = p.session_id WHERE s.deleted_at IS NULL ORDER BY s.created_at DESC LIMIT 50"
            ).fetchall()
            for r in rows:
                if os.path.normcase(os.path.normpath(r["root_path"])) == target_norm:
                    try:
                        parsed = json.loads(r["keep"] or "[]")
                        if isinstance(parsed, list):
                            return [str(x) for x in parsed if isinstance(x, str) and x.strip()]
                    except Exception:
                        pass
                    return []
        return []

    def get_scan_baseline(self, root_path: str, exclude_session_id: Optional[str] = None) -> Optional[dict]:
        """Return lightweight historical entry/byte baseline for root_path (exact or ancestor session)."""
        try:
            target = Path(root_path).resolve()
        except Exception:
            return None
        target_norm = os.path.normcase(os.path.normpath(str(target)))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, root_path FROM sessions WHERE deleted_at IS NULL ORDER BY created_at DESC LIMIT 40"
            ).fetchall()
            # 1. Exact path match from most recent completed session
            for r in rows:
                sid = r["id"]
                if exclude_session_id and sid == exclude_session_id:
                    continue
                if os.path.normcase(os.path.normpath(r["root_path"])) != target_norm:
                    continue
                agg = conn.execute(
                    """SELECT a.file_count, a.dir_count, a.logical_bytes, a.allocated_bytes
                       FROM nodes n
                       JOIN aggregates a ON n.id = a.node_id
                       WHERE n.session_id = ? AND n.parent_id IS NULL
                       ORDER BY n.generation DESC
                       LIMIT 1""",
                    (sid,),
                ).fetchone()
                if agg and (agg["file_count"] + agg["dir_count"]) > 0:
                    return {
                        "basis": "history",
                        "estimated_entries": int(agg["file_count"] + agg["dir_count"]),
                        "estimated_logical_bytes": int(agg["logical_bytes"] or 0),
                        "estimated_allocated_bytes": int(agg["allocated_bytes"]) if agg["allocated_bytes"] is not None else None,
                    }

            # 2. Ancestor session subtree match (e.g. D:\ previously scanned, now scanning D:\app)
            for r in rows:
                sid = r["id"]
                if exclude_session_id and sid == exclude_session_id:
                    continue
                try:
                    sess_root = Path(r["root_path"]).resolve()
                    rel = target.relative_to(sess_root)
                except Exception:
                    continue
                rel_key = normalize_rel_key(rel.as_posix())
                if not rel_key:
                    continue
                agg = conn.execute(
                    """SELECT a.file_count, a.dir_count, a.logical_bytes, a.allocated_bytes
                       FROM nodes n
                       JOIN aggregates a ON n.id = a.node_id
                       WHERE n.session_id = ? AND n.norm_path_key = ?
                       ORDER BY n.generation DESC
                       LIMIT 1""",
                    (sid, rel_key),
                ).fetchone()
                if agg and (agg["file_count"] + agg["dir_count"]) > 0:
                    return {
                        "basis": "history_parent",
                        "estimated_entries": int(agg["file_count"] + agg["dir_count"]),
                        "estimated_logical_bytes": int(agg["logical_bytes"] or 0),
                        "estimated_allocated_bytes": int(agg["allocated_bytes"]) if agg["allocated_bytes"] is not None else None,
                    }
        return None

    def cleanup_unaggregated_generation(self, session_id: str, generation: int) -> None:
        """Remove unaggregated nodes from a cancelled scan generation while keeping job audit record."""
        with self._lock, self._connect(foreign_keys=False) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "DELETE FROM aggregates WHERE session_id = ? AND generation = ?",
                    (session_id, generation),
                )
                conn.execute(
                    "DELETE FROM nodes WHERE session_id = ? AND generation = ?",
                    (session_id, generation),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def list_entries_page(
        self,
        session_id: str,
        generation: int,
        parent_id: Optional[int] = None,
        kind_filter: Optional[str] = None,
        sort_by: str = "size_desc",
        cursor: Optional[str] = None,
        limit: int = 50,
        query_text: Optional[str] = None,
    ) -> tuple[list[dict], Optional[str]]:
        """Paginated list of nodes.
        Cursor format: base64(f"{sort_value}:{id}") for deterministic stable traversal.
        """
        limit = min(max(1, limit), 100)
        # File-only pages hit partial indexes (idx_nodes_file_size / idx_nodes_file_mtime)
        # directly without joining directory aggregates or building a temp B-tree.
        file_only = kind_filter == "file"
        size_key = "n.size_bytes"
        if not file_only:
            size_key = "CASE WHEN n.kind = 'dir' THEN COALESCE(a.logical_bytes, n.size_bytes) ELSE n.size_bytes END"
        if file_only:
            query = [
                f"SELECT n.*, {size_key} AS effective_size, "
                "NULL AS agg_allocated, NULL AS agg_files, NULL AS agg_dirs "
                "FROM nodes n "
                "WHERE n.session_id = ? AND n.generation = ? AND n.observation_status != 'RECYCLED'"
            ]
        else:
            query = [
                f"SELECT n.*, {size_key} AS effective_size, "
                "a.allocated_bytes AS agg_allocated, a.file_count AS agg_files, a.dir_count AS agg_dirs "
                "FROM nodes n LEFT JOIN aggregates a ON n.id = a.node_id "
                "WHERE n.session_id = ? AND n.generation = ? AND n.observation_status != 'RECYCLED'"
            ]
        params: list[Any] = [session_id, generation]

        clean_q = query_text.strip().lower() if query_text else ""
        if clean_q:
            # Exclude session root row when searching globally without parent_id
            if parent_id is None:
                query.append("AND n.parent_id IS NOT NULL")
            escaped = clean_q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like_pat = f"%{escaped}%"
            query.append("AND (n.norm_path_key LIKE ? ESCAPE '\\' OR LOWER(n.name) LIKE ? ESCAPE '\\')")
            params.extend([like_pat, like_pat])

        if parent_id is not None:
            if clean_q:
                # Search descendants inside the selected directory subtree
                parent_row = None
                with self._connect(readonly=True) as pconn:
                    parent_row = pconn.execute(
                        "SELECT norm_path_key FROM nodes WHERE id = ? AND session_id = ? AND generation = ?",
                        (parent_id, session_id, generation),
                    ).fetchone()
                if parent_row and parent_row["norm_path_key"]:
                    pkey = parent_row["norm_path_key"]
                    query.append("AND n.norm_path_key >= ? AND n.norm_path_key < ?")
                    params.extend([pkey + "/", pkey + "0"])
                else:
                    query.append("AND n.parent_id IS NOT NULL")
            else:
                query.append("AND n.parent_id = ?")
                params.append(parent_id)
        if kind_filter:
            query.append("AND n.kind = ?")
            params.append(kind_filter)

        # Decode cursor
        cur_val = None
        cur_id = None
        if cursor:
            try:
                decoded = base64.b64decode(cursor.encode("ascii")).decode("utf-8")
                parts = decoded.split(":", 1)
                cur_val = parts[0]
                cur_id = int(parts[1])
            except Exception:
                pass

        if sort_by == "size_desc":
            if cur_val is not None and cur_id is not None:
                query.append(f"AND ({size_key} < ? OR ({size_key} = ? AND n.id > ?))")
                params.extend([int(cur_val), int(cur_val), cur_id])
            query.append(f"ORDER BY {size_key} DESC, n.id ASC LIMIT ?")
            params.append(limit + 1)
        elif sort_by == "mtime_asc":
            if cur_val is not None and cur_id is not None:
                cur_mtime = float(cur_val)
                query.append("AND (n.mtime > ? OR (n.mtime = ? AND n.id > ?))")
                params.extend([cur_mtime, cur_mtime, cur_id])
            query.append("ORDER BY n.mtime ASC, n.id ASC LIMIT ?")
            params.append(limit + 1)
        elif sort_by == "name_asc":
            if cur_val is not None and cur_id is not None:
                query.append("AND (n.name > ? OR (n.name = ? AND n.id > ?))")
                params.extend([cur_val, cur_val, cur_id])
            query.append("ORDER BY n.name ASC, n.id ASC LIMIT ?")
            params.append(limit + 1)
        else:  # default id asc
            if cur_id is not None:
                query.append("AND n.id > ?")
                params.append(cur_id)
            query.append("ORDER BY n.id ASC LIMIT ?")
            params.append(limit + 1)

        sql = " ".join(query)
        with self._connect(readonly=True) as conn:
            rows = conn.execute(sql, params).fetchall()

        items = []
        has_next = len(rows) > limit
        selected_rows = rows[:limit]

        for r in selected_rows:
            kind = r["kind"]
            r_keys = r.keys()
            node_alloc = r["allocated_bytes"] if "allocated_bytes" in r_keys else None
            eff_alloc = r["agg_allocated"] if kind == "dir" else node_alloc
            items.append({
                "id": r["id"],
                "parent_id": r["parent_id"],
                "relative_path": r["relative_path"],
                "name": r["name"],
                "kind": kind,
                "size_bytes": r["effective_size"],
                "allocated_bytes": eff_alloc,
                "file_count": r["agg_files"] if kind == "dir" else None,
                "dir_count": r["agg_dirs"] if kind == "dir" else None,
                "mtime": r["mtime"],
                "observation_status": r["observation_status"],
                "error": r["error"],
            })

        next_cursor = None
        if has_next and selected_rows:
            last = selected_rows[-1]
            if sort_by == "size_desc":
                raw_cur = f"{last['effective_size']}:{last['id']}"
            elif sort_by == "mtime_asc":
                raw_cur = f"{repr(float(last['mtime']))}:{last['id']}"
            elif sort_by == "name_asc":
                raw_cur = f"{last['name']}:{last['id']}"
            else:
                raw_cur = f"{last['id']}:{last['id']}"
            next_cursor = base64.b64encode(raw_cur.encode("utf-8")).decode("ascii")

        return items, next_cursor

    # Plans and Execution
    def create_plan(
        self, plan: PlanRecord, items: list[dict], *, completed_job: Optional[JobRecord] = None
    ) -> None:
        with self._lock, self._connect() as conn:
            try:
                conn.execute("ALTER TABLE plans ADD COLUMN content_budget_bytes INTEGER DEFAULT 8589934592")
            except Exception:
                pass
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """INSERT INTO plans (id, session_id, generation, policy_revision, authorization, approval_token_hash, expires_at, status, total_items, total_bytes, created_at, updated_at, content_budget_bytes)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    plan.id,
                    plan.session_id,
                    plan.generation,
                    plan.policy_revision,
                    plan.authorization,
                    plan.approval_token_hash,
                    plan.expires_at,
                    plan.status.value,
                    plan.total_items,
                    plan.total_bytes,
                    plan.created_at,
                    plan.updated_at,
                    getattr(plan, "content_budget_bytes", 8589934592),
                )
            )
            for it in items:
                conn.execute(
                    """INSERT INTO plan_items (plan_id, node_id, relative_path, kind, size_bytes, content_binding, status, error, receipt, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        plan.id,
                        it["node_id"],
                        it["relative_path"],
                        it["kind"],
                        it["size_bytes"],
                        json.dumps(it["content_binding"]),
                        it["status"],
                        it.get("error"),
                        json.dumps(it["receipt"]) if it.get("receipt") else None,
                        it["updated_at"],
                    )
                )
            if completed_job is not None:
                self._write_job(conn, completed_job)
            conn.execute("COMMIT")

    def get_plan(self, plan_id: str) -> PlanRecord:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
            if not row:
                raise RecordNotFound(f"计划不存在: {plan_id}")
            budget = row["content_budget_bytes"] if "content_budget_bytes" in row.keys() and row["content_budget_bytes"] is not None else 8589934592
            return PlanRecord(
                id=row["id"],
                session_id=row["session_id"],
                generation=row["generation"],
                policy_revision=row["policy_revision"],
                authorization=row["authorization"],
                approval_token_hash=row["approval_token_hash"],
                expires_at=row["expires_at"],
                status=PlanStatus(row["status"]),
                total_items=row["total_items"],
                total_bytes=row["total_bytes"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                content_budget_bytes=budget,
            )

    def list_plans_for_session(self, session_id: str, limit: int = 20) -> list[PlanRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM plans
                   WHERE session_id = ?
                   ORDER BY created_at DESC
                   LIMIT ?""",
                (session_id, max(1, min(limit, 50))),
            ).fetchall()
            results = []
            for row in rows:
                budget = row["content_budget_bytes"] if "content_budget_bytes" in row.keys() and row["content_budget_bytes"] is not None else 8589934592
                results.append(
                    PlanRecord(
                        id=row["id"],
                        session_id=row["session_id"],
                        generation=row["generation"],
                        policy_revision=row["policy_revision"],
                        authorization=row["authorization"],
                        approval_token_hash=row["approval_token_hash"],
                        expires_at=row["expires_at"],
                        status=PlanStatus(row["status"]),
                        total_items=row["total_items"],
                        total_bytes=row["total_bytes"],
                        created_at=row["created_at"],
                        updated_at=row["updated_at"],
                        content_budget_bytes=budget,
                    )
                )
            return results

    def count_executed_plans_by_session(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT session_id, COUNT(*) AS c
                   FROM plans
                   WHERE status IN ('COMPLETED', 'CANCELLED', 'FAILED', 'EXECUTING')
                   GROUP BY session_id"""
            ).fetchall()
            return {r["session_id"]: int(r["c"]) for r in rows}

    def get_plan_items(self, plan_id: str) -> list[PlanItemRecord]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM plan_items WHERE plan_id = ? ORDER BY id ASC", (plan_id,)).fetchall()
            return [
                PlanItemRecord(
                    id=r["id"],
                    plan_id=r["plan_id"],
                    node_id=r["node_id"],
                    relative_path=r["relative_path"],
                    kind=r["kind"],
                    size_bytes=r["size_bytes"],
                    content_binding=json.loads(r["content_binding"]),
                    status=ItemStatus(r["status"]),
                    error=r["error"],
                    receipt=json.loads(r["receipt"]) if r["receipt"] else None,
                    updated_at=r["updated_at"],
                )
                for r in rows
            ]

    def update_plan_approval(self, plan_id: str, token_hash: str) -> None:
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE plans SET approval_token_hash = ?, status = ?, updated_at = ? WHERE id = ?",
                (token_hash, PlanStatus.APPROVED.value, now, plan_id)
            )

    def update_plan_status(self, plan_id: str, status: PlanStatus) -> None:
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE plans SET status = ?, updated_at = ? WHERE id = ?", (status.value, now, plan_id))

    def update_plan_item_status(self, item_id: int, status: ItemStatus, receipt: Optional[dict] = None, error: Optional[str] = None) -> None:
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self._lock, self._connect() as conn:
            conn.execute(
                """UPDATE plan_items SET status = ?, receipt = ?, error = ?, updated_at = ? WHERE id = ?""",
                (status.value, json.dumps(receipt) if receipt else None, error, now, item_id)
            )
