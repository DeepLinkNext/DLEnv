-- Shared completed imports; no sample mapping and no pending import lists.
CREATE TABLE unified_image_archives (
    image TEXT NOT NULL,
    platform TEXT NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY(image, platform)
);
