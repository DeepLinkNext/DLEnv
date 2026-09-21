//! Installation-relative paths shared by service configuration entrypoints.
use std::path::{Path, PathBuf};

pub fn installation_root() -> std::io::Result<Option<PathBuf>> {
    let Some(value) = std::env::var_os("UENV_INSTALL_ROOT") else {
        return Ok(None);
    };
    let root = PathBuf::from(value);
    if !root.is_absolute() {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidInput,
            "UENV_INSTALL_ROOT must be absolute",
        ));
    }
    Ok(Some(root))
}

pub fn resolve(root: &Path, path: &mut PathBuf) {
    if path.is_relative() {
        // Do not collapse '..': configuration may be a generation symlink.
        *path = root.join(&*path);
    }
}

/// All UEnv gRPC callers use the same optional deployment trust root.
pub fn grpc_endpoint(
    uri: String,
) -> Result<tonic::transport::Endpoint, Box<dyn std::error::Error + Send + Sync>> {
    let mut endpoint = tonic::transport::Endpoint::from_shared(uri.clone())?;
    if uri.starts_with("https://") {
        let mut tls = tonic::transport::ClientTlsConfig::new().with_native_roots();
        if let Some(path) = std::env::var_os("UENV_CA_CERT") {
            tls = tls.ca_certificate(tonic::transport::Certificate::from_pem(std::fs::read(
                path,
            )?));
        }
        endpoint = endpoint.tls_config(tls)?;
    }
    Ok(endpoint)
}
