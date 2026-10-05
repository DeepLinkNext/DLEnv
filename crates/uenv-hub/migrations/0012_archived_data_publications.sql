-- Catalog lifecycle is separate from immutable manifests, samples and shared blobs.
CREATE TABLE archived_data_publications (
    id TEXT NOT NULL,
    revision TEXT NOT NULL,
    reason TEXT NOT NULL,
    archived_at INTEGER NOT NULL,
    PRIMARY KEY (id, revision)
);
