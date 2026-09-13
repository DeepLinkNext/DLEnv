//! Reconciles one persisted Worker intent through the Kubernetes API.
use super::client::KubernetesApiClient;
use super::objects::*;
use crate::domain::deployment::*;
use crate::domain::ports::WorkerProvisioner;
use serde_json::Value;
use uenv_contracts::ControlError;
use uenv_contracts::Result;

pub struct KubernetesWorkerProvisioner {
    client: KubernetesApiClient,
}

impl KubernetesWorkerProvisioner {
    pub fn new(configuration: &DeploymentConfiguration) -> Result<Self> {
        Ok(Self {
            client: KubernetesApiClient::new(configuration)?,
        })
    }

    async fn create_if_missing(
        &self,
        item_path: &str,
        collection_path: &str,
        object: &Value,
        instance: &ManagedWorker,
    ) -> Result<()> {
        if let Some(existing) = self.client.get(item_path).await? {
            return verify_owned(&existing, instance);
        }
        self.client.create(collection_path, object).await?;
        let existing = self
            .client
            .get(item_path)
            .await?
            .ok_or_else(|| ControlError::new("KUBERNETES_CREATE_UNCONFIRMED"))?;
        verify_owned(&existing, instance)
    }

    async fn ensure_objects(&self, instance: &ManagedWorker) -> Result<()> {
        let paths = KubernetesPaths::new(instance)?;
        let objects = worker_objects(instance)?;
        for (item, collection, object) in [
            (&paths.pvc, &paths.pvcs, &objects.pvc),
            (&paths.secret, &paths.secrets, &objects.secret),
            (&paths.service, &paths.services, &objects.service),
            (&paths.pod, &paths.pods, &objects.pod),
        ] {
            self.create_if_missing(item, collection, object, instance)
                .await?;
        }
        Ok(())
    }
}

#[tonic::async_trait]
impl WorkerProvisioner for KubernetesWorkerProvisioner {
    async fn provisioning_capacity(&self) -> Result<Vec<ProvisioningCapacity>> {
        Ok(Vec::new())
    }

    async fn observe(&self, instance: &ManagedWorker) -> Result<WorkerDeploymentObservation> {
        let paths = KubernetesPaths::new(instance)?;
        let Some(pod) = self.client.get(&paths.pod).await? else {
            return Ok(WorkerDeploymentObservation::Absent);
        };
        verify_owned(&pod, instance)?;
        match pod["status"]["phase"].as_str() {
            Some("Running") if pod["metadata"]["deletionTimestamp"].is_null() => {
                Ok(WorkerDeploymentObservation::Running)
            }
            Some("Failed" | "Succeeded") => Ok(WorkerDeploymentObservation::Absent),
            Some("Pending") | None => Ok(WorkerDeploymentObservation::Starting),
            _ => Ok(WorkerDeploymentObservation::Unknown),
        }
    }

    async fn ensure_running(
        &self,
        instance: &ManagedWorker,
    ) -> Result<WorkerDeploymentObservation> {
        let paths = KubernetesPaths::new(instance)?;
        if let Some(pod) = self.client.get(&paths.pod).await? {
            verify_owned(&pod, instance)?;
            if matches!(
                pod["status"]["phase"].as_str(),
                Some("Failed" | "Succeeded")
            ) {
                self.client.delete(&paths.pod).await?;
                return Ok(WorkerDeploymentObservation::Unknown);
            }
        }
        self.ensure_objects(instance).await?;
        self.observe(instance).await
    }

    async fn ensure_stopped(
        &self,
        instance: &ManagedWorker,
    ) -> Result<WorkerDeploymentObservation> {
        if instance.state != InstanceState::Stopping {
            return Err(ControlError::new("WORKER_DRAIN_INTENT_REQUIRED"));
        }
        let paths = KubernetesPaths::new(instance)?;
        // PVC intentionally remains after automatic stop. Storage lifecycle is
        // an administrator operation until a single retention policy is defined.
        for path in [&paths.pod, &paths.service, &paths.secret] {
            if let Some(object) = self.client.get(path).await? {
                verify_owned(&object, instance)?;
                self.client.delete(path).await?;
            }
        }
        if self.client.get(&paths.pod).await?.is_none() {
            Ok(WorkerDeploymentObservation::Stopped)
        } else {
            Ok(WorkerDeploymentObservation::Unknown)
        }
    }
}
