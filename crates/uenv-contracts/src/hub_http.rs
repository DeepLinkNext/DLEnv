//! Hub administration and host telemetry DTOs. Package/task contracts come from uenv-contracts.
use serde::Deserialize;
use serde::Serialize;
use serde_json::Value;
use std::collections::BTreeMap;

// ---------------------------------------------------------------------------
// Errors
// ---------------------------------------------------------------------------

/// Stable machine-readable error codes returned by the HTTP API.
///
/// The wire representation is the SCREAMING_SNAKE string (e.g. `NOT_FOUND`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum ErrorCode {
    #[serde(rename = "UNAUTHORIZED")]
    Unauthorized,
    #[serde(rename = "FORBIDDEN")]
    Forbidden,
    #[serde(rename = "NOT_FOUND")]
    NotFound,
    #[serde(rename = "VERSION_ALREADY_EXISTS")]
    VersionAlreadyExists,
    #[serde(rename = "ENV_ALREADY_EXISTS")]
    EnvAlreadyExists,
    #[serde(rename = "INVALID_MANIFEST")]
    InvalidManifest,
    #[serde(rename = "INVALID_VERSION")]
    InvalidVersion,
    #[serde(rename = "INVALID_CONSTRAINT")]
    InvalidConstraint,
    #[serde(rename = "SCHEMA_VALIDATION_FAILED")]
    SchemaValidationFailed,
    #[serde(rename = "RATE_LIMITED")]
    RateLimited,
    #[serde(rename = "CONFLICT")]
    Conflict,
    #[serde(rename = "INTERNAL_ERROR")]
    InternalError,
}

/// Body of a structured error response.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ErrorBody {
    pub code: ErrorCode,
    pub message: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub details: Option<Value>,
}

/// Top-level error envelope used by every non-2xx response.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ErrorResponse {
    pub error: ErrorBody,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub request_id: Option<String>,
}

// ---------------------------------------------------------------------------
// Token identities and administration
/// RBAC role for an API token.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Role {
    Admin,
    Publisher,
    Reader,
}

/// Request body for `POST /api/v1/admin/tokens`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CreateTokenRequest {
    pub name: String,
    #[serde(default)]
    pub owner: Option<String>,
    pub role: Role,
    #[serde(default)]
    pub namespaces: Vec<String>,
    #[serde(default)]
    pub expires_at: Option<i64>,
}

/// Response for token creation. The plaintext token is shown exactly once.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CreateTokenResponse {
    pub id: i64,
    pub name: String,
    pub role: Role,
    pub token: String,
}

/// Information about the authenticated principal (injected by middleware).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TokenInfo {
    pub id: i64,
    pub name: String,
    pub owner: Option<String>,
    pub role: Role,
    pub namespaces: Vec<String>,
}

// ---------------------------------------------------------------------------
// Audit
// ---------------------------------------------------------------------------

/// Audit log entry as returned by the admin API.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AuditEntryDto {
    pub id: i64,
    pub timestamp: i64,
    pub actor: Option<String>,
    pub action: String,
    pub resource_type: String,
    pub resource_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub details: Option<Value>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub source_ip: Option<String>,
}

// ---------------------------------------------------------------------------
// Validation details returned by the Hub error boundary
// ---------------------------------------------------------------------------

/// Severity of a validation issue.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Severity {
    Error,
    Warning,
}

/// A single validation problem with a JSON pointer-ish location.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ValidationIssue {
    pub severity: Severity,
    pub location: String,
    pub message: String,
}

/// Result of validating a manifest / schema locally or server-side.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct ValidationReport {
    pub valid: bool,
    pub issues: Vec<ValidationIssue>,
}

impl ValidationReport {
    pub fn ok() -> Self {
        Self {
            valid: true,
            issues: Vec::new(),
        }
    }

    pub fn error(location: impl Into<String>, message: impl Into<String>) -> Self {
        Self {
            valid: false,
            issues: vec![ValidationIssue {
                severity: Severity::Error,
                location: location.into(),
                message: message.into(),
            }],
        }
    }

    pub fn push_error(&mut self, location: impl Into<String>, message: impl Into<String>) {
        self.valid = false;
        self.issues.push(ValidationIssue {
            severity: Severity::Error,
            location: location.into(),
            message: message.into(),
        });
    }

    pub fn push_warning(&mut self, location: impl Into<String>, message: impl Into<String>) {
        self.issues.push(ValidationIssue {
            severity: Severity::Warning,
            location: location.into(),
            message: message.into(),
        });
    }

    pub fn merge(&mut self, other: ValidationReport) {
        if !other.valid {
            self.valid = false;
        }
        self.issues.extend(other.issues);
    }
}
/// Response for `GET /version`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct VersionInfo {
    pub name: String,
    pub version: String,
    pub git_sha: Option<String>,
}

/// Response for `GET /healthz`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HealthResponse {
    pub status: String,
    pub db: String,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub details: BTreeMap<String, String>,
}
/// Physical footprint of the Hub on its host.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StorageStats {
    pub artifact_dir: String,
    /// `false` when the directory has not been created yet (nothing published).
    pub artifact_dir_exists: bool,
    /// Files actually present under the content-addressed artifact store.
    pub artifact_files: u64,
    /// Bytes present on disk, including unpublished uploads.
    pub artifact_bytes: u64,
    pub database_url: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub database_bytes: Option<u64>,
}

/// Host resource snapshot, collected at request time.
///
/// Every field beyond `os`/`arch`/`cpu_cores` is optional: the values come from
/// Linux `/proc`, and on a non-Linux host (a developer laptop) they are simply
/// absent rather than fabricated.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HostStats {
    pub os: String,
    pub arch: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cpu_cores: Option<u64>,
    /// Whole-host CPU busy percentage sampled over a short window.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cpu_usage_percent: Option<f64>,
    /// 1 / 5 / 15 minute load averages.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub load_average: Option<[f64; 3]>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub memory_total_bytes: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub memory_available_bytes: Option<u64>,
    /// Resident set size of the Hub process itself.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub process_resident_bytes: Option<u64>,
}
