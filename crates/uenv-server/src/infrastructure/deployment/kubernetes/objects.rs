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

/// Hub-installed packages and original dataset publications use fixed locations.
fn package_cache_mounts(config: &Value) -> Result<Vec<Value>> {
    if config["hub"].is_null() {
        return Ok(Vec::new());
    }
    let invalid = || ControlError::new("INVALID_WORKER_PACKAGE_CACHE");
    let root = config["runtime"]["platform_rootfs"]
        .as_str()
        .ok_or_else(invalid)?;
    if !root.starts_with('/')
        || root.contains(['\\', ',', '\0'])
        || root[1..]
            .split('/')
            .any(|part| matches!(part, "" | "." | ".."))
    {
        return Err(invalid());
    }
    let mut mounts = Vec::new();
    for directory in ["packages", "datasets"] {
        let mount = format!("{root}/{directory}");
        if ["/var/lib/uenv", "/etc/uenv/secret"]
            .iter()
            .any(|protected| {
                mount == *protected
                    || mount.starts_with(&format!("{protected}/"))
                    || protected.starts_with(&format!("{mount}/"))
            })
        {
            return Err(invalid());
        }
        mounts.push(
            json!({"name":"data", "mountPath":mount, "subPath":format!("components/{directory}")}),
        );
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
    let mut secret_data = json!({
        "tls.crt":encode_secret(&certificate),
        "tls.key":encode_secret(&private_key),
    });
    let mut mounts = vec![
        json!({"name":"secret","mountPath":"/etc/uenv/secret","readOnly":true}),
        json!({"name":"data","mountPath":"/var/lib/uenv"}),
    ];
    mounts.extend(package_cache_mounts(&config)?);
    secret_data["config.yaml"] = json!(encode_secret(
        serde_yaml::to_string(&config)
            .map_err(|_| ControlError::new("INVALID_WORKER_TEMPLATE"))?
            .as_bytes()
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
                "args":["--config","/etc/uenv/secret/config.yaml","--delegate-cgroup",instance.template.control_resources.to_string()],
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
        std::fs::write(root.join("tls.crt"), b"certificate").unwrap();
        std::fs::write(root.join("tls.key"), b"private key").unwrap();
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
                    "runtime":{},"components":{},
                    "tls":{"certificate":root.join("tls.crt"),"private_key":root.join("tls.key")}
                }),
                control_resources: json!({"cpu_cores":1,"memory_bytes":2,"disk_bytes":3,"process_limit":4}),
            },
            registration: json!({"endpoint":"https://managed-0123456789abcdef0123456789abcdef.uenv.svc:19100","resource_capacity":{"cpu_cores":2,"memory_bytes":5,"disk_bytes":7,"process_limit":11}}),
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
            "/etc/uenv/secret/config.yaml"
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
    fn hub_endpoint_and_fixed_cache_layout_are_propagated() {
        let root = tempfile::tempdir().unwrap();
        let mut instance = instance(root.path());
        instance.template.config["runtime"] = json!({"platform_rootfs":"/runtime"});
        instance.template.config["hub"] = json!({"endpoint":"https://hub.example"});
        instance.template.config["components"] =
            json!({"agents":[{"id":"agents/plain", "version":"1.0.1"}]});
        let before = instance.template.config.clone();
        let objects = worker_objects(&instance).unwrap();
        let config: Value =
            serde_yaml::from_slice(&decoded_secret(&objects, "config.yaml")).unwrap();
        assert_eq!(config["hub"]["endpoint"], "https://hub.example");
        assert!(objects.secret["data"].get("hub.token").is_none());
        assert_eq!(config["components"], before["components"]);
        assert_eq!(instance.template.config, before);
        let mounts = objects.pod["spec"]["containers"][0]["volumeMounts"]
            .as_array()
            .unwrap();
        assert!(mounts.iter().any(|m| m["mountPath"] == "/runtime/packages"));
        assert!(mounts.iter().any(|m| m["mountPath"] == "/runtime/datasets"));
    }

    #[test]
    fn offline_images_keep_preinstalled_paths_without_cache_overlay() {
        let root = tempfile::tempdir().unwrap();
        let objects = worker_objects(&instance(root.path())).unwrap();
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
    fn cache_mounts_reject_escaping_and_overlapping_roots() {
        for root in [
            "/runtime/..",
            "/runtime//other",
            "relative",
            "/var/lib/uenv",
            "/etc/uenv/secret",
        ] {
            assert!(
                package_cache_mounts(&json!({"hub":{},"runtime":{"platform_rootfs":root}}))
                    .is_err()
            );
        }
    }
}
