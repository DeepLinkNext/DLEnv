//! Bounded Kubernetes HTTP operations with in-cluster authentication.
use crate::domain::deployment::DeploymentConfiguration;
use reqwest::StatusCode;
use serde_json::Value;
use serde_json::json;
use std::path::PathBuf;
use std::time::Duration;
use uenv_contracts::ControlError;
use uenv_contracts::Result;

pub(crate) struct KubernetesApiClient {
    client: reqwest::Client,
    api_server: String,
    token_file: PathBuf,
}

impl KubernetesApiClient {
    pub(crate) fn new(configuration: &DeploymentConfiguration) -> Result<Self> {
        let DeploymentConfiguration::Kubernetes {
            api_server,
            token_file,
            ca_certificate,
            ..
        } = configuration
        else {
            return Err(ControlError::new("KUBERNETES_CONFIGURATION_REQUIRED"));
        };
        let api_server = api_server.clone().unwrap_or_else(|| {
            let host = std::env::var("KUBERNETES_SERVICE_HOST").unwrap_or_default();
            let port =
                std::env::var("KUBERNETES_SERVICE_PORT_HTTPS").unwrap_or_else(|_| "443".into());
            format!("https://{host}:{port}")
        });
        if api_server == "https://:443" {
            return Err(ControlError::new("KUBERNETES_API_SERVER_REQUIRED"));
        }
        let token_file = token_file.clone().unwrap_or_else(|| {
            PathBuf::from("/var/run/secrets/kubernetes.io/serviceaccount/token")
        });
        read_token(&token_file)?;
        let in_cluster_ca = PathBuf::from("/var/run/secrets/kubernetes.io/serviceaccount/ca.crt");
        let ca_certificate = ca_certificate
            .clone()
            .or_else(|| in_cluster_ca.exists().then_some(in_cluster_ca));
        let mut client_builder = reqwest::Client::builder()
            .connect_timeout(Duration::from_secs(3))
            .timeout(Duration::from_secs(10));
        if let Some(ca_certificate) = ca_certificate {
            let certificate = reqwest::Certificate::from_pem(
                &std::fs::read(ca_certificate)
                    .map_err(|_| ControlError::new("KUBERNETES_CA_UNAVAILABLE"))?,
            )
            .map_err(|_| ControlError::new("INVALID_KUBERNETES_CA"))?;
            client_builder = client_builder.add_root_certificate(certificate);
        }
        let client = client_builder
            .build()
            .map_err(|_| ControlError::new("KUBERNETES_CLIENT_FAILED"))?;
        Ok(Self {
            client,
            api_server: api_server.trim_end_matches('/').to_owned(),
            token_file,
        })
    }

    pub(crate) async fn get(&self, path: &str) -> Result<Option<Value>> {
        let response = self
            .client
            .get(format!("{}{}", self.api_server, path))
            .bearer_auth(read_token(&self.token_file)?)
            .send()
            .await
            .map_err(|_| ControlError::new("KUBERNETES_API_UNAVAILABLE"))?;
        if response.status() == StatusCode::NOT_FOUND {
            return Ok(None);
        }
        if !response.status().is_success() {
            return Err(ControlError::new("KUBERNETES_API_REJECTED"));
        }
        response
            .json()
            .await
            .map(Some)
            .map_err(|_| ControlError::new("INVALID_KUBERNETES_RESPONSE"))
    }

    pub(crate) async fn create(&self, collection: &str, object: &Value) -> Result<()> {
        let response = self
            .client
            .post(format!("{}{}", self.api_server, collection))
            .bearer_auth(read_token(&self.token_file)?)
            .json(object)
            .send()
            .await
            .map_err(|_| ControlError::new("KUBERNETES_API_UNAVAILABLE"))?;
        if response.status().is_success() || response.status() == StatusCode::CONFLICT {
            Ok(())
        } else {
            Err(ControlError::new("KUBERNETES_API_REJECTED"))
        }
    }

    pub(crate) async fn delete(&self, path: &str) -> Result<()> {
        let response = self
            .client
            .delete(format!("{}{}", self.api_server, path))
            .bearer_auth(read_token(&self.token_file)?)
            .json(
                &json!({"apiVersion":"v1","kind":"DeleteOptions","propagationPolicy":"Foreground"}),
            )
            .send()
            .await
            .map_err(|_| ControlError::new("KUBERNETES_API_UNAVAILABLE"))?;
        if response.status().is_success() || response.status() == StatusCode::NOT_FOUND {
            Ok(())
        } else {
            Err(ControlError::new("KUBERNETES_API_REJECTED"))
        }
    }
}

// Projected service-account files are atomically replaced by kubelet. Open the
// path for every operation; never retain a file descriptor or expired token.
fn read_token(path: &std::path::Path) -> Result<String> {
    let value = std::fs::read_to_string(path)
        .map_err(|_| ControlError::new("KUBERNETES_TOKEN_UNAVAILABLE"))?;
    let token = value.trim();
    if token.is_empty() || token.chars().any(char::is_control) {
        return Err(ControlError::new("INVALID_KUBERNETES_TOKEN"));
    }
    Ok(token.to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::domain::deployment::WorkerTemplate;
    use serde_json::json;

    #[tokio::test]
    async fn every_operation_reopens_rotated_token_and_fails_closed_if_missing() {
        use axum::{Router, http::HeaderMap, routing::any};
        use std::sync::{Arc, Mutex};
        let observed = Arc::new(Mutex::new(Vec::new()));
        let headers = observed.clone();
        let app = Router::new().route(
            "/resource",
            any(move |request: HeaderMap| {
                let headers = headers.clone();
                async move {
                    headers
                        .lock()
                        .unwrap()
                        .push(request["authorization"].to_str().unwrap().to_owned());
                    axum::Json(json!({}))
                }
            }),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            axum::serve(listener, app).await.unwrap();
        });
        let root = tempfile::tempdir().unwrap();
        let token_file = root.path().join("token");
        std::fs::write(&token_file, "first\n").unwrap();
        let client = KubernetesApiClient {
            client: reqwest::Client::new(),
            api_server: format!("http://{address}"),
            token_file: token_file.clone(),
        };
        client.get("/resource").await.unwrap();
        std::fs::write(root.path().join("replacement"), "second").unwrap();
        std::fs::rename(root.path().join("replacement"), &token_file).unwrap();
        client.create("/resource", &json!({})).await.unwrap();
        std::fs::write(&token_file, "third").unwrap();
        client.delete("/resource").await.unwrap();
        std::fs::remove_file(&token_file).unwrap();
        assert_eq!(
            client.get("/resource").await.unwrap_err().code,
            "KUBERNETES_TOKEN_UNAVAILABLE"
        );
        assert_eq!(
            *observed.lock().unwrap(),
            vec!["Bearer first", "Bearer second", "Bearer third"]
        );
        server.abort();
    }

    #[test]
    fn external_api_can_use_system_roots_without_ca_file() {
        let root = tempfile::tempdir().unwrap();
        let token_file = root.path().join("token");
        std::fs::write(&token_file, "test-token").unwrap();
        let configuration = DeploymentConfiguration::Kubernetes {
            namespace: "uenv".into(),
            container_template: json!({"image": format!("example/uenv-worker@sha256:{}", "a".repeat(64)), "imagePullPolicy":"IfNotPresent"}),
            service_account: "uenv-worker".into(),
            storage_class: "fast-rwo".into(),
            worker_port: 19100,
            api_server: Some("https://kubernetes.example.test".into()),
            token_file: Some(token_file),
            ca_certificate: None,
            worker: WorkerTemplate {
                config: json!({}),
                control_resources: json!({}),
            },
        };
        KubernetesApiClient::new(&configuration).unwrap();
    }
}
