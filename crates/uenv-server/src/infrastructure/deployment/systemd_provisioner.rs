//! Bounded JSON calls to an installed helper; SSH verifies administrator host keys.
use crate::domain::deployment::*;
use crate::domain::ports::WorkerProvisioner;
use serde_json::Value;
use serde_json::json;
use std::process::Stdio;
use std::time::Duration;
use tokio::io::AsyncRead;
use tokio::io::AsyncReadExt;
use tokio::io::AsyncWriteExt;
use tokio::process::Command;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
pub struct SystemdWorkerProvisioner {
    machines: Vec<SystemdMachine>,
}
fn quote(s: &str) -> String {
    format!("'{}'", s.replace(char::from(39), "'\\''"))
}
async fn read_bounded(reader: impl AsyncRead + Unpin) -> Result<Vec<u8>> {
    const LIMIT: u64 = 65536;
    let mut bytes = Vec::new();
    reader
        .take(LIMIT + 1)
        .read_to_end(&mut bytes)
        .await
        .map_err(|_| ControlError::new("DEPLOYMENT_TRANSPORT_FAILED"))?;
    if bytes.len() as u64 > LIMIT {
        return Err(ControlError::new("DEPLOYMENT_RESPONSE_TOO_LARGE"));
    }
    Ok(bytes)
}
impl SystemdWorkerProvisioner {
    pub fn new(configuration: &DeploymentConfiguration) -> Result<Self> {
        let DeploymentConfiguration::Systemd { machines, .. } = configuration else {
            return Err(ControlError::new("SYSTEMD_CONFIGURATION_REQUIRED"));
        };
        Ok(Self {
            machines: machines.clone(),
        })
    }

    async fn invoke(
        &self,
        machine: &SystemdMachine,
        operation: &str,
        instance: Option<&ManagedWorker>,
    ) -> Result<Value> {
        let mut cmd = if let Some(host) = &machine.ssh_target {
            let mut c = Command::new("ssh");
            c.args([
                "-o",
                "BatchMode=yes",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                "ConnectTimeout=3",
            ]);
            if let Some(key) = &machine.ssh_identity_file {
                c.arg("-i").arg(key);
            }
            c.arg(host).arg(format!(
                "{} --request",
                quote(&machine.helper.to_string_lossy())
            ));
            c
        } else {
            let mut c = Command::new(&machine.helper);
            c.arg("--request");
            c
        };
        cmd.kill_on_drop(true)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        tokio::time::timeout(Duration::from_secs(8), async {
            let mut child = cmd
                .spawn()
                .map_err(|_| ControlError::new("DEPLOYMENT_TRANSPORT_UNAVAILABLE"))?;
            let bytes = serde_json::to_vec(
                &json!({"operation":operation,"machine":machine,"instance":instance}),
            )
            .map_err(|_| ControlError::new("INVALID_DEPLOYMENT_REQUEST"))?;
            if bytes.len() > 2 * 1024 * 1024 {
                return Err(ControlError::new("DEPLOYMENT_REQUEST_TOO_LARGE"));
            }
            let mut stdin = child.stdin.take().unwrap();
            let stdout = child.stdout.take().unwrap();
            let stderr = child.stderr.take().unwrap();
            // Drain both pipes while writing stdin, with independent byte bounds.
            // An unknown remote outcome keeps its durable instance reservation.
            let (_, status, stdout, _) = tokio::try_join!(
                async {
                    stdin
                        .write_all(&bytes)
                        .await
                        .map_err(|_| ControlError::new("DEPLOYMENT_SEND_FAILED"))?;
                    drop(stdin);
                    Ok(())
                },
                async {
                    child
                        .wait()
                        .await
                        .map_err(|_| ControlError::new("DEPLOYMENT_TRANSPORT_FAILED"))
                },
                read_bounded(stdout),
                read_bounded(stderr)
            )?;
            if !status.success() {
                return Err(ControlError::new("DEPLOYMENT_OPERATION_UNCONFIRMED"));
            }
            serde_json::from_slice::<Value>(&stdout)
                .map_err(|_| ControlError::new("INVALID_DEPLOYMENT_RESPONSE"))
        })
        .await
        .map_err(|_| ControlError::new("DEPLOYMENT_TIMEOUT_UNKNOWN"))?
    }
}
#[tonic::async_trait]
impl WorkerProvisioner for SystemdWorkerProvisioner {
    async fn provisioning_capacity(&self) -> Result<Vec<ProvisioningCapacity>> {
        let mut probes = Vec::new();
        for machine in &self.machines {
            match self.invoke(machine, "probe", None).await {
                Ok(value) => {
                    let mut probe: ProvisioningCapacity = serde_json::from_value(value)
                        .map_err(|_| ControlError::new("INVALID_MACHINE_PROBE"))?;
                    probe.target_id = machine.id.clone();
                    use uenv_common::ports::Clock;
                    probe.sampled_at_ms = uenv_common::ports::SystemClock.unix_time_ms();
                    probes.push(probe);
                }
                Err(error) => eprintln!(
                    "Systemd Worker machine {} unavailable: {}",
                    machine.id, error.code
                ),
            }
        }
        Ok(probes)
    }
    async fn observe(&self, i: &ManagedWorker) -> Result<WorkerDeploymentObservation> {
        let machine = i
            .systemd_machine()
            .ok_or_else(|| ControlError::new("WORKER_PROVISIONER_MISMATCH"))?;
        serde_json::from_value(self.invoke(machine, "inspect", Some(i)).await?)
            .map_err(|_| ControlError::new("INVALID_PROCESS_STATE"))
    }
    async fn ensure_running(&self, i: &ManagedWorker) -> Result<WorkerDeploymentObservation> {
        let machine = i
            .systemd_machine()
            .ok_or_else(|| ControlError::new("WORKER_PROVISIONER_MISMATCH"))?;
        serde_json::from_value(self.invoke(machine, "start", Some(i)).await?)
            .map_err(|_| ControlError::new("INVALID_PROCESS_STATE"))
    }
    async fn ensure_stopped(&self, i: &ManagedWorker) -> Result<WorkerDeploymentObservation> {
        let machine = i
            .systemd_machine()
            .ok_or_else(|| ControlError::new("WORKER_PROVISIONER_MISMATCH"))?;
        serde_json::from_value(self.invoke(machine, "stop", Some(i)).await?)
            .map_err(|_| ControlError::new("INVALID_PROCESS_STATE"))
    }
}

#[cfg(test)]
mod output_tests {
    use super::*;
    #[tokio::test]
    async fn deployment_output_has_a_hard_memory_bound() {
        assert_eq!(read_bounded(&b"{}"[..]).await.unwrap(), b"{}");
        let oversized = vec![b'x'; 65537];
        assert_eq!(
            read_bounded(oversized.as_slice()).await.unwrap_err().code,
            "DEPLOYMENT_RESPONSE_TOO_LARGE"
        );
    }
}
