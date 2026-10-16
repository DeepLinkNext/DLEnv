-- Existing imports have unknown ownership and remain protected.
ALTER TABLE unified_registry_images ADD COLUMN managed_storage INTEGER NOT NULL DEFAULT 0;
ALTER TABLE unified_registry_images ADD COLUMN reclaimed INTEGER NOT NULL DEFAULT 0;
CREATE TABLE image_storage (
 workspace_id TEXT NOT NULL, image TEXT NOT NULL, platform TEXT NOT NULL,
 registry_image TEXT NOT NULL, size_bytes INTEGER NOT NULL CHECK(size_bytes>=0),
 expires_at_ms INTEGER NOT NULL, state TEXT NOT NULL CHECK(state IN ('reserved','ready','reclaimed')),
 PRIMARY KEY(workspace_id,image,platform)
);
CREATE INDEX image_storage_target ON image_storage(registry_image,state,expires_at_ms);
CREATE TABLE hub_storage_identity(id INTEGER PRIMARY KEY CHECK(id=1), identity TEXT NOT NULL);
INSERT INTO hub_storage_identity VALUES(1,lower(hex(randomblob(16))));
