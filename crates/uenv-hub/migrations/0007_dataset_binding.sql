-- Existing unbound releases remain historical records. New releases require dataset.v1.
CREATE UNIQUE INDEX data_package_one_to_one
ON unified_releases(json_extract(body, '$.dataset_package.id'), json_extract(body, '$.dataset_package.version'))
WHERE kind = 'data' AND json_extract(body, '$.release_format') = 'dataset.v1';
