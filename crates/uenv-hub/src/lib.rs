//! One Hub service: HTTP, publication transactions and persistence.
pub mod application;
mod bootstrap;
pub mod config;
pub mod domain;
pub mod infrastructure;
pub mod interfaces;
pub use bootstrap::build_unified_state;
pub use domain::error::HubError;
pub use domain::error::Result;
pub use infrastructure::token_repository::SqliteStore;
