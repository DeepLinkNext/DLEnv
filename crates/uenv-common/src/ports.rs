use std::sync::OnceLock;
use std::time::Instant;
use std::time::SystemTime;
use std::time::UNIX_EPOCH;

use serde_json::Value;

use crate::Result;
use crate::contracts::canonical_bytes;

pub trait Clock {
    /// Process-local monotonic milliseconds for enforcing timeouts.
    fn monotonic_ms(&self) -> u64;

    /// UTC Unix milliseconds for persisted timestamps.
    fn unix_time_ms(&self) -> u64;
}

pub trait Cancellation {
    fn is_cancelled(&self) -> bool;
}

#[derive(Clone, Copy, Debug, Default)]
pub struct NeverCancelled;

impl Cancellation for NeverCancelled {
    fn is_cancelled(&self) -> bool {
        false
    }
}

pub static NEVER_CANCELLED: NeverCancelled = NeverCancelled;

#[derive(Clone, Copy, Debug, Default)]
pub struct SystemClock;

impl Clock for SystemClock {
    fn monotonic_ms(&self) -> u64 {
        static ORIGIN: OnceLock<Instant> = OnceLock::new();
        ORIGIN.get_or_init(Instant::now).elapsed().as_millis() as u64
    }

    fn unix_time_ms(&self) -> u64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .expect("system clock must be after Unix epoch")
            .as_millis() as u64
    }
}

/// Internal byte-storage port, not a user extension or a standalone service.
/// Callers own authorization, package metadata, trajectory structure and
/// retention policy. Storage operations keep the existing ArtifactRef wire type.
pub trait FileStore {
    fn put_bytes(&mut self, content: &[u8], media_type: &str) -> Result<Value>;

    fn put_json(&mut self, value: &Value) -> Result<Value> {
        let content = canonical_bytes(value)?;
        self.put_bytes(&content, "application/json")
    }

    fn read(&self, reference: &Value) -> Result<Vec<u8>>;
    fn open_reader(&self, reference: &Value) -> Result<Box<dyn std::io::Read>> {
        Ok(Box::new(std::io::Cursor::new(self.read(reference)?)))
    }
}
