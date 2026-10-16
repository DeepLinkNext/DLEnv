//! Operator maintenance uses the same database, storage lock and Registry client.
use crate::{
    Result,
    config::Config,
    domain::registry::invalid,
    infrastructure::{db, image_storage, images},
};
use serde_json::{Value, json};
use std::path::Path;

pub async fn prune(config: &Config, apply: bool) -> Result<Value> {
    let root = Path::new(&config.packages.artifact_dir).join("unified");
    let access = uenv_common::storage::StorageAccess::maintenance(&root)
        .map_err(|e| invalid(e.to_string()))?;
    let pool = db::connect(&db::DbConfig {
        url: config.database.url.clone(),
        max_connections: 1,
        create_if_missing: false,
    })
    .await?;
    image_storage::bind(&pool, &access).await?;
    let candidates =
        image_storage::candidates(&pool, crate::domain::models::now() as u64 * 1000).await?;
    let mut deleted = 0;
    for (target, _) in &candidates {
        if apply {
            images::remove(&config.images, target).await?;
            image_storage::reclaimed(&pool, target).await?;
            deleted += 1;
        }
    }
    let bytes = candidates
        .iter()
        .try_fold(0u64, |n, (_, size)| n.checked_add(*size))
        .ok_or_else(|| invalid("IMAGE_SIZE_OVERFLOW"))?;
    Ok(
        json!({"candidate_images":candidates.len(),"candidate_image_bytes":bytes,"deleted_manifests":deleted,"applied":apply,"registry_gc_required":deleted>0,"physical_reclaimed_bytes":null,"images":candidates.iter().map(|(target,bytes)|json!({"registry_image":target,"size_bytes":bytes})).collect::<Vec<_>>()}),
    )
}
