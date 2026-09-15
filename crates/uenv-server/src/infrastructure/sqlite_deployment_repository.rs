//! Persistent machine allocations. Only confirmed stopped instances free quota.
use crate::domain::deployment::*;
use crate::domain::ports::DeploymentRepository;
use crate::domain::resource_fit;
use rusqlite::Connection;
use rusqlite::OptionalExtension;
use rusqlite::TransactionBehavior;
use rusqlite::params;
use serde_json::Value;
use serde_json::json;
use std::path::Path;
use std::time::Duration;
use uenv_contracts::ControlError;
use uenv_contracts::Result;
fn db_error(_: rusqlite::Error) -> ControlError {
    ControlError::new("DEPLOYMENT_DATABASE_FAILED")
}
fn encode(i: &ManagedWorker) -> Result<String> {
    serde_json::to_string(i).map_err(|_| ControlError::new("DEPLOYMENT_ENCODING_FAILED"))
}
fn records(db: &Connection) -> Result<Vec<ManagedWorker>> {
    db.prepare("SELECT payload FROM managed_workers ORDER BY rowid")
        .map_err(db_error)?
        .query_map([], |r| r.get::<_, String>(0))
        .map_err(db_error)?
        .map(|r| {
            serde_json::from_str(&r.map_err(db_error)?)
                .map_err(|_| ControlError::new("CORRUPT_DEPLOYMENT_RECORD"))
        })
        .collect()
}
fn owned(db: &Connection, owner: &str, now: u64) -> Result<()> {
    let valid:bool=db.query_row("SELECT EXISTS(SELECT 1 FROM deployment_coordinator WHERE id=1 AND owner=? AND expires_at_ms>?)",params![owner,now],|r|r.get(0)).map_err(db_error)?;
    if valid {
        Ok(())
    } else {
        Err(ControlError::new("DEPLOYMENT_COORDINATOR_CHANGED"))
    }
}
pub struct SqliteDeploymentRepository {
    db: Connection,
}
impl SqliteDeploymentRepository {
    pub fn open(path: &Path) -> Result<Self> {
        let db = Connection::open(path).map_err(db_error)?;
        db.busy_timeout(Duration::from_secs(5)).map_err(db_error)?;
        db.execute_batch("PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS managed_workers(worker_id TEXT PRIMARY KEY,payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS deployment_coordinator(id INTEGER PRIMARY KEY,owner TEXT NOT NULL,expires_at_ms INTEGER NOT NULL,demand_since_ms INTEGER);").map_err(db_error)?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600))
                .map_err(|_| ControlError::new("DEPLOYMENT_DATABASE_PERMISSION_FAILED"))?;
        }
        Ok(Self { db })
    }
}
impl DeploymentRepository for SqliteDeploymentRepository {
    fn acquire(&mut self, owner: &str, now: u64) -> Result<bool> {
        let n=self.db.execute("INSERT INTO deployment_coordinator(id,owner,expires_at_ms) VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET owner=excluded.owner,expires_at_ms=excluded.expires_at_ms WHERE owner=excluded.owner OR expires_at_ms<=?",
            params![owner,now.saturating_add(30000),now]).map_err(db_error)?;
        Ok(n > 0)
    }
    fn release(&mut self, owner: &str) -> Result<()> {
        self.db
            .execute(
                "UPDATE deployment_coordinator SET expires_at_ms=0 WHERE id=1 AND owner=?",
                [owner],
            )
            .map_err(db_error)?;
        Ok(())
    }
    fn instances(&self) -> Result<Vec<ManagedWorker>> {
        records(&self.db)
    }
    fn demand_since(&mut self, owner: &str, needed: bool, now: u64) -> Result<Option<u64>> {
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        owned(&tx, owner, now)?;
        tx.execute("UPDATE deployment_coordinator SET demand_since_ms=CASE WHEN ? THEN COALESCE(demand_since_ms,?) ELSE NULL END WHERE id=1",params![needed,now]).map_err(db_error)?;
        let since = tx
            .query_row(
                "SELECT demand_since_ms FROM deployment_coordinator WHERE id=1",
                [],
                |r| r.get(0),
            )
            .map_err(db_error)?;
        tx.commit().map_err(db_error)?;
        Ok(since)
    }
    fn reserve_launch(
        &mut self,
        owner: &str,
        settings: &AutoscalingSettings,
        config: &DeploymentConfiguration,
        probes: &[ProvisioningCapacity],
        registration: &Value,
        now: u64,
    ) -> Result<Option<ManagedWorker>> {
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        owned(&tx, owner, now)?;
        let instances = records(&tx)?;
        let active = instances
            .iter()
            .filter(|i| i.state != InstanceState::Stopped)
            .collect::<Vec<_>>();
        if active.len() >= settings.max_workers
            || active
                .iter()
                .filter(|i| i.state == InstanceState::Starting)
                .count()
                >= settings.max_starting_workers
        {
            return Ok(None);
        }
        let requirement = vec![
            registration["resource_capacity"].clone(),
            config.worker().control_resources.clone(),
        ];
        let worker_id = format!("managed-{}", uuid::Uuid::new_v4().simple());
        let scheme = if config.worker().config["tls"].is_null() {
            "http"
        } else {
            "https"
        };
        let selected = match config {
            DeploymentConfiguration::Systemd {
                machines,
                program,
                program_digest,
                ..
            } => {
                let mut selected = None;
                for machine in machines {
                    let Some(probe) = probes.iter().find(|probe| probe.target_id == machine.id)
                    else {
                        continue;
                    };
                    let on_machine = active
                        .iter()
                        .filter(|instance| {
                            instance
                                .systemd_machine()
                                .is_some_and(|current| current.id == machine.id)
                        })
                        .collect::<Vec<_>>();
                    // A changed machine identity cannot silently inherit old allocations.
                    if on_machine.iter().any(|instance| {
                        serde_json::to_value(instance.systemd_machine().unwrap()).ok()
                            != serde_json::to_value(machine).ok()
                    }) {
                        continue;
                    }
                    let mut total = on_machine
                        .iter()
                        .flat_map(|instance| instance.allocations())
                        .collect::<Vec<_>>();
                    total.extend(requirement.clone());
                    let mut not_started = on_machine
                        .iter()
                        .filter(|instance| instance.state == InstanceState::Starting)
                        .flat_map(|instance| instance.allocations())
                        .collect::<Vec<_>>();
                    not_started.extend(requirement.clone());
                    if !resource_fit::fits(&machine.resource_capacity, &total)?
                        || !probe.admits(&not_started, now)
                    {
                        continue;
                    }
                    let Some(port) = (machine.port_start..=machine.port_end).find(|port| {
                        on_machine.iter().all(|instance| {
                            !matches!(
                                instance.location,
                                WorkerLocation::Systemd { port: used, .. } if used == *port
                            )
                        })
                    }) else {
                        continue;
                    };
                    let host = if machine.worker_host.contains(':') {
                        format!("[{}]", machine.worker_host)
                    } else {
                        machine.worker_host.clone()
                    };
                    selected = Some((
                        WorkerLocation::Systemd {
                            machine: machine.clone(),
                            port,
                            program: program.clone(),
                            program_digest: program_digest.clone(),
                        },
                        format!("{scheme}://{host}:{port}"),
                    ));
                    break;
                }
                selected
            }
            DeploymentConfiguration::Kubernetes {
                namespace,
                container_template,
                service_account,
                storage_class,
                worker_port,
                ..
            } => Some((
                WorkerLocation::Kubernetes {
                    namespace: namespace.clone(),
                    container_template: container_template.clone(),
                    service_account: service_account.clone(),
                    storage_class: storage_class.clone(),
                    worker_port: *worker_port,
                },
                format!("{scheme}://{worker_id}.{namespace}.svc:{worker_port}"),
            )),
        };
        if let Some((location, endpoint)) = selected {
            let mut reg = registration.clone();
            reg["worker_id"] = json!(worker_id);
            reg["endpoint"] = json!(endpoint);
            let instance = ManagedWorker {
                worker_id,
                location,
                template: config.worker().clone(),
                registration: reg,
                token: format!(
                    "{}{}",
                    uuid::Uuid::new_v4().simple(),
                    uuid::Uuid::new_v4().simple()
                ),
                state: InstanceState::Starting,
                created_at_ms: now,
                idle_since_ms: None,
                retry_after_ms: now,
                last_error: None,
            };
            tx.execute(
                "INSERT INTO managed_workers VALUES(?,?)",
                params![instance.worker_id, encode(&instance)?],
            )
            .map_err(db_error)?;
            tx.commit().map_err(db_error)?;
            return Ok(Some(instance));
        }
        Ok(None)
    }
    fn update(&mut self, owner: &str, i: &ManagedWorker, now: u64) -> Result<()> {
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        owned(&tx, owner, now)?;
        let old = records(&tx)?
            .into_iter()
            .find(|a| a.worker_id == i.worker_id)
            .ok_or_else(|| ControlError::new("UNKNOWN_MANAGED_WORKER"))?;
        // Identity, program, configuration and resource allocation are immutable.
        let mut expected = old.clone();
        expected.state = i.state;
        expected.idle_since_ms = i.idle_since_ms;
        expected.retry_after_ms = i.retry_after_ms;
        expected.last_error = i.last_error.clone();
        let valid_state = old.state == i.state
            || matches!(
                (old.state, i.state),
                (InstanceState::Starting, InstanceState::Running)
                    | (InstanceState::Running, InstanceState::Starting)
                    | (InstanceState::Draining, InstanceState::Stopping)
                    | (InstanceState::Stopping, InstanceState::Stopped)
            );
        if encode(&expected)? != encode(i)? || !valid_state {
            return Err(ControlError::new("INVALID_INSTANCE_TRANSITION"));
        }
        tx.execute(
            "UPDATE managed_workers SET payload=? WHERE worker_id=?",
            params![encode(i)?, i.worker_id],
        )
        .map_err(db_error)?;
        tx.commit().map_err(db_error)
    }
    fn begin_drain(&mut self, owner: &str, id: &str, min_workers: usize, now: u64) -> Result<bool> {
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(db_error)?;
        owned(&tx, owner, now)?;
        let rows = records(&tx)?;
        let count = rows
            .iter()
            .filter(|i| matches!(i.state, InstanceState::Starting | InstanceState::Running))
            .count();
        let Some(mut i) = rows
            .into_iter()
            .find(|i| i.worker_id == id && i.state == InstanceState::Running)
        else {
            return Ok(false);
        };
        if count <= min_workers {
            return Ok(false);
        }
        let busy: u64 = tx
            .query_row(
                "SELECT count(*) FROM dispatches WHERE worker_id=? AND released_at_ms IS NULL",
                [id],
                |r| r.get(0),
            )
            .map_err(db_error)?;
        if busy > 0 {
            return Ok(false);
        }
        let heartbeat: Option<String> = tx
            .query_row(
                "SELECT heartbeat FROM workers WHERE worker_id=?",
                [id],
                |r| r.get(0),
            )
            .optional()
            .map_err(db_error)?
            .flatten();
        let Some(hb) = heartbeat.and_then(|s| serde_json::from_str::<Value>(&s).ok()) else {
            return Ok(false);
        };
        if hb["available_slots"] != i.registration["capacity"]
            || hb["active_leases"].as_array().is_none_or(|a| !a.is_empty())
        {
            return Ok(false);
        }
        // This update shares the same SQLite transaction boundary as task reserve().
        tx.execute("UPDATE workers SET draining=1 WHERE worker_id=?", [id])
            .map_err(db_error)?;
        i.state = InstanceState::Draining;
        tx.execute(
            "UPDATE managed_workers SET payload=? WHERE worker_id=?",
            params![encode(&i)?, id],
        )
        .map_err(db_error)?;
        tx.commit().map_err(db_error)?;
        Ok(true)
    }
}
