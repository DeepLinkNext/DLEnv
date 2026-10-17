//! Service transport authentication; resource ownership remains in applications.
use serde::Deserialize;
use std::collections::BTreeMap;
use tonic::{Request, Status};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Entry {
    token: String,
    scopes: Vec<String>,
    worker_id: Option<String>,
    #[serde(default)]
    principal_id: Option<String>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Credentials {
    incoming: Vec<Entry>,
    outgoing: BTreeMap<String, String>,
}
fn invalid() -> Status {
    Status::failed_precondition("INVALID_SERVICE_AUTH_FILE")
}
fn load() -> Result<Option<Credentials>, Status> {
    let Some(path) = std::env::var_os("UENV_SERVICE_AUTH_FILE") else {
        return Ok(None);
    };
    let path = std::path::PathBuf::from(path);
    if !path.is_absolute() {
        return Err(invalid());
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if std::fs::metadata(&path)
            .map_err(|_| invalid())?
            .permissions()
            .mode()
            & 0o077
            != 0
        {
            return Err(invalid());
        }
    }
    let value: Credentials = serde_json::from_slice(&std::fs::read(path).map_err(|_| invalid())?)
        .map_err(|_| invalid())?;
    for token in value
        .incoming
        .iter()
        .map(|e| &e.token)
        .chain(value.outgoing.values())
    {
        if token.len() < 32
            || !token
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'_')
        {
            return Err(invalid());
        }
    }
    Ok(Some(value))
}
pub fn validate() -> Result<(), Status> {
    load().map(|_| ())
}
fn equal(a: &str, b: &str) -> bool {
    use sha2::{Digest, Sha256};
    Sha256::digest(a.as_bytes())
        .iter()
        .zip(Sha256::digest(b.as_bytes()))
        .fold(0u8, |v, (a, b)| v | (a ^ b))
        == 0
}
pub fn authorize(header: Option<&str>, scope: &str, worker: Option<&str>) -> Result<(), Status> {
    let _ = principal(header, scope, worker)?;
    Ok(())
}
/// Resolves an authenticated caller identity for application-level ownership
/// checks. Transport scope remains separate from run/episode ACL decisions.
pub fn principal(
    header: Option<&str>,
    scope: &str,
    worker: Option<&str>,
) -> Result<String, Status> {
    let Some(value) = load()? else {
        return Ok("anonymous".to_owned());
    };
    let token = header
        .and_then(|v| v.strip_prefix("Bearer "))
        .ok_or_else(|| Status::unauthenticated("SERVICE_AUTH_REQUIRED"))?;
    let entry = value
        .incoming
        .iter()
        .find(|e| equal(token, &e.token))
        .ok_or_else(|| Status::unauthenticated("INVALID_SERVICE_CREDENTIAL"))?;
    if !entry.scopes.iter().any(|s| s == scope)
        || (scope == "server.control"
            && (entry.worker_id.is_none() || entry.worker_id.as_deref() != worker))
    {
        return Err(Status::permission_denied("SERVICE_SCOPE_DENIED"));
    }
    if let Some(principal) = &entry.principal_id {
        return Ok(principal.clone());
    }
    use sha2::{Digest, Sha256};
    let digest = Sha256::digest(token.as_bytes());
    let encoded = digest
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect::<String>();
    Ok(format!("token:{encoded}"))
}
pub type AuthChannel =
    tonic::service::interceptor::InterceptedService<tonic::transport::Channel, Outgoing>;
#[derive(Clone)]
pub struct Outgoing(pub String);
impl tonic::service::Interceptor for Outgoing {
    fn call(&mut self, mut request: Request<()>) -> Result<Request<()>, Status> {
        if let Some(value) = load()? {
            let uri: tonic::codegen::http::Uri = self.0.parse().map_err(|_| invalid())?;
            if uri.scheme_str() != Some("https")
                && !(uri.scheme_str() == Some("http")
                    && matches!(uri.host(), Some("localhost" | "127.0.0.1" | "[::1]")))
            {
                return Err(Status::failed_precondition("SERVICE_AUTH_REQUIRES_TLS"));
            }
            let token = value
                .outgoing
                .get(self.0.trim_end_matches('/'))
                .ok_or_else(|| {
                    Status::failed_precondition("SERVICE_AUTH_DESTINATION_NOT_CONFIGURED")
                })?;
            request.metadata_mut().insert(
                "authorization",
                format!("Bearer {token}").parse().map_err(|_| invalid())?,
            );
        }
        Ok(request)
    }
}
#[derive(Clone)]
pub struct Incoming(pub &'static str);
impl tonic::service::Interceptor for Incoming {
    fn call(&mut self, mut request: Request<()>) -> Result<Request<()>, Status> {
        let worker = request
            .metadata()
            .get_bin("x-uenv-worker-id-bin")
            .and_then(|v| v.to_bytes().ok())
            .and_then(|v| String::from_utf8(v.to_vec()).ok());
        let principal = principal(
            request
                .metadata()
                .get("authorization")
                .and_then(|v| v.to_str().ok()),
            self.0,
            worker.as_deref(),
        )?;
        request.extensions_mut().insert(principal);
        Ok(request)
    }
}
