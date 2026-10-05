-- Registry is the sole image distribution path. Legacy bytes stay in BlobStore
-- until the separately verified offline migration and resource reclamation.
DROP TABLE unified_image_archives;
CREATE TABLE unified_registry_images (
    image TEXT NOT NULL,
    platform TEXT NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY(image, platform)
);
