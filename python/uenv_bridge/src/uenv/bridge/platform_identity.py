"""Platform identities and membership; execution state remains in Server/journal.

The operator provisions accounts and issues bounded personal access tokens. Only
token digests are stored. Every request rechecks account and membership state.
"""
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from uuid import uuid4


class IdentityError(ValueError):
    def __init__(self, code, status=400):
        self.code, self.status = code, status
        super().__init__(code)


@dataclass(frozen=True)
class Principal:
    user_id: str
    workspace_id: str
    role: str
    token_id: str


def _name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{2,63}", value):
        raise IdentityError("INVALID_ACCOUNT_NAME")
    return value


def _identifier(*values):
    if any(not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) for value in values):
        raise IdentityError("INVALID_IDENTITY_ID")


class IdentityStore:
    """One private database beside the existing single-process Web journal."""

    def __init__(self, directory):
        root = Path(directory).absolute()
        if root.is_symlink() or not root.is_dir() or root.stat().st_mode & 0o077:
            raise ValueError("Platform directory must be private (mode 0700)")
        path = root / "platform.sqlite3"
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        if path.stat().st_mode & 0o077:
            raise ValueError("Platform database must be private (mode 0600)")
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute("PRAGMA secure_delete=ON")
        size = self._db.execute("PRAGMA page_size").fetchone()[0]
        self._db.execute(f"PRAGMA max_page_count={256 * 1024 * 1024 // size}")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL,
                active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)));
            CREATE TABLE IF NOT EXISTS workspaces (
                id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL,
                personal_owner TEXT UNIQUE REFERENCES users(id));
            CREATE TABLE IF NOT EXISTS memberships (
                workspace_id TEXT REFERENCES workspaces(id), user_id TEXT REFERENCES users(id),
                role TEXT NOT NULL CHECK(role IN ('reader','member','admin')),
                PRIMARY KEY(workspace_id,user_id));
            CREATE TABLE IF NOT EXISTS tokens (
                id TEXT PRIMARY KEY, digest TEXT UNIQUE NOT NULL,
                user_id TEXT NOT NULL REFERENCES users(id),
                workspace_id TEXT NOT NULL REFERENCES workspaces(id),
                created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
                revoked INTEGER NOT NULL DEFAULT 0 CHECK(revoked IN (0,1)));
            CREATE INDEX IF NOT EXISTS token_owner ON tokens(user_id,created_at,id);
            CREATE TABLE IF NOT EXISTS external_identities (
                provider TEXT NOT NULL, subject TEXT NOT NULL,
                user_id TEXT NOT NULL REFERENCES users(id),
                PRIMARY KEY(provider,subject), UNIQUE(provider,user_id));
        """)

        # Additive metadata migration; existing credentials and account IDs stay valid.
        with self._db:
            for table, column, definition in (
                ('tokens', 'name', "TEXT NOT NULL DEFAULT ''"),
                ('tokens', 'purpose', "TEXT NOT NULL DEFAULT 'legacy'"),
                ('external_identities', 'login', "TEXT NOT NULL DEFAULT ''"),
            ):
                columns = {row[1] for row in self._db.execute(f'PRAGMA table_info({table})')}
                if column not in columns:
                    self._db.execute(f'ALTER TABLE {table} ADD COLUMN {column} {definition}')

        from .platform_resources import ResourcePolicy
        self.resources = ResourcePolicy(self)
        from .platform_quota import QuotaPolicy
        self.quotas = QuotaPolicy(self)

    def close(self):
        self._db.close()

    def create_user(self, name):
        name = _name(name)
        try:
            with self._lock, self._db:
                return self._create_user(name)
        except sqlite3.IntegrityError:
            raise IdentityError("ACCOUNT_ALREADY_EXISTS", 409) from None

    def _create_user(self, name):
        # Caller owns the transaction; OAuth binding and account creation commit
        # together, sharing the existing personal-workspace rules.
        user_id, workspace_id = str(uuid4()), str(uuid4())
        self._db.execute("INSERT INTO users(id,name) VALUES (?,?)", (user_id, name))
        self._db.execute("INSERT INTO workspaces VALUES (?,?,?)", (workspace_id, "personal-" + user_id, user_id))
        self._db.execute("INSERT INTO memberships VALUES (?,?,?)", (workspace_id, user_id, "admin"))
        return {"user_id": user_id, "name": name, "workspace_id": workspace_id}

    def github_account(self, subject, login):
        if (type(subject) is not int or not 0 < subject < 2**63 or not isinstance(login, str)
                or not re.fullmatch(r'[A-Za-z0-9-]{1,39}', login)):
            raise IdentityError('INVALID_GITHUB_IDENTITY')
        with self._lock, self._db:
            row = self._db.execute('''SELECT u.id,u.name,u.active,w.id AS workspace_id
                FROM external_identities e JOIN users u ON u.id=e.user_id
                JOIN workspaces w ON w.personal_owner=u.id
                WHERE e.provider='github' AND e.subject=?''', (str(subject),)).fetchone()
            if row is not None:
                if not row['active']:
                    raise IdentityError('ACCOUNT_DISABLED', 403)
                self._db.execute("UPDATE external_identities SET login=? WHERE provider='github' AND subject=?", (login, str(subject)))
                return {'user_id': row['id'], 'name': row['name'], 'workspace_id': row['workspace_id']}
            # Never merge by mutable login/email: only the verified GitHub ID.
            account = self._create_user('gh-' + login.lower()[:28] + '-' + str(subject) + '-' + secrets.token_hex(4))
            self._db.execute('INSERT INTO external_identities(provider,subject,user_id,login) VALUES (?,?,?,?)', ('github', str(subject), account['user_id'], login))
            return account

    def create_workspace(self, name):
        name = _name(name)
        identifier = str(uuid4())
        try:
            with self._lock, self._db:
                self._db.execute("INSERT INTO workspaces(id,name) VALUES (?,?)", (identifier, name))
        except sqlite3.IntegrityError:
            raise IdentityError("WORKSPACE_ALREADY_EXISTS", 409) from None
        return {"workspace_id": identifier, "name": name}

    def set_member(self, workspace_id, user_id, role):
        _identifier(workspace_id, user_id)
        if role not in {None, "reader", "member", "admin"}:
            raise IdentityError("INVALID_MEMBERSHIP_ROLE")
        with self._lock, self._db:
            workspace = self._db.execute("SELECT personal_owner FROM workspaces WHERE id=?", (workspace_id,)).fetchone()
            if workspace is None or self._db.execute("SELECT 1 FROM users WHERE id=?", (user_id,)).fetchone() is None:
                raise IdentityError("IDENTITY_NOT_FOUND", 404)
            if workspace[0] is not None:
                raise IdentityError("PERSONAL_WORKSPACE_MEMBERSHIP_FIXED", 403)
            if role is None:
                self._db.execute("DELETE FROM memberships WHERE workspace_id=? AND user_id=?", (workspace_id, user_id))
                # Re-adding a member must not revive credentials issued before removal.
                self._db.execute("UPDATE tokens SET revoked=1 WHERE workspace_id=? AND user_id=?", (workspace_id, user_id))
            else:
                self._db.execute("""INSERT INTO memberships VALUES (?,?,?)
                    ON CONFLICT(workspace_id,user_id) DO UPDATE SET role=excluded.role""", (workspace_id, user_id, role))
        return {"workspace_id": workspace_id, "user_id": user_id, "role": role}

    def submission_owner(self, value):
        """Validate an operator's explicit assignment before journal admission."""
        if not isinstance(value, dict) or set(value) != {"workspace_id", "submitted_by"}:
            raise IdentityError("INVALID_SUBMISSION_OWNER")
        _identifier(value["workspace_id"], value["submitted_by"])
        with self._lock:
            row = self._db.execute("""SELECT m.role FROM memberships m JOIN users u ON u.id=m.user_id
                WHERE m.workspace_id=? AND m.user_id=? AND u.active=1""",
                (value["workspace_id"], value["submitted_by"])).fetchone()
        if row is None or row[0] not in {"member", "admin"}:
            raise IdentityError("ACTIVE_SUBMITTER_REQUIRED", 403)
        return dict(value)

    def set_active(self, user_id, active):
        _identifier(user_id)
        if type(active) is not bool:
            raise IdentityError("INVALID_ACCOUNT_STATE")
        with self._lock, self._db:
            if not self._db.execute("UPDATE users SET active=? WHERE id=?", (int(active), user_id)).rowcount:
                raise IdentityError("IDENTITY_NOT_FOUND", 404)
            if not active:
                self._db.execute("UPDATE tokens SET revoked=1 WHERE user_id=?", (user_id,))
        return {"user_id": user_id, "active": active}

    def issue_token(self, user_id, workspace_id, ttl_seconds=86400, *, name="", purpose="api"):
        _identifier(user_id, workspace_id)
        if type(ttl_seconds) is not int or not 60 <= ttl_seconds <= 90 * 86400:
            raise IdentityError("INVALID_TOKEN_LIFETIME")
        if (not isinstance(name, str) or len(name.strip()) > 64
                or any(ord(c) < 32 for c in name) or purpose not in {'api', 'browser'}):
            raise IdentityError('INVALID_TOKEN_METADATA')
        name = name.strip()
        secret = "uenv_" + secrets.token_urlsafe(48)
        identifier, now = str(uuid4()), int(time.time())
        with self._lock, self._db:
            member = self._db.execute("""SELECT 1 FROM memberships m JOIN users u ON u.id=m.user_id
                WHERE m.workspace_id=? AND m.user_id=? AND u.active=1""", (workspace_id, user_id)).fetchone()
            if member is None:
                raise IdentityError("ACTIVE_MEMBERSHIP_REQUIRED", 403)
            self._db.execute("INSERT INTO tokens(id,digest,user_id,workspace_id,created_at,expires_at,revoked,name,purpose) VALUES (?,?,?,?,?,?,0,?,?)",
                (identifier, hashlib.sha256(secret.encode()).hexdigest(), user_id, workspace_id, now, now + ttl_seconds, name, purpose))
        return {"token_id": identifier, "token": secret, "expires_at": now + ttl_seconds,
                "user_id": user_id, "workspace_id": workspace_id}

    def authenticate(self, secret):
        if not isinstance(secret, str) or not re.fullmatch(r"uenv_[A-Za-z0-9_-]{64}", secret):
            raise IdentityError("PLATFORM_AUTH_REQUIRED", 401)
        with self._lock:
            row = self._db.execute("""SELECT t.id,t.user_id,t.workspace_id,m.role FROM tokens t
                JOIN users u ON u.id=t.user_id JOIN memberships m
                ON m.user_id=t.user_id AND m.workspace_id=t.workspace_id
                WHERE t.digest=? AND t.revoked=0 AND t.expires_at>? AND u.active=1""",
                (hashlib.sha256(secret.encode()).hexdigest(), int(time.time()))).fetchone()
        if row is None:
            raise IdentityError("PLATFORM_AUTH_REQUIRED", 401)
        return Principal(row["user_id"], row["workspace_id"], row["role"], row["id"])

    def identity(self, principal):
        with self._lock:
            row = self._db.execute("""SELECT u.name AS user_name,w.name AS workspace_name,w.personal_owner,t.expires_at
                FROM users u JOIN workspaces w ON w.id=? JOIN tokens t ON t.id=? WHERE u.id=?""",
                (principal.workspace_id, principal.token_id, principal.user_id)).fetchone()
            external = self._db.execute("SELECT subject,login FROM external_identities WHERE provider='github' AND user_id=?", (principal.user_id,)).fetchone()
        profile = None
        if external is not None:
            login = external['login']
            # Old generated names retained only the first 28 login characters.
            # Recover only an untruncated value; a later OAuth login refreshes it.
            if not login:
                old = re.fullmatch(r'gh-([a-z0-9-]{1,27})-' + re.escape(external['subject']) + r'-[0-9a-f]{8}', row['user_name'])
                login = old[1] if old else ''
            profile = {'login': login, 'avatar_url': 'https://avatars.githubusercontent.com/u/' + external['subject'] + '?s=96'}
        return {"user_id": principal.user_id, "user_name": row["user_name"], "github": profile,
                "workspace_id": principal.workspace_id, "workspace_name": row["workspace_name"],
                "personal": row["personal_owner"] is not None, "role": principal.role,
                "token_id": principal.token_id, "expires_at": row["expires_at"]}

    def personal_tokens(self, principal, *, offset=0, limit=20):
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise IdentityError('INVALID_PAGE')
        with self._lock:
            where = "user_id=? AND workspace_id=? AND purpose!='browser' AND id!=? AND revoked=0"
            args = (principal.user_id, principal.workspace_id, principal.token_id)
            rows = self._db.execute(f"SELECT id,name,purpose,created_at,expires_at FROM tokens WHERE {where} ORDER BY created_at DESC,id LIMIT ? OFFSET ?", (*args, limit, offset)).fetchall()
            total = self._db.execute(f"SELECT count(*) FROM tokens WHERE {where}", args).fetchone()[0]
        return {'items': [dict(row) for row in rows], 'total': total}

    def revoke_personal_token(self, principal, identifier):
        _identifier(identifier)
        with self._lock, self._db:
            row = self._db.execute("SELECT 1 FROM tokens WHERE id=? AND user_id=? AND workspace_id=? AND purpose!='browser' AND id!=?",
                (identifier, principal.user_id, principal.workspace_id, principal.token_id)).fetchone()
            if row is None:
                raise IdentityError('TOKEN_NOT_FOUND', 404)
            return self.revoke_token(identifier, user_id=principal.user_id)

    def revoke_token(self, identifier, *, user_id=None):
        _identifier(identifier, *([user_id] if user_id is not None else []))
        with self._lock, self._db:
            query, args = "UPDATE tokens SET revoked=1 WHERE id=?", [identifier]
            if user_id is not None:
                query += " AND user_id=?"
                args.append(user_id)
            if not self._db.execute(query, args).rowcount:
                raise IdentityError("TOKEN_NOT_FOUND", 404)
        return {"revoked": True}

    def list_accounts(self, kind, *, offset=0, limit=50):
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise IdentityError("INVALID_PAGE")
        table, columns = {"users": ("users", "id,name,active"),
                          "workspaces": ("workspaces", "id,name,personal_owner")}[kind]
        with self._lock:
            rows = self._db.execute(f"SELECT {columns} FROM {table} ORDER BY name,id LIMIT ? OFFSET ?", (limit, offset)).fetchall()
            count = self._db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        return {"items": [dict(row) for row in rows], "total": count}
