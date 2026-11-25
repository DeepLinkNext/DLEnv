"""Private submission journal, not an execution queue or a task-status database.

The existing Server owns batch idempotency. This journal preserves the exact
BatchRequest across an HTTP disconnect or Web restart so that boundary can be
reused. No task samples or model secrets are included in browser projections.
"""

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from uuid import uuid4


_PUBLIC_COLUMNS = "id, name, state, created_at_ms, run_id, receipt, error"


class SubmissionJournal:
    """One Web process per state directory; short, serialized SQLite transactions."""

    def __init__(self, directory, endpoint, *, recover_interrupted=True):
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
                self._db.execute("""CREATE TABLE IF NOT EXISTS training_environments (
                    id TEXT PRIMARY KEY, configuration TEXT NOT NULL)""")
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
                self._db.execute("""CREATE TABLE IF NOT EXISTS training_collection (
                    id TEXT PRIMARY KEY REFERENCES operations(id), cursor INTEGER NOT NULL DEFAULT 0,
                    complete INTEGER NOT NULL DEFAULT 0, checked_at INTEGER NOT NULL DEFAULT 0
                )""")
                columns = {row[1] for row in self._db.execute("PRAGMA table_info(training_collection)")}
                if "cancel_sampling" not in columns:
                    self._db.execute("ALTER TABLE training_collection ADD COLUMN cancel_sampling INTEGER")
                if recover_interrupted:
                    self._db.execute("UPDATE operations SET state='unknown',error='OPERATION_INTERRUPTED' WHERE state='running'")
                self._db.execute("""CREATE TABLE IF NOT EXISTS uploads (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, size INTEGER NOT NULL,
                    digest TEXT NOT NULL, created_at_ms INTEGER NOT NULL
                )""")
                upload_columns={row[1] for row in self._db.execute("PRAGMA table_info(uploads)")}
                if 'workspace_id' not in upload_columns:
                    self._db.execute('ALTER TABLE uploads ADD COLUMN workspace_id TEXT')
                columns = {row[1] for row in self._db.execute("PRAGMA table_info(submissions)")}
                for column in ("workspace_id", "submitted_by"):
                    if column not in columns:
                        self._db.execute(f"ALTER TABLE submissions ADD COLUMN {column} TEXT")
                if "intent" not in columns:
                    self._db.execute("ALTER TABLE submissions ADD COLUMN intent TEXT")
                if "training_attempt_id" not in columns:
                    self._db.execute("ALTER TABLE submissions ADD COLUMN training_attempt_id TEXT")
                if "training_id" not in columns:
                    self._db.execute("ALTER TABLE submissions ADD COLUMN training_id TEXT")
                self._db.execute("CREATE INDEX IF NOT EXISTS submissions_workspace ON submissions(workspace_id,created_at_ms,id)")
                self._db.execute("CREATE INDEX IF NOT EXISTS submissions_created ON submissions(created_at_ms,id)")
                self._db.execute("CREATE INDEX IF NOT EXISTS submissions_run ON submissions(run_id)")
                self._db.execute("""CREATE TABLE IF NOT EXISTS run_windows (
                    id TEXT PRIMARY KEY REFERENCES submissions(id), prepared TEXT NOT NULL,
                    batch_size INTEGER NOT NULL, next_index INTEGER NOT NULL DEFAULT 0,
                    after_sequence INTEGER NOT NULL DEFAULT 0, pending TEXT NOT NULL DEFAULT '[]',
                    complete INTEGER NOT NULL DEFAULT 0, checked_at INTEGER NOT NULL DEFAULT 0
                )""")
                window_columns = {row[1] for row in self._db.execute("PRAGMA table_info(run_windows)")}
                if "model_credential_worker_ids" not in window_columns:
                    self._db.execute("ALTER TABLE run_windows ADD COLUMN model_credential_worker_ids TEXT")
                # Preparation has no submission side effect. Once saved, a request
                # can have reached Server even when its acknowledgement was lost.
                if recover_interrupted:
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

    def scoped_identifier(self, key, operation, ownership=None):
        """Scope the caller key before looking up or admitting durable work."""
        self.validate_id(key)
        if operation not in {"run", "prepared_run"}:
            raise ValueError("Invalid submission operation")
        if not ownership:
            return key  # Preserve existing operator/CLI receipt URLs.
        # Keep pre-scope receipts idempotent after an upgrade. They retain their
        # original operation collision boundary; never adopt another workspace.
        with self._lock:
            legacy = self._db.execute("SELECT workspace_id FROM submissions WHERE id=?", (key,)).fetchone()
        if legacy is not None and legacy["workspace_id"] == ownership["workspace_id"]:
            return key
        value = json.dumps([ownership["workspace_id"], operation, key], separators=(",", ":"))
        return "submission_" + hashlib.sha256(value.encode()).hexdigest()

    def collect_training(self, identifier):
        self.validate_id(identifier)
        with self._lock, self._db:
            self._db.execute("INSERT INTO training_collection(id) VALUES (?) ON CONFLICT(id) DO UPDATE SET complete=0", (identifier,))

    def request_training_stop(self, identifier, cancel_sampling):
        """Commit options before either Server or Ray calls; replay after a crash."""
        self.validate_id(identifier)
        with self._lock, self._db:
            self._db.execute("""INSERT INTO training_collection(id,cancel_sampling) VALUES (?,?)
                ON CONFLICT(id) DO UPDATE SET complete=0,
                cancel_sampling=max(coalesce(training_collection.cancel_sampling,0),excluded.cancel_sampling)""",
                (identifier, int(cancel_sampling)))

    def save_window(self, identifier, prepared, batch_size, *, model_credential_worker_ids=None):
        content = json.dumps(prepared, sort_keys=True, allow_nan=False)
        if len(content.encode()) > 64 * 1024 * 1024:
            raise ValueError("PREPARED_REQUEST_TOO_LARGE")
        workers = json.dumps(model_credential_worker_ids) if model_credential_worker_ids is not None else None
        with self._lock, self._db:
            self._check_reserved_run(identifier, prepared)
            row = self._db.execute(
                "SELECT prepared,batch_size,model_credential_worker_ids FROM run_windows WHERE id=?", (identifier,)
            ).fetchone()
            if row and tuple(row) != (content, batch_size, workers):
                raise ValueError("MANAGED_WINDOW_CONFLICT")
            self._db.execute(
                "INSERT OR IGNORE INTO run_windows(id,prepared,batch_size,model_credential_worker_ids) VALUES (?,?,?,?)",
                (identifier, content, batch_size, workers),
            )
            self._db.execute("UPDATE submissions SET state='accepted',run_id=?,error=NULL,prepared=NULL,intent=NULL WHERE id=?",
                             (prepared["run_spec"]["run_id"], identifier))

    def read_window(self, identifier):
        with self._lock:
            row = self._db.execute("SELECT * FROM run_windows WHERE id=?", (identifier,)).fetchone()
            if row is None:
                raise KeyError(identifier)
            workers = row["model_credential_worker_ids"]
            return {"prepared": json.loads(row["prepared"]), "batch_size": row["batch_size"],
                    "next_index": row["next_index"], "after": row["after_sequence"], "pending": json.loads(row["pending"]),
                    "model_credential_worker_ids": json.loads(workers) if workers is not None else None}

    def window_page(self, limit=8):
        with self._lock:
            return [r[0] for r in self._db.execute(
                "SELECT id FROM run_windows WHERE complete=0 ORDER BY checked_at,id LIMIT ?", (limit,))]

    def window_checkpoint(self, identifier, value, *, complete=False):
        with self._lock, self._db:
            self._db.execute("UPDATE run_windows SET next_index=?,after_sequence=?,pending=?,complete=?,checked_at=? WHERE id=?",
                (value["next_index"], value["after"], json.dumps(value["pending"]), int(complete), time.time_ns() // 1_000_000, identifier))
            self._db.execute("UPDATE submissions SET error=NULL WHERE id=?", (identifier,))

    def window_error(self, identifier, code):
        with self._lock, self._db:
            self._db.execute("UPDATE submissions SET error=? WHERE id=?", (code, identifier))
            self._db.execute("UPDATE run_windows SET checked_at=? WHERE id=?", (time.time_ns() // 1_000_000, identifier))

    def collection_page(self, limit=8):
        with self._lock:
            return [dict(row) for row in self._db.execute(
                "SELECT id,cursor,cancel_sampling FROM training_collection WHERE complete=0 ORDER BY checked_at,id LIMIT ?", (limit,))]

    def collection_checkpoint(self, identifier, cursor, *, complete=False):
        with self._lock, self._db:
            self._db.execute("UPDATE training_collection SET cursor=?,complete=?,checked_at=? WHERE id=?",
                             (cursor, int(complete), int(time.time() * 1000), identifier))

    def collection_deferred(self, identifier):
        with self._lock, self._db:
            self._db.execute("UPDATE training_collection SET checked_at=? WHERE id=?",
                             (time.time_ns() // 1_000_000, identifier))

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

    def begin(self, identifier, fingerprint, name, *, ownership=None, intent=None, pending_limit=None):
        """Return (public record, is_new). Reusing a key for another input conflicts."""
        self.validate_id(identifier)
        ownership = ownership or {}
        if ownership and (set(ownership) != {"workspace_id", "submitted_by"} or any(
                not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", v) for v in ownership.values())):
            raise ValueError("INVALID_SUBMISSION_OWNERSHIP")
        with self._lock, self._db:
            row = self._db.execute(
                f"SELECT {_PUBLIC_COLUMNS}, workspace_id, submitted_by, fingerprint FROM submissions WHERE id=?", (identifier,),
            ).fetchone()
            if row is not None:
                if row["fingerprint"] != fingerprint or any(row[key] != ownership.get(key) for key in ("workspace_id", "submitted_by")):
                    raise FileExistsError("IDEMPOTENCY_CONFLICT")
                return self._public(row), False
            if ownership and pending_limit is not None:
                count=self._db.execute("SELECT count(*) FROM submissions WHERE workspace_id=? AND state IN ('preparing','submitting','unknown')",(ownership['workspace_id'],)).fetchone()[0]
                if count>=pending_limit:
                    from .platform_identity import IdentityError
                    raise IdentityError('WORKSPACE_PENDING_QUOTA',429)
            content = run_id = None
            if intent is not None:
                # The original authored request is private journal state, never
                # a browser projection. Fix the run identity before preparation.
                intent = json.loads(json.dumps(intent, allow_nan=False))
                fields = {"run", "samples", "batch_size", "seed", "model_session_id", "model_credential_worker_ids",
                          "training_id", "training_attempt_id"}
                if set(intent) - fields or not isinstance(intent.get("run"), dict):
                    raise ValueError("INVALID_SUBMISSION_INTENT")
                run_id = intent["run"].get("run_id") or str(uuid4())
                if not isinstance(run_id, str) or not 1 <= len(run_id) <= 256:
                    raise ValueError("INVALID_RUN_ID")
                intent["run"]["run_id"] = run_id
                content = json.dumps(intent, ensure_ascii=False, allow_nan=False)
                if len(content.encode()) > 64 * 1024 * 1024:
                    raise ValueError("SUBMISSION_INTENT_TOO_LARGE")
            self._db.execute(
                "INSERT INTO submissions(id,fingerprint,name,state,created_at_ms,workspace_id,submitted_by,run_id,intent) VALUES (?,?,?,'preparing',?,?,?,?,?)",
                (identifier, fingerprint, name, time.time_ns() // 1_000_000, ownership.get("workspace_id"), ownership.get("submitted_by"), run_id, content),
            )
            return self._public(self._row(identifier)), True

    def preparation(self, identifier):
        self.validate_id(identifier)
        with self._lock:
            row = self._db.execute("SELECT intent FROM submissions WHERE id=?", (identifier,)).fetchone()
            if row is None or row["intent"] is None:
                raise KeyError(identifier)
            return json.loads(row["intent"])

    def observation_plan(self, run_id):
        from .management_client import observation_plan
        with self._lock:
            rows = self._db.execute("""SELECT s.id,s.name,w.prepared FROM submissions s
                JOIN run_windows w ON s.id=w.id WHERE s.run_id=? LIMIT 2""", (run_id,)).fetchall()
            if not rows:
                raise KeyError(run_id)
            if len(rows) != 1:
                raise ValueError("AMBIGUOUS_RUN_OBSERVATION")
            row = rows[0]
            return observation_plan(json.loads(row["prepared"]), name=row["name"], ownership=self.ownership(row["id"]))

    def _check_reserved_run(self, identifier, prepared):
        row = self._db.execute("SELECT run_id FROM submissions WHERE id=?", (identifier,)).fetchone()
        if row is None:
            raise KeyError(identifier)
        if row["run_id"] is not None and row["run_id"] != prepared["run_spec"]["run_id"]:
            raise ValueError("SUBMISSION_RUN_ID_CONFLICT")

    def save_prepared(self, identifier, prepared):
        content = json.dumps(prepared, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(content.encode("utf-8")) > 64 * 1024 * 1024:
            raise ValueError("PREPARED_REQUEST_TOO_LARGE")
        with self._lock, self._db:
            self._check_reserved_run(identifier, prepared)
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
        """Claim one retry; after preparation always reuse the exact saved batch."""
        with self._lock, self._db:
            # A local model session is deliberately not replayable after loss of
            # its caller. Never fall back to an authored localhost endpoint.
            intent_row = self._db.execute("SELECT intent FROM submissions WHERE id=?", (identifier,)).fetchone()
            if intent_row and intent_row[0] and json.loads(intent_row[0]).get("model_session_id"):
                raise ValueError("MODEL_SESSION_RETRY_NOT_ALLOWED")
            row = self._row(identifier, with_prepared=True)
            if row["state"] == "failed":
                try:
                    work = self.preparation(identifier)
                except KeyError:
                    return self._public(row), None  # Old journal has no authored intent.
                self._db.execute("UPDATE submissions SET state='preparing',error=NULL WHERE id=?", (identifier,))
                return self._public(self._row(identifier)), work
            if row["state"] != "unknown":
                return self._public(row), None
            prepared = json.loads(row["prepared"])
            self._db.execute("UPDATE submissions SET state='submitting',error=NULL WHERE id=?", (identifier,))
            intent = self._db.execute("SELECT intent FROM submissions WHERE id=?", (identifier,)).fetchone()[0]
            batch_size = json.loads(intent).get("batch_size", 100) if intent else 100
            return self._public(self._row(identifier)), {"prepared": prepared, "batch_size": batch_size}

    def get(self, identifier):
        with self._lock:
            return self._public(self._row(identifier))

    def ownership(self, identifier):
        self.validate_id(identifier)
        with self._lock:
            row = self._db.execute("SELECT workspace_id,submitted_by FROM submissions WHERE id=?", (identifier,)).fetchone()
            if row is None:
                raise KeyError(identifier)
            return {key: row[key] for key in ("workspace_id", "submitted_by") if row[key] is not None}

    def training_link(self, identifier, training_id=None, training_attempt_id=None):
        with self._lock, self._db:
            row=self._db.execute('SELECT training_id,training_attempt_id FROM submissions WHERE id=?',(identifier,)).fetchone()
            if row is None: raise KeyError(identifier)
            if training_id is not None:
                if row[0] is not None and (row[0],row[1]) != (training_id,training_attempt_id): raise ValueError('TRAINING_LINK_CHANGED')
                self._db.execute('UPDATE submissions SET training_id=?,training_attempt_id=? WHERE id=?',(training_id,training_attempt_id,identifier))
                row=(training_id,training_attempt_id)
            return {k:v for k,v in zip(('training_id','training_attempt_id'),row) if v is not None}

    def list(self, limit=20, offset=0, *, workspace_id=None):
        with self._lock:
            rows = self._db.execute(
                f"SELECT {_PUBLIC_COLUMNS} FROM submissions WHERE (? IS NULL OR workspace_id=?) ORDER BY created_at_ms DESC,id DESC LIMIT ? OFFSET ?", (workspace_id, workspace_id, limit + 1, offset),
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
            # Execution defaults may change; each accepted training owns its binding.
            identity = json.loads(json.dumps(identity))
            encoded = json.dumps(identity, sort_keys=True, allow_nan=False)
            row = self._db.execute("SELECT identity FROM management_binding").fetchone()
            if row and row[0] != encoded:
                previous = json.loads(row[0])
                legacy_training = previous.get("settings", {}).pop("training", None)
                comparable = json.loads(json.dumps(identity))
                comparable.get("settings", {}).pop("training", None)
                if previous != comparable:
                    raise ValueError("Use a separate Web state directory for different management targets")
                if legacy_training is not None:
                    from .training_settings import load_training_settings, select_environment
                    training = load_training_settings(legacy_training, self.directory)
                    server = self._db.execute("SELECT origin FROM endpoint").fetchone()[0]
                    for operation in self._db.execute("SELECT id,request FROM operations WHERE kind='training'").fetchall():
                        if self.training_environment(operation["id"]) is not None:
                            continue
                        request = json.loads(operation["request"])
                        control, target = select_environment(training, request.get("framework", "verl"))
                        binding = {**target, "control_python": control, "server": server,
                                   "hub": identity["hub"],
                                   "release_directory": identity["settings"]["release_directory"]}
                        self._db.execute("INSERT OR IGNORE INTO training_environments VALUES (?,?)",
                                         (operation["id"], json.dumps(binding)))
                self._db.execute("UPDATE management_binding SET identity=?", (encoded,))
            if not row:
                self._db.execute("INSERT INTO management_binding VALUES (?)", (encoded,))

    def relocate_management(self, expected, replacement, *, cluster_targets=None):
        """Offline operator relocation of local programs, never management targets."""
        before = json.dumps(expected, sort_keys=True, allow_nan=False)
        after = json.dumps(replacement, sort_keys=True, allow_nan=False)
        old, new = json.loads(before), json.loads(after)
        if cluster_targets is not None:
            # First attachment only: retain the journal's Server/Hub and all
            # existing training destinations. Never silently replace a cluster.
            path = Path(new['settings'].get('cluster_config', ''))
            if ('cluster_config' in old['settings'] or not path.is_absolute() or not path.is_file()
                    or not isinstance(cluster_targets, dict) or not cluster_targets.get('workers')
                    or cluster_targets.get('hub') != old.get('hub')):
                raise ValueError('CONSOLE_CLUSTER_ATTACHMENT_INVALID')
            new['settings'].pop('cluster_config')
        for field in ("deployment_python", "release_directory"):
            if (field in old["settings"]) != (field in new["settings"]):
                raise ValueError("CONSOLE_RELOCATION_TARGET_CHANGED")
            if field in old["settings"]:
                old["settings"].pop(field)
                new["settings"].pop(field)
        if "training" in old["settings"] and "training" in new["settings"]:
            from .training_settings import load_training_settings
            for value in (old, new):
                training = load_training_settings(value["settings"]["training"], self.directory)
                training.pop("control_python")
                for target in training["environments"].values():
                    target.pop("python")
                value["settings"]["training"] = training
        if old != new:
            raise ValueError("CONSOLE_RELOCATION_TARGET_CHANGED")
        settings = replacement["settings"]
        for field in ("deployment_python", "release_directory"):
            if field in settings:
                path = Path(settings[field])
                valid = path.is_dir() if field == "release_directory" else path.is_file() and os.access(path, os.X_OK)
                if not path.is_absolute() or not valid:
                    raise ValueError("CONSOLE_RELOCATION_PATH_INVALID")
        if "training" in settings:
            from .training_settings import load_training_settings
            path = Path(load_training_settings(settings["training"], self.directory)["control_python"])
            if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
                raise ValueError("CONSOLE_RELOCATION_PATH_INVALID")
        with self._lock, self._db:
            if cluster_targets is not None:
                endpoint = self._db.execute('SELECT origin FROM endpoint').fetchone()[0]
                if cluster_targets.get('server') != endpoint:
                    raise ValueError('CONSOLE_CLUSTER_ATTACHMENT_TARGET_CHANGED')
            row = self._db.execute("SELECT identity FROM management_binding").fetchone()
            def comparable_binding(value):
                value = json.loads(value)
                if "training" in value["settings"]:
                    from .training_settings import load_training_settings
                    value["settings"]["training"] = load_training_settings(value["settings"]["training"], self.directory)
                return value
            if row is None or comparable_binding(row[0]) != comparable_binding(before):
                raise ValueError("CONSOLE_RELOCATION_BINDING_CHANGED")
            pending = (
                "SELECT 1 FROM submissions WHERE state IN ('preparing','submitting','unknown') LIMIT 1",
                "SELECT 1 FROM operations WHERE state IN ('running','unknown') LIMIT 1",
                "SELECT 1 FROM run_windows WHERE complete=0 LIMIT 1",
                "SELECT 1 FROM training_collection WHERE complete=0 LIMIT 1",
            )
            if any(self._db.execute(query).fetchone() for query in pending):
                raise ValueError("CONSOLE_RELOCATION_BUSY")
            self._db.execute("CREATE TABLE IF NOT EXISTS management_relocations (created_at_ms INTEGER NOT NULL, previous TEXT NOT NULL, replacement TEXT NOT NULL)")
            self._db.execute("INSERT INTO management_relocations VALUES (?,?,?)", (time.time_ns() // 1_000_000, before, after))
            self._db.execute("UPDATE management_binding SET identity=?", (after,))

    @staticmethod
    def operation_public(row):
        result = {k: row[k] for k in ("id", "kind", "state", "stage", "created_at_ms", "updated_at_ms")}
        if row["error"] is not None:
            result["error"] = row["error"]
        if row["result"] is not None:
            result["result"] = json.loads(row["result"])
        return result

    def training_environment(self, identifier):
        with self._lock:
            row = self._db.execute("SELECT configuration FROM training_environments WHERE id=?", (identifier,)).fetchone()
            return json.loads(row[0]) if row else None

    def begin_operation(self, identifier, kind, fingerprint, request, *, training_environment=None):
        self.validate_id(identifier)
        if kind not in {"package_validate", "package_publish", "dataset_publish", "resource_enable", "credential_register", "training", "local_training", "image_import"}:
            raise ValueError("Unsupported operation kind")
        encoded = json.dumps(request, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(encoded.encode()) > 16 * 1024 * 1024:
            raise ValueError("Operation request too large")
        with self._lock, self._db:
            row = self._db.execute("SELECT * FROM operations WHERE id=?", (identifier,)).fetchone()
            if row:
                same_request = row["fingerprint"] == fingerprint
                if not same_request and row["kind"] == kind and kind in {"training", "local_training"}:
                    previous = json.loads(row["request"])
                    comparable = dict(request)
                    # These historical endpoints selected only VeRL. An upgraded
                    # caller may make that choice explicit on an otherwise exact
                    # retry; keep the original request and fingerprint unchanged.
                    if "framework" not in previous and comparable.pop("framework", None) == "verl":
                        same_request = comparable == previous
                if row["kind"] != kind or not same_request:
                    raise FileExistsError("IDEMPOTENCY_CONFLICT")
                return self.operation_public(row), False
            now = time.time_ns() // 1_000_000
            self._db.execute("INSERT INTO operations VALUES(?,?,?,?,?,'received',?,?,NULL,NULL)",
                             (identifier, kind, fingerprint, encoded, "running", now, now))
            if training_environment is not None:
                if kind != "training":
                    raise ValueError("NOT_A_TRAINING_OPERATION")
                self._db.execute("INSERT INTO training_environments VALUES (?,?)",
                                 (identifier, json.dumps(training_environment, allow_nan=False)))
            if kind == "training":
                # The collector must discover the intent even if the process
                # exits before the background submission starts.
                self._db.execute("INSERT INTO training_collection(id) VALUES (?)", (identifier,))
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

    def register_upload(self, identifier, name, size, digest, *, workspace_id=None, max_stored_bytes=None):
        self.validate_id(identifier)
        with self._lock, self._db:
            previous=self._db.execute('SELECT name,size,digest,workspace_id FROM uploads WHERE id=?',(identifier,)).fetchone()
            if previous is not None:
                if tuple(previous)!=(name,size,digest,workspace_id): raise ValueError('UPLOAD_IDEMPOTENCY_CONFLICT')
            else:
                total=self._db.execute('SELECT COALESCE(SUM(size),0) FROM uploads WHERE workspace_id IS ?',(workspace_id,)).fetchone()[0]
                if total+size > (max_stored_bytes or 1024*1024*1024): raise ValueError('UPLOAD_QUOTA_EXCEEDED')
                self._db.execute('INSERT INTO uploads(id,name,size,digest,created_at_ms,workspace_id) VALUES(?,?,?,?,?,?)',
                    (identifier,name,size,digest,time.time_ns()//1_000_000,workspace_id))
        return {'id':identifier,'name':name,'size_bytes':size,'digest':digest}

    def verified_upload(self, identifier, reference):
        """Workspace-scoped receipt proves bytes were supplied, not guessed by digest."""
        row = self.upload(identifier)
        if row['digest'] != reference['digest'] or row['size'] != reference['size_bytes'] or row['name'] != reference['media_type']:
            raise ValueError('PUBLICATION_UPLOAD_REQUIRED')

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
