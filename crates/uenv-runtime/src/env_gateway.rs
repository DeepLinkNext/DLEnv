//! Worker-owned env-gateway control and instance API adapter.
//! The caller supplies validated instance policy; this module never accepts
//! an upstream URL or credential value.

use base64::Engine as _;
use reqwest::blocking::Client;
use serde_json::{Value, json};
use std::sync::Mutex;
use std::thread;
use std::time::Duration;
use uenv_contracts::{ControlError, Result};

const MAX_BODY: usize = 2 * 1024 * 1024;

#[derive(Clone)]
pub struct EnvGatewayClient {
    client: Client,
    control_url: String,
    bearer: String,
}

#[derive(Clone, Debug)]
pub struct InstanceHandle {
    pub env_id: String,
    pub url: String,
}

/// Serializes operations for one remote instance. remote-exec-server executes
/// /exec synchronously per instance; the queue therefore belongs here.
pub struct InstanceInteractionSupervisor {
    client: EnvGatewayClient,
    handle: InstanceHandle,
    operation_lock: Mutex<()>,
}

impl InstanceInteractionSupervisor {
    pub fn new(client: EnvGatewayClient, handle: InstanceHandle) -> Self {
        Self {
            client,
            handle,
            operation_lock: Mutex::new(()),
        }
    }

    pub fn health(&self) -> Result<Value> {
        let _guard = self
            .operation_lock
            .lock()
            .map_err(|_| ControlError::new("INSTANCE_LOCK_POISONED"))?;
        self.client.health(&self.handle)
    }

    pub fn exec(&self, operation: &Value) -> Result<Value> {
        let _guard = self
            .operation_lock
            .lock()
            .map_err(|_| ControlError::new("INSTANCE_LOCK_POISONED"))?;
        self.client.exec(&self.handle, operation)
    }

    pub fn upload(&self, path: &str, content: &[u8]) -> Result<Value> {
        let _guard = self
            .operation_lock
            .lock()
            .map_err(|_| ControlError::new("INSTANCE_LOCK_POISONED"))?;
        self.client.upload(&self.handle, path, content)
    }

    pub fn download(&self, path: &str) -> Result<Vec<u8>> {
        let _guard = self
            .operation_lock
            .lock()
            .map_err(|_| ControlError::new("INSTANCE_LOCK_POISONED"))?;
        self.client.download(&self.handle, path)
    }

    pub fn download_dir(&self, path: &str) -> Result<Vec<u8>> {
        let _guard = self
            .operation_lock
            .lock()
            .map_err(|_| ControlError::new("INSTANCE_LOCK_POISONED"))?;
        self.client.download_dir(&self.handle, path)
    }

    pub fn close(&self, attempts: usize) -> Result<()> {
        let _guard = self
            .operation_lock
            .lock()
            .map_err(|_| ControlError::new("INSTANCE_LOCK_POISONED"))?;
        self.client.close(&self.handle, attempts)
    }
}

impl EnvGatewayClient {
    pub fn new(control_url: &str, bearer: String, timeout: Duration) -> Result<Self> {
        let control_url = validate_base_url(control_url)?;
        let client = Client::builder()
            .timeout(timeout)
            .redirect(reqwest::redirect::Policy::none())
            .build()
            .map_err(|_| ControlError::new("ENV_GATEWAY_CLIENT_INIT_FAILED"))?;
        Ok(Self {
            client,
            control_url,
            bearer,
        })
    }

    pub fn create(&self, spec: &Value) -> Result<InstanceHandle> {
        let response = self.request(
            self.client
                .post(format!("{}/envs", self.control_url))
                .json(spec),
        )?;
        let env_id = response["env_id"]
            .as_str()
            .ok_or_else(|| ControlError::new("ENV_GATEWAY_CREATE_INVALID_RESPONSE"))?;
        let url = response["url"]
            .as_str()
            .ok_or_else(|| ControlError::new("ENV_GATEWAY_CREATE_INVALID_RESPONSE"))?;
        Ok(InstanceHandle {
            env_id: env_id.to_owned(),
            url: validate_instance_url(url)?,
        })
    }

    /// Creates an instance and waits for the provider's ready state before
    /// exposing the handle to the interaction supervisor.
    pub fn open(&self, spec: &Value, wait_timeout: Duration) -> Result<InstanceHandle> {
        let handle = self.create(spec)?;
        let started = std::time::Instant::now();
        loop {
            let state = self.get(&handle.env_id)?;
            match state["status"].as_str() {
                Some("ready") => {
                    let health = self.health(&handle)?;
                    if health["ok"] == true {
                        return Ok(handle);
                    }
                    return Err(ControlError::new("ENV_GATEWAY_HEALTH_FAILED"));
                }
                Some("error") | Some("failed") => {
                    return Err(ControlError::new("ENV_GATEWAY_INSTANCE_FAILED"));
                }
                _ if started.elapsed() >= wait_timeout => {
                    return Err(ControlError::new("ENV_GATEWAY_READY_TIMEOUT"));
                }
                _ => thread::sleep(Duration::from_millis(250)),
            }
        }
    }

    pub fn get(&self, env_id: &str) -> Result<Value> {
        self.request(self.client.get(format!(
            "{}/envs/{}",
            self.control_url,
            path_segment(env_id)?
        )))
    }

    pub fn delete(&self, env_id: &str) -> Result<()> {
        let _ = self.request(self.client.delete(format!(
            "{}/envs/{}",
            self.control_url,
            path_segment(env_id)?
        )))?;
        Ok(())
    }

    /// DELETE is bounded and idempotent at the adapter boundary. Unknown
    /// transport outcomes remain errors so cleanup cannot be reported complete.
    pub fn close(&self, handle: &InstanceHandle, attempts: usize) -> Result<()> {
        let mut last_error = None;
        for _ in 0..attempts.max(1) {
            match self.delete(&handle.env_id) {
                Ok(()) => return Ok(()),
                Err(error) => {
                    last_error = Some(error);
                    thread::sleep(Duration::from_millis(100));
                }
            }
        }
        Err(last_error.unwrap_or_else(|| ControlError::new("ENV_GATEWAY_DELETE_FAILED")))
    }

    pub fn health(&self, handle: &InstanceHandle) -> Result<Value> {
        self.request(self.client.get(instance_endpoint(&handle.url, "/health")?))
    }

    pub fn exec(&self, handle: &InstanceHandle, operation: &Value) -> Result<Value> {
        self.request(
            self.client
                .post(instance_endpoint(&handle.url, "/exec")?)
                .json(operation),
        )
    }

    pub fn upload(
        &self,
        handle: &InstanceHandle,
        target_path: &str,
        content: &[u8],
    ) -> Result<Value> {
        if content.len() > MAX_BODY {
            return Err(ControlError::new("RESOURCE_EXHAUSTED"));
        }
        let body = json!({"path": target_path, "content": base64::engine::general_purpose::STANDARD.encode(content)});
        self.request(
            self.client
                .post(instance_endpoint(&handle.url, "/upload")?)
                .json(&body),
        )
    }

    pub fn download(&self, handle: &InstanceHandle, source_path: &str) -> Result<Vec<u8>> {
        let body = json!({"path": source_path});
        let response = self.request(
            self.client
                .post(instance_endpoint(&handle.url, "/download")?)
                .json(&body),
        )?;
        let encoded = response["content"]
            .as_str()
            .ok_or_else(|| ControlError::new("ENV_GATEWAY_DOWNLOAD_INVALID_RESPONSE"))?;
        let bytes = base64::engine::general_purpose::STANDARD
            .decode(encoded)
            .map_err(|_| ControlError::new("ENV_GATEWAY_DOWNLOAD_INVALID_RESPONSE"))?;
        if bytes.len() > MAX_BODY {
            return Err(ControlError::new("RESOURCE_EXHAUSTED"));
        }
        Ok(bytes)
    }

    pub fn download_dir(&self, handle: &InstanceHandle, source_path: &str) -> Result<Vec<u8>> {
        let body = json!({"path": source_path});
        let response = self.request(
            self.client
                .post(instance_endpoint(&handle.url, "/download_dir")?)
                .json(&body),
        )?;
        let encoded = response["content"]
            .as_str()
            .ok_or_else(|| ControlError::new("ENV_GATEWAY_DOWNLOAD_INVALID_RESPONSE"))?;
        let bytes = base64::engine::general_purpose::STANDARD
            .decode(encoded)
            .map_err(|_| ControlError::new("ENV_GATEWAY_DOWNLOAD_INVALID_RESPONSE"))?;
        if bytes.len() > MAX_BODY {
            return Err(ControlError::new("RESOURCE_EXHAUSTED"));
        }
        Ok(bytes)
    }

    fn request(&self, request: reqwest::blocking::RequestBuilder) -> Result<Value> {
        let response = request
            .header(
                reqwest::header::AUTHORIZATION,
                format!("Bearer {}", self.bearer),
            )
            .send()
            .map_err(|_| ControlError::new("ENV_GATEWAY_REQUEST_UNKNOWN"))?;
        let status = response.status();
        let bytes = response
            .bytes()
            .map_err(|_| ControlError::new("ENV_GATEWAY_RESPONSE_INVALID"))?;
        if bytes.len() > MAX_BODY {
            return Err(ControlError::new("RESOURCE_EXHAUSTED"));
        }
        if !status.is_success() {
            return Err(ControlError::new("ENV_GATEWAY_REQUEST_FAILED"));
        }
        serde_json::from_slice(&bytes)
            .map_err(|_| ControlError::new("ENV_GATEWAY_RESPONSE_INVALID"))
    }
}

fn validate_base_url(value: &str) -> Result<String> {
    let url =
        reqwest::Url::parse(value).map_err(|_| ControlError::new("ENV_GATEWAY_URL_INVALID"))?;
    if url.scheme() != "http" && url.scheme() != "https" || url.host_str().is_none() {
        return Err(ControlError::new("ENV_GATEWAY_URL_INVALID"));
    }
    Ok(value.trim_end_matches('/').to_owned())
}

fn validate_instance_url(value: &str) -> Result<String> {
    let url = reqwest::Url::parse(value)
        .map_err(|_| ControlError::new("ENV_GATEWAY_INSTANCE_URL_INVALID"))?;
    if url.scheme() != "http" && url.scheme() != "https" || url.host_str().is_none() {
        return Err(ControlError::new("ENV_GATEWAY_INSTANCE_URL_INVALID"));
    }
    Ok(value.trim_end_matches('/').to_owned())
}

fn instance_endpoint(base: &str, path: &str) -> Result<String> {
    let url = reqwest::Url::parse(base)
        .map_err(|_| ControlError::new("ENV_GATEWAY_INSTANCE_URL_INVALID"))?;
    let mut joined = url;
    joined.set_path(&format!(
        "{}/{}",
        joined.path().trim_end_matches('/'),
        path.trim_start_matches('/')
    ));
    Ok(joined.to_string())
}

fn path_segment(value: &str) -> Result<String> {
    if value.is_empty() || value.contains('/') || value.contains('?') || value.contains('#') {
        return Err(ControlError::new("ENV_GATEWAY_ID_INVALID"));
    }
    Ok(value.to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};
    use std::net::TcpListener;
    use std::thread;

    #[test]
    fn instance_endpoint_appends_before_provider_query() {
        let endpoint =
            instance_endpoint("https://gateway.example/base?token=secret", "/exec").unwrap();
        assert_eq!(endpoint, "https://gateway.example/base/exec?token=secret");
    }

    #[test]
    fn instance_url_rejects_non_http_schemes() {
        assert!(validate_instance_url("file:///tmp/env").is_err());
        assert!(validate_instance_url("https://gateway.example/env").is_ok());
    }

    #[test]
    fn ids_cannot_escape_control_path() {
        assert!(path_segment("../other").is_err());
        assert!(path_segment("env/other").is_err());
        assert_eq!(path_segment("env-1").unwrap(), "env-1");
    }

    #[test]
    fn adapter_runs_the_complete_instance_http_lifecycle() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let server = thread::spawn(move || {
            for _ in 0..7 {
                let (mut stream, _) = listener.accept().unwrap();
                let mut request = [0_u8; 8192];
                let size = stream.read(&mut request).unwrap();
                let request = String::from_utf8_lossy(&request[..size]);
                let first = request.lines().next().unwrap_or_default();
                let (status, body) = if first.starts_with("POST /envs ") {
                    ("200 OK", json!({"env_id":"env-1","url":format!("http://{address}/instance/env-1")}).to_string())
                } else if first.starts_with("GET /envs/env-1 ") {
                    ("200 OK", json!({"status":"ready"}).to_string())
                } else if first.starts_with("GET /instance/env-1/health ") {
                    ("200 OK", json!({"ok":true}).to_string())
                } else if first.starts_with("POST /instance/env-1/exec ") {
                    ("200 OK", json!({"exit_code":0}).to_string())
                } else if first.starts_with("POST /instance/env-1/upload ") {
                    ("200 OK", json!({"ok":true}).to_string())
                } else if first.starts_with("POST /instance/env-1/download ") {
                    ("200 OK", json!({"content":base64::engine::general_purpose::STANDARD.encode(b"hello")}).to_string())
                } else if first.starts_with("DELETE /envs/env-1 ") {
                    ("200 OK", "{}".to_owned())
                } else {
                    ("404 Not Found", "{}".to_owned())
                };
                write!(stream, "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).unwrap();
            }
        });
        let client = EnvGatewayClient::new(&format!("http://{address}"), "test-token".into(), Duration::from_secs(2)).unwrap();
        let handle = client.open(&json!({"image":"sandbox:latest"}), Duration::from_secs(2)).unwrap();
        assert_eq!(client.exec(&handle, &json!({"argv":["echo","hello"]})).unwrap()["exit_code"], 0);
        assert_eq!(client.upload(&handle, "/tmp/a", b"hello").unwrap()["ok"], true);
        assert_eq!(client.download(&handle, "/tmp/a").unwrap(), b"hello");
        client.close(&handle, 1).unwrap();
        server.join().unwrap();
    }
}
