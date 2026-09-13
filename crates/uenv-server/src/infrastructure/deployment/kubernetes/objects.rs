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

pub(crate) fn worker_objects(instance: &ManagedWorker) -> Result<WorkerObjects> {
    let WorkerLocation::Kubernetes {
        image,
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
    let cpu = add_cpu(instance)?;
    let memory = add_u64(instance, "memory_bytes")?.to_string();
    let disk = add_u64(instance, "disk_bytes")?.to_string();
    let resources = json!({
        "requests":{"cpu":cpu,"memory":memory,"ephemeral-storage":disk},
        "limits":{"cpu":cpu,"memory":memory,"ephemeral-storage":disk},
    });
    let selector = json!({"uenv.dev/worker-id":instance.worker_id});
    let pod = json!({
        "apiVersion":"v1","kind":"Pod","metadata":metadata(instance)?,
        "spec":{
            "restartPolicy":"Always","serviceAccountName":service_account,
            "containers":[{
                "name":"worker","image":image,"imagePullPolicy":"IfNotPresent",
                "args":["--config","/etc/uenv/secret/config.json"],
                "ports":[{"name":"grpc","containerPort":worker_port}],"resources":resources,
                "volumeMounts":[
                    {"name":"secret","mountPath":"/etc/uenv/secret","readOnly":true},
                    {"name":"data","mountPath":"/var/lib/uenv"}
                ]
            }],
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
        "data":{
            "token":encode_secret(instance.token.as_bytes()),
            "config.json":encode_secret(&serde_json::to_vec(&config).map_err(|_| ControlError::new("INVALID_WORKER_TEMPLATE"))?),
            "dispatch.key":encode_secret(&dispatch_key),"tls.crt":encode_secret(&certificate),
            "tls.key":encode_secret(&private_key),
        }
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
        ManagedWorker {
            worker_id: "managed-0123456789abcdef0123456789abcdef".into(),
            location: WorkerLocation::Kubernetes {
                namespace: "uenv".into(),
                image: format!("example/uenv-worker@sha256:{}", "a".repeat(64)),
                service_account: "uenv-worker".into(),
                storage_class: "fast-rwo".into(),
                worker_port: 19100,
            },
            template: WorkerTemplate {
                config: json!({
                    "runtime":{},"dispatch_key_file":root.join("dispatch.key"),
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
        let mut foreign = objects.pod.clone();
        foreign["metadata"]["annotations"]["uenv.dev/intent-digest"] = json!("changed");
        assert_eq!(
            verify_owned(&foreign, &instance).unwrap_err().code,
            "UNOWNED_KUBERNETES_RESOURCE"
        );
    }
}
