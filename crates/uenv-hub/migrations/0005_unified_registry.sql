-- Unified immutable registry. Old tables remain for migration audits.
CREATE TABLE IF NOT EXISTS unified_uploads (
    token_id INTEGER NOT NULL,
    digest TEXT NOT NULL,
    size INTEGER NOT NULL CHECK (size >= 0),
    PRIMARY KEY (token_id, digest)
);
CREATE TABLE IF NOT EXISTS unified_releases (
    kind TEXT NOT NULL CHECK (kind IN ('package', 'data')),
    id TEXT NOT NULL,
    revision TEXT NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY (kind, id, revision)
);
CREATE TABLE IF NOT EXISTS unified_samples (
    id TEXT NOT NULL,
    revision TEXT NOT NULL,
    sample_id TEXT NOT NULL,
    position INTEGER NOT NULL CHECK (position >= 0),
    blob TEXT NOT NULL,
    byte_offset INTEGER NOT NULL CHECK (byte_offset >= 0),
    length INTEGER NOT NULL CHECK (length > 0),
    PRIMARY KEY (id, revision, sample_id),
    UNIQUE (id, revision, position)
);
