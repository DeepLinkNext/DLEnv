//! Shared infrastructure and protocol validation. No Server or Worker business logic.
pub use uenv_contracts as contracts;
pub use uenv_contracts::ControlError;
pub use uenv_contracts::Result;
pub mod catalog;
pub mod installation;
pub mod lease;
pub mod ports;
#[cfg(target_os = "linux")]
pub mod process;
pub mod references;
pub mod shutdown;
pub mod storage;
pub mod trajectory;
pub mod validation;
