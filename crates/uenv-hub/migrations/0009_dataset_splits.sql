-- Data splits share exact implementation versions; each DatasetRef stays immutable.
DROP INDEX IF EXISTS data_package_one_to_one;

-- Retire combined publications and their sample indexes. Package releases and
-- content-addressed blobs may be shared with other data and must remain intact.
DELETE FROM unified_samples
WHERE EXISTS (
    SELECT 1 FROM unified_releases r
    WHERE r.kind = 'data' AND r.id = unified_samples.id
      AND r.revision = unified_samples.revision
      AND json_extract(r.body, '$.dataset.split') = 'all'
);
DELETE FROM unified_releases
WHERE kind = 'data' AND json_extract(body, '$.dataset.split') = 'all';
