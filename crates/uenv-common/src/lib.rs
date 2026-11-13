//! Shared infrastructure and protocol validation. No Server or Worker business logic.
pub use uenv_contracts as contracts;
pub use uenv_contracts::ControlError;
pub use uenv_contracts::Result;
pub mod catalog;
pub mod catalog_loader;
pub mod configuration;
pub mod lease;
pub mod ports;
pub mod references;
pub mod service_auth;
pub mod storage;
pub mod termination_signal;
#[cfg(any(test, feature = "test-support"))]
pub mod test_support;
pub mod trajectory;
pub mod validation;

pub mod dataset_catalog;

pub mod preparation;

pub mod resource_admission;
