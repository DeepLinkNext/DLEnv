//! Transport identity checks; never consult task metadata for authority.
use sha2::Digest;
use sha2::Sha256;
use tonic::Status;
use tonic::metadata::MetadataMap;

pub fn authenticate(metadata: &MetadataMap, expected: &str) -> Result<(), Status> {
    if expected.len() < 32 {
        return Err(Status::internal("INVALID_SERVER_CREDENTIAL_CONFIGURATION"));
    }
    let token = metadata
        .get("authorization")
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.strip_prefix("Bearer "))
        .ok_or_else(|| Status::unauthenticated("BEARER_TOKEN_REQUIRED"))?;
    let a = Sha256::digest(token.as_bytes());
    let b = Sha256::digest(expected.as_bytes());
    let difference = a
        .iter()
        .zip(b.iter())
        .fold(0u8, |acc, (x, y)| acc | (x ^ y));
    if difference != 0 {
        return Err(Status::unauthenticated("INVALID_BEARER_TOKEN"));
    }
    Ok(())
}
