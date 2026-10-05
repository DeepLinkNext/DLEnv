-- Selection lifecycle never deletes immutable manifests or their artifacts.
CREATE TABLE archived_package_releases (
 id TEXT NOT NULL, version TEXT NOT NULL, reason TEXT NOT NULL,
 archived_at INTEGER NOT NULL, PRIMARY KEY(id, version)
);
