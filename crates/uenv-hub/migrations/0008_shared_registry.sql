-- Retire internal authentication. Keep publications, verified uploads and audit history.
CREATE TABLE shared_uploads (
    digest TEXT PRIMARY KEY NOT NULL,
    size INTEGER NOT NULL CHECK (size >= 0)
);
INSERT INTO shared_uploads(digest,size) SELECT digest,MAX(size) FROM unified_uploads GROUP BY digest;
DROP TABLE unified_uploads;
ALTER TABLE shared_uploads RENAME TO unified_uploads;
DROP TABLE api_tokens;
