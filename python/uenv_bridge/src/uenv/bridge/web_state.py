"""Private submission journal, not an execution queue or a task-status database.

The existing Server owns batch idempotency. This journal preserves the exact
BatchRequest across an HTTP disconnect or Web restart so that boundary can be
reused. No task samples or model secrets are included in browser projections.
"""

import fcntl
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path


_PUBLIC_COLUMNS = "id, name, state, created_at_ms, run_id, receipt, error"


class SubmissionJournal:
    """One Web process per state directory; short, serialized SQLite transactions."""

    def __init__(self, directory, endpoint):
        root = Path(directory).expanduser().absolute()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if root.is_symlink() or root.stat().st_mode & 0o077:
            raise ValueError("Web state directory must be private (mode 0700)")
        self.directory = root
        self._lock = threading.RLock()
        self._lease = os.fdopen(os.open(root / "web.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "a+b")
        try:
            fcntl.flock(self._lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path = root / "submissions.sqlite3"
            # Refuse links and keep private scoring materials out of shared files.
            fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            os.close(fd)
            if path.stat().st_mode & 0o077:
                raise ValueError("Web submission journal must have mode 0600")
            self._db = sqlite3.connect(path, check_same_thread=False)
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA secure_delete=ON")
            self._db.execute("PRAGMA synchronous=FULL")
            page_size = self._db.execute("PRAGMA page_size").fetchone()[0]
            self._db.execute(f"PRAGMA max_page_count={256 * 1024 * 1024 // page_size}")
            with self._db:
                self._db.execute("CREATE TABLE IF NOT EXISTS endpoint (origin TEXT NOT NULL)")
                row = self._db.execute("SELECT origin FROM endpoint").fetchone()
                if row and row[0] != endpoint:
                    raise ValueError("Use a different Web state directory for a different Server")
                if not row:
                    self._db.execute("INSERT INTO endpoint VALUES (?)", (endpoint,))
                self._db.execute("""CREATE TABLE IF NOT EXISTS submissions (
                    id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, name TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('preparing','submitting','accepted','failed','unknown')),
                    created_at_ms INTEGER NOT NULL, run_id TEXT, prepared TEXT,
                    receipt TEXT, error TEXT
                )""")
                self._db.execute("""CREATE TABLE IF NOT EXISTS operations (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    request TEXT NOT NULL, state TEXT NOT NULL, stage TEXT NOT NULL,
                    created_at_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL,
                    result TEXT, error TEXT
                )""")
                self._db.execute("CREATE INDEX IF NOT EXISTS operations_kind_created ON operations(kind,created_at_ms,id)")
                self._db.execute("UPDATE operations SET state='unknown',error='OPERATION_INTERRUPTED' WHERE state='running'")
                self._db.execute("""CREATE TABLE IF NOT EXISTS uploads (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, size INTEGER NOT NULL,
                    digest TEXT NOT NULL, created_at_ms INTEGER NOT NULL
                )""")
                self._db.execute("CREATE INDEX IF NOT EXISTS submissions_created ON submissions(created_at_ms,id)")
                self._db.execute("CREATE INDEX IF NOT EXISTS submissions_run ON submissions(run_id)")
                # Preparation has no submission side effect. Once saved, a request
                # can have reached Server even when its acknowledgement was lost.
                self._db.execute("UPDATE submissions SET state='failed', error='PREPARATION_INTERRUPTED' WHERE state='preparing'")
                self._db.execute("UPDATE submissions SET state='unknown', error='SUBMISSION_INTERRUPTED' WHERE state='submitting'")
        except BaseException:
            if hasattr(self, "_db"):
                self._db.close()
            self._lease.close()
            raise

    @staticmethod
    def validate_id(identifier):
        if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", identifier):
            raise ValueError("Invalid submission identity")

    def _row(self, identifier, *, with_prepared=False):
        self.validate_id(identifier)
        columns = _PUBLIC_COLUMNS + (", prepared" if with_prepared else "")
        row = self._db.execute(f"SELECT {columns} FROM submissions WHERE id=?", (identifier,)).fetchone()
        if row is None:
            raise KeyError(identifier)
        return row

    @staticmethod
    def _public(row):
        result = {k: row[k] for k in ("id", "name", "state", "created_at_ms")}
        for key in ("run_id", "error"):
            if row[key] is not None:
                result[key] = row[key]
        if row["receipt"] is not None:
            result["receipt"] = json.loads(row["receipt"])
        return result

    def begin(self, identifier, fingerprint, name):
        """Return (public record, is_new). Reusing a key for another input conflicts."""
        self.validate_id(identifier)
        with self._lock, self._db:
            row = self._db.execute(
                f"SELECT {_PUBLIC_COLUMNS}, fingerprint FROM submissions WHERE id=?", (identifier,),
            ).fetchone()
            if row is not None:
                if row["fingerprint"] != fingerprint:
                    raise FileExistsError("IDEMPOTENCY_CONFLICT")
                return self._public(row), False
            self._db.execute(
                "INSERT INTO submissions(id,fingerprint,name,state,created_at_ms) VALUES (?,?,?,'preparing',?)",
                (identifier, fingerprint, name, time.time_ns() // 1_000_000),
            )
            return self._public(self._row(identifier)), True

    def save_prepared(self, identifier, prepared):
        content = json.dumps(prepared, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(content.encode("utf-8")) > 64 * 1024 * 1024:
            raise ValueError("PREPARED_REQUEST_TOO_LARGE")
        with self._lock, self._db:
            changed = self._db.execute(
                "UPDATE submissions SET state='submitting',prepared=?,run_id=? WHERE id=? AND state='preparing'",
                (content, prepared["run_spec"]["run_id"], identifier),
            ).rowcount
            if changed != 1:
                raise RuntimeError("Unexpected submission transition")

    def accepted(self, identifier, receipt):
        with self._lock, self._db:
            self._db.execute(
                "UPDATE submissions SET state='accepted',receipt=?,prepared=NULL,error=NULL WHERE id=? AND state='submitting'",
                (json.dumps(receipt, allow_nan=False), identifier),
            )

    def failed(self, identifier, code):
        with self._lock, self._db:
            self._db.execute(
                "UPDATE submissions SET state=CASE WHEN prepared IS NULL THEN 'failed' ELSE 'unknown' END,error=? WHERE id=? AND state IN ('preparing','submitting')",
                (code, identifier),
            )

    def retry(self, identifier):
        """Claim a saved uncertain request once; never prepare it a second time."""
        with self._lock, self._db:
            row = self._row(identifier, with_prepared=True)
            if row["state"] != "unknown":
                return self._public(row), None
            prepared = json.loads(row["prepared"])
            self._db.execute("UPDATE submissions SET state='submitting',error=NULL WHERE id=?", (identifier,))
            return self._public(self._row(identifier)), prepared

    def get(self, identifier):
        with self._lock:
            return self._public(self._row(identifier))

    def list(self, limit=20, offset=0):
        with self._lock:
            rows = self._db.execute(
                f"SELECT {_PUBLIC_COLUMNS} FROM submissions ORDER BY created_at_ms DESC,id DESC LIMIT ? OFFSET ?", (limit + 1, offset),
            ).fetchall()
            result = {"submissions": [self._public(row) for row in rows[:limit]]}
            if len(rows) > limit:
                result["next_offset"] = offset + limit
            return result

    def name(self, run_id):
        with self._lock:
            row = self._db.execute(
                "SELECT name FROM submissions WHERE run_id=? ORDER BY created_at_ms,id LIMIT 1", (run_id,),
            ).fetchone()
            return row[0] if row else None

    def bind_management(self, identity):
        """The same journal cannot silently switch deployment or Ray targets."""
        with self._lock, self._db:
            self._db.execute("CREATE TABLE IF NOT EXISTS management_binding (identity TEXT NOT NULL)")
            encoded = json.dumps(identity, sort_keys=True, allow_nan=False)
            row = self._db.execute("SELECT identity FROM management_binding").fetchone()
            if row and row[0] != encoded:
                raise ValueError("Use a separate Web state directory for different management targets")
            if not row:
                self._db.execute("INSERT INTO management_binding VALUES (?)", (encoded,))

    @staticmethod
    def operation_public(row):
        result = {k: row[k] for k in ("id", "kind", "state", "stage", "created_at_ms", "updated_at_ms")}
        if row["error"] is not None:
            result["error"] = row["error"]
        if row["result"] is not None:
            result["result"] = json.loads(row["result"])
        return result

    def begin_operation(self, identifier, kind, fingerprint, request):
        self.validate_id(identifier)
        if kind not in {"package_validate", "package_publish", "dataset_publish", "resource_enable", "credential_register", "training"}:
            raise ValueError("Unsupported operation kind")
        encoded = json.dumps(request, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(encoded.encode()) > 16 * 1024 * 1024:
            raise ValueError("Operation request too large")
        with self._lock, self._db:
            row = self._db.execute("SELECT * FROM operations WHERE id=?", (identifier,)).fetchone()
            if row:
                if row["kind"] != kind or row["fingerprint"] != fingerprint:
                    raise FileExistsError("IDEMPOTENCY_CONFLICT")
                return self.operation_public(row), False
            now = time.time_ns() // 1_000_000
            self._db.execute("INSERT INTO operations VALUES(?,?,?,?,?,'received',?,?,NULL,NULL)",
                             (identifier, kind, fingerprint, encoded, "running", now, now))
            return self.get_operation(identifier), True

    def get_operation(self, identifier):
        self.validate_id(identifier)
        with self._lock:
            row = self._db.execute("SELECT id,kind,state,stage,created_at_ms,updated_at_ms,result,error FROM operations WHERE id=?", (identifier,)).fetchone()
            if row is None:
                raise KeyError(identifier)
            return self.operation_public(row)

    def operation_request(self, identifier):
        self.validate_id(identifier)
        with self._lock:
            row = self._db.execute("SELECT kind,request FROM operations WHERE id=?", (identifier,)).fetchone()
            if row is None:
                raise KeyError(identifier)
            return row["kind"], json.loads(row["request"])

    def update_operation(self, identifier, *, stage=None, state=None, result=None, error=None):
        if state is not None and state not in {"running", "succeeded", "failed", "partial_failed", "unknown"}:
            raise ValueError("Invalid operation state")
        with self._lock, self._db:
            self._db.execute("""UPDATE operations SET stage=COALESCE(?,stage), state=COALESCE(?,state),
                result=COALESCE(?,result), error=?, updated_at_ms=? WHERE id=?""",
                (stage, state, json.dumps(result, allow_nan=False) if result is not None else None,
                 error, time.time_ns() // 1_000_000, identifier))

    def retry_operation(self, identifier):
        with self._lock, self._db:
            current = self.get_operation(identifier)
            if current["state"] not in {"failed", "partial_failed", "unknown"} and not (current["kind"] == "credential_register" and current["state"] == "succeeded"):
                return False
            self.update_operation(identifier, state="running")
            return True

    def list_operations(self, *, limit=20, offset=0, kind=None):
        with self._lock:
            rows = self._db.execute("""SELECT id,kind,state,stage,created_at_ms,updated_at_ms,result,error
                FROM operations WHERE (? IS NULL OR kind=?)
                ORDER BY created_at_ms DESC,id DESC LIMIT ? OFFSET ?""", (kind, kind, limit+1, offset)).fetchall()
            result = {"operations": [self.operation_public(row) for row in rows[:limit]]}
            if len(rows) > limit:
                result["next_offset"] = offset+limit
            return result

    def owned_directory(self, category, identifier):
        self.validate_id(identifier)
        if category not in {"operations", "uploads"}:
            raise ValueError("Invalid Web storage category")
        parent = self.directory / category
        parent.mkdir(mode=0o700, exist_ok=True)
        if parent.is_symlink() or parent.resolve() != parent:
            raise ValueError("Web storage path contains a link")
        directory = parent / identifier
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink() or directory.stat().st_mode & 0o077:
            raise ValueError("Web storage directory must be private")
        return directory

    def register_upload(self, identifier, name, size, digest):
        self.validate_id(identifier)
        with self._lock, self._db:
            total = self._db.execute("SELECT COALESCE(SUM(size),0) FROM uploads").fetchone()[0]
            if total + size > 1024 * 1024 * 1024:
                raise ValueError("UPLOAD_QUOTA_EXCEEDED")
            self._db.execute("INSERT INTO uploads VALUES (?,?,?,?,?)",
                (identifier, name, size, digest, time.time_ns() // 1_000_000))
        return {"id": identifier, "name": name, "size_bytes": size, "digest": digest}

    def upload(self, identifier):
        self.validate_id(identifier)
        with self._lock:
            row = self._db.execute("SELECT * FROM uploads WHERE id=?", (identifier,)).fetchone()
            if row is None:
                raise KeyError(identifier)
            return dict(row)

    def delete_upload(self, identifier):
        self.validate_id(identifier)
        with self._lock, self._db:
            # An uncertain publish still needs the exact input for recovery.
            row = self._db.execute("SELECT 1 FROM operations WHERE json_extract(request,'$.upload_id')=? AND state!='succeeded' LIMIT 1", (identifier,)).fetchone()
            if row is not None:
                raise FileExistsError("UPLOAD_STILL_REFERENCED")
            self._db.execute("DELETE FROM uploads WHERE id=?", (identifier,))

    def close(self):
        with self._lock:
            self._db.close()
            self._lease.close()
