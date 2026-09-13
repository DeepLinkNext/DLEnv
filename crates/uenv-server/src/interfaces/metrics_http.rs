//! Administrator-only Prometheus projection; exposes no task or credential data.
use crate::domain::monitoring::SchedulingMetrics;
use crate::domain::ports::SharedEpisodeRepository;
use axum::Router;
use axum::extract::State;
use axum::http::HeaderMap;
use axum::http::StatusCode;
use axum::response::IntoResponse;
use axum::routing::get;
use std::sync::Arc;
use uenv_contracts::auth;

#[derive(Clone)]
struct MetricsState {
    repository: SharedEpisodeRepository,
    token: Arc<String>,
}
pub fn router(repository: SharedEpisodeRepository, token: String) -> Router {
    Router::new()
        .route("/metrics", get(metrics))
        .route("/workers", get(workers))
        .with_state(MetricsState {
            repository,
            token: Arc::new(token),
        })
}

async fn workers(
    State(state): State<MetricsState>,
    headers: HeaderMap,
) -> axum::response::Response {
    if auth::authenticate(
        &tonic::metadata::MetadataMap::from_headers(headers),
        &state.token,
    )
    .is_err()
    {
        return (StatusCode::UNAUTHORIZED, "METRICS_IDENTITY_REQUIRED").into_response();
    }
    let snapshot = tokio::task::spawn_blocking(move || {
        let repository = state.repository.lock()
            .map_err(|_| uenv_contracts::ControlError::new("DATABASE_LOCK_POISONED"))?;
        repository.workers()?.into_iter().map(|worker| {
            let reservations: Vec<_> = worker["reservations"].as_array().into_iter().flatten().map(|dispatch| {
                let plan = &dispatch["plan"];
                serde_json::json!({"episode_id":plan["episode_id"],"attempt_id":plan["attempt_id"],
                                  "run_id":plan["run_id"],"deadline_at_ms":plan["deadline_at_ms"]})
            }).collect();
            let mut value = serde_json::json!({"registration":worker["registration"],
                "seen_at_ms":worker["seen_at_ms"],
                "draining":worker["draining"] == true || worker["heartbeat"]["draining"] == true,
                "reservations":reservations});
            if !worker["heartbeat"].is_null() { value["heartbeat"] = worker["heartbeat"].clone(); }
            uenv_contracts::ContractSchema::bundled().validate("WorkerStatus", &value)?;
            Ok(value)
        }).collect::<uenv_contracts::Result<Vec<_>>>()
    }).await;
    match snapshot {
        Ok(Ok(value)) => (
            [(axum::http::header::CACHE_CONTROL, "no-store")],
            axum::Json(value),
        )
            .into_response(),
        _ => (StatusCode::SERVICE_UNAVAILABLE, "WORKER_STATUS_UNAVAILABLE").into_response(),
    }
}

async fn metrics(
    State(state): State<MetricsState>,
    headers: HeaderMap,
) -> axum::response::Response {
    let metadata = tonic::metadata::MetadataMap::from_headers(headers);
    if auth::authenticate(&metadata, &state.token).is_err() {
        return (StatusCode::UNAUTHORIZED, "METRICS_IDENTITY_REQUIRED").into_response();
    }
    let snapshot = tokio::task::spawn_blocking(move || {
        state
            .repository
            .lock()
            .map_err(|_| uenv_contracts::ControlError::new("DATABASE_LOCK_POISONED"))?
            .scheduling_metrics()
    })
    .await;
    match snapshot {
        Ok(Ok(snapshot)) => (
            [
                (
                    axum::http::header::CONTENT_TYPE,
                    "text/plain; version=0.0.4; charset=utf-8",
                ),
                (axum::http::header::CACHE_CONTROL, "no-store"),
            ],
            render(snapshot),
        )
            .into_response(),
        _ => (StatusCode::SERVICE_UNAVAILABLE, "METRICS_UNAVAILABLE").into_response(),
    }
}
fn render(snapshot: SchedulingMetrics) -> String {
    let mut output = String::from(
        "# HELP uenv_episodes Current episodes by persisted execution state.\n# TYPE uenv_episodes gauge\n",
    );
    for (state, count) in snapshot.episodes {
        // State is database-owned, but still escape it for the wire format.
        let state = state
            .replace('\\', "\\\\")
            .replace('"', "\\\"")
            .replace('\n', "\\n");
        output.push_str(&format!("uenv_episodes{{state=\"{state}\"}} {count}\n"));
    }
    for (name, help, value) in [
        (
            "uenv_registered_workers",
            "Registered workers including stale and draining workers.",
            snapshot.registered_workers,
        ),
        (
            "uenv_reserved_attempts",
            "Dispatch reservations not yet released, including pending cleanup.",
            snapshot.reserved_attempts,
        ),
        (
            "uenv_pending_cleanup",
            "Accepted attempts whose resources are not yet confirmed released.",
            snapshot.pending_cleanup,
        ),
    ] {
        output.push_str(&format!(
            "# HELP {name} {help}\n# TYPE {name} gauge\n{name} {value}\n"
        ));
    }
    output
}
#[cfg(test)]
mod tests {
    use super::*;
    use crate::infrastructure::sqlite_repository::SqliteEpisodeRepository;
    #[tokio::test]
    async fn actual_http_requires_admin_token_and_exposes_no_records() {
        let temp = tempfile::tempdir().unwrap();
        let repository = Arc::new(std::sync::Mutex::new(Box::new(
            SqliteEpisodeRepository::open(&temp.path().join("state.db"), 10).unwrap(),
        )
            as Box<dyn crate::domain::ports::EpisodeRepository>));
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let token = "metrics-test-private-token-at-least-32-bytes";
        let server = tokio::spawn(async move {
            axum::serve(listener, router(repository, token.into()))
                .await
                .unwrap();
        });
        let client = reqwest::Client::new();
        for provided in [None, Some("wrong")] {
            let mut request = client.get(format!("http://{address}/metrics"));
            if let Some(value) = provided {
                request = request.bearer_auth(value);
            }
            assert_eq!(
                request.send().await.unwrap().status(),
                StatusCode::UNAUTHORIZED
            );
        }
        let response = client
            .get(format!("http://{address}/metrics"))
            .bearer_auth(token)
            .send()
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::OK);
        let body = response.text().await.unwrap();
        assert!(body.contains("uenv_registered_workers 0"));
        assert!(body.contains("uenv_reserved_attempts 0"));
        assert!(body.contains("uenv_pending_cleanup 0"));
        assert!(!body.contains(token));
        for provided in [None, Some("wrong")] {
            let mut request = client.get(format!("http://{address}/workers"));
            if let Some(value) = provided {
                request = request.bearer_auth(value);
            }
            assert_eq!(
                request.send().await.unwrap().status(),
                StatusCode::UNAUTHORIZED
            );
        }
        let response = client
            .get(format!("http://{address}/workers"))
            .bearer_auth(token)
            .send()
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(response.text().await.unwrap(), "[]");
        server.abort();
        let _ = server.await;
    }
}
