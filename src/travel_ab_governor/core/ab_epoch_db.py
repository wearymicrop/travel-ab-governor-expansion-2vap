"""SQLite WAL experiment epoch store with CAS optimistic concurrency and circuit-revert logging."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


class StaleEpochVersionError(RuntimeError):
    """Raised when expected_lock_version mismatches the persisted experiment epoch version."""

    def __init__(self, epoch_id: str, expected_lock: int, current_lock: int | None) -> None:
        self.epoch_id = epoch_id
        self.expected_lock = expected_lock
        self.current_lock = current_lock
        super().__init__(
            f"STALE_EPOCH_LOCK: epoch={epoch_id} expected={expected_lock} current={current_lock}"
        )


@dataclass(frozen=True)
class EpochAdvanceOutcome:
    """Outcome record returned by atomic epoch promotion or circuit-breaker revert."""

    epoch_id: str
    layer_id: str
    status: str
    lock_version: int
    journal_seq: int
    invalidated_plans: int
    epoch_digest: str


def current_utc_z() -> str:
    """Return current UTC ISO timestamp ending with Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class AbEpochStore:
    """SQLite WAL store managing layer epochs, routing plan caches, and verdict journals."""

    def __init__(self, sqlite_file: str | Path) -> None:
        self.sqlite_file = str(sqlite_file)
        if self.sqlite_file != ":memory:":
            Path(self.sqlite_file).parent.mkdir(parents=True, exist_ok=True)
        self._bootstrap_tables()

    @contextmanager
    def _tx_conn(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.sqlite_file, timeout=12.0, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA foreign_keys=ON")
        try:
            yield db
        finally:
            db.close()

    def _bootstrap_tables(self) -> None:
        with self._tx_conn() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS ab_layer_epochs (
                    epoch_id TEXT PRIMARY KEY,
                    layer_id TEXT NOT NULL,
                    domain_id TEXT NOT NULL,
                    layer_salt TEXT NOT NULL,
                    status TEXT NOT NULL,
                    effective_from TEXT NOT NULL,
                    effective_to TEXT NOT NULL,
                    arms_json TEXT NOT NULL,
                    epoch_digest TEXT NOT NULL,
                    lock_version INTEGER NOT NULL DEFAULT 1,
                    revert_reason TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS epoch_wal_journal (
                    journal_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    op_kind TEXT NOT NULL,
                    epoch_id TEXT NOT NULL,
                    layer_id TEXT NOT NULL,
                    detail_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ortho_plan_cache (
                    plan_key TEXT PRIMARY KEY,
                    plan_digest TEXT NOT NULL,
                    layer_id TEXT NOT NULL,
                    plan_json TEXT NOT NULL,
                    active_flag INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ab_verdict_log (
                    verdict_id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL,
                    corp_user_id TEXT NOT NULL,
                    plan_digest TEXT NOT NULL,
                    assignments_json TEXT NOT NULL,
                    reverted_layers_json TEXT NOT NULL,
                    journal_seq INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )

    def save_epoch(
        self,
        *,
        epoch_id: str,
        layer_id: str,
        domain_id: str,
        layer_salt: str,
        status: str,
        effective_from: str,
        effective_to: str,
        arms_json: str,
        epoch_digest: str,
        expected_lock: int | None = None,
    ) -> int:
        """Insert a new layer epoch or perform CAS-guarded update."""
        stamp = current_utc_z()
        with self._tx_conn() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                found = db.execute(
                    "SELECT lock_version FROM ab_layer_epochs WHERE epoch_id = ?",
                    (epoch_id,),
                ).fetchone()
                if found is None:
                    next_lock = 1
                    db.execute(
                        """
                        INSERT INTO ab_layer_epochs (
                            epoch_id, layer_id, domain_id, layer_salt, status,
                            effective_from, effective_to, arms_json, epoch_digest,
                            lock_version, revert_reason, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?)
                        """,
                        (
                            epoch_id,
                            layer_id,
                            domain_id,
                            layer_salt,
                            status,
                            effective_from,
                            effective_to,
                            arms_json,
                            epoch_digest,
                            next_lock,
                            stamp,
                        ),
                    )
                else:
                    cur_lock = int(found["lock_version"])
                    if expected_lock is not None and cur_lock != expected_lock:
                        raise StaleEpochVersionError(epoch_id, expected_lock, cur_lock)
                    next_lock = cur_lock + 1
                    res = db.execute(
                        """
                        UPDATE ab_layer_epochs
                        SET layer_id = ?, domain_id = ?, layer_salt = ?, status = ?,
                            effective_from = ?, effective_to = ?, arms_json = ?,
                            epoch_digest = ?, lock_version = ?, updated_at = ?
                        WHERE epoch_id = ? AND lock_version = ?
                        """,
                        (
                            layer_id,
                            domain_id,
                            layer_salt,
                            status,
                            effective_from,
                            effective_to,
                            arms_json,
                            epoch_digest,
                            next_lock,
                            stamp,
                            epoch_id,
                            cur_lock,
                        ),
                    )
                    if res.rowcount != 1:
                        raise StaleEpochVersionError(epoch_id, cur_lock, None)

                db.execute(
                    """
                    INSERT INTO epoch_wal_journal (op_kind, epoch_id, layer_id, detail_json, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        "EPOCH_SAVED",
                        epoch_id,
                        layer_id,
                        json.dumps({"status": status, "lock_version": next_lock}),
                        stamp,
                    ),
                )
                db.execute("COMMIT")
                return next_lock
            except Exception:
                db.execute("ROLLBACK")
                raise

    def transition_epoch_atomic(
        self,
        *,
        epoch_id: str,
        target_status: str,
        expected_lock: int,
        revert_reason: str = "",
    ) -> EpochAdvanceOutcome:
        """Atomically advance an epoch to ACTIVE or REVERTED, invalidating stale grid plans."""
        stamp = current_utc_z()
        with self._tx_conn() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM ab_layer_epochs WHERE epoch_id = ?",
                    (epoch_id,),
                ).fetchone()
                if row is None:
                    raise StaleEpochVersionError(epoch_id, expected_lock, None)
                cur_lock = int(row["lock_version"])
                if cur_lock != expected_lock:
                    raise StaleEpochVersionError(epoch_id, expected_lock, cur_lock)

                layer_id = str(row["layer_id"])
                if target_status == "ACTIVE":
                    db.execute(
                        """
                        UPDATE ab_layer_epochs
                        SET status = 'RETIRED', lock_version = lock_version + 1, updated_at = ?
                        WHERE layer_id = ? AND status = 'ACTIVE' AND epoch_id != ?
                        """,
                        (stamp, layer_id, epoch_id),
                    )

                new_lock = cur_lock + 1
                res = db.execute(
                    """
                    UPDATE ab_layer_epochs
                    SET status = ?, lock_version = ?, revert_reason = ?, updated_at = ?
                    WHERE epoch_id = ? AND lock_version = ?
                    """,
                    (target_status, new_lock, revert_reason, stamp, epoch_id, cur_lock),
                )
                if res.rowcount != 1:
                    raise StaleEpochVersionError(epoch_id, expected_lock, cur_lock)

                inv = db.execute(
                    "UPDATE ortho_plan_cache SET active_flag = 0 WHERE active_flag = 1"
                )
                jcur = db.execute(
                    """
                    INSERT INTO epoch_wal_journal (op_kind, epoch_id, layer_id, detail_json, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        f"EPOCH_{target_status}",
                        epoch_id,
                        layer_id,
                        json.dumps(
                            {
                                "lock_version": new_lock,
                                "revert_reason": revert_reason,
                                "invalidated_plans": int(inv.rowcount),
                            }
                        ),
                        stamp,
                    ),
                )
                seq = int(jcur.lastrowid or 0)
                db.execute("COMMIT")
                return EpochAdvanceOutcome(
                    epoch_id=epoch_id,
                    layer_id=layer_id,
                    status=target_status,
                    lock_version=new_lock,
                    journal_seq=seq,
                    invalidated_plans=int(inv.rowcount),
                    epoch_digest=str(row["epoch_digest"]),
                )
            except Exception:
                db.execute("ROLLBACK")
                raise

    def query_epochs(self, layer_id: str | None = None) -> list[dict[str, Any]]:
        """List stored experiment epochs ordered by layer and effective_from."""
        with self._tx_conn() as db:
            if layer_id:
                rows = db.execute(
                    "SELECT * FROM ab_layer_epochs WHERE layer_id = ? ORDER BY effective_from ASC",
                    (layer_id,),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM ab_layer_epochs ORDER BY layer_id ASC, effective_from ASC"
                ).fetchall()
        return [dict(r) for r in rows]

    def query_epoch(self, epoch_id: str) -> dict[str, Any] | None:
        """Fetch a single epoch row by epoch_id."""
        with self._tx_conn() as db:
            row = db.execute("SELECT * FROM ab_layer_epochs WHERE epoch_id = ?", (epoch_id,)).fetchone()
        return dict(row) if row else None

    def put_cached_plan(self, *, plan_key: str, plan_digest: str, layer_id: str, plan_json: str) -> None:
        """Persist a digest-bound orthogonal routing plan."""
        stamp = current_utc_z()
        with self._tx_conn() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    """
                    INSERT INTO ortho_plan_cache (plan_key, plan_digest, layer_id, plan_json, active_flag, updated_at)
                    VALUES (?, ?, ?, ?, 1, ?)
                    ON CONFLICT(plan_key) DO UPDATE SET
                        plan_digest = excluded.plan_digest,
                        plan_json = excluded.plan_json,
                        active_flag = 1,
                        updated_at = excluded.updated_at
                    """,
                    (plan_key, plan_digest, layer_id, plan_json, stamp),
                )
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise

    def get_cached_plan(self, plan_key: str, expected_digest: str) -> dict[str, Any] | None:
        """Return cached routing plan only when active_flag=1 and plan_digest matches."""
        with self._tx_conn() as db:
            row = db.execute(
                """
                SELECT * FROM ortho_plan_cache
                WHERE plan_key = ? AND plan_digest = ? AND active_flag = 1
                """,
                (plan_key, expected_digest),
            ).fetchone()
        return dict(row) if row else None

    def write_verdict(
        self,
        *,
        verdict_id: str,
        request_id: str,
        corp_user_id: str,
        plan_digest: str,
        assignments: list[dict[str, Any]],
        reverted_layers: list[str],
    ) -> int:
        """Record a split verdict into ab_verdict_log and epoch_wal_journal."""
        stamp = current_utc_z()
        with self._tx_conn() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                jcur = db.execute(
                    """
                    INSERT INTO epoch_wal_journal (op_kind, epoch_id, layer_id, detail_json, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        "VERDICT_ISSUED",
                        verdict_id,
                        "all_layers",
                        json.dumps({"request_id": request_id, "reverted_layers": reverted_layers}),
                        stamp,
                    ),
                )
                seq = int(jcur.lastrowid or 0)
                db.execute(
                    """
                    INSERT OR REPLACE INTO ab_verdict_log (
                        verdict_id, request_id, corp_user_id, plan_digest,
                        assignments_json, reverted_layers_json, journal_seq, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        verdict_id,
                        request_id,
                        corp_user_id,
                        plan_digest,
                        json.dumps(assignments),
                        json.dumps(reverted_layers),
                        seq,
                        stamp,
                    ),
                )
                db.execute("COMMIT")
                return seq
            except Exception:
                db.execute("ROLLBACK")
                raise

    def read_verdicts(self, limit: int = 50) -> list[dict[str, Any]]:
        """Read recent traffic split verdicts."""
        with self._tx_conn() as db:
            rows = db.execute(
                "SELECT * FROM ab_verdict_log ORDER BY journal_seq DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def read_journal(self, limit: int = 50) -> list[dict[str, Any]]:
        """Read recent WAL journal entries."""
        with self._tx_conn() as db:
            rows = db.execute(
                "SELECT * FROM epoch_wal_journal ORDER BY journal_seq DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]
