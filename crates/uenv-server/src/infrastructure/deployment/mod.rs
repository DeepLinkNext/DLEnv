//! Worker deployment implementations. Exactly one provisioner is assembled by
//! Server configuration; both realize the same persisted Worker lifecycle.
pub mod kubernetes;
#[cfg(target_os = "linux")]
pub mod systemd_host;
pub mod systemd_provisioner;
