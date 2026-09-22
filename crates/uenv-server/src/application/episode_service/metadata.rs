//! Server-owned reuse of verified immutable publications, never task validation.
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet, VecDeque};
use std::sync::{Arc, Mutex, OnceLock};
use uenv_common::catalog::{AgentToolProfile, ComponentCatalog};
use uenv_common::catalog_loader::{InstalledCatalog, MetadataSource};
use uenv_common::dataset_catalog::DatasetCatalog;
use uenv_contracts::{ContractSchema, ControlError, Result, canonical_bytes, string};

// Bound retained entries and their serialized publication size. In-flight
// requests retain their own Arc; this is not a total process memory limit.
const MAX_ENTRIES: usize = 64;
const MAX_PUBLICATION_BYTES: usize = 64 * 1024 * 1024;

#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub(super) struct MetadataKey {
    components: BTreeSet<(String, String)>,
    datasets: BTreeSet<Vec<u8>>,
}

fn references(run: &Value) -> impl Iterator<Item = &Value> {
    [
        &run["agent"]["implementation"],
        &run["backend"]["implementation"],
        &run["dataset_package"],
    ]
    .into_iter()
    .chain(
        run["tools"]
            .as_array()
            .into_iter()
            .flatten()
            .map(|t| &t["implementation"]),
    )
}

impl MetadataKey {
    pub(super) fn new(run: &Value, datasets: &[Value]) -> Result<Self> {
        Ok(Self {
            components: references(run)
                .map(|r| {
                    Ok((
                        string(r, "id")?.to_owned(),
                        string(r, "version")?.to_owned(),
                    ))
                })
                .collect::<Result<_>>()?,
            datasets: datasets
                .iter()
                .map(canonical_bytes)
                .collect::<Result<_>>()?,
        })
    }
}

pub(super) struct SelectedMetadata {
    pub schema: ContractSchema,
    pub catalog: ComponentCatalog,
    pub datasets: DatasetCatalog,
    pub agent_profiles: Vec<AgentToolProfile>,
    pub extensions: Vec<Value>,
    publication_bytes: usize,
}

impl SelectedMetadata {
    fn resolve(installed: InstalledCatalog) -> Result<Self> {
        let publication_bytes = serde_json::to_vec(&installed)
            .map_err(|_| ControlError::new("INVALID_COMPONENT_METADATA"))?
            .len();
        let (schema, catalog) = installed.resolve()?;
        let datasets = installed.dataset_catalog(&schema, &catalog)?;
        Ok(Self {
            schema,
            catalog,
            datasets,
            agent_profiles: installed.agent_profiles,
            extensions: installed.schemas,
            publication_bytes,
        })
    }

    fn check_references(&self, run: &Value) -> Result<()> {
        // An omitted digest and an exact digest share immutable id/version
        // metadata. A conflicting digest must still fail on every cache hit.
        for reference in references(run) {
            self.catalog.get(reference)?;
        }
        Ok(())
    }
}

type Loading = Arc<OnceLock<Result<Arc<SelectedMetadata>>>>;

struct Entry {
    value: Loading,
    bytes: usize,
}

#[derive(Default)]
struct Entries {
    values: BTreeMap<MetadataKey, Entry>,
    order: VecDeque<MetadataKey>,
    bytes: usize,
}

impl Entries {
    fn remove(&mut self, key: &MetadataKey) {
        if let Some(entry) = self.values.remove(key) {
            self.bytes -= entry.bytes;
            self.order.retain(|k| k != key);
        }
    }

    fn evict_oldest(&mut self) {
        if let Some(key) = self.order.front().cloned() {
            self.remove(&key);
        }
    }
}

pub(super) struct MetadataCache {
    entries: Mutex<Entries>,
    max_entries: usize,
    max_bytes: usize,
}

impl Default for MetadataCache {
    fn default() -> Self {
        Self {
            entries: Mutex::default(),
            max_entries: MAX_ENTRIES,
            max_bytes: MAX_PUBLICATION_BYTES,
        }
    }
}

impl MetadataCache {
    pub(super) fn selected(
        &self,
        source: &MetadataSource,
        run: &Value,
        datasets: &[Value],
    ) -> Result<Arc<SelectedMetadata>> {
        self.get_or_load(run, datasets, || {
            // Load the immutable publication independently of any caller's
            // claimed digest. Otherwise one incorrect claim could fail the
            // concurrent load shared by callers requesting the correct digest.
            let mut selection = run.clone();
            for path in [
                "/agent/implementation",
                "/backend/implementation",
                "/dataset_package",
            ] {
                if let Some(reference) = selection.pointer_mut(path).and_then(Value::as_object_mut)
                {
                    reference.remove("digest");
                }
            }
            if let Some(tools) = selection["tools"].as_array_mut() {
                for tool in tools {
                    if let Some(reference) = tool["implementation"].as_object_mut() {
                        reference.remove("digest");
                    }
                }
            }
            source.selected(&selection, datasets)
        })
    }

    fn get_or_load(
        &self,
        run: &Value,
        datasets: &[Value],
        load: impl FnOnce() -> Result<InstalledCatalog>,
    ) -> Result<Arc<SelectedMetadata>> {
        let key = MetadataKey::new(run, datasets)?;
        let value = {
            let mut entries = self
                .entries
                .lock()
                .map_err(|_| ControlError::new("METADATA_CACHE_LOCK_POISONED"))?;
            if !entries.values.contains_key(&key) {
                while entries.values.len() >= self.max_entries {
                    entries.evict_oldest();
                }
                entries.order.push_back(key.clone());
                entries.values.insert(
                    key.clone(),
                    Entry {
                        value: Arc::new(OnceLock::new()),
                        bytes: 0,
                    },
                );
            }
            entries.values[&key].value.clone()
        };
        // Coordinate only this key's first load. No global or database lock is
        // held during Python/Hub I/O or while validating publication content.
        let result = value
            .get_or_init(|| {
                let metadata = SelectedMetadata::resolve(load()?)?;
                Ok(Arc::new(metadata))
            })
            .clone();
        {
            let mut entries = self
                .entries
                .lock()
                .map_err(|_| ControlError::new("METADATA_CACHE_LOCK_POISONED"))?;
            if entries
                .values
                .get(&key)
                .is_some_and(|e| Arc::ptr_eq(&e.value, &value))
            {
                match &result {
                    Ok(metadata) if metadata.publication_bytes <= self.max_bytes => {
                        let entry = entries.values.get_mut(&key).unwrap();
                        if entry.bytes == 0 {
                            entry.bytes = metadata.publication_bytes;
                            entries.bytes += metadata.publication_bytes;
                        }
                        while entries.bytes > self.max_bytes {
                            entries.evict_oldest();
                        }
                    }
                    // A failed load is retryable; an oversized publication is
                    // valid but must not remain in the bounded cache.
                    _ => entries.remove(&key),
                }
            }
        }
        let metadata = result?;
        metadata.check_references(run)?;
        Ok(metadata)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::sync::atomic::{AtomicUsize, Ordering};

    fn publications(version: &str) -> InstalledCatalog {
        let mut installed = InstalledCatalog::builtin_backends(&["process"]).unwrap();
        installed.components[0].component["version"] = json!(version);
        installed
    }

    fn run(version: &str) -> Value {
        let reference = json!({"id":"backends/process", "version":version});
        json!({"agent":{"implementation":reference}, "backend":{"implementation":reference},
            "dataset_package":reference, "tools":[]})
    }

    #[test]
    fn reuse_checks_digests_and_keeps_versions_and_datasets_separate() {
        let cache = MetadataCache::default();
        let calls = AtomicUsize::new(0);
        let load = || {
            calls.fetch_add(1, Ordering::SeqCst);
            Ok(publications("1.0.0"))
        };
        let request = run("1.0.0");
        let first = cache.get_or_load(&request, &[], load).unwrap();
        let mut pinned = request.clone();
        pinned["backend"]["implementation"] = first
            .catalog
            .get(&request["backend"]["implementation"])
            .unwrap()
            .component
            .clone();
        pinned["limits"] = json!({"max_generations":2});
        assert!(Arc::ptr_eq(
            &first,
            &cache.get_or_load(&pinned, &[], load).unwrap()
        ));
        pinned["backend"]["implementation"]["digest"] = json!(format!("sha256:{}", "0".repeat(64)));
        assert_eq!(
            cache.get_or_load(&pinned, &[], load).err().unwrap().code,
            "COMPONENT_DIGEST_MISMATCH"
        );
        assert_eq!(calls.load(Ordering::SeqCst), 1);
        let second = cache
            .get_or_load(&run("2.0.0"), &[], || Ok(publications("2.0.0")))
            .unwrap();
        assert!(!Arc::ptr_eq(&first, &second));
        let other_dataset = cache
            .get_or_load(&request, &[json!({"id":"new","revision":"2"})], load)
            .unwrap();
        assert!(!Arc::ptr_eq(&first, &other_dataset));
    }

    #[test]
    fn concurrent_requests_share_one_load() {
        let cache = MetadataCache::default();
        let calls = AtomicUsize::new(0);
        let barrier = std::sync::Barrier::new(8);
        std::thread::scope(|scope| {
            let threads: Vec<_> = (0..8)
                .map(|_| {
                    scope.spawn(|| {
                        barrier.wait();
                        cache
                            .get_or_load(&run("1.0.0"), &[], || {
                                calls.fetch_add(1, Ordering::SeqCst);
                                Ok(publications("1.0.0"))
                            })
                            .unwrap()
                    })
                })
                .collect();
            let values: Vec<_> = threads.into_iter().map(|t| t.join().unwrap()).collect();
            assert!(values.iter().all(|v| Arc::ptr_eq(v, &values[0])));
        });
        assert_eq!(calls.load(Ordering::SeqCst), 1);
    }

    #[test]
    fn wrong_digest_does_not_poison_the_shared_publication() {
        let cache = MetadataCache::default();
        let mut wrong = run("1.0.0");
        wrong["backend"]["implementation"]["digest"] = json!(format!("sha256:{}", "0".repeat(64)));
        assert_eq!(
            cache
                .get_or_load(&wrong, &[], || Ok(publications("1.0.0")))
                .err()
                .unwrap()
                .code,
            "COMPONENT_DIGEST_MISMATCH"
        );
        assert!(
            cache
                .get_or_load(&run("1.0.0"), &[], || panic!(
                    "publication must remain reusable"
                ))
                .is_ok()
        );
    }

    #[test]
    fn independent_publications_do_not_wait_for_a_slow_load() {
        let cache = MetadataCache::default();
        let (entered, ready) = std::sync::mpsc::channel();
        let (release, wait) = std::sync::mpsc::channel();
        let (finished, done) = std::sync::mpsc::channel();
        std::thread::scope(|scope| {
            scope.spawn(|| {
                cache
                    .get_or_load(&run("1.0.0"), &[], move || {
                        entered.send(()).unwrap();
                        wait.recv_timeout(std::time::Duration::from_secs(10))
                            .unwrap();
                        Ok(publications("1.0.0"))
                    })
                    .unwrap()
            });
            ready
                .recv_timeout(std::time::Duration::from_secs(10))
                .unwrap();
            scope.spawn(|| {
                let result = cache.get_or_load(&run("2.0.0"), &[], || Ok(publications("2.0.0")));
                finished.send(result.is_ok()).unwrap();
            });
            let independent = done.recv_timeout(std::time::Duration::from_secs(5));
            release.send(()).unwrap();
            assert_eq!(independent.unwrap(), true);
        });
    }

    #[test]
    fn failed_or_invalid_loads_retry_and_eviction_reloads() {
        let cache = MetadataCache {
            max_entries: 1,
            ..MetadataCache::default()
        };
        assert!(
            cache
                .get_or_load(&run("1.0.0"), &[], || Err(ControlError::new("UNAVAILABLE")))
                .is_err()
        );
        assert!(
            cache
                .get_or_load(&run("1.0.0"), &[], || {
                    let mut bad = publications("1.0.0");
                    bad.schemas.push(json!({"$id":"urn:bad","type":"invalid"}));
                    Ok(bad)
                })
                .is_err()
        );
        let first = cache
            .get_or_load(&run("1.0.0"), &[], || Ok(publications("1.0.0")))
            .unwrap();
        cache
            .get_or_load(&run("2.0.0"), &[], || Ok(publications("2.0.0")))
            .unwrap();
        let reloaded = cache
            .get_or_load(&run("1.0.0"), &[], || Ok(publications("1.0.0")))
            .unwrap();
        assert!(!Arc::ptr_eq(&first, &reloaded));
        assert_eq!(
            first.catalog.get(&run("1.0.0")["dataset_package"]).unwrap(),
            reloaded
                .catalog
                .get(&run("1.0.0")["dataset_package"])
                .unwrap()
        );
    }

    #[test]
    fn publication_byte_limit_does_not_retain_oversized_entries() {
        let cache = MetadataCache {
            max_bytes: 1,
            ..MetadataCache::default()
        };
        let first = cache
            .get_or_load(&run("1.0.0"), &[], || Ok(publications("1.0.0")))
            .unwrap();
        let again = cache
            .get_or_load(&run("1.0.0"), &[], || Ok(publications("1.0.0")))
            .unwrap();
        assert!(!Arc::ptr_eq(&first, &again));
        assert!(cache.entries.lock().unwrap().values.is_empty());
    }
}
