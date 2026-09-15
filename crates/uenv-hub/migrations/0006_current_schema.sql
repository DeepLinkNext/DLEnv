-- Current Hub schema. Applies both to fresh databases and retired versions 1-5.
-- Authentication, audit and unified registry rows are preserved.

CREATE TABLE IF NOT EXISTS api_tokens (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash    TEXT NOT NULL,
    -- short non-secret prefix used to locate the matching hash quickly.
    token_prefix  TEXT NOT NULL,
    name          TEXT NOT NULL,
    owner         TEXT,
    role          TEXT NOT NULL,          -- admin | publisher | reader
    namespaces    TEXT NOT NULL DEFAULT '[]',  -- JSON array
    expires_at    INTEGER,
    created_at    INTEGER NOT NULL,
    last_used_at  INTEGER,
    is_revoked    INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_tokens_prefix ON api_tokens(token_prefix);

-- ---------------------------------------------------------------------------
-- audit_log: append-only audit trail
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS audit_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp     INTEGER NOT NULL,
    actor         TEXT,
    action        TEXT NOT NULL,          -- PUBLISH | YANK | DELETE | UPDATE | CREATE
    resource_type TEXT NOT NULL,
    resource_id   TEXT,
    details       TEXT,                   -- JSON
    source_ip     TEXT
);

CREATE INDEX IF NOT EXISTS idx_audit_timestamp ON audit_log(timestamp);
CREATE INDEX IF NOT EXISTS idx_audit_action    ON audit_log(action);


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

-- Retired storage has no runtime readers. Back up existing databases before upgrade.
DROP TABLE IF EXISTS episode_stack_versions;
DROP TABLE IF EXISTS episode_stacks;
DROP TABLE IF EXISTS env_package_artifacts;
DROP TABLE IF EXISTS env_package_versions;
DROP TABLE IF EXISTS env_packages;
DROP TABLE IF EXISTS env_images;
DROP TABLE IF EXISTS env_configs;
DROP TABLE IF EXISTS env_tags;
DROP TABLE IF EXISTS env_versions;
DROP TABLE IF EXISTS env_templates;
DROP TABLE IF EXISTS envs;
