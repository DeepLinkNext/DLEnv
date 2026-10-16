"""Hub access metadata in the platform DB; manifests and bytes remain in Hub.

A resource name has one workspace owner across its immutable versions. Importing
existing internal publications is operator-only. Public discovery never grants
raw data/scoring downloads, and does not implicitly publish dependencies.
"""
from .platform_identity import IdentityError, _identifier


class ResourcePolicy:
    def __init__(self, identities):
        self._db, self._lock = identities._db, identities._lock
        with self._lock:
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS hub_names (
                    kind TEXT NOT NULL CHECK(kind IN ('package','data')),
                    id TEXT NOT NULL, workspace_id TEXT NOT NULL REFERENCES workspaces(id),
                    PRIMARY KEY(kind,id));
                CREATE TABLE IF NOT EXISTS hub_access (
                    kind TEXT NOT NULL, id TEXT NOT NULL, version TEXT NOT NULL,
                    visibility TEXT NOT NULL CHECK(visibility IN ('private','public')),
                    public_inputs INTEGER NOT NULL CHECK(public_inputs IN (0,1)),
                    public_source INTEGER NOT NULL CHECK(public_source IN (0,1)),
                    PRIMARY KEY(kind,id,version), FOREIGN KEY(kind,id) REFERENCES hub_names(kind,id));
                CREATE TABLE IF NOT EXISTS hub_access_dependencies (
                    kind TEXT NOT NULL, id TEXT NOT NULL, version TEXT NOT NULL,
                    package_id TEXT NOT NULL, package_version TEXT NOT NULL,
                    PRIMARY KEY(kind,id,version,package_id,package_version),
                    FOREIGN KEY(kind,id,version) REFERENCES hub_access(kind,id,version));
                CREATE INDEX IF NOT EXISTS hub_workspace ON hub_names(workspace_id,kind,id);
            """)

            columns = {row[1] for row in self._db.execute('PRAGMA table_info(hub_access)')}
            if 'public_execute' not in columns:
                with self._db:
                    self._db.execute('ALTER TABLE hub_access ADD COLUMN public_execute INTEGER NOT NULL DEFAULT 0 CHECK(public_execute IN (0,1))')

    @staticmethod
    def identity(kind, id, version):
        if kind not in {'package', 'data'} or any(not isinstance(v, str) or not 1 <= len(v) <= 256 for v in (id, version)):
            raise IdentityError('INVALID_HUB_RESOURCE')

    def assign(self, *, kind, id, version, workspace_id, visibility='private',
               public_inputs=False, public_source=False, public_execute=False, dependencies=()):
        """Called after the HTTP boundary resolves the existing Hub version."""
        self.identity(kind, id, version)
        _identifier(workspace_id)
        if visibility not in {'private', 'public'} or type(public_inputs) is not bool or type(public_source) is not bool or type(public_execute) is not bool:
            raise IdentityError('INVALID_HUB_VISIBILITY')
        if (public_inputs and kind != 'data') or (public_source and kind != 'package'):
            raise IdentityError('INVALID_HUB_PERMISSION')
        if visibility != 'public' and (public_inputs or public_source or public_execute):
            raise IdentityError('PUBLIC_VISIBILITY_REQUIRED')
        dependencies = sorted(set(dependencies))
        for dep_id, dep_version in dependencies:
            self.identity('package', dep_id, dep_version)
        with self._lock, self._db:
            if self._db.execute('SELECT 1 FROM workspaces WHERE id=?', (workspace_id,)).fetchone() is None:
                raise IdentityError('IDENTITY_NOT_FOUND', 404)
            self._db.execute('INSERT INTO hub_names VALUES (?,?,?) ON CONFLICT DO NOTHING', (kind, id, workspace_id))
            owner = self._db.execute('SELECT workspace_id FROM hub_names WHERE kind=? AND id=?', (kind, id)).fetchone()[0]
            if owner != workspace_id:
                raise IdentityError('HUB_OWNER_CONFLICT', 409)
            for dep_id, dep_version in dependencies:
                row = self._db.execute("""SELECT a.visibility,n.workspace_id FROM hub_access a JOIN hub_names n USING(kind,id)
                    WHERE a.kind='package' AND a.id=? AND a.version=?""", (dep_id, dep_version)).fetchone()
                if row is None or (row['visibility'] != 'public' and (visibility == 'public' or row['workspace_id'] != workspace_id)):
                    raise IdentityError('HUB_DEPENDENCY_NOT_ACCESSIBLE', 409)
            if kind == 'package' and visibility != 'public':
                dependent = self._db.execute("""SELECT 1 FROM hub_access_dependencies d JOIN hub_access a USING(kind,id,version)
                    JOIN hub_names n USING(kind,id) WHERE d.package_id=? AND d.package_version=?
                    AND (a.visibility='public' OR n.workspace_id!=?) LIMIT 1""", (id, version, workspace_id)).fetchone()
                if dependent:
                    raise IdentityError('HUB_DEPENDENCY_IN_USE', 409)
            self._db.execute("""INSERT INTO hub_access(kind,id,version,visibility,public_inputs,public_source,public_execute) VALUES (?,?,?,?,?,?,?) ON CONFLICT(kind,id,version)
                DO UPDATE SET visibility=excluded.visibility,public_inputs=excluded.public_inputs,public_source=excluded.public_source,public_execute=excluded.public_execute""",
                (kind, id, version, visibility, int(public_inputs), int(public_source), int(public_execute)))
            self._db.execute('DELETE FROM hub_access_dependencies WHERE kind=? AND id=? AND version=?', (kind, id, version))
            self._db.executemany('INSERT INTO hub_access_dependencies VALUES (?,?,?,?,?)',
                [(kind, id, version, dep_id, dep_version) for dep_id, dep_version in dependencies])
        return dict(kind=kind, id=id, version=version, workspace_id=workspace_id,
                    visibility=visibility, public_inputs=public_inputs, public_source=public_source, public_execute=public_execute)

    @staticmethod
    def namespace(principal):
        return 'workspaces/' + principal.workspace_id + '/'

    def reserve(self, principal, kind, id):
        """Reserve the actual declared ID before any Hub publication side effect."""
        self.identity(kind, id, 'reserved')
        if principal.role not in {'admin', 'member'}:
            raise IdentityError('WORKSPACE_WRITE_REQUIRED', 403)
        prefix = self.namespace(principal)
        if not id.startswith(prefix) or not id[len(prefix):] or any(
                part in {'', '.', '..'} for part in id.split('/')) or '\\' in id:
            raise IdentityError('HUB_NAMESPACE_REQUIRED', 403)
        with self._lock, self._db:
            self._db.execute('INSERT INTO hub_names VALUES (?,?,?) ON CONFLICT DO NOTHING',
                             (kind, id, principal.workspace_id))
            self.require_owner(principal, kind, id)

    def require_owner(self, principal, kind, id):
        with self._lock:
            row = self._db.execute('SELECT workspace_id FROM hub_names WHERE kind=? AND id=?', (kind, id)).fetchone()
        if row is None or row[0] != principal.workspace_id:
            raise IdentityError('HUB_RESOURCE_NOT_FOUND', 404)
        if principal.role not in {'admin', 'member'}:
            raise IdentityError('WORKSPACE_WRITE_REQUIRED', 403)

    def published(self, principal, kind, id, version, *, dependencies=()):
        """A byte-identical retry must not reset an owner's later visibility edit."""
        with self._lock:
            self.require_owner(principal, kind, id)
            row = self._db.execute('SELECT 1 FROM hub_access WHERE kind=? AND id=? AND version=?',
                                   (kind, id, version)).fetchone()
            if row is None:
                self.assign(kind=kind, id=id, version=version, workspace_id=principal.workspace_id,
                            dependencies=dependencies)

    def set_visibility(self, principal, *, kind, id, version, visibility='private',
                       public_inputs=False, public_source=False, public_execute=False):
        with self._lock:
            self.require_owner(principal, kind, id)
            self.require(principal, kind, id, version)
            dependencies = [(r[0],r[1]) for r in self._db.execute(
                'SELECT package_id,package_version FROM hub_access_dependencies WHERE kind=? AND id=? AND version=?',
                (kind,id,version)).fetchall()]
            return self.assign(kind=kind, id=id, version=version, workspace_id=principal.workspace_id,
                visibility=visibility, public_inputs=public_inputs, public_source=public_source, public_execute=public_execute, dependencies=dependencies)

    def scope(self, principal, kind, *, view='all'):
        if kind not in {'data', 'package'} or view not in {'all', 'public', 'mine'}:
            raise IdentityError('INVALID_HUB_VIEW')
        with self._lock:
            rows = self._db.execute("""SELECT a.id,a.version FROM hub_access a JOIN hub_names n USING(kind,id)
                WHERE a.kind=? AND (n.workspace_id=? OR a.visibility='public')
                AND (?!='public' OR a.visibility='public') AND (?!='mine' OR n.workspace_id=?)
                ORDER BY a.id,a.version LIMIT 10001""",
                (kind, principal.workspace_id, view, view, principal.workspace_id)).fetchall()
        if len(rows) > 10000:
            raise IdentityError('HUB_SCOPE_CAPACITY_EXCEEDED', 503)
        return {'versions': [dict(row) for row in rows]}

    def require(self, principal, kind, id, version, *, permission='discover'):
        self.identity(kind, id, version)
        if permission not in {'discover', 'inputs', 'source', 'execute'}:
            raise ValueError('Invalid Hub permission')
        with self._lock:
            row = self._db.execute("""SELECT a.*,n.workspace_id FROM hub_access a JOIN hub_names n USING(kind,id)
                WHERE a.kind=? AND a.id=? AND a.version=?""", (kind, id, version)).fetchone()
        if row is None or (row['workspace_id'] != principal.workspace_id and
                (row['visibility'] != 'public' or (permission != 'discover' and not row['public_' + permission]))):
            raise IdentityError('HUB_RESOURCE_NOT_FOUND', 404)
        return dict(row)
