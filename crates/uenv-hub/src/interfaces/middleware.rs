//! HTTP middleware: request IDs, metrics, tracing and per-IP rate limits.

use crate::application::state::AppState;
use crate::interfaces::errors::ApiError;
use crate::interfaces::errors::ApiResult;
use crate::interfaces::errors::REQUEST_ID;
use axum::extract::ConnectInfo;
use axum::extract::State;
use axum::http::HeaderValue;
use axum::http::Request;
use axum::middleware::Next;
use axum::response::Response;
use std::net::{IpAddr, SocketAddr};
use std::time::Instant;

const REQUEST_ID_HEADER: &str = "x-request-id";

/// Generate / propagate a request id, emit metrics and a tracing span, and make
/// the id available to error responses via the `REQUEST_ID` task-local.
pub async fn request_context(mut req: Request<axum::body::Body>, next: Next) -> Response {
    let request_id = req
        .headers()
        .get(REQUEST_ID_HEADER)
        .and_then(|v| v.to_str().ok())
        .map(|s| s.to_string())
        .unwrap_or_else(|| format!("req_{}", uuid::Uuid::new_v4().simple()));

    let method = req.method().clone();
    let path = req
        .extensions()
        .get::<axum::extract::MatchedPath>()
        .map(|m| m.as_str().to_string())
        .unwrap_or_else(|| req.uri().path().to_string());

    req.extensions_mut().insert(request_id.clone());

    let started = Instant::now();
    let span = tracing::info_span!(
        "http_request",
        %request_id,
        method = %method,
        path = %path,
    );
    let _enter = span.enter();

    let rid_for_scope = request_id.clone();
    let mut response = REQUEST_ID
        .scope(rid_for_scope, async move { next.run(req).await })
        .await;

    let status = response.status();
    let elapsed = started.elapsed().as_secs_f64();

    metrics::counter!(
        "uenv_hub_http_requests_total",
        "method" => method.to_string(),
        "path" => path.clone(),
        "status" => status.as_u16().to_string(),
    )
    .increment(1);
    metrics::histogram!(
        "uenv_hub_http_request_duration_seconds",
        "method" => method.to_string(),
        "path" => path,
    )
    .record(elapsed);

    if let Ok(hv) = HeaderValue::from_str(&request_id) {
        response.headers_mut().insert(REQUEST_ID_HEADER, hv);
    }
    response
}

/// Keep request throttling independent of caller credentials.
pub async fn rate_limit(
    State(state): State<AppState>,
    connect_info: Option<ConnectInfo<SocketAddr>>,
    req: Request<axum::body::Body>,
    next: Next,
) -> ApiResult<Response> {
    let key = connect_info
        .map(|ci| {
            client_ip(
                ci.0.ip(),
                req.headers(),
                &state.config.rate_limit.trusted_proxies,
            )
            .to_string()
        })
        .unwrap_or_else(|| "local".into());
    if !state.rate_limiter.check(&key) {
        return Err(ApiError::rate_limited());
    }
    Ok(next.run(req).await)
}

/// Walk from the verified peer towards the client, stopping at the first
/// untrusted hop. Invalid forwarding data falls back to the actual peer.
fn client_ip(peer: IpAddr, headers: &axum::http::HeaderMap, trusted: &[IpAddr]) -> IpAddr {
    if !trusted.contains(&peer) {
        return peer;
    }
    let mut forwarded = Vec::new();
    for header in headers.get_all("x-forwarded-for") {
        let Ok(value) = header.to_str() else {
            return peer;
        };
        for address in value.split(',') {
            let Ok(address) = address.trim().parse::<IpAddr>() else {
                return peer;
            };
            forwarded.push(address);
        }
    }
    let mut address = peer;
    for hop in forwarded.into_iter().rev() {
        if !trusted.contains(&address) {
            break;
        }
        address = hop;
    }
    address
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn forwarded_addresses_require_a_trusted_chain() {
        let peer: IpAddr = "127.0.0.1".parse().unwrap();
        let proxy: IpAddr = "127.0.0.2".parse().unwrap();
        let client: IpAddr = "192.0.2.1".parse().unwrap();
        let mut headers = axum::http::HeaderMap::new();
        assert_eq!(client_ip(peer, &headers, &[peer]), peer);
        headers.insert(
            "x-forwarded-for",
            "198.51.100.9, 192.0.2.1, 127.0.0.2".parse().unwrap(),
        );
        assert_eq!(client_ip(peer, &headers, &[]), peer);
        assert_eq!(client_ip(peer, &headers, &[peer]), proxy);
        assert_eq!(client_ip(peer, &headers, &[peer, proxy]), client);
        headers.insert("x-forwarded-for", "invalid, 192.0.2.1".parse().unwrap());
        assert_eq!(client_ip(peer, &headers, &[peer]), peer);
        headers.insert("x-forwarded-for", "2001:db8::1".parse().unwrap());
        assert_eq!(
            client_ip(peer, &headers, &[peer]),
            "2001:db8::1".parse::<IpAddr>().unwrap()
        );
        headers.append("x-forwarded-for", "127.0.0.2".parse().unwrap());
        assert_eq!(
            client_ip(peer, &headers, &[peer, proxy]),
            "2001:db8::1".parse::<IpAddr>().unwrap()
        );
    }
}
