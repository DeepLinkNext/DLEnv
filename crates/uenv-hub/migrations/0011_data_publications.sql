-- Group existing DatasetRefs under their existing data revision; no new version identity.
CREATE TABLE data_publications (
    id TEXT NOT NULL,
    revision TEXT NOT NULL,
    declaration TEXT NOT NULL,
    PRIMARY KEY (id, revision)
);
-- Historical partition records stay readable, with completeness explicitly unknown.
CREATE INDEX unified_data_publication ON unified_releases(id, json_extract(body,'$.dataset.revision')) WHERE kind='data';
