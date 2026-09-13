//! Origin policy for the unified HTTP API.
/// Build a CORS layer from configuration (`["*"]` => permissive).
pub(crate) fn build_cors(cfg: &crate::config::CorsConfig) -> tower_http::cors::CorsLayer {
    use tower_http::cors::Any;
    use tower_http::cors::CorsLayer;
    if cfg.allow_origins.iter().any(|o| o == "*") {
        CorsLayer::new()
            .allow_origin(Any)
            .allow_methods(Any)
            .allow_headers(Any)
    } else {
        let origins: Vec<_> = cfg
            .allow_origins
            .iter()
            .filter_map(|o| o.parse::<axum::http::HeaderValue>().ok())
            .collect();
        CorsLayer::new()
            .allow_origin(origins)
            .allow_methods(Any)
            .allow_headers(Any)
    }
}

// ---------------------------------------------------------------------------
