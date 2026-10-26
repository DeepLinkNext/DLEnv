//! Management projections; expose no task content or credentials.
use crate::domain::monitoring::SchedulingMetrics;
use crate::domain::ports::SharedEpisodeRepository;
use axum::Router;
use axum::extract::{Query, State};
use axum::http::StatusCode;
use axum::response::IntoResponse;
use axum::routing::get;

#[derive(Clone)]
struct MetricsState {
    repository: SharedEpisodeRepository,
}
pub fn router(repository: SharedEpisodeRepository) -> Router {
    Router::new()
        .route("/metrics", get(metrics))
        .route("/workers", get(workers))
        .route("/workers/page", get(workers_page))
        .with_state(MetricsState { repository })
}

fn worker_snapshot(
    repository: &SharedEpisodeRepository,
) -> uenv_contracts::Result<Vec<serde_json::Value>> {
    let repository = repository
        .lock()
        .map_err(|_| uenv_contracts::ControlError::new("DATABASE_LOCK_POISONED"))?;
    use uenv_common::ports::{Clock, SystemClock};
    let now = SystemClock.unix_time_ms();
    repository.workers()?.into_iter().map(|worker| {
        use crate::domain::worker_capacity::{WorkerState, current_state};
        let state = current_state(&worker, now)?;
        let ready = state == WorkerState::Ready;
        let reservations: Vec<_> = worker["reservations"].as_array().into_iter().flatten().map(|dispatch| {
            let plan = &dispatch["plan"];
            serde_json::json!({"episode_id":plan["episode_id"],"attempt_id":plan["attempt_id"],
                              "run_id":plan["run_id"],"deadline_at_ms":plan["deadline_at_ms"]})
        }).collect();
        let mut value = serde_json::json!({"registration":worker["registration"],
            "seen_at_ms":worker["seen_at_ms"], "ready":ready, "state":state,
            "draining":worker["draining"] == true || worker["heartbeat"]["draining"] == true,
            "reservations":reservations});
        if !worker["heartbeat"].is_null() { value["heartbeat"] = worker["heartbeat"].clone(); }
        uenv_contracts::ContractSchema::bundled().validate("WorkerStatus", &value)?;
        Ok(value)
    }).collect()
}

async fn workers(State(state): State<MetricsState>) -> axum::response::Response {
    match tokio::task::spawn_blocking(move || worker_snapshot(&state.repository)).await {
        Ok(Ok(value)) => (
            [(axum::http::header::CACHE_CONTROL, "no-store")],
            axum::Json(value),
        )
            .into_response(),
        _ => (StatusCode::SERVICE_UNAVAILABLE, "WORKER_STATUS_UNAVAILABLE").into_response(),
    }
}

async fn workers_page(
    State(state): State<MetricsState>,
    Query(fields): Query<Vec<(String, String)>>,
) -> axum::response::Response {
    let mut query = serde_json::json!({"search":"", "state":"all", "offset":0, "limit":20});
    let mut seen = std::collections::BTreeSet::new();
    for (key, value) in fields {
        if !seen.insert(key.clone())
            || !["search", "state", "offset", "limit"].contains(&key.as_str())
        {
            return (StatusCode::BAD_REQUEST, "INVALID_WORKER_QUERY").into_response();
        }
        query[&key] = if ["offset", "limit"].contains(&key.as_str()) {
            match value.parse::<i64>() {
                Ok(value) => serde_json::json!(value),
                Err(_) => return (StatusCode::BAD_REQUEST, "INVALID_WORKER_QUERY").into_response(),
            }
        } else {
            serde_json::json!(value)
        };
    }
    if uenv_contracts::ContractSchema::bundled()
        .validate("WorkerPageQuery", &query)
        .is_err()
    {
        return (StatusCode::BAD_REQUEST, "INVALID_WORKER_QUERY").into_response();
    }
    let page = tokio::task::spawn_blocking(move || {
        let mut rows = worker_snapshot(&state.repository)?;
        let mut page = serde_json::json!({"total_workers":rows.len(),
            "ready_workers":rows.iter().filter(|w| w["ready"] == true).count(),
            "online_workers":rows.iter().filter(|w| matches!(w["state"].as_str(), Some("ready" | "unready" | "draining"))).count(),
            "offline_workers":rows.iter().filter(|w| w["state"] == "offline").count(),
            "missing_heartbeat":rows.iter().filter(|w| w["heartbeat"].is_null()).count()});
        let ready_capacity = rows.iter().filter(|w| w["ready"] == true).try_fold(0_u64, |total, row| {
            total.checked_add(row["registration"]["capacity"].as_u64().unwrap_or(0))
        }).ok_or_else(|| uenv_contracts::ControlError::new("WORKER_CAPACITY_OVERFLOW"))?;
        page["ready_capacity"] = serde_json::json!(ready_capacity);
        let capacity = rows.iter().try_fold(0_u64, |total, row| {
            total.checked_add(row["registration"]["capacity"].as_u64().unwrap_or(0))
        }).ok_or_else(|| uenv_contracts::ControlError::new("WORKER_CAPACITY_OVERFLOW"))?;
        page["capacity"] = serde_json::json!(capacity);
        let search = query["search"].as_str().unwrap().to_lowercase();
        let filter = query["state"].as_str().unwrap();
        rows.retain(|w| w["registration"]["worker_id"].as_str().unwrap_or("").to_lowercase().contains(&search)
            && match filter { "ready" => w["ready"] == true, "unready" => w["ready"] != true,
                              "online" => matches!(w["state"].as_str(), Some("ready" | "unready" | "draining")),
                              "draining" | "offline" | "missing_heartbeat" => w["state"] == filter, _ => true });
        rows.sort_by(|a,b| a["registration"]["worker_id"].as_str().cmp(&b["registration"]["worker_id"].as_str()));
        let count = rows.len();
        let offset = usize::try_from(query["offset"].as_u64().unwrap()).unwrap_or(usize::MAX);
        let limit = query["limit"].as_u64().unwrap() as usize;
        page["matched_count"] = serde_json::json!(count);
        let selected: Vec<_> = rows.into_iter().skip(offset).take(limit).collect();
        if offset.saturating_add(selected.len()) < count { page["next_offset"] = serde_json::json!(offset + selected.len()); }
        page["workers"] = serde_json::json!(selected);
        uenv_contracts::ContractSchema::bundled().validate("WorkerPage", &page)?;
        Ok::<_, uenv_contracts::ControlError>(page)
    }).await;
    match page {
        Ok(Ok(page)) => (
            [(axum::http::header::CACHE_CONTROL, "no-store")],
            axum::Json(page),
        )
            .into_response(),
        _ => (StatusCode::SERVICE_UNAVAILABLE, "WORKER_STATUS_UNAVAILABLE").into_response(),
    }
}

async fn metrics(State(state): State<MetricsState>) -> axum::response::Response {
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
    for (name, help, value) in [
        (
            "uenv_resource_shadow_observations",
            "Candidate placement observations retained for the shadow rollout gate.",
            snapshot.shadow_gate.observations,
        ),
        (
            "uenv_resource_shadow_false_rejects",
            "Static-fit candidates rejected by the shadow estimate.",
            snapshot.shadow_gate.false_rejects,
        ),
        (
            "uenv_resource_shadow_selected_attempts",
            "Shadow-selected attempts.",
            snapshot.shadow_gate.selected_attempts,
        ),
        (
            "uenv_resource_shadow_sampled_attempts",
            "Selected attempts with trusted memory telemetry.",
            snapshot.shadow_gate.sampled_attempts,
        ),
        (
            "uenv_resource_shadow_underestimates",
            "Trusted attempts whose observed peak exceeded the estimate.",
            snapshot.shadow_gate.underestimates,
        ),
        (
            "uenv_resource_shadow_storage_bytes",
            "Encoded candidate resource estimates retained for the gate.",
            snapshot.shadow_gate.storage_bytes,
        ),
        (
            "uenv_resource_shadow_p95_scheduling_microseconds",
            "95th percentile shadow scheduling pass latency in microseconds.",
            snapshot.shadow_gate.p95_scheduling_us,
        ),
        (
            "uenv_resource_shadow_gate_passed",
            "Whether predeclared shadow rollout conditions pass.",
            if snapshot.shadow_gate.passed { 1 } else { 0 },
        ),
    ] {
        output.push_str(&format!(
            "# HELP {name} {help}\n# TYPE {name} gauge\n{name} {value}\n"
        ));
    }
    for (name, help, value) in [
        (
            "uenv_online_profiles",
            "Persisted resource profiles.",
            snapshot.online_profiles,
        ),
        (
            "uenv_frozen_profiles",
            "Profiles whose downward updates are quarantined.",
            snapshot.frozen_profiles,
        ),
    ] {
        output.push_str(&format!(
            "# HELP {name} {help}\n# TYPE {name} gauge\n{name} {value}\n"
        ));
    }
    for (name, help, counts) in [
        (
            "uenv_resource_shadow_static_rejections",
            "Candidate placements rejected by the static resource view, by blocking dimension.",
            &snapshot.shadow_gate.static_rejections,
        ),
        (
            "uenv_resource_shadow_estimate_rejections",
            "Candidate placements rejected by the estimate view at registered capacity, by blocking dimension.",
            &snapshot.shadow_gate.estimate_rejections,
        ),
        (
            "uenv_resource_shadow_clamp_only_rejections",
            "Candidate placements rejected only because of the heartbeat available-capacity clamp, by blocking dimension.",
            &snapshot.shadow_gate.clamp_only_rejections,
        ),
    ] {
        output.push_str(&format!("# HELP {name} {help}\n# TYPE {name} gauge\n"));
        for (dimension, count) in counts {
            let dimension = dimension
                .replace('\\', "\\\\")
                .replace('"', "\\\"")
                .replace('\n', "\\n");
            output.push_str(&format!("{name}{{dimension=\"{dimension}\"}} {count}\n"));
        }
    }
    output.push_str("# HELP uenv_dispatch_estimate_sources Persisted dispatches by scheduling estimate source.\n# TYPE uenv_dispatch_estimate_sources gauge\n");
    for (source, count) in snapshot.estimate_sources {
        let source = source
            .replace('\\', "\\\\")
            .replace('"', "\\\"")
            .replace('\n', "\\n");
        output.push_str(&format!(
            "uenv_dispatch_estimate_sources{{source=\"{source}\"}} {count}\n"
        ));
    }
    output
}
#[cfg(test)]
mod tests {
    use super::*;
    use crate::infrastructure::sqlite_repository::SqliteEpisodeRepository;
    use std::sync::Arc;
    #[tokio::test]
    async fn actual_http_without_credentials_preserves_management_projections() {
        let temp = tempfile::tempdir().unwrap();
        let repository = Arc::new(std::sync::Mutex::new(Box::new(
            SqliteEpisodeRepository::open(&temp.path().join("state.db"), 10).unwrap(),
        )
            as Box<dyn crate::domain::ports::EpisodeRepository>));
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let test_repository = repository.clone();
        let server = tokio::spawn(async move {
            axum::serve(listener, router(repository)).await.unwrap();
        });
        let client = reqwest::Client::new();
        let response = client
            .get(format!("http://{address}/metrics"))
            .send()
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::OK);
        let body = response.text().await.unwrap();
        assert!(body.contains("uenv_registered_workers 0"));
        assert!(body.contains("uenv_reserved_attempts 0"));
        assert!(body.contains("uenv_pending_cleanup 0"));
        assert!(body.contains("uenv_resource_shadow_gate_passed 0"));
        assert!(body.contains("uenv_resource_shadow_observations 0"));
        let response = client
            .get(format!("http://{address}/workers"))
            .send()
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(response.text().await.unwrap(), "[]");
        use serde_json::json;
        use uenv_common::ports::{Clock, SystemClock};
        let registration = json!({"worker_id":"ready-test", "endpoint":"http://127.0.0.1:1",
            "capacity":1, "capabilities":[], "components":[], "datasets":[],
            "resource_capacity":{"cpu_cores":1,"memory_bytes":1024,"process_limit":16,"disk_bytes":1024}});
        test_repository
            .lock()
            .unwrap()
            .register_worker(&registration)
            .unwrap();
        for (age, prepared, draining, expected, observed) in [
            (0, true, false, true, "ready"),
            (20_000, true, false, false, "offline"),
            (20_000, true, true, false, "offline"),
            (0, false, false, false, "unready"),
            (0, true, true, false, "draining"),
        ] {
            let now = SystemClock.unix_time_ms();
            test_repository
                .lock()
                .unwrap()
                .heartbeat_worker(
                    &json!({
                        "worker_id":"ready-test", "available_slots":0, "preparation_ready":prepared,
                        "active_leases":[], "draining":draining, "timestamp_ms":now,
                    }),
                    now - age,
                )
                .unwrap();
            let response: serde_json::Value = client
                .get(format!("http://{address}/workers"))
                .send()
                .await
                .unwrap()
                .json()
                .await
                .unwrap();
            assert_eq!(response[0]["ready"], expected, "{response}");
            assert_eq!(response[0]["state"], observed, "{response}");
        }
        // Historical drain flags must not count as current draining or capacity.
        for (id, capacity, age) in [
            ("offline-test", 1, Some(20_000)),
            ("live-test", 2, Some(0)),
            ("new-test", 1, None),
        ] {
            let mut r = registration.clone();
            r["worker_id"] = json!(id);
            r["capacity"] = json!(capacity);
            let mut repo = test_repository.lock().unwrap();
            repo.register_worker(&r).unwrap();
            if let Some(age) = age {
                let now = SystemClock.unix_time_ms();
                repo.heartbeat_worker(&json!({"worker_id":id,"available_slots":capacity,
                    "preparation_ready":true,"active_leases":[],"draining":age > 0,"timestamp_ms":now}),now-age).unwrap();
            }
        }
        let page: serde_json::Value = client
            .get(format!(
                "http://{address}/workers/page?state=draining&limit=1"
            ))
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(page["workers"].as_array().unwrap().len(), 1);
        assert_eq!(page["total_workers"], 4);
        assert_eq!(page["online_workers"], 2);
        assert_eq!(page["offline_workers"], 1);
        assert_eq!(page["missing_heartbeat"], 1);
        assert_eq!(page["ready_capacity"], 2);
        assert_eq!(page["matched_count"], 1);
        assert_eq!(page["capacity"], 5);
        assert!(page.get("next_offset").is_none());
        let empty: serde_json::Value = client
            .get(format!("http://{address}/workers/page?search=absent"))
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(empty["matched_count"], 0);
        assert_eq!(empty["total_workers"], 4);
        assert_eq!(empty["ready_capacity"], 2);
        for (filter, count) in [
            ("offline", 1),
            ("online", 2),
            ("missing_heartbeat", 1),
            ("unready", 3),
        ] {
            let page: serde_json::Value = client
                .get(format!(
                    "http://{address}/workers/page?state={filter}&limit=1"
                ))
                .send()
                .await
                .unwrap()
                .json()
                .await
                .unwrap();
            assert_eq!(page["matched_count"], count);
            assert_eq!(page["ready_capacity"], 2);
            assert_eq!(page["workers"].as_array().unwrap().len(), 1);
            if count > 1 {
                assert_eq!(page["next_offset"], 1);
            }
        }
        for query in [
            "limit=0",
            "limit=101",
            "offset=-1",
            "state=invalid",
            "limit=1&limit=2",
            "host=other",
        ] {
            assert_eq!(
                client
                    .get(format!("http://{address}/workers/page?{query}"))
                    .send()
                    .await
                    .unwrap()
                    .status(),
                StatusCode::BAD_REQUEST
            );
        }
        server.abort();
        let _ = server.await;
    }
}
