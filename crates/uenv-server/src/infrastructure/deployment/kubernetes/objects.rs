//! Deterministic Pod, Service, Secret and PVC objects for one Worker identity.
use crate::domain::deployment::*;
use base64::Engine as _;
use serde_json::Value;
use serde_json::json;
use uenv_contracts::ControlError;
use uenv_contracts::Result;

pub(crate) struct KubernetesPaths {
    pub(crate) pod: String,
    pub(crate) pods: String,
    pub(crate) service: String,
    pub(crate) services: String,
    pub(crate) secret: String,
    pub(crate) secrets: String,
    pub(crate) pvc: String,
    pub(crate) pvcs: String,
}
impl KubernetesPaths {
    pub(crate) fn new(instance: &ManagedWorker) -> Result<Self> {
        let WorkerLocation::Kubernetes { namespace, .. } = &instance.location else {
            return Err(ControlError::new("WORKER_PROVISIONER_MISMATCH"));
        };
        let name = &instance.worker_id;
        let base = format!("/api/v1/namespaces/{namespace}");
        Ok(Self {
            pod: format!("{base}/pods/{name}"),
            pods: format!("{base}/pods"),
            service: format!("{base}/services/{name}"),
            services: format!("{base}/services"),
            secret: format!("{base}/secrets/{name}"),
            secrets: format!("{base}/secrets"),
            pvc: format!("{base}/persistentvolumeclaims/{name}"),
            pvcs: format!("{base}/persistentvolumeclaims"),
        })
    }
}

pub(crate) struct WorkerObjects {
    pub(crate) pod: Value,
    pub(crate) service: Value,
    pub(crate) secret: Value,
    pub(crate) pvc: Value,
}

fn identity(instance: &ManagedWorker) -> Result<String> {
    uenv_contracts::digest(&json!({
        "worker_id": instance.worker_id,
        "location": instance.location,
        "template": instance.template,
        "registration": instance.registration,
        "created_at_ms": instance.created_at_ms,
    }))
}

fn metadata(instance: &ManagedWorker) -> Result<Value> {
    Ok(json!({
        "name": instance.worker_id,
        "labels": {
            "app.kubernetes.io/name": "uenv-worker",
            "app.kubernetes.io/managed-by": "uenv-server",
            "uenv.dev/worker-id": instance.worker_id,
        },
        "annotations": {"uenv.dev/intent-digest": identity(instance)?},
    }))
}

pub(crate) fn verify_owned(object: &Value, instance: &ManagedWorker) -> Result<()> {
    if object["metadata"]["name"] != instance.worker_id
        || object["metadata"]["labels"]["app.kubernetes.io/managed-by"] != "uenv-server"
        || object["metadata"]["labels"]["uenv.dev/worker-id"] != instance.worker_id
        || object["metadata"]["annotations"]["uenv.dev/intent-digest"] != identity(instance)?
    {
        return Err(ControlError::new("UNOWNED_KUBERNETES_RESOURCE"));
    }
    Ok(())
}

fn add_u64(instance: &ManagedWorker, field: &str) -> Result<u64> {
    instance
        .allocations()
        .iter()
        .try_fold(0u64, |sum, value| sum.checked_add(value[field].as_u64()?))
        .ok_or_else(|| ControlError::new("INVALID_WORKER_RESOURCE_ALLOCATION"))
}

fn add_cpu(instance: &ManagedWorker) -> Result<String> {
    let total = crate::domain::resource_fit::sum_cpu_cores(&instance.allocations())?;
    if total == "0" {
        return Err(ControlError::new("INVALID_WORKER_RESOURCE_ALLOCATION"));
    }
    Ok(total)
}

fn encode_secret(bytes: &[u8]) -> String {
    base64::engine::general_purpose::STANDARD.encode(bytes)
}

/// Pod mounts supply storage; the ordinary Worker installer still downloads and
/// verifies releases. Keep the configured package paths and exact identities.
fn package_cache_mounts(config: &Value) -> Result<Vec<Value>> {
    let invalid = || ControlError::new("INVALID_WORKER_PACKAGE_CACHE");
    if config["runtime"]["hub"].is_null() {
        // Offline images retain their preinstalled packages; do not hide them.
        return Ok(Vec::new());
    }
    let packages = config["runtime"]["component_packages"]
        .as_array()
        .ok_or_else(invalid)?;
    if packages.is_empty() {
        return Ok(Vec::new());
    }
    let clean = |path: &str| {
        path.starts_with('/')
            && !path.contains(['\\', ',', '\0'])
            && path[1..].split('/').all(|p| !matches!(p, "" | "." | ".."))
    };
    let root = config["runtime"]["platform_rootfs"]
        .as_str()
        .ok_or_else(invalid)?;
    if !clean(root) {
        return Err(invalid());
    }
    let mut parents = std::collections::BTreeSet::new();
    for package in packages {
        let directory = package["directory"].as_str().ok_or_else(invalid)?;
        let digest = package["component"]["digest"]
            .as_str()
            .and_then(|s| s.strip_prefix("sha256:"))
            .filter(|s| {
                s.len() == 64
                    && s.bytes()
                        .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
            })
            .ok_or_else(invalid)?;
        let (parent, leaf) = directory.rsplit_once('/').ok_or_else(invalid)?;
        if !clean(directory) || parent.is_empty() || leaf != digest {
            return Err(invalid());
        }
        parents.insert(parent);
    }
    let mut mounts = Vec::new();
    for parent in &parents {
        let mount = format!("{root}{parent}");
        // Never shadow another package cache, Worker state or its credentials.
        if parents
            .iter()
            .any(|other| other != parent && parent.starts_with(&format!("{other}/")))
            || ["/var/lib/uenv", "/etc/uenv/secret"]
                .iter()
                .any(|protected| {
                    mount == *protected
                        || mount.starts_with(&format!("{protected}/"))
                        || protected.starts_with(&format!("{mount}/"))
                })
        {
            return Err(invalid());
        }
        let key = uenv_contracts::digest(&json!(parent))?;
        mounts.push(json!({
            "name":"data", "mountPath":mount,
            "subPath":format!("component-packages/{}", key.trim_start_matches("sha256:")),
        }));
    }
    Ok(mounts)
}

pub(crate) fn worker_objects(instance: &ManagedWorker) -> Result<WorkerObjects> {
    let WorkerLocation::Kubernetes {
        container_template,
        service_account,
        storage_class,
        worker_port,
        ..
    } = &instance.location
    else {
        return Err(ControlError::new("WORKER_PROVISIONER_MISMATCH"));
    };
    let mut config = instance.template.config.clone();
    config["worker_id"] = json!(instance.worker_id);
    config["endpoint"] = instance.registration["endpoint"].clone();
    config["listen"] = json!(format!("0.0.0.0:{worker_port}"));
    config["database"] = json!("/var/lib/uenv/worker.db");
    config["files"] = json!("/var/lib/uenv/files");
    config["token_file"] = json!("/etc/uenv/secret/token");
    let dispatch_key_path = config["dispatch_key_file"]
        .as_str()
        .ok_or_else(|| ControlError::new("INVALID_WORKER_TEMPLATE"))?;
    let dispatch_key = std::fs::read(dispatch_key_path)
        .map_err(|_| ControlError::new("WORKER_DISPATCH_KEY_UNAVAILABLE"))?;
    config["dispatch_key_file"] = json!("/etc/uenv/secret/dispatch.key");
    let certificate_path = config["tls"]["certificate"]
        .as_str()
        .ok_or_else(|| ControlError::new("INVALID_WORKER_TEMPLATE"))?;
    let private_key_path = config["tls"]["private_key"]
        .as_str()
        .ok_or_else(|| ControlError::new("INVALID_WORKER_TEMPLATE"))?;
    let certificate = std::fs::read(certificate_path)
        .map_err(|_| ControlError::new("WORKER_TLS_MATERIAL_UNAVAILABLE"))?;
    let private_key = std::fs::read(private_key_path)
        .map_err(|_| ControlError::new("WORKER_TLS_MATERIAL_UNAVAILABLE"))?;
    config["tls"]["certificate"] = json!("/etc/uenv/secret/tls.crt");
    config["tls"]["private_key"] = json!("/etc/uenv/secret/tls.key");
    config["runtime"]["session_directory"] = json!("/var/lib/uenv/sessions");
    // The catalog is self-contained JSON (including extension schemas), not a
    // host pathname that can be assumed to exist inside the Worker image.
    let catalog_path = config["catalog"]
        .as_str()
        .ok_or_else(|| ControlError::new("WORKER_CATALOG_UNAVAILABLE"))?;
    let catalog =
        std::fs::read(catalog_path).map_err(|_| ControlError::new("WORKER_CATALOG_UNAVAILABLE"))?;
    let parsed: uenv_common::catalog_loader::InstalledCatalog = serde_json::from_slice(&catalog)
        .map_err(|_| ControlError::new("INVALID_INSTALLATION_INDEX"))?;
    parsed.resolve()?;
    config["catalog"] = json!("/etc/uenv/secret/catalog.json");
    let mut secret_data = json!({
        "token":encode_secret(instance.token.as_bytes()),
        "dispatch.key":encode_secret(&dispatch_key),"tls.crt":encode_secret(&certificate),
        "tls.key":encode_secret(&private_key),"catalog.json":encode_secret(&catalog),
    });
    if !config["runtime"]["hub"].is_null() {
        let path = config["runtime"]["hub"]["token_file"]
            .as_str()
            .ok_or_else(|| ControlError::new("WORKER_HUB_TOKEN_UNAVAILABLE"))?;
        let token = std::fs::read_to_string(path)
            .map_err(|_| ControlError::new("WORKER_HUB_TOKEN_UNAVAILABLE"))?;
        if token.trim().is_empty() {
            return Err(ControlError::new("WORKER_HUB_TOKEN_UNAVAILABLE"));
        }
        secret_data["hub.token"] = json!(encode_secret(token.trim().as_bytes()));
        config["runtime"]["hub"]["token_file"] = json!("/etc/uenv/secret/hub.token");
    }
    let mut mounts = vec![
        json!({"name":"secret","mountPath":"/etc/uenv/secret","readOnly":true}),
        json!({"name":"data","mountPath":"/var/lib/uenv"}),
    ];
    mounts.extend(package_cache_mounts(&config)?);
    secret_data["config.json"] = json!(encode_secret(
        &serde_json::to_vec(&config).map_err(|_| ControlError::new("INVALID_WORKER_TEMPLATE"))?
    ));
    // Kubernetes limits the decoded data of one Secret to 1 MiB. Reject an
    // oversized catalog/config before trying to create a partially usable Pod.
    let secret_size: usize = secret_data
        .as_object()
        .unwrap()
        .values()
        .map(|v| {
            base64::engine::general_purpose::STANDARD
                .decode(v.as_str().unwrap())
                .unwrap()
                .len()
        })
        .sum();
    if secret_size > 1024 * 1024 {
        return Err(ControlError::new("WORKER_SECRET_TOO_LARGE"));
    }
    let cpu = add_cpu(instance)?;
    let memory = add_u64(instance, "memory_bytes")?.to_string();
    let disk = add_u64(instance, "disk_bytes")?.to_string();
    let resources = json!({
        "requests":{"cpu":cpu,"memory":memory,"ephemeral-storage":disk},
        "limits":{"cpu":cpu,"memory":memory,"ephemeral-storage":disk},
    });
    let selector = json!({"uenv.dev/worker-id":instance.worker_id});
    let mut container = container_template.clone();
    let controlled = json!({
                "name":"worker",
                "args":["--config","/etc/uenv/secret/config.json","--delegate-cgroup",instance.template.control_resources.to_string()],
                "securityContext":{"runAsUser":0,"privileged":true},
                "ports":[{"name":"grpc","containerPort":worker_port}],"resources":resources,
                "volumeMounts":mounts
    });
    let supplied = container
        .as_object_mut()
        .ok_or_else(|| ControlError::new("INVALID_WORKER_CONTAINER_TEMPLATE"))?;
    if controlled
        .as_object()
        .unwrap()
        .keys()
        .any(|key| supplied.contains_key(key))
    {
        return Err(ControlError::new("WORKER_CONTAINER_TEMPLATE_CONFLICT"));
    }
    supplied.extend(controlled.as_object().unwrap().clone());
    let pod = json!({
        "apiVersion":"v1","kind":"Pod","metadata":metadata(instance)?,
        "spec":{
            "restartPolicy":"Always","serviceAccountName":service_account,
            "containers":[container],
            "volumes":[
                {"name":"secret","secret":{"secretName":instance.worker_id}},
                {"name":"data","persistentVolumeClaim":{"claimName":instance.worker_id}}
            ]
        }
    });
    let service = json!({
        "apiVersion":"v1","kind":"Service","metadata":metadata(instance)?,
        "spec":{"type":"ClusterIP","selector":selector,"ports":[{"name":"grpc","port":worker_port,"targetPort":worker_port}]}
    });
    let secret = json!({
        "apiVersion":"v1","kind":"Secret","metadata":metadata(instance)?,"type":"Opaque",
        "data":secret_data
    });
    let pvc = json!({
        "apiVersion":"v1","kind":"PersistentVolumeClaim","metadata":metadata(instance)?,
        "spec":{"accessModes":["ReadWriteOnce"],"storageClassName":storage_class,"resources":{"requests":{"storage":disk}}}
    });
    Ok(WorkerObjects {
        pod,
        service,
        secret,
        pvc,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn instance(root: &std::path::Path) -> ManagedWorker {
        std::fs::write(root.join("dispatch.key"), [7; 32]).unwrap();
        std::fs::write(root.join("tls.crt"), b"certificate").unwrap();
        std::fs::write(root.join("tls.key"), b"private key").unwrap();
        std::fs::write(
            root.join("catalog.json"),
            br#"{"components":[],"agent_profiles":[],"schemas":[]}"#,
        )
        .unwrap();
        ManagedWorker {
            worker_id: "managed-0123456789abcdef0123456789abcdef".into(),
            location: WorkerLocation::Kubernetes {
                namespace: "uenv".into(),
                container_template: json!({"image": format!("example/uenv-worker@sha256:{}", "a".repeat(64)), "imagePullPolicy":"IfNotPresent"}),
                service_account: "uenv-worker".into(),
                storage_class: "fast-rwo".into(),
                worker_port: 19100,
            },
            template: WorkerTemplate {
                config: json!({
                    "runtime":{},"catalog":root.join("catalog.json"),"dispatch_key_file":root.join("dispatch.key"),
                    "tls":{"certificate":root.join("tls.crt"),"private_key":root.join("tls.key")}
                }),
                control_resources: json!({"cpu_cores":1,"memory_bytes":2,"disk_bytes":3,"process_limit":4}),
            },
            registration: json!({"endpoint":"https://managed-0123456789abcdef0123456789abcdef.uenv.svc:19100","resource_capacity":{"cpu_cores":2,"memory_bytes":5,"disk_bytes":7,"process_limit":11}}),
            token: "secret".into(),
            state: InstanceState::Starting,
            created_at_ms: 1,
            idle_since_ms: None,
            retry_after_ms: 1,
            last_error: None,
        }
    }

    #[test]
    fn template_is_forwarded_but_cannot_override_generated_worker_configuration() {
        let root = tempfile::tempdir().unwrap();
        let mut instance = instance(root.path());
        let expected = match &instance.location {
            WorkerLocation::Kubernetes {
                container_template, ..
            } => container_template["image"].clone(),
            _ => unreachable!(),
        };
        assert_eq!(
            worker_objects(&instance).unwrap().pod["spec"]["containers"][0]["image"],
            expected
        );
        if let WorkerLocation::Kubernetes {
            container_template, ..
        } = &mut instance.location
        {
            container_template["resources"] = json!({"limits":{"cpu":"999"}});
        }
        assert!(
            matches!(worker_objects(&instance), Err(error) if error.code == "WORKER_CONTAINER_TEMPLATE_CONFLICT")
        );
    }

    #[test]
    fn objects_use_one_worker_identity_and_derive_resources() {
        let root = tempfile::tempdir().unwrap();
        let instance = instance(root.path());
        let objects = worker_objects(&instance).unwrap();
        for object in [
            &objects.pod,
            &objects.service,
            &objects.secret,
            &objects.pvc,
        ] {
            verify_owned(object, &instance).unwrap();
        }
        assert_eq!(
            objects.pod["spec"]["containers"][0]["resources"]["limits"]["memory"],
            "7"
        );
        assert_eq!(
            objects.pvc["spec"]["resources"]["requests"]["storage"],
            "10"
        );
        assert_eq!(
            objects.service["spec"]["selector"]["uenv.dev/worker-id"],
            instance.worker_id
        );
        assert_eq!(
            objects.pod["spec"]["containers"][0]["args"][1],
            "/etc/uenv/secret/config.json"
        );
        assert!(objects.pod.get("replicas").is_none());
        assert!(objects.pod["spec"].get("resources").is_none());
        let container = &objects.pod["spec"]["containers"][0];
        assert_eq!(container["args"][2], "--delegate-cgroup");
        assert_eq!(
            serde_json::from_str::<Value>(container["args"][3].as_str().unwrap()).unwrap(),
            instance.template.control_resources
        );
        assert_eq!(container["securityContext"]["privileged"], true);
        assert!(
            objects.pod["spec"]["volumes"]
                .as_array()
                .unwrap()
                .iter()
                .all(|volume| volume.get("hostPath").is_none())
        );
        let mut foreign = objects.pod.clone();
        foreign["metadata"]["annotations"]["uenv.dev/intent-digest"] = json!("changed");
        assert_eq!(
            verify_owned(&foreign, &instance).unwrap_err().code,
            "UNOWNED_KUBERNETES_RESOURCE"
        );
    }

    fn decoded_secret(objects: &WorkerObjects, key: &str) -> Vec<u8> {
        base64::engine::general_purpose::STANDARD
            .decode(objects.secret["data"][key].as_str().unwrap())
            .unwrap()
    }

    #[test]
    fn hub_configuration_and_catalog_reach_worker_with_persistent_package_cache() {
        let root = tempfile::tempdir().unwrap();
        let mut instance = instance(root.path());
        std::fs::write(root.path().join("hub.token"), "hub-only-secret\n").unwrap();
        let packages = json!([
            {"component":{"digest":format!("sha256:{}", "a".repeat(64))},"directory":format!("/packages/{}", "a".repeat(64))},
            {"component":{"digest":format!("sha256:{}", "b".repeat(64))},"directory":format!("/packages/{}", "b".repeat(64))}
        ]);
        instance.template.config["runtime"] = json!({
            "platform_rootfs":"/runtime", "component_packages":packages,
            "hub":{"endpoint":"https://hub.example", "token_file":root.path().join("hub.token")}
        });
        let before = instance.template.config.clone();
        let objects = worker_objects(&instance).unwrap();
        let config: Value =
            serde_json::from_slice(&decoded_secret(&objects, "config.json")).unwrap();
        assert_eq!(decoded_secret(&objects, "hub.token"), b"hub-only-secret");
        assert_eq!(
            decoded_secret(&objects, "catalog.json"),
            std::fs::read(root.path().join("catalog.json")).unwrap()
        );
        assert_eq!(config["catalog"], "/etc/uenv/secret/catalog.json");
        assert_eq!(
            config["runtime"]["hub"]["token_file"],
            "/etc/uenv/secret/hub.token"
        );
        assert_eq!(config["runtime"]["hub"]["endpoint"], "https://hub.example");
        assert_eq!(config["runtime"]["component_packages"], packages);
        assert_eq!(instance.template.config, before);
        let mounts = objects.pod["spec"]["containers"][0]["volumeMounts"]
            .as_array()
            .unwrap();
        let cache: Vec<_> = mounts
            .iter()
            .filter(|m| m.get("subPath").is_some())
            .collect();
        assert_eq!(cache.len(), 1); // common parent gets one mount, not one per version
        assert_eq!(cache[0]["name"], "data");
        assert_eq!(cache[0]["mountPath"], "/runtime/packages");
        assert!(
            cache[0]["subPath"]
                .as_str()
                .unwrap()
                .starts_with("component-packages/")
        );
        let mut reordered = instance.clone();
        reordered.template.config["runtime"]["component_packages"]
            .as_array_mut()
            .unwrap()
            .reverse();
        assert_eq!(
            worker_objects(&reordered).unwrap().pod["spec"]["containers"][0]["volumeMounts"],
            json!(mounts)
        );
        assert!(!objects.pod.to_string().contains("hub-only-secret"));
        assert!(!config.to_string().contains("hub-only-secret"));
        assert!(objects.pod["spec"].get("initContainers").is_none());
    }

    #[test]
    fn offline_images_keep_preinstalled_paths_without_cache_overlay() {
        let root = tempfile::tempdir().unwrap();
        let instance = instance(root.path());
        let objects = worker_objects(&instance).unwrap();
        assert!(objects.secret["data"].get("hub.token").is_none());
        assert_eq!(
            objects.pod["spec"]["containers"][0]["volumeMounts"]
                .as_array()
                .unwrap()
                .len(),
            2
        );
    }

    #[test]
    fn unusable_hub_credentials_and_catalog_fail_before_pod_creation() {
        let root = tempfile::tempdir().unwrap();
        let mut instance = instance(root.path());
        instance.template.config["runtime"]["hub"] =
            json!({"endpoint":"https://hub.example", "token_file":root.path().join("missing")});
        assert!(
            matches!(worker_objects(&instance),Err(e) if e.code == "WORKER_HUB_TOKEN_UNAVAILABLE")
        );
        std::fs::write(root.path().join("missing"), " \n").unwrap();
        assert!(
            matches!(worker_objects(&instance),Err(e) if e.code == "WORKER_HUB_TOKEN_UNAVAILABLE")
        );
        instance.template.config["runtime"] = json!({});
        std::fs::write(root.path().join("catalog.json"), b"invalid JSON").unwrap();
        assert!(
            matches!(worker_objects(&instance),Err(e) if e.code == "INVALID_INSTALLATION_INDEX")
        );
    }

    #[test]
    fn cache_mounts_reject_escaping_overlapping_and_non_digest_paths() {
        let hash = "a".repeat(64);
        let package = |directory: String| json!({"component":{"digest":format!("sha256:{hash}")}, "directory":directory});
        for path in [
            format!("/{hash}"),
            format!("/packages/../{hash}"),
            format!("/packages//{hash}"),
            "/packages/wrong".into(),
        ] {
            let config = json!({"runtime":{"hub":{},"platform_rootfs":"/runtime","component_packages":[package(path)]}});
            assert!(
                matches!(package_cache_mounts(&config), Err(e) if e.code == "INVALID_WORKER_PACKAGE_CACHE")
            );
        }
        for (root, paths) in [
            ("/runtime/..", vec![format!("/packages/{hash}")]),
            ("/etc/uenv", vec![format!("/secret/{hash}")]),
            ("/var/lib", vec![format!("/uenv/{hash}")]),
            (
                "/runtime",
                vec![
                    format!("/packages/{hash}"),
                    format!("/packages/nested/{hash}"),
                ],
            ),
        ] {
            let config = json!({"runtime":{"hub":{},"platform_rootfs":root,"component_packages":paths.into_iter().map(package).collect::<Vec<_>>()}});
            assert!(package_cache_mounts(&config).is_err());
        }
    }
}
