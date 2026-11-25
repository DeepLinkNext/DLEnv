//! REST façade for instance-interaction sessions.
//!
//! This is a thin HTTP adaptation over the same application services the
//! EpisodeService gRPC handlers use: submission (`submit_as`), ownership
//! (`instance_dispatch` / `authorize_episode_owner`), state projections and
//! the Worker proxy in `worker_client`. No submission window, retry, or
//! lifecycle rule is reimplemented here; the module only translates between
//! HTTP/JSON shapes and the existing application calls.
//!
//! The route and body shapes mirror the retired business-side compatibility
//! shell (`local/gateway-http-uenv-compat`): `env_id` is the full UEnv
//! `episode_id`, so the façade keeps no session state of its own.

use crate::application::episode_service::EpisodeApplication;
use crate::config::RestDefaults;
use axum::Router;
use axum::body::{Body, Bytes};
use axum::extract::{DefaultBodyLimit, FromRequest, Path, Query, Request, State};
use axum::http::{HeaderMap, StatusCode, header};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use base64::Engine as _;
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Instant, SystemTime, UNIX_EPOCH};
use uenv_common::ports::{Clock, SystemClock};
use uenv_contracts::ControlError;

#[derive(Clone)]
pub struct RestState {
    application: Arc<EpisodeApplication>,
    public_base_url: Option<String>,
    defaults: RestDefaults,
    auth_required: bool,
}

/// Build the façade router. `auth_required` mirrors the gRPC deployment rule:
/// when a service credential file is configured, anonymous callers are
/// rejected instead of sharing the development-mode `anonymous` principal.
pub fn router(
    application: Arc<EpisodeApplication>,
    settings: &crate::config::RestSettings,
    auth_required: bool,
) -> Router {
    let state = RestState {
        application,
        public_base_url: settings
            .public_base_url
            .as_ref()
            .map(|value| value.trim_end_matches('/').to_owned()),
        defaults: settings.defaults.clone(),
        auth_required,
    };
    Router::new()
        .route("/", get(health))
        .route("/healthz", get(health))
        // TEMPORARY(2026-11-02 对接): platform `wait_ready` calls `_get("/health")`.
        // Absolute "/health" urljoin-resolves to the host root and drops
        // `/instances/{env_id}/`, so these root aliases exist until the platform
        // joins a relative `health` (or equivalent) under `env.url`. Pair with
        // `env_url` userinfo embedding below. Remove with that client fix.
        .route("/health", get(compat_root_health))
        .route("/health/", get(compat_root_health))
        .route("/exec", post(compat_root_exec))
        .route("/exec/", post(compat_root_exec))
        .route("/upload", post(compat_root_upload))
        .route("/upload/", post(compat_root_upload))
        .route("/download", post(compat_root_download))
        .route("/download/", post(compat_root_download))
        .route("/download_dir", post(compat_root_download_dir))
        .route("/download_dir/", post(compat_root_download_dir))
        .route("/envs", post(create_env))
        .route("/envs/", post(create_env))
        .route(
            "/envs/{env_id}",
            get(get_env).delete(delete_env),
        )
        .route(
            "/envs/{env_id}/",
            get(get_env).delete(delete_env),
        )
        .route("/instances/{env_id}/health", get(instance_health))
        .route("/instances/{env_id}/health/", get(instance_health))
        .route("/instances/{env_id}/exec", post(instance_exec))
        .route("/instances/{env_id}/exec/", post(instance_exec))
        .route("/instances/{env_id}/upload", post(instance_upload))
        .route("/instances/{env_id}/upload/", post(instance_upload))
        .route("/instances/{env_id}/download", post(instance_download))
        .route("/instances/{env_id}/download/", post(instance_download))
        .route(
            "/instances/{env_id}/download_dir",
            post(instance_download_dir),
        )
        .route(
            "/instances/{env_id}/download_dir/",
            post(instance_download_dir),
        )
        .route(
            "/instances/{env_id}/operations/{operation_id}",
            get(get_operation),
        )
        .route(
            "/instances/{env_id}/operations/{operation_id}/",
            get(get_operation),
        )
        .fallback(not_found)
        // Capsule toolchain uploads are large base64 JSON bodies; do not apply
        // the historical 2 MiB default. Practical bounds remain on gRPC and
        // local_instance write size ([`INSTANCE_TRANSFER_MAX_BYTES`]).
        .layer(DefaultBodyLimit::disable())
        .with_state(state)
}

struct RestError {
    status: StatusCode,
    message: String,
}

impl RestError {
    fn new(status: StatusCode, message: impl Into<String>) -> Self {
        Self {
            status,
            message: message.into(),
        }
    }
}

impl IntoResponse for RestError {
    fn into_response(self) -> Response {
        (
            self.status,
            axum::Json(json!({"ok": false, "message": self.message})),
        )
            .into_response()
    }
}

type RestResult<T> = Result<T, RestError>;

fn control_error(error: ControlError) -> RestError {
    let code = error.code;
    let status = if code == "INSTANCE_IMAGE_MAPPING_NOT_FOUND" {
        // Must precede the generic *_NOT_FOUND branch (mapping miss is a client
        // content error, not a missing resource).
        StatusCode::UNPROCESSABLE_ENTITY
    } else if code == "EPISODE_NOT_FOUND" || code.ends_with("_NOT_FOUND") {
        StatusCode::NOT_FOUND
    } else if code == "RUN_ACCESS_DENIED" {
        StatusCode::FORBIDDEN
    } else if code == "RUN_OWNER_CONFLICT" {
        StatusCode::CONFLICT
    } else if code == "SUBMISSION_CAPACITY" {
        StatusCode::SERVICE_UNAVAILABLE
    } else if code == "INSTANCE_IMAGE_MAPPING_UNAVAILABLE"
        || code == "INSTANCE_IMAGE_MAP_CATALOG_UNAVAILABLE"
    {
        StatusCode::SERVICE_UNAVAILABLE
    } else if code.starts_with("DATABASE_") {
        StatusCode::INTERNAL_SERVER_ERROR
    } else {
        StatusCode::UNPROCESSABLE_ENTITY
    };
    let message = if code == "INSTANCE_IMAGE_MAPPING_NOT_FOUND" {
        "INSTANCE_IMAGE_MAPPING_NOT_FOUND: image does not exist".to_owned()
    } else {
        code
    };
    RestError::new(status, message)
}

fn status_error(status: tonic::Status) -> RestError {
    let message = status.message().to_owned();
    let http = match status.code() {
        tonic::Code::Unauthenticated => StatusCode::UNAUTHORIZED,
        tonic::Code::PermissionDenied => StatusCode::FORBIDDEN,
        tonic::Code::NotFound => StatusCode::NOT_FOUND,
        tonic::Code::InvalidArgument => StatusCode::UNPROCESSABLE_ENTITY,
        tonic::Code::FailedPrecondition => {
            if message == "INVALID_SERVICE_AUTH_FILE" {
                StatusCode::INTERNAL_SERVER_ERROR
            } else {
                StatusCode::CONFLICT
            }
        }
        tonic::Code::ResourceExhausted => StatusCode::SERVICE_UNAVAILABLE,
        tonic::Code::DeadlineExceeded => StatusCode::GATEWAY_TIMEOUT,
        _ => StatusCode::BAD_GATEWAY,
    };
    RestError::new(http, message)
}

/// Resolve the caller principal exactly like the gRPC interceptor does for
/// the `server.episode` scope, including token-derived identities.
fn principal(state: &RestState, headers: &HeaderMap) -> RestResult<String> {
    let header_value = headers
        .get(header::AUTHORIZATION)
        .and_then(|value| value.to_str().ok());
    let caller =
        uenv_common::service_auth::principal(header_value, "server.episode", None)
            .map_err(status_error)?;
    if state.auth_required && caller == "anonymous" {
        return Err(RestError::new(
            StatusCode::UNAUTHORIZED,
            "INSTANCE_AUTH_REQUIRED",
        ));
    }
    Ok(caller)
}

async fn health() -> impl IntoResponse {
    axum::Json(json!({"ok": true, "service": "uenv-server-rest", "version": "v1"}))
}

async fn not_found() -> impl IntoResponse {
    RestError::new(StatusCode::NOT_FOUND, "not found")
}

/// TEMPORARY(2026-11-02 对接): recover `env_id` from URL userinfo that HTTP
/// clients typically turn into `Authorization: Basic <userinfo>`. Used only by
/// root `/health|/exec|...` aliases. Not a substitute for Bearer service auth.
fn env_id_from_basic_userinfo(headers: &HeaderMap) -> Option<String> {
    let value = headers.get(header::AUTHORIZATION)?.to_str().ok()?;
    let encoded = value.strip_prefix("Basic ")?.trim();
    let decoded = base64::engine::general_purpose::STANDARD
        .decode(encoded)
        .ok()?;
    let text = String::from_utf8(decoded).ok()?;
    let user = text.split_once(':').map(|(u, _)| u).unwrap_or(&text);
    // episode_id / env_id is a standard UUID string.
    if user.len() == 36 && user.chars().filter(|c| *c == '-').count() == 4 {
        Some(user.to_owned())
    } else {
        None
    }
}

fn require_compat_env_id(headers: &HeaderMap) -> RestResult<String> {
    env_id_from_basic_userinfo(headers).ok_or_else(|| {
        RestError::new(StatusCode::NOT_FOUND, "not found")
    })
}

async fn compat_root_health(
    State(state): State<RestState>,
    headers: HeaderMap,
) -> RestResult<Response> {
    if let Some(env_id) = env_id_from_basic_userinfo(&headers) {
        return instance_health(State(state), headers, Path(env_id)).await;
    }
    // Clients that strip userinfo still need wait_ready to observe HTTP 200
    // `ok: true` instead of root 404. Real readiness remains on GET /envs and
    // on `/instances/{env_id}/health` when the path is preserved.
    Ok(axum::Json(json!({"ok": true})).into_response())
}

async fn compat_root_exec(
    State(state): State<RestState>,
    headers: HeaderMap,
    axum::Json(body): axum::Json<Value>,
) -> RestResult<Response> {
    let env_id = require_compat_env_id(&headers)?;
    instance_exec(State(state), headers, Path(env_id), axum::Json(body)).await
}

async fn compat_root_upload(State(state): State<RestState>, request: Request) -> Response {
    match require_compat_env_id(request.headers()) {
        Ok(env_id) => instance_upload(State(state), Path(env_id), request).await,
        Err(error) => error.into_response(),
    }
}

async fn compat_root_download(
    State(state): State<RestState>,
    headers: HeaderMap,
    axum::Json(body): axum::Json<Value>,
) -> RestResult<Response> {
    let env_id = require_compat_env_id(&headers)?;
    instance_download(State(state), headers, Path(env_id), axum::Json(body)).await
}

async fn compat_root_download_dir(
    State(state): State<RestState>,
    headers: HeaderMap,
    axum::Json(body): axum::Json<Value>,
) -> RestResult<Response> {
    let env_id = require_compat_env_id(&headers)?;
    instance_download_dir(State(state), headers, Path(env_id), axum::Json(body)).await
}

fn operation_id(headers: &HeaderMap, kind: &str) -> String {
    headers
        .get("x-uenv-operation-id")
        .or_else(|| headers.get("x-operation-id"))
        .and_then(|value| value.to_str().ok())
        .map(str::trim)
        .filter(|value| !value.is_empty() && value.len() <= 256)
        .map(str::to_owned)
        .unwrap_or_else(|| format!("rest-{kind}-{}", uuid::Uuid::new_v4()))
}

/// Current state of one owned episode: either not dispatched yet, or the
/// Worker-projected `InstanceState` together with its dispatch record.
#[derive(Debug)]
enum Resolved {
    Pending,
    Live {
        dispatch: Value,
        state: Value,
    },
}

async fn resolve_state(
    app: &EpisodeApplication,
    episode_id: &str,
    principal: &str,
) -> RestResult<Resolved> {
    let dispatch = match app.instance_dispatch(episode_id, principal) {
        Ok(dispatch) => dispatch,
        Err(error) if error.code == "INSTANCE_ATTEMPT_NOT_ACTIVE" => {
            return Ok(Resolved::Pending);
        }
        Err(error) => return Err(control_error(error)),
    };
    let attempt_id = dispatch["plan"]["attempt_id"].as_u64().unwrap_or(0);
    let state = app
        .instance_state_projection(episode_id, attempt_id)
        .map_err(control_error)?;
    Ok(Resolved::Live { dispatch, state })
}

/// Map a native UEnv instance state onto the gateway status vocabulary.
fn gateway_status(native: Option<&str>) -> &'static str {
    match native {
        Some("ready") => "ready",
        Some("failed" | "error") => "error",
        Some("closed" | "deleted") => "deleted",
        _ => "pending",
    }
}

fn insert_url_userinfo(base: &str, user: &str) -> String {
    let Some(scheme_end) = base.find("://") else {
        return base.to_owned();
    };
    let scheme = &base[..scheme_end];
    let rest = &base[scheme_end + 3..];
    if rest.contains('@') {
        return base.to_owned();
    }
    format!("{scheme}://{user}@{rest}")
}

fn env_url(state: &RestState, env_id: &str) -> String {
    match &state.public_base_url {
        Some(base) => {
            let base = base.trim_end_matches('/');
            // TEMPORARY(2026-11-02 对接): platform `_get("/health")` uses an
            // absolute path, so urljoin keeps only `https://host/health` and
            // drops `/instances/{env_id}/`. Embedding env_id as URL userinfo
            // survives that join; HTTP clients usually send it as Basic auth
            // username for the root aliases above. `host` stays without
            // userinfo so TCP/address parsers are unaffected. Revert with the
            // root aliases when the platform joins relative paths under env.url.
            let with_user = insert_url_userinfo(base, env_id);
            format!("{with_user}/instances/{env_id}/")
        }
        None => format!("/instances/{env_id}/"),
    }
}

fn public_host(state: &RestState) -> String {
    state
        .public_base_url
        .as_ref()
        .and_then(|base| {
            base.split("://")
                .nth(1)
                .map(|rest| rest.trim_end_matches('/').to_owned())
        })
        .unwrap_or_default()
}

/// The gateway-shaped environment body. Fields that cannot be derived from
/// Server-owned records stay `null` instead of being invented.
fn env_body(
    state: &RestState,
    env_id: &str,
    run_id: Option<&str>,
    run_spec: Option<&Value>,
    status: &str,
    native_state: Option<&Value>,
    created_at_ms: Option<u64>,
) -> Value {
    let instance = run_spec.and_then(|run| run.get("instance"));
    let ttl_seconds = instance
        .and_then(|value| value.get("ttl_seconds"))
        .and_then(Value::as_u64);
    let url = env_url(state, env_id);
    let host = public_host(state);
    json!({
        "env_id": env_id,
        "image": instance.and_then(|value| value.get("image")).cloned().unwrap_or(Value::Null),
        "namespace": "uenv",
        "knative_service_name": format!("sbx-{env_id}"),
        "host": host,
        "url": url,
        "pod_name": format!("sbx-{env_id}"),
        "pod_uid": Value::Null,
        "pod_ip": Value::Null,
        "node_name": Value::Null,
        "container_port": 18000,
        "user": instance.and_then(|value| value.get("user")).cloned().unwrap_or(Value::Null),
        "status": status,
        "created_at": created_at_ms.map(|ms| ms as f64 / 1000.0),
        "expires_at": match (created_at_ms, ttl_seconds) {
            (Some(ms), Some(ttl)) => json!((ms as f64) / 1000.0 + ttl as f64),
            _ => Value::Null,
        },
        "message": if status == "ready" { Value::Null } else { json!("creation accepted by uenv-server") },
        "cluster_name": instance.and_then(|value| value.get("cluster_name")).cloned().unwrap_or(Value::Null),
        "provider_resource_id": env_id,
        "provider_parent_id": run_id,
        "project": instance.and_then(|value| value.get("project")).cloned().unwrap_or(Value::Null),
        "uenv_episode_id": env_id,
        "uenv_run_id": run_id,
        "uenv_state": native_state.cloned().unwrap_or(Value::Null),
    })
}

/// Owned episode context (run identity and spec) for response bodies.
struct EpisodeContext {
    run_id: String,
    run_spec: Value,
}

fn episode_context(
    app: &EpisodeApplication,
    episode_id: &str,
    principal: &str,
) -> RestResult<EpisodeContext> {
    app.authorize_episode_owner(episode_id, principal)
        .map_err(control_error)?;
    let run_id = app.episode_run_id(episode_id).map_err(control_error)?;
    let run_spec = app.stored_run_spec(&run_id).map_err(control_error)?;
    Ok(EpisodeContext { run_id, run_spec })
}

/// Acceptance time derivable from the sealed plan: `deadline - total_timeout`.
fn created_at_ms(dispatch: &Value) -> Option<u64> {
    let deadline = dispatch["plan"]["deadline_at_ms"].as_u64()?;
    let total = dispatch["plan"]["limits"]["total_timeout_ms"].as_u64()?;
    deadline.checked_sub(total)
}

async fn create_env(
    State(state): State<RestState>,
    headers: HeaderMap,
    Query(query): Query<HashMap<String, String>>,
    axum::Json(body): axum::Json<Value>,
) -> RestResult<Response> {
    let caller = principal(&state, &headers)?;
    if !body.is_object() {
        return Err(RestError::new(
            StatusCode::UNPROCESSABLE_ENTITY,
            "create body must be a JSON object",
        ));
    }
    let mut run_spec = if let Some(run) = body.get("run_spec") {
        let run = run.clone();
        if run["execution_kind"] != "instance_interaction" {
            return Err(RestError::new(
                StatusCode::UNPROCESSABLE_ENTITY,
                "REST façade only serves instance_interaction runs",
            ));
        }
        run
    } else if body.get("execution_kind").and_then(Value::as_str) == Some("instance_interaction") {
        body.clone()
    } else {
        gateway_create_to_run(&body, &state.defaults).map_err(|message| {
            RestError::new(StatusCode::UNPROCESSABLE_ENTITY, message)
        })?
    };
    apply_instance_network_policy(&mut run_spec).map_err(|message| {
        RestError::new(StatusCode::UNPROCESSABLE_ENTITY, message)
    })?;
    let episode_id = body
        .get("episode_id")
        .and_then(Value::as_str)
        .map(str::to_owned)
        .unwrap_or_else(|| uuid::Uuid::new_v4().to_string());
    let batch_id = uuid::Uuid::new_v4().to_string();
    let batch = json!({
        "run_spec": run_spec.clone(),
        "batch_id": batch_id,
        "episodes": [{
            "request_id": uuid::Uuid::new_v4().to_string(),
            "episode_id": episode_id,
            "batch_id": batch_id,
            "sample_index": 0,
            "seed": body.get("seed").and_then(Value::as_u64).unwrap_or(0),
        }],
    });
    static SUBMISSIONS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(8);
    let permit = SUBMISSIONS.try_acquire().map_err(|_| {
        RestError::new(StatusCode::SERVICE_UNAVAILABLE, "SUBMISSION_CAPACITY")
    })?;
    let app = state.application.clone();
    let accepted_at = SystemClock.unix_time_ms();
    let submit_caller = caller.clone();
    let receipt = tokio::task::spawn_blocking(move || {
        let _permit = permit;
        app.submit_as(&batch, accepted_at, &submit_caller)
    })
    .await
    .map_err(|_| RestError::new(StatusCode::INTERNAL_SERVER_ERROR, "SUBMISSION_TASK_FAILED"))?
    .map_err(control_error)?;
    let env_id = receipt["episode_ids"][0]
        .as_str()
        .ok_or_else(|| {
            RestError::new(StatusCode::INTERNAL_SERVER_ERROR, "SUBMISSION_RECEIPT_INVALID")
        })?
        .to_owned();
    let run_id = run_spec["run_id"].as_str().map(str::to_owned);
    let wait_seconds = query
        .get("wait_ready_seconds")
        .and_then(|value| value.parse::<u64>().ok())
        .unwrap_or(0)
        .min(120);
    let mut status = "pending";
    let mut native_state = None;
    if wait_seconds > 0 {
        let deadline =
            tokio::time::Instant::now() + std::time::Duration::from_secs(wait_seconds);
        loop {
            match resolve_state(&state.application, &env_id, &caller).await {
                Ok(Resolved::Live { state: live, .. }) => {
                    status = gateway_status(live["state"].as_str());
                    native_state = Some(live);
                    if matches!(status, "ready" | "error" | "deleted") {
                        break;
                    }
                }
                Ok(Resolved::Pending) => {}
                Err(_) => {}
            }
            if tokio::time::Instant::now() >= deadline {
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(500)).await;
        }
    }
    Ok(axum::Json(json!({
        "ok": true,
        "env": env_body(
            &state,
            &env_id,
            run_id.as_deref(),
            Some(&run_spec),
            status,
            native_state.as_ref(),
            Some(accepted_at),
        ),
    }))
    .into_response())
}

async fn get_env(
    State(state): State<RestState>,
    headers: HeaderMap,
    Path(env_id): Path<String>,
) -> RestResult<Response> {
    let caller = principal(&state, &headers)?;
    let app = state.application.clone();
    let episode = env_id.clone();
    let principal_name = caller.clone();
    let context = tokio::task::spawn_blocking(move || {
        episode_context(&app, &episode, &principal_name)
    })
    .await
    .map_err(|_| RestError::new(StatusCode::INTERNAL_SERVER_ERROR, "STATE_TASK_FAILED"))??;
    // UEnv is the ubox/provider backend behind env-gateway. The gateway provider
    // client requires `{ok, env}` on GET (error text: "ubox get response missing
    // env"); create already uses the same envelope. The sandbox guide's flat GET
    // body is what gateway exposes to end clients, not the provider wire shape.
    match resolve_state(&state.application, &env_id, &caller).await? {
        Resolved::Pending => Ok(axum::Json(json!({
            "ok": true,
            "env": env_body(
                &state,
                &env_id,
                Some(&context.run_id),
                Some(&context.run_spec),
                "pending",
                None,
                None,
            ),
        }))
        .into_response()),
        Resolved::Live { dispatch, state: live } => {
            let status = gateway_status(live["state"].as_str());
            Ok(axum::Json(json!({
                "ok": true,
                "env": env_body(
                    &state,
                    &env_id,
                    Some(&context.run_id),
                    Some(&context.run_spec),
                    status,
                    Some(&live),
                    created_at_ms(&dispatch),
                ),
            }))
            .into_response())
        }
    }
}

async fn delete_env(
    State(state): State<RestState>,
    headers: HeaderMap,
    Path(env_id): Path<String>,
) -> RestResult<Response> {
    let caller = principal(&state, &headers)?;
    // Ownership (and existence) are decided by the same check as gRPC.
    let app = state.application.clone();
    let episode = env_id.clone();
    let principal_name = caller.clone();
    tokio::task::spawn_blocking(move || {
        app.authorize_episode_owner(&episode, &principal_name)
    })
    .await
    .map_err(|_| RestError::new(StatusCode::INTERNAL_SERVER_ERROR, "STATE_TASK_FAILED"))?
    .map_err(control_error)?;
    let deleted = axum::Json(
        json!({"ok": true, "env_id": env_id, "deleted": true, "message": "deleted"}),
    )
    .into_response();
    let dispatch = match state.application.instance_dispatch(&env_id, &caller) {
        Ok(dispatch) => dispatch,
        Err(error) if error.code == "INSTANCE_ATTEMPT_NOT_ACTIVE" => {
            // Nothing is live yet: deleting a queued instance is the same
            // cancellation the gRPC CancelEpisode path records (ownership
            // was authorized above), so it can never dispatch afterwards.
            cancel_episode(&state, &env_id).await?;
            return Ok(deleted);
        }
        Err(error) => return Err(control_error(error)),
    };
    let endpoint = dispatch["worker"]["endpoint"]
        .as_str()
        .ok_or_else(|| {
            RestError::new(StatusCode::FAILED_DEPENDENCY, "WORKER_ENDPOINT_MISSING")
        })?
        .to_owned();
    let mut forwarded = json!({"episode_id": env_id});
    forwarded["attempt_id"] = dispatch["plan"]["attempt_id"].clone();
    forwarded["lease"] = dispatch["lease"].clone();
    match crate::infrastructure::worker_client::close_instance(
        &endpoint,
        &forwarded,
        &state.application.schema,
    )
    .await
    {
        Ok(()) => Ok(deleted),
        // The Worker never opened this instance (for example its gateway
        // open is still failing): there is nothing to close remotely, so
        // deleting falls back to the same recorded cancellation.
        Err(status) if status.message() == "INSTANCE_ATTEMPT_NOT_ACTIVE" => {
            cancel_episode(&state, &env_id).await?;
            Ok(deleted)
        }
        Err(status) => Err(status_error(status)),
    }
}

/// Record the standard episode cancellation for a REST delete that has no
/// live instance to close. Ownership was authorized by the caller.
async fn cancel_episode(state: &RestState, env_id: &str) -> RestResult<()> {
    let app = state.application.clone();
    let episode = env_id.to_owned();
    tokio::task::spawn_blocking(move || {
        app.cancel(
            &json!({
                "request_id": uuid::Uuid::new_v4().to_string(),
                "episode_id": episode,
                "reason": "deleted via REST",
            }),
            SystemClock.unix_time_ms(),
        )
    })
    .await
    .map_err(|_| RestError::new(StatusCode::INTERNAL_SERVER_ERROR, "CANCELLATION_TASK_FAILED"))?
    .map_err(control_error)
}

/// Resolve state and require `ready` before interacting, like the shell did.
async fn ready_dispatch(
    state: &RestState,
    env_id: &str,
    caller: &str,
) -> RestResult<Value> {
    match resolve_state(&state.application, env_id, caller).await? {
        Resolved::Pending => Err(RestError::new(
            StatusCode::CONFLICT,
            "INSTANCE_NOT_READY:pending",
        )),
        Resolved::Live { dispatch, state: live } => {
            let status = gateway_status(live["state"].as_str());
            if status != "ready" {
                return Err(RestError::new(
                    StatusCode::CONFLICT,
                    format!("INSTANCE_NOT_READY:{status}"),
                ));
            }
            Ok(dispatch)
        }
    }
}

async fn interact(
    state: RestState,
    headers: HeaderMap,
    env_id: String,
    kind: &'static str,
    payload: Value,
) -> RestResult<Response> {
    let caller = principal(&state, &headers)?;
    let op = operation_id(&headers, kind);
    let dispatch = ready_dispatch(&state, &env_id, &caller).await?;
    let endpoint = dispatch["worker"]["endpoint"]
        .as_str()
        .ok_or_else(|| {
            RestError::new(StatusCode::FAILED_DEPENDENCY, "WORKER_ENDPOINT_MISSING")
        })?
        .to_owned();
    let mut forwarded = json!({
        "episode_id": env_id.clone(),
        "operation_id": op,
        "kind": kind,
        "payload": payload,
    });
    forwarded["attempt_id"] = dispatch["plan"]["attempt_id"].clone();
    forwarded["lease"] = dispatch["lease"].clone();
    // Capsule inject alternates upload + exec(dd); time the full Server→Worker
    // round trip so inter-chunk stalls can be attributed without client logs.
    let summary = instance_op_summary(kind, &payload);
    let started = std::time::Instant::now();
    let response = crate::infrastructure::worker_client::proxy_instance(
        &endpoint,
        &forwarded,
        &dispatch["plan"],
        &state.application.schema,
    )
    .await;
    let elapsed_ms = started.elapsed().as_millis();
    match &response {
        Ok(value) => eprintln!(
            "REST instance op env_id={env_id} kind={kind} operation_id={op} state={} elapsed_ms={elapsed_ms} {summary}",
            value["state"].as_str().unwrap_or("unknown"),
        ),
        Err(error) => eprintln!(
            "REST instance op env_id={env_id} kind={kind} operation_id={op} state=error elapsed_ms={elapsed_ms} error={} {summary}",
            error.message()
        ),
    }
    let response = response.map_err(status_error)?;
    let operation = response["operation_id"]
        .as_str()
        .unwrap_or(&op)
        .to_owned();
    match response["state"].as_str() {
        Some("completed") => {
            let payload = response.get("payload").cloned().unwrap_or(Value::Null);
            Ok(axum::Json(complete_payload(payload, &operation, kind)).into_response())
        }
        Some("known_error") => Ok(axum::Json(json!({
            "ok": false,
            "operation_id": operation,
            "state": "known_error",
            "message": response["error"].as_str().unwrap_or("INSTANCE_OPERATION_FAILED"),
        }))
        .into_response()),
        _ => Err(RestError::new(
            StatusCode::BAD_GATEWAY,
            format!(
                "INSTANCE_OPERATION_UNKNOWN:{operation}:{}",
                response["error"].as_str().unwrap_or_default()
            ),
        )),
    }
}

fn truncate_log(text: &str, max: usize) -> String {
    if text.chars().count() <= max {
        text.to_owned()
    } else {
        let cut: String = text.chars().take(max).collect();
        format!("{cut}…")
    }
}

fn instance_op_summary(kind: &str, payload: &Value) -> String {
    match kind {
        "exec" => {
            let command = payload
                .get("command")
                .and_then(Value::as_str)
                .map(|value| value.to_owned())
                .or_else(|| {
                    payload.get("argv").and_then(Value::as_array).map(|argv| {
                        argv.iter()
                            .filter_map(Value::as_str)
                            .collect::<Vec<_>>()
                            .join(" ")
                    })
                })
                .unwrap_or_default();
            let dd = command.split_whitespace().any(|token| token == "dd")
                || command.contains("|dd")
                || command.contains("dd ");
            format!(
                "dd_like={} command={}",
                dd,
                truncate_log(&command.replace('\n', "\\n"), 240)
            )
        }
        "upload" => {
            let path = payload
                .get("target_path")
                .and_then(Value::as_str)
                .unwrap_or("");
            let chars = payload
                .get("content_b64")
                .or_else(|| payload.get("content"))
                .and_then(Value::as_str)
                .map(str::len)
                .unwrap_or(0);
            format!("target_path={path} content_chars={chars}")
        }
        _ => String::new(),
    }
}

fn complete_payload(payload: Value, operation: &str, kind: &str) -> Value {
    match payload {
        Value::Object(mut map) => {
            if matches!(kind, "download" | "download_dir")
                && !map.contains_key("content_b64")
                && let Some(content) = map.get("content").cloned()
            {
                map.insert("content_b64".to_owned(), content);
            }
            map.entry("operation_id".to_owned())
                .or_insert_with(|| json!(operation));
            Value::Object(map)
        }
        other => json!({"ok": true, "operation_id": operation, "result": other}),
    }
}

fn json_body(body: &Value) -> RestResult<&Map<String, Value>> {
    body.as_object().ok_or_else(|| {
        RestError::new(
            StatusCode::UNPROCESSABLE_ENTITY,
            "JSON body must be an object",
        )
    })
}

async fn instance_health(
    State(state): State<RestState>,
    headers: HeaderMap,
    Path(env_id): Path<String>,
) -> RestResult<Response> {
    interact(state, headers, env_id, "health", json!({})).await
}

async fn instance_exec(
    State(state): State<RestState>,
    headers: HeaderMap,
    Path(env_id): Path<String>,
    axum::Json(body): axum::Json<Value>,
) -> RestResult<Response> {
    let object = json_body(&body)?;
    if !object.contains_key("command") && !object.contains_key("argv") {
        return Err(RestError::new(
            StatusCode::UNPROCESSABLE_ENTITY,
            "exec requires command or argv",
        ));
    }
    interact(state, headers, env_id, "exec", body).await
}

async fn instance_upload(
    State(state): State<RestState>,
    Path(env_id): Path<String>,
    request: Request,
) -> Response {
    let headers = request.headers().clone();
    match read_upload_body(request, &env_id).await {
        Ok(body) => handle_upload(state, headers, env_id, body)
            .await
            .into_response(),
        Err(response) => response,
    }
}

async fn read_upload_body(request: Request, env_id: &str) -> Result<Value, Response> {
    let (parts, stream) = request.into_parts();
    let log_header = |name| {
        parts
            .headers
            .get(name)
            .and_then(|value| value.to_str().ok())
            .filter(|value| value.len() <= 256)
            .unwrap_or("-")
    };
    let request_id = parts
        .headers
        .get("x-uenv-request-id")
        .and_then(|value| value.to_str().ok())
        .filter(|value| !value.is_empty() && value.len() <= 256)
        .map(str::to_owned)
        .unwrap_or_else(|| uuid::Uuid::new_v4().to_string());
    let operation_id = log_header("x-operation-id").to_owned();
    let content_length = log_header("content-length").to_owned();
    let started = Instant::now();
    eprintln!(
        "REST upload_body_start request_id={request_id} env_id={env_id} operation_id={operation_id} content_length={content_length}"
    );

    let bytes = match Bytes::from_request(Request::from_parts(parts.clone(), stream), &()).await {
        Ok(bytes) => bytes,
        Err(error) => {
            let body_read_ms = started.elapsed().as_millis();
            eprintln!(
                "REST upload_body_end request_id={request_id} env_id={env_id} operation_id={operation_id} state=error phase=body_read elapsed_ms={body_read_ms} body_read_ms={body_read_ms} json_parse_ms=0 bytes_read=0 content_length={content_length} error={}",
                error.status()
            );
            return Err(error.into_response());
        }
    };
    let body_read_ms = started.elapsed().as_millis();
    let bytes_read = bytes.len();
    let parse_started = Instant::now();
    // Keep the standard JSON content type checks and rejection responses.
    let body =
        axum::Json::<Value>::from_request(Request::from_parts(parts, Body::from(bytes)), &()).await;
    let json_parse_ms = parse_started.elapsed().as_millis();
    let elapsed_ms = started.elapsed().as_millis();
    let details = format!(
        "elapsed_ms={elapsed_ms} body_read_ms={body_read_ms} json_parse_ms={json_parse_ms} bytes_read={bytes_read} content_length={content_length}"
    );
    match body {
        Ok(axum::Json(body)) => {
            eprintln!(
                "REST upload_body_end request_id={request_id} env_id={env_id} operation_id={operation_id} state=completed {details}"
            );
            Ok(body)
        }
        Err(error) => {
            eprintln!(
                "REST upload_body_end request_id={request_id} env_id={env_id} operation_id={operation_id} state=error phase=json_parse {details} error={}",
                error.status()
            );
            Err(error.into_response())
        }
    }
}

async fn handle_upload(
    state: RestState,
    headers: HeaderMap,
    env_id: String,
    body: Value,
) -> RestResult<Response> {
    // Inspect the inbound upload before any Worker / local_instance work so
    // Capsule empty-body failures are visible at the REST edge.
    let inspection = inspect_upload_request(&env_id, &body);
    eprintln!(
        "REST upload inspect env_id={} target_path={:?} content_field={} content_chars={} decoded_bytes={} decoded_sha256={} empty={} dump={}",
        env_id,
        inspection.target_path,
        inspection.content_field,
        inspection.content_chars,
        inspection
            .decoded_bytes
            .map(|n| n.to_string())
            .unwrap_or_else(|| "n/a".to_owned()),
        inspection.decoded_sha256.as_deref().unwrap_or("n/a"),
        inspection.empty_payload,
        inspection.dump_path.display()
    );

    let object = json_body(&body)?;
    let path = object
        .get("target_path")
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
        .ok_or_else(|| {
            RestError::new(StatusCode::UNPROCESSABLE_ENTITY, "target_path is required")
        })?;
    let content = object
        .get("content")
        .or_else(|| object.get("content_b64"))
        .and_then(Value::as_str)
        .ok_or_else(|| {
            RestError::new(
                StatusCode::UNPROCESSABLE_ENTITY,
                "content or content_b64 is required",
            )
        })?;
    let payload = json!({
        "target_path": path,
        "content": content,
        "content_b64": content,
    });
    interact(state, headers, env_id, "upload", payload).await
}

#[derive(Debug)]
struct UploadInspection {
    target_path: Option<String>,
    content_field: &'static str,
    content_chars: usize,
    decoded_bytes: Option<usize>,
    decoded_sha256: Option<String>,
    empty_payload: bool,
    dump_path: PathBuf,
}

fn upload_inspect_dir() -> PathBuf {
    std::env::var_os("UENV_UPLOAD_INSPECT_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("/tmp/uenv-upload-inspect"))
}

/// Persist the full upload JSON (and decoded bytes when possible) before the
/// request is forwarded into the instance-interaction framework.
fn inspect_upload_request(env_id: &str, body: &Value) -> UploadInspection {
    let object = body.as_object();
    let target_path = object
        .and_then(|map| map.get("target_path"))
        .and_then(Value::as_str)
        .map(str::to_owned);
    let (content_field, content) = match object {
        Some(map) if map.get("content_b64").and_then(Value::as_str).is_some() => (
            "content_b64",
            map.get("content_b64").and_then(Value::as_str),
        ),
        Some(map) if map.get("content").and_then(Value::as_str).is_some() => {
            ("content", map.get("content").and_then(Value::as_str))
        }
        _ => ("missing", None),
    };
    let content_chars = content.map(str::len).unwrap_or(0);
    let decoded = content.and_then(|encoded| {
        base64::engine::general_purpose::STANDARD
            .decode(encoded.trim())
            .ok()
    });
    let decoded_bytes = decoded.as_ref().map(Vec::len);
    let decoded_sha256 = decoded.as_ref().map(|bytes| {
        let digest = Sha256::digest(bytes);
        digest.iter().map(|b| format!("{b:02x}")).collect::<String>()
    });
    let empty_payload = content_chars == 0 || decoded_bytes == Some(0);

    let stamp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0);
    let safe_env: String = env_id
        .chars()
        .map(|c| if c.is_ascii_alphanumeric() || c == '-' { c } else { '_' })
        .collect();
    let dir = upload_inspect_dir();
    let _ = std::fs::create_dir_all(&dir);
    let dump_path = dir.join(format!("{stamp}-{safe_env}-upload-request.json"));
    if let Ok(text) = serde_json::to_string_pretty(body) {
        let _ = std::fs::write(&dump_path, text.as_bytes());
    }
    if let Some(bytes) = decoded.as_ref() {
        let bin_path = dir.join(format!("{stamp}-{safe_env}-upload-decoded.bin"));
        let _ = std::fs::write(bin_path, bytes);
    }

    UploadInspection {
        target_path,
        content_field,
        content_chars,
        decoded_bytes,
        decoded_sha256,
        empty_payload,
        dump_path,
    }
}

async fn instance_download(
    State(state): State<RestState>,
    headers: HeaderMap,
    Path(env_id): Path<String>,
    axum::Json(body): axum::Json<Value>,
) -> RestResult<Response> {
    let object = json_body(&body)?;
    let path = object
        .get("source_path")
        .or_else(|| object.get("path"))
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
        .ok_or_else(|| {
            RestError::new(StatusCode::UNPROCESSABLE_ENTITY, "source_path is required")
        })?;
    interact(state, headers, env_id, "download", json!({"source_path": path})).await
}

async fn instance_download_dir(
    State(state): State<RestState>,
    headers: HeaderMap,
    Path(env_id): Path<String>,
    axum::Json(body): axum::Json<Value>,
) -> RestResult<Response> {
    let object = json_body(&body)?;
    let path = object
        .get("source_dir")
        .or_else(|| object.get("path"))
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
        .ok_or_else(|| {
            RestError::new(
                StatusCode::UNPROCESSABLE_ENTITY,
                "source_dir or path is required",
            )
        })?;
    interact(
        state,
        headers,
        env_id,
        "download_dir",
        json!({"path": path, "source_dir": path}),
    )
    .await
}

async fn get_operation(
    State(state): State<RestState>,
    headers: HeaderMap,
    Path((env_id, operation_id)): Path<(String, String)>,
) -> RestResult<Response> {
    let caller = principal(&state, &headers)?;
    let app = state.application.clone();
    let dispatch = match app.instance_dispatch(&env_id, &caller) {
        Ok(dispatch) => dispatch,
        Err(error) if error.code == "INSTANCE_ATTEMPT_NOT_ACTIVE" => {
            return Err(RestError::new(
                StatusCode::NOT_FOUND,
                "INSTANCE_OPERATION_NOT_FOUND",
            ));
        }
        Err(error) => return Err(control_error(error)),
    };
    let attempt_id = dispatch["plan"]["attempt_id"].as_u64().unwrap_or(0);
    if let Some(operation) = app
        .instance_operation_projection(&env_id, attempt_id, &operation_id)
        .map_err(control_error)?
    {
        return Ok(axum::Json(operation).into_response());
    }
    let endpoint = dispatch["worker"]["endpoint"]
        .as_str()
        .or_else(|| dispatch["worker_endpoint"].as_str())
        .ok_or_else(|| {
            RestError::new(StatusCode::FAILED_DEPENDENCY, "WORKER_ENDPOINT_MISSING")
        })?
        .to_owned();
    let request = json!({
        "episode_id": env_id,
        "attempt_id": dispatch["plan"]["attempt_id"],
        "operation_id": operation_id,
    });
    let operation =
        crate::infrastructure::worker_client::instance_operation(&endpoint, &request, &app.schema)
            .await
            .map_err(status_error)?;
    Ok(axum::Json(operation).into_response())
}

/// Load the deployment certificate as a rustls server config for the REST
/// listener (the same PEM pair the gRPC listener uses).
pub fn tls_server_config(
    certificate: &std::path::Path,
    private_key: &std::path::Path,
) -> Result<Arc<rustls::ServerConfig>, Box<dyn std::error::Error>> {
    use std::io::BufReader;
    let certificates = rustls_pemfile::certs(&mut BufReader::new(std::fs::File::open(
        certificate,
    )?))
    .collect::<Result<Vec<_>, _>>()?;
    let key = rustls_pemfile::private_key(&mut BufReader::new(std::fs::File::open(
        private_key,
    )?))?
    .ok_or("REST_TLS_PRIVATE_KEY_MISSING")?;
    let config = rustls::ServerConfig::builder_with_provider(Arc::new(
        rustls::crypto::ring::default_provider(),
    ))
    .with_safe_default_protocol_versions()?
    .with_no_client_auth()
    .with_single_cert(certificates, key)?;
    Ok(Arc::new(config))
}

/// Serve the façade on an already-bound listener until `shutdown` flips.
/// Plain mode uses axum's graceful serve; TLS mode terminates rustls per
/// connection and hands the stream to hyper's HTTP/1.1+HTTP/2 auto server.
pub async fn serve(
    listener: tokio::net::TcpListener,
    router: Router,
    tls_config: Option<Arc<rustls::ServerConfig>>,
    mut shutdown: tokio::sync::watch::Receiver<bool>,
) -> std::io::Result<()> {
    match tls_config {
        None => {
            axum::serve(listener, router)
                .with_graceful_shutdown(async move {
                    let _ = shutdown.changed().await;
                })
                .await
        }
        Some(config) => {
            let acceptor = tokio_rustls::TlsAcceptor::from(config);
            loop {
                tokio::select! {
                    _ = shutdown.changed() => break,
                    accepted = listener.accept() => {
                        let (stream, _) = accepted?;
                        let acceptor = acceptor.clone();
                        let router = router.clone();
                        tokio::spawn(async move {
                            if let Ok(stream) = acceptor.accept(stream).await {
                                let service =
                                    hyper_util::service::TowerToHyperService::new(router);
                                let _ = hyper_util::server::conn::auto::Builder::new(
                                    hyper_util::rt::TokioExecutor::new(),
                                )
                                .serve_connection(
                                    hyper_util::rt::TokioIo::new(stream),
                                    service,
                                )
                                .await;
                            }
                        });
                    }
                }
            }
            Ok(())
        }
    }
}

/// Canonical REST / instance_interaction network policies accepted by
/// `local_instance` (`restricted` | `internet`). External gateway vocabulary
/// (`public` / `open`) is normalized here so sealed plans never carry aliases.
fn normalize_instance_network_policy(raw: &str) -> Result<&'static str, String> {
    match raw.trim() {
        "restricted" => Ok("restricted"),
        "internet" | "public" | "open" => Ok("internet"),
        other => Err(format!(
            "network_policy must be restricted or internet (aliases: public, open); got {other}"
        )),
    }
}

fn apply_instance_network_policy(run_spec: &mut Value) -> Result<(), String> {
    let Some(policy) = run_spec
        .pointer("/instance/network_policy")
        .and_then(Value::as_str)
        .map(str::to_owned)
    else {
        return Ok(());
    };
    let canonical = normalize_instance_network_policy(&policy)?;
    if let Some(instance) = run_spec.get_mut("instance") {
        instance["network_policy"] = json!(canonical);
    }
    Ok(())
}

/// Port of the shell's gateway-shape create mapping. Defaults come from the
/// Server deployment (`rest.defaults`), never from per-process shell state.
fn gateway_create_to_run(body: &Value, defaults: &RestDefaults) -> Result<Value, String> {
    let object = body
        .as_object()
        .ok_or_else(|| "create body must be a JSON object".to_owned())?;
    let required_text = |value: Option<&Value>, message: &str| -> Result<String, String> {
        value
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|value| !value.is_empty())
            .map(str::to_owned)
            .ok_or_else(|| message.to_owned())
    };
    let image = required_text(
        object.get("env").or_else(|| object.get("image")),
        "env is required",
    )?;
    let user = required_text(object.get("user"), "user is required")?;
    let cluster_name = required_text(object.get("cluster_name"), "cluster_name is required")?;
    let ttl_seconds = object
        .get("ttl_seconds")
        .and_then(Value::as_i64)
        .ok_or_else(|| "ttl_seconds must be an integer".to_owned())?;
    if !(60..=86400).contains(&ttl_seconds) {
        return Err("ttl_seconds out of range".to_owned());
    }
    let mut extra = match object.get("extra_params") {
        None | Some(Value::Null) => Map::new(),
        Some(Value::Object(map)) => map.clone(),
        Some(_) => return Err("extra_params must be an object".to_owned()),
    };
    let project = object
        .get("project")
        .and_then(Value::as_str)
        .map(str::to_owned)
        .or_else(|| extra.remove("project").and_then(|v| v.as_str().map(str::to_owned)))
        .or_else(|| defaults.project.clone())
        .filter(|value| !value.trim().is_empty())
        .ok_or_else(|| {
            "project is required (body.project or rest.defaults.project)".to_owned()
        })?;
    let credential_ref = object
        .get("credential_ref")
        .and_then(Value::as_str)
        .map(str::to_owned)
        .or_else(|| defaults.credential_ref.clone())
        .filter(|value| !value.trim().is_empty())
        .ok_or_else(|| {
            "credential_ref is required (body.credential_ref or rest.defaults.credential_ref)"
                .to_owned()
        })?;
    let network_policy_raw = object
        .get("network_policy")
        .and_then(Value::as_str)
        .map(str::to_owned)
        .or_else(|| defaults.network_policy.clone())
        .filter(|value| !value.trim().is_empty())
        .ok_or_else(|| {
            "network_policy is required (body.network_policy or rest.defaults.network_policy)"
                .to_owned()
        })?;
    let network_policy = normalize_instance_network_policy(&network_policy_raw)?.to_owned();
    let mut resources = defaults.resources.to_json();
    if let Some(value) = extra.remove("resources") {
        merge_gateway_resources(&mut resources, &value)?;
    }
    if let Some(value) = object.get("resources") {
        let value = value
            .as_object()
            .ok_or_else(|| "resources must be an object".to_owned())?;
        for key in ["cpu_cores", "memory_bytes", "process_limit", "disk_bytes"] {
            if let Some(item) = value.get(key) {
                let item = item
                    .as_u64()
                    .ok_or_else(|| format!("resources.{key} must be an integer"))?;
                resources.insert(key.to_owned(), json!(item));
            }
        }
    }
    for key in ["cpu_cores", "memory_bytes", "process_limit", "disk_bytes"] {
        if !resources.contains_key(key) {
            return Err(format!(
                "instance resources require {key} (body.resources, extra_params.resources or rest.defaults.resources)"
            ));
        }
    }
    let session_timeout_ms = match object.get("session_timeout_ms") {
        None | Some(Value::Null) => ttl_seconds as u64 * 1000,
        Some(value) => value
            .as_u64()
            .filter(|value| *value >= 1)
            .ok_or_else(|| "session_timeout_ms must be a positive integer".to_owned())?,
    };
    let mut instance = json!({
        "image": image,
        "cluster_name": cluster_name,
        "ttl_seconds": ttl_seconds,
        "user": user,
        "project": project,
        "credential_ref": credential_ref,
        "network_policy": network_policy,
        "session_timeout_ms": session_timeout_ms,
        "resources": Value::Object(resources),
    });
    if !extra.is_empty() {
        instance["extra_params"] = Value::Object(extra);
    }
    let total_timeout_ms = match object.get("total_timeout_ms") {
        None | Some(Value::Null) => session_timeout_ms,
        Some(value) => value
            .as_u64()
            .ok_or_else(|| "total_timeout_ms must be an integer".to_owned())?,
    };
    let run_id = object
        .get("run_id")
        .and_then(Value::as_str)
        .map(str::to_owned)
        .unwrap_or_else(|| uuid::Uuid::new_v4().to_string());
    Ok(json!({
        "schema_version": "vnext.3",
        "run_id": run_id,
        "purpose": defaults.purpose.clone().unwrap_or_else(|| "trajectory_collection".to_owned()),
        "execution_kind": "instance_interaction",
        "instance": instance,
        "limits": {
            "total_timeout_ms": total_timeout_ms,
            "finalize_reserve_ms": defaults.finalize_reserve_ms.unwrap_or(30000),
        },
        // Same values the SDK's apply_defaults fills for full RunSpecs.
        "retry": {"max_attempts": 1, "initial_backoff_ms": 500, "max_backoff_ms": 5000},
        "trajectory_retention_days": object
            .get("trajectory_retention_days")
            .and_then(Value::as_u64)
            .unwrap_or(7),
    }))
}

fn merge_gateway_resources(target: &mut Map<String, Value>, value: &Value) -> Result<(), String> {
    let object = value
        .as_object()
        .ok_or_else(|| "extra_params.resources must be an object".to_owned())?;
    let integer = |key: &str| -> Result<Option<u64>, String> {
        match object.get(key) {
            None => Ok(None),
            Some(value) => value
                .as_u64()
                .map(Some)
                .ok_or_else(|| format!("extra_params.resources.{key} must be an integer")),
        }
    };
    if let Some(cpu) = integer("cpu")?.or(integer("cpu_cores")?) {
        target.insert("cpu_cores".to_owned(), json!(cpu));
    }
    if let Some(memory) = integer("memory_bytes")?.or_else(|| {
        // The sandbox guide expresses memory in GiB.
        integer("memory").ok().flatten().map(|gib| gib * 1024 * 1024 * 1024)
    }) {
        target.insert("memory_bytes".to_owned(), json!(memory));
    }
    if let Some(limit) = integer("process_limit")? {
        target.insert("process_limit".to_owned(), json!(limit));
    }
    if let Some(disk) = integer("disk_bytes")? {
        target.insert("disk_bytes".to_owned(), json!(disk));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn defaults() -> RestDefaults {
        RestDefaults {
            project: Some("proj".to_owned()),
            credential_ref: Some("cred".to_owned()),
            network_policy: Some("restricted".to_owned()),
            resources: Default::default(),
            finalize_reserve_ms: None,
            purpose: None,
        }
    }

    #[test]
    fn gateway_create_maps_shell_shape_and_defaults() {
        let run = gateway_create_to_run(
            &json!({
                "env": "img:1", "user": "alice", "cluster_name": "dbox",
                "ttl_seconds": 600,
                "extra_params": {"resources": {"cpu": 2, "memory": 4, "process_limit": 32, "disk_bytes": 2048}, "team": "x"}
            }),
            &defaults(),
        )
        .unwrap();
        assert_eq!(run["execution_kind"], "instance_interaction");
        assert_eq!(run["instance"]["image"], "img:1");
        assert_eq!(run["instance"]["project"], "proj");
        assert_eq!(run["instance"]["network_policy"], "restricted");
        assert_eq!(run["instance"]["session_timeout_ms"], 600_000);
        assert_eq!(run["instance"]["resources"]["cpu_cores"], 2);
        assert_eq!(
            run["instance"]["resources"]["memory_bytes"],
            4u64 * 1024 * 1024 * 1024
        );
        assert_eq!(run["instance"]["extra_params"], json!({"team": "x"}));
        assert_eq!(run["limits"]["finalize_reserve_ms"], 30000);
    }

    #[test]
    fn gateway_create_normalizes_public_and_open_to_internet() {
        let mut base = defaults();
        base.resources = crate::config::RestInstanceResources {
            cpu_cores: Some(1),
            memory_bytes: Some(1024),
            process_limit: Some(64),
            disk_bytes: Some(1024),
        };
        for alias in ["public", "open", "internet"] {
            let run = gateway_create_to_run(
                &json!({
                    "env": "img:1", "user": "alice", "cluster_name": "dbox",
                    "ttl_seconds": 600, "network_policy": alias,
                }),
                &base,
            )
            .unwrap();
            assert_eq!(run["instance"]["network_policy"], "internet", "alias={alias}");
        }
    }

    #[test]
    fn gateway_create_rejects_unknown_network_policy() {
        let mut base = defaults();
        base.resources = crate::config::RestInstanceResources {
            cpu_cores: Some(1),
            memory_bytes: Some(1024),
            process_limit: Some(64),
            disk_bytes: Some(1024),
        };
        let err = gateway_create_to_run(
            &json!({
                "env": "img:1", "user": "alice", "cluster_name": "dbox",
                "ttl_seconds": 600, "network_policy": "none",
            }),
            &base,
        )
        .unwrap_err();
        assert!(err.contains("network_policy must be restricted or internet"));
    }

    #[test]
    fn apply_instance_network_policy_rewrites_run_spec_aliases() {
        let mut run = json!({
            "execution_kind": "instance_interaction",
            "instance": {"network_policy": "public"},
        });
        apply_instance_network_policy(&mut run).unwrap();
        assert_eq!(run["instance"]["network_policy"], "internet");
    }

    #[test]
    fn gateway_create_rejects_missing_identity_and_bad_ttl() {
        let missing = gateway_create_to_run(
            &json!({"user": "a", "cluster_name": "dbox", "ttl_seconds": 60}),
            &defaults(),
        );
        assert_eq!(missing.unwrap_err(), "env is required");
        let bad_ttl = gateway_create_to_run(
            &json!({"env": "i", "user": "a", "cluster_name": "dbox", "ttl_seconds": 30}),
            &defaults(),
        );
        assert_eq!(bad_ttl.unwrap_err(), "ttl_seconds out of range");
        let no_project = gateway_create_to_run(
            &json!({"env": "i", "user": "a", "cluster_name": "dbox", "ttl_seconds": 60}),
            &RestDefaults::default(),
        );
        assert!(no_project.unwrap_err().contains("project is required"));
    }

    #[test]
    fn gateway_status_matches_shell_vocabulary() {
        assert_eq!(gateway_status(Some("ready")), "ready");
        assert_eq!(gateway_status(Some("error")), "error");
        assert_eq!(gateway_status(Some("closed")), "deleted");
        assert_eq!(gateway_status(Some("closing")), "pending");
        assert_eq!(gateway_status(None), "pending");
    }

    #[test]
    fn rustls_has_exactly_one_process_provider() {
        // tonic (gRPC TLS) and this façade share the process-level rustls
        // provider; enabling a second provider feature makes rustls panic
        // at startup instead of choosing one.
        // ServerConfig::builder() resolves the process-level provider and
        // panics when crate features make the choice ambiguous.
        let _builder = rustls::ServerConfig::builder().with_no_client_auth();
    }

    #[test]
    fn download_payload_gains_content_b64_and_operation_id() {
        let out = complete_payload(
            json!({"content": "aGVsbG8=", "size_bytes": 5}),
            "op-1",
            "download",
        );
        assert_eq!(out["content_b64"], "aGVsbG8=");
        assert_eq!(out["operation_id"], "op-1");
        let wrapped = complete_payload(json!("text"), "op-2", "exec");
        assert_eq!(wrapped["result"], "text");
    }

    #[test]
    fn upload_inspection_reports_empty_and_non_empty_payloads() {
        let dir = tempfile::tempdir().unwrap();
        // SAFETY: test-only process env for dump path isolation.
        unsafe {
            std::env::set_var("UENV_UPLOAD_INSPECT_DIR", dir.path());
        }
        let empty = inspect_upload_request(
            "00000000-0000-0000-0000-000000000001",
            &json!({"target_path": "/tmp/a", "content_b64": ""}),
        );
        assert!(empty.empty_payload);
        assert_eq!(empty.content_chars, 0);
        assert!(empty.dump_path.exists());

        let encoded = base64::engine::general_purpose::STANDARD.encode(b"capsule-bytes");
        let filled = inspect_upload_request(
            "00000000-0000-0000-0000-000000000002",
            &json!({"target_path": "/tmp/b", "content": encoded}),
        );
        assert!(!filled.empty_payload);
        assert_eq!(filled.decoded_bytes, Some(b"capsule-bytes".len()));
        assert!(filled.dump_path.exists());
        unsafe {
            std::env::remove_var("UENV_UPLOAD_INSPECT_DIR");
        }
    }
}
