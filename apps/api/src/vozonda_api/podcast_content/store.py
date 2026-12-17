"""Durable run, stage, artifact and segment store (PHASE 7).

The tables live in the same SQLite database as the core job store
(``VOZONDA_DB``, default ``data/jobs.db``) and are created by the same
migration pass (``jobs.init_db``). They are namespaced ``content_*`` so they
never collide with, or leak into, the episode library.

Artifacts are written to a per-run folder with an atomic replace, so a crash
never leaves a half-written file that a later resume would trust. Unknown
provider outcomes are recorded as ``UNKNOWN`` and are never re-sent by a blind
retry.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any

from .ids import sha256_bytes

RUN_ID_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}"

SCHEMA = """
CREATE TABLE IF NOT EXISTS content_runs (
  id TEXT PRIMARY KEY,
  mode TEXT NOT NULL,
  source_id TEXT NOT NULL,
  source_hash TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'running',
  current_stage TEXT,
  settings TEXT NOT NULL DEFAULT '{}',
  manifest TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS content_stages (
  run_id TEXT NOT NULL,
  name TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  signature TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT '',
  updated_at REAL NOT NULL,
  PRIMARY KEY (run_id, name)
);
CREATE TABLE IF NOT EXISTS content_artifacts (
  run_id TEXT NOT NULL,
  key TEXT NOT NULL,
  path TEXT NOT NULL,
  hash TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'json',
  updated_at REAL NOT NULL,
  PRIMARY KEY (run_id, key)
);
CREATE TABLE IF NOT EXISTS content_segments (
  run_id TEXT NOT NULL,
  segment_id TEXT NOT NULL,
  signature TEXT NOT NULL,
  path TEXT NOT NULL,
  hash TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'done',
  updated_at REAL NOT NULL,
  PRIMARY KEY (run_id, segment_id)
);
CREATE TABLE IF NOT EXISTS content_provider_requests (
  request_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  task TEXT NOT NULL,
  status TEXT NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS content_provider_responses (
  request_id TEXT PRIMARY KEY,
  response TEXT NOT NULL,
  hash TEXT NOT NULL
);
"""


class ContentStore:
    def __init__(self, db_path: str | Path, output_dir: str | Path) -> None:
        self.db_path = Path(db_path)
        self.output_dir = Path(output_dir)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.executescript(SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    # -- runs -------------------------------------------------------------
    def create_run(
        self, run_id: str, *, mode: str, source_id: str, source_hash: str, settings: dict
    ) -> dict:
        self.validate_run_id(run_id)
        now = time.time()
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO content_runs (id, mode, source_id, source_hash, settings, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (run_id, mode, source_id, source_hash, json.dumps(settings), now, now),
            )
        return self.get_run(run_id)

    @staticmethod
    def validate_run_id(run_id: str) -> None:
        if not re.fullmatch(RUN_ID_PATTERN, run_id):
            raise ValueError("run id must contain 1..128 letters, digits, underscores or hyphens")

    def queue_run(
        self, run_id: str, *, mode: str, source_id: str, source_hash: str,
        source_text: str, settings: dict,
    ) -> dict:
        """Reserve a run and its immutable snapshot before returning HTTP 202.

        SQLite serializes competing submissions, including different API workers.
        The same source/mode can resume, but never overwrite another run's source.
        """
        self.validate_run_id(run_id)
        now = time.time()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM content_runs WHERE id = ?", (run_id,)).fetchone()
            if row is not None:
                if row["status"] in ("queued", "running"):
                    raise ValueError(f"run {run_id} is already {row['status']}")
                if row["mode"] != mode or row["source_hash"] != source_hash:
                    raise ValueError(f"run {run_id} holds a different source or mode; use another run id")
            snapshot = self.run_dir(run_id) / "source.md"
            if row is None or not snapshot.is_file():
                self._atomic_write(snapshot, source_text.encode("utf-8"))
            if row is None:
                conn.execute(
                    "INSERT INTO content_runs (id, mode, source_id, source_hash, status, settings, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 'queued', ?, ?, ?)",
                    (run_id, mode, source_id, source_hash, json.dumps(settings), now, now),
                )
            else:
                conn.execute(
                    "UPDATE content_runs SET status='queued', updated_at=? WHERE id=?", (now, run_id),
                )
        return self.get_run(run_id)

    def fail_interrupted(self) -> int:
        """On service startup, expose interrupted jobs for explicit safe resume.

        Never restart the writer automatically. In-flight requests may have been
        billed and therefore become UNKNOWN; already audited artifacts survive.
        """
        now = time.time()
        detail = "Service interrupted; resume from the last valid stage. Pending provider outcomes are UNKNOWN."
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("SELECT id, manifest FROM content_runs WHERE status IN ('queued', 'running')").fetchall()
            for row in rows:
                manifest = json.loads(row["manifest"] or "{}")
                manifest.update(error=detail, finished_at=now)
                conn.execute(
                    "UPDATE content_runs SET status='failed', manifest=?, updated_at=? WHERE id=?",
                    (json.dumps(manifest, ensure_ascii=False), now, row["id"]),
                )
                conn.execute(
                    "UPDATE content_stages SET status='failed', detail=?, updated_at=? WHERE run_id=? AND status='running'",
                    (detail, now, row["id"]),
                )
                conn.execute(
                    "UPDATE content_provider_requests SET status='UNKNOWN', updated_at=? WHERE run_id=? AND status='pending'",
                    (now, row["id"]),
                )
        return len(rows)

    def get_run(self, run_id: str) -> dict:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM content_runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(run_id)
        run = dict(row)
        run["settings"] = json.loads(run["settings"] or "{}")
        run["manifest"] = json.loads(run["manifest"] or "{}")
        return run

    def list_runs(self) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute("SELECT id, mode, status, current_stage, updated_at FROM content_runs ORDER BY updated_at DESC").fetchall()
        return [dict(row) for row in rows]

    def set_run_status(self, run_id: str, status: str, *, stage: str | None = None) -> None:
        with self._conn() as conn:
            if stage is None:
                conn.execute(
                    "UPDATE content_runs SET status = ?, updated_at = ? WHERE id = ?",
                    (status, time.time(), run_id),
                )
            else:
                conn.execute(
                    "UPDATE content_runs SET status = ?, current_stage = ?, updated_at = ? WHERE id = ?",
                    (status, stage, time.time(), run_id),
                )

    def set_run_context(self, run_id: str, *, source_id: str, source_hash: str, settings: dict) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE content_runs SET source_id=?, source_hash=?, settings=?, updated_at=? WHERE id=?",
                (source_id, source_hash, json.dumps(settings), time.time(), run_id),
            )

    def update_manifest(self, run_id: str, /, **values: Any) -> dict:
        run = self.get_run(run_id)
        manifest = {**run["manifest"], **values}
        with self._conn() as conn:
            conn.execute(
                "UPDATE content_runs SET manifest = ?, updated_at = ? WHERE id = ?",
                (json.dumps(manifest, ensure_ascii=False), time.time(), run_id),
            )
        return manifest

    # -- stages -----------------------------------------------------------
    def set_stage(
        self,
        run_id: str,
        name: str,
        status: str,
        *,
        signature: str = "",
        detail: str = "",
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO content_stages (run_id, name, status, signature, detail, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(run_id, name) DO UPDATE SET status=excluded.status, "
                "signature=excluded.signature, detail=excluded.detail, updated_at=excluded.updated_at",
                (run_id, name, status, signature, detail[:2000], time.time()),
            )

    def get_stage(self, run_id: str, name: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM content_stages WHERE run_id = ? AND name = ?", (run_id, name)
            ).fetchone()
        return dict(row) if row else None

    def stages(self, run_id: str) -> dict[str, dict]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM content_stages WHERE run_id = ?", (run_id,)).fetchall()
        return {row["name"]: dict(row) for row in rows}

    def stage_done(self, run_id: str, name: str, signature: str) -> bool:
        stage = self.get_stage(run_id, name)
        return bool(stage and stage["status"] == "done" and stage["signature"] == signature)

    # -- artifacts --------------------------------------------------------
    def run_dir(self, run_id: str) -> Path:
        self.validate_run_id(run_id)
        path = self.output_dir / "content" / run_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def artifact_path(self, run_id: str, key: str, suffix: str = ".json") -> Path:
        safe = "".join(ch for ch in key if ch.isalnum() or ch in "-_.")
        return self.run_dir(run_id) / f"{safe}{suffix}"

    def _record_artifact(self, run_id: str, key: str, path: Path, kind: str) -> None:
        digest = sha256_bytes(path.read_bytes())
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO content_artifacts (run_id, key, path, hash, kind, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, key, str(path), digest, kind, time.time()),
            )

    def write_json(self, run_id: str, key: str, value: Any) -> Path:
        path = self.artifact_path(run_id, key)
        payload = json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")
        self._atomic_write(path, payload)
        self._record_artifact(run_id, key, path, "json")
        return path

    def read_json(self, run_id: str, key: str) -> Any:
        path = self.artifact_path(run_id, key)
        if not path.is_file():
            raise FileNotFoundError(path)
        return json.loads(path.read_text(encoding="utf-8"))

    def write_text(self, run_id: str, key: str, text: str, suffix: str = ".md") -> Path:
        path = self.artifact_path(run_id, key, suffix)
        self._atomic_write(path, text.encode("utf-8"))
        self._record_artifact(run_id, key, path, "text")
        return path

    @staticmethod
    def _atomic_write(path: Path, payload: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, suffix=".tmp") as handle:
            temp_name = handle.name
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.replace(temp_name, path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

    # -- segments ---------------------------------------------------------
    def get_segment(self, run_id: str, segment_id: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM content_segments WHERE run_id = ? AND segment_id = ?",
                (run_id, segment_id),
            ).fetchone()
        return dict(row) if row else None

    def save_segment(self, run_id: str, segment_id: str, signature: str, path: Path) -> dict:
        digest = sha256_bytes(path.read_bytes())
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO content_segments (run_id, segment_id, signature, path, hash, status, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'done', ?)",
                (run_id, segment_id, signature, str(path), digest, time.time()),
            )
        return {"segment_id": segment_id, "signature": signature, "path": str(path), "hash": digest}

    # -- provider requests ------------------------------------------------
    def response_for_request(self, request_id: str) -> str | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT response, hash FROM content_provider_responses WHERE request_id=?", (request_id,),
            ).fetchone()
        if row is None:
            return None
        if sha256_bytes(row["response"].encode("utf-8")) != row["hash"]:
            raise ValueError("stored provider response failed its integrity check")
        return str(row["response"])

    def complete_request(self, request_id: str, response: str) -> None:
        """Keep the paid answer and completion state in one durable transaction."""
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO content_provider_responses (request_id, response, hash) VALUES (?, ?, ?)",
                (request_id, response, sha256_bytes(response.encode("utf-8"))),
            )
            conn.execute(
                "UPDATE content_provider_requests SET status='done', updated_at=? WHERE request_id=?",
                (time.time(), request_id),
            )

    def reserve_request(self, request_id: str, run_id: str, task: str) -> bool:
        """Fail closed on concurrent, interrupted or UNKNOWN model requests."""
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            prior = conn.execute(
                "SELECT status FROM content_provider_requests WHERE request_id=?", (request_id,),
            ).fetchone()
            if prior is not None and prior["status"] in ("pending", "UNKNOWN", "done"):
                return False
            conn.execute(
                "INSERT OR REPLACE INTO content_provider_requests (request_id, run_id, task, status, updated_at) "
                "VALUES (?, ?, ?, 'pending', ?)", (request_id, run_id, task, time.time()),
            )
        return True

    def record_request(self, request_id: str, run_id: str, task: str, status: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO content_provider_requests (request_id, run_id, task, status, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (request_id, run_id, task, status, time.time()),
            )

    def request_status(self, request_id: str) -> str | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT status FROM content_provider_requests WHERE request_id = ?", (request_id,)
            ).fetchone()
        return row["status"] if row else None
