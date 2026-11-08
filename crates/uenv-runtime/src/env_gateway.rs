//! Worker-owned env-gateway control and instance API adapter.
//!
//! Maps UEnv InstanceSpec / instance_interaction payloads to the env-gateway
//! and remote-exec-server contracts documented in the sandbox guide. Upstream
//! callers never supply gateway URLs or credentials.

use base64::Engine as _;
use reqwest::blocking::Client;
use serde_json::{Map, Value, json};
use std::io::Read;
use std::sync::{
    Mutex,
    atomic::{AtomicBool, Ordering},
};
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
    /// Present for Worker-local Docker sessions (`provider=local_docker`).
    pub container_id: Option<String>,
}

impl InstanceHandle {
    pub fn to_json(&self) -> Value {
        let mut value = json!({
            "env_id": self.env_id,
            "url": self.url,
        });
        if let Some(container_id) = &self.container_id {
            value["container_id"] = json!(container_id);
            value["provider"] = json!("local_docker");
        }
        value
    }

    pub fn from_json(value: &Value) -> Result<Self> {
        let env_id = value
            .get("env_id")
            .and_then(Value::as_str)
            .filter(|v| !v.is_empty())
            .ok_or_else(|| ControlError::new("INSTANCE_HANDLE_INVALID"))?
            .to_owned();
        let url = value
            .get("url")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_owned();
        let container_id = value
            .get("container_id")
            .and_then(Value::as_str)
            .filter(|v| !v.is_empty())
            .map(str::to_owned)
            .or_else(|| {
                url.strip_prefix("docker://")
                    .filter(|v| !v.is_empty())
                    .map(str::to_owned)
            });
        Ok(Self {
            env_id,
            url,
            container_id,
        })
    }
}

/// Shared open/exec/file/close surface for remote gateway and local Docker.
pub trait InstanceSessionBackend: Send + Sync {
    fn health(&self, handle: &InstanceHandle) -> Result<Value>;
    fn exec(&self, handle: &InstanceHandle, operation: &Value) -> Result<Value>;
    fn upload(&self, handle: &InstanceHandle, target_path: &str, content: &[u8]) -> Result<Value>;
    fn download(&self, handle: &InstanceHandle, source_path: &str) -> Result<Vec<u8>>;
    fn download_dir(&self, handle: &InstanceHandle, source_path: &str) -> Result<Vec<u8>>;
    /// Nonblocking revocation before close waits for an in-flight operation.
    /// Actual resource deletion still belongs to close and must be confirmed.
    fn request_cancel(&self) {}
    fn close(&self, handle: &InstanceHandle, attempts: usize) -> Result<()>;
    /// Samples remain available after successful close; unsupported remote
    /// providers return None instead of a fabricated zero.
    fn resource_sample(&self, _handle: &InstanceHandle) -> Option<Value> {
        None
    }
}

/// Serializes operations for one instance session (remote gateway or local Docker).
pub struct InstanceInteractionSupervisor {
    backend: std::sync::Arc<dyn InstanceSessionBackend>,
    handle: InstanceHandle,
    operation_lock: Mutex<()>,
    closing: AtomicBool,
}

impl InstanceInteractionSupervisor {
    pub fn new(
        backend: std::sync::Arc<dyn InstanceSessionBackend>,
        handle: InstanceHandle,
    ) -> Self {
        Self {
            backend,
            handle,
            operation_lock: Mutex::new(()),
            closing: AtomicBool::new(false),
        }
    }

    pub fn health(&self) -> Result<Value> {
        let _guard = self
            .operation_lock
            .lock()
            .map_err(|_| ControlError::new("INSTANCE_LOCK_POISONED"))?;
        self.check_open()?;
        self.backend.health(&self.handle)
    }

    pub fn exec(&self, operation: &Value) -> Result<Value> {
        let _guard = self
            .operation_lock
            .lock()
            .map_err(|_| ControlError::new("INSTANCE_LOCK_POISONED"))?;
        self.check_open()?;
        self.backend.exec(&self.handle, operation)
    }

    pub fn upload(&self, path: &str, content: &[u8]) -> Result<Value> {
        let _guard = self
            .operation_lock
            .lock()
            .map_err(|_| ControlError::new("INSTANCE_LOCK_POISONED"))?;
        self.check_open()?;
        self.backend.upload(&self.handle, path, content)
    }

    pub fn download(&self, path: &str) -> Result<Vec<u8>> {
        let _guard = self
            .operation_lock
            .lock()
            .map_err(|_| ControlError::new("INSTANCE_LOCK_POISONED"))?;
        self.check_open()?;
        self.backend.download(&self.handle, path)
    }

    pub fn download_dir(&self, path: &str) -> Result<Vec<u8>> {
        let _guard = self
            .operation_lock
            .lock()
            .map_err(|_| ControlError::new("INSTANCE_LOCK_POISONED"))?;
        self.check_open()?;
        self.backend.download_dir(&self.handle, path)
    }

    pub fn close(&self, attempts: usize) -> Result<()> {
        // Revoke before waiting: the running command owns operation_lock and
        // must observe cancellation to release it promptly.
        self.closing.store(true, Ordering::SeqCst);
        self.backend.request_cancel();
        let _guard = self
            .operation_lock
            .lock()
            .map_err(|_| ControlError::new("INSTANCE_LOCK_POISONED"))?;
        self.backend.close(&self.handle, attempts)
    }

    fn check_open(&self) -> Result<()> {
        if self.closing.load(Ordering::SeqCst) {
            Err(ControlError::new("EPISODE_CANCELLED"))
        } else {
            Ok(())
        }
    }

    pub fn handle_json(&self) -> Value {
        self.handle.to_json()
    }

    pub fn resource_sample(&self) -> Option<Value> {
        self.backend.resource_sample(&self.handle)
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
        let body = gateway_create_body(spec)?;
        let response = self.request(
            self.client
                .post(format!("{}/envs", self.control_url))
                .json(&body),
        )?;
        parse_create_handle(&response)
    }

    /// The Worker persists the confirmed create handle before polling. A
    /// readiness failure must never discard the identity needed by close.
    pub fn wait_ready(
        &self,
        handle: &InstanceHandle,
        wait_timeout: Duration,
        check: impl Fn() -> Result<()>,
    ) -> Result<()> {
        let started = std::time::Instant::now();
        loop {
            check()?;
            if started.elapsed() >= wait_timeout {
                return Err(ControlError::new("ENV_GATEWAY_READY_TIMEOUT"));
            }
            let state = self.get(&handle.env_id)?;
            check()?;
            match gateway_status(&state).as_deref() {
                Some("ready") => {
                    let health = self.health(handle)?;
                    check()?;
                    if started.elapsed() >= wait_timeout {
                        return Err(ControlError::new("ENV_GATEWAY_READY_TIMEOUT"));
                    }
                    if health["ok"] == true {
                        return Ok(());
                    }
                    return Err(ControlError::new("ENV_GATEWAY_HEALTH_FAILED"));
                }
                Some("error") | Some("failed") | Some("deleted") => {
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
    fn request(&self, request: reqwest::blocking::RequestBuilder) -> Result<Value> {
        let request = if self.bearer.is_empty() {
            request
        } else {
            request.header(
                reqwest::header::AUTHORIZATION,
                format!("Bearer {}", self.bearer),
            )
        };
        let response = request
            .send()
            .map_err(|_| ControlError::new("ENV_GATEWAY_REQUEST_UNKNOWN"))?;
        let status = response.status();
        let mut bytes = Vec::new();
        // Bound the read itself: a provider may stream indefinitely or declare
        // a body larger than the Worker can retain. One extra byte distinguishes
        // an exact-limit response from an oversized one without waiting for EOF.
        response
            .take((MAX_BODY + 1) as u64)
            .read_to_end(&mut bytes)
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

impl InstanceSessionBackend for EnvGatewayClient {
    fn health(&self, handle: &InstanceHandle) -> Result<Value> {
        self.request(self.client.get(instance_endpoint(&handle.url, "/health")?))
    }

    fn exec(&self, handle: &InstanceHandle, operation: &Value) -> Result<Value> {
        let body = gateway_exec_body(operation)?;
        let response = self.request(
            self.client
                .post(instance_endpoint(&handle.url, "/exec")?)
                .json(&body),
        )?;
        Ok(normalize_exec_response(response))
    }

    fn upload(&self, handle: &InstanceHandle, target_path: &str, content: &[u8]) -> Result<Value> {
        if content.len() > MAX_BODY {
            return Err(ControlError::new("RESOURCE_EXHAUSTED"));
        }
        let body = json!({
            "target_path": target_path,
            "content_b64": base64::engine::general_purpose::STANDARD.encode(content),
        });
        self.request(
            self.client
                .post(instance_endpoint(&handle.url, "/upload")?)
                .json(&body),
        )
    }

    fn download(&self, handle: &InstanceHandle, source_path: &str) -> Result<Vec<u8>> {
        let body = json!({"source_path": source_path});
        let response = self.request(
            self.client
                .post(instance_endpoint(&handle.url, "/download")?)
                .json(&body),
        )?;
        decode_b64_field(&response, &["content_b64", "content"])
    }

    fn download_dir(&self, handle: &InstanceHandle, source_path: &str) -> Result<Vec<u8>> {
        let body = json!({"source_dir": source_path});
        let response = self.request(
            self.client
                .post(instance_endpoint(&handle.url, "/download_dir")?)
                .json(&body),
        )?;
        decode_b64_field(&response, &["content_b64", "content"])
    }

    fn close(&self, handle: &InstanceHandle, attempts: usize) -> Result<()> {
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
}

impl EnvGatewayClient {
    pub fn health(&self, handle: &InstanceHandle) -> Result<Value> {
        InstanceSessionBackend::health(self, handle)
    }

    pub fn exec(&self, handle: &InstanceHandle, operation: &Value) -> Result<Value> {
        InstanceSessionBackend::exec(self, handle, operation)
    }

    pub fn upload(
        &self,
        handle: &InstanceHandle,
        target_path: &str,
        content: &[u8],
    ) -> Result<Value> {
        InstanceSessionBackend::upload(self, handle, target_path, content)
    }

    pub fn download(&self, handle: &InstanceHandle, source_path: &str) -> Result<Vec<u8>> {
        InstanceSessionBackend::download(self, handle, source_path)
    }

    pub fn download_dir(&self, handle: &InstanceHandle, source_path: &str) -> Result<Vec<u8>> {
        InstanceSessionBackend::download_dir(self, handle, source_path)
    }

    pub fn close(&self, handle: &InstanceHandle, attempts: usize) -> Result<()> {
        InstanceSessionBackend::close(self, handle, attempts)
    }
}

/// Maps a UEnv InstanceSpec into env-gateway `POST /envs` body.
fn gateway_create_body(spec: &Value) -> Result<Value> {
    let image = spec
        .get("env")
        .and_then(Value::as_str)
        .or_else(|| spec.get("image").and_then(Value::as_str))
        .filter(|value| !value.is_empty())
        .ok_or_else(|| ControlError::new("ENV_GATEWAY_CREATE_IMAGE_MISSING"))?;
    let user = spec
        .get("user")
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
        .ok_or_else(|| ControlError::new("ENV_GATEWAY_CREATE_USER_MISSING"))?;
    let cluster_name = spec
        .get("cluster_name")
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
        .ok_or_else(|| ControlError::new("ENV_GATEWAY_CREATE_CLUSTER_MISSING"))?;
    let ttl_seconds = spec
        .get("ttl_seconds")
        .and_then(Value::as_u64)
        .ok_or_else(|| ControlError::new("ENV_GATEWAY_CREATE_TTL_MISSING"))?;

    let mut body = json!({
        "env": image,
        "user": user,
        "cluster_name": cluster_name,
        "ttl_seconds": ttl_seconds,
    });

    let mut extra = Map::new();
    if let Some(Value::Object(existing)) = spec.get("extra_params") {
        extra.extend(existing.clone());
    }
    if let Some(project) = spec
        .get("project")
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
    {
        extra
            .entry("project".to_owned())
            .or_insert_with(|| Value::String(project.to_owned()));
    }
    if let Some(resources) = spec.get("resources").and_then(Value::as_object) {
        let mut mapped = Map::new();
        if let Some(cpu) = resources.get("cpu_cores").and_then(Value::as_u64) {
            mapped.insert("cpu".to_owned(), json!(cpu));
        }
        if let Some(memory_bytes) = resources.get("memory_bytes").and_then(Value::as_u64) {
            let gib = memory_bytes.div_ceil(1024 * 1024 * 1024).max(1);
            mapped.insert("memory".to_owned(), json!(gib));
        }
        if !mapped.is_empty() {
            match extra.get_mut("resources") {
                Some(Value::Object(existing)) => {
                    for (key, value) in mapped {
                        existing.entry(key).or_insert(value);
                    }
                }
                _ => {
                    extra.insert("resources".to_owned(), Value::Object(mapped));
                }
            }
        }
    }
    if !extra.is_empty() {
        body["extra_params"] = Value::Object(extra);
    }
    Ok(body)
}

fn parse_create_handle(response: &Value) -> Result<InstanceHandle> {
    let env = response.get("env").unwrap_or(response);
    let env_id = env
        .get("env_id")
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
        .ok_or_else(|| ControlError::new("ENV_GATEWAY_CREATE_INVALID_RESPONSE"))?;
    let url = env
        .get("url")
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
        .ok_or_else(|| ControlError::new("ENV_GATEWAY_CREATE_INVALID_RESPONSE"))?;
    Ok(InstanceHandle {
        env_id: env_id.to_owned(),
        url: validate_instance_url(url)?,
        container_id: None,
    })
}

fn gateway_status(state: &Value) -> Option<String> {
    state
        .get("status")
        .and_then(Value::as_str)
        .or_else(|| state.pointer("/env/status").and_then(Value::as_str))
        .map(str::to_owned)
}

/// Maps a UEnv instance_interaction exec payload to remote-exec-server `/exec`.
pub(crate) fn gateway_exec_body(operation: &Value) -> Result<Value> {
    let command = if let Some(command) = operation.get("command").and_then(Value::as_str) {
        if command.is_empty() {
            return Err(ControlError::new("ENV_GATEWAY_EXEC_COMMAND_MISSING"));
        }
        command.to_owned()
    } else if let Some(argv) = operation.get("argv").and_then(Value::as_array) {
        command_from_argv(argv)?
    } else {
        return Err(ControlError::new("ENV_GATEWAY_EXEC_COMMAND_MISSING"));
    };

    let mut body = json!({"command": command});
    if let Some(cwd) = operation.get("cwd").and_then(Value::as_str) {
        body["cwd"] = json!(cwd);
    }
    if let Some(env) = operation.get("env").cloned() {
        body["env"] = env;
    }
    if let Some(timeout_sec) = operation.get("timeout_sec").cloned() {
        body["timeout_sec"] = timeout_sec;
    }
    if let Some(detach) = operation.get("detach").cloned() {
        body["detach"] = detach;
    }
    Ok(body)
}

pub(crate) fn command_from_argv(argv: &[Value]) -> Result<String> {
    let parts: Vec<&str> = argv
        .iter()
        .map(|value| value.as_str())
        .collect::<Option<Vec<_>>>()
        .ok_or_else(|| ControlError::new("ENV_GATEWAY_EXEC_ARGV_INVALID"))?;
    if parts.is_empty() {
        return Err(ControlError::new("ENV_GATEWAY_EXEC_COMMAND_MISSING"));
    }
    if parts.len() >= 3 {
        let shell = parts[0].rsplit('/').next().unwrap_or(parts[0]);
        if matches!(shell, "sh" | "bash" | "ash" | "dash")
            && matches!(parts[1], "-c" | "-lc" | "-ac")
        {
            return Ok(parts[2].to_owned());
        }
    }
    Ok(parts
        .iter()
        .map(|part| shell_quote(part))
        .collect::<Vec<_>>()
        .join(" "))
}

fn shell_quote(value: &str) -> String {
    if value.is_empty() {
        return "''".to_owned();
    }
    if value.bytes().all(|byte| {
        byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-' | b'.' | b'/' | b':' | b'=')
    }) {
        return value.to_owned();
    }
    format!("'{}'", value.replace('\'', "'\"'\"'"))
}

pub(crate) fn normalize_exec_response(mut response: Value) -> Value {
    if response.get("exit_code").is_none() {
        if let Some(return_code) = response.get("return_code").cloned() {
            response
                .as_object_mut()
                .map(|object| object.insert("exit_code".to_owned(), return_code));
        }
    }
    response
}

fn decode_b64_field(response: &Value, keys: &[&str]) -> Result<Vec<u8>> {
    let encoded = keys
        .iter()
        .find_map(|key| response.get(*key).and_then(Value::as_str))
        .ok_or_else(|| ControlError::new("ENV_GATEWAY_DOWNLOAD_INVALID_RESPONSE"))?;
    let bytes = base64::engine::general_purpose::STANDARD
        .decode(encoded)
        .map_err(|_| ControlError::new("ENV_GATEWAY_DOWNLOAD_INVALID_RESPONSE"))?;
    if bytes.len() > MAX_BODY {
        return Err(ControlError::new("RESOURCE_EXHAUSTED"));
    }
    Ok(bytes)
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
    fn create_body_maps_instance_spec_to_gateway_contract() {
        let body = gateway_create_body(&json!({
            "image": "registry.example.com/team/sandbox:latest",
            "user": "alice",
            "cluster_name": "pbox",
            "ttl_seconds": 1800,
            "project": "ailab-evalservice",
            "resources": {"cpu_cores": 2, "memory_bytes": 2147483648_u64, "process_limit": 64, "disk_bytes": 1}
        }))
        .unwrap();
        assert_eq!(body["env"], "registry.example.com/team/sandbox:latest");
        assert_eq!(body["user"], "alice");
        assert_eq!(body["cluster_name"], "pbox");
        assert_eq!(body["ttl_seconds"], 1800);
        assert_eq!(body["extra_params"]["project"], "ailab-evalservice");
        assert_eq!(body["extra_params"]["resources"]["cpu"], 2);
        assert_eq!(body["extra_params"]["resources"]["memory"], 2);
        assert!(body.get("image").is_none());
        assert!(body.get("credential_ref").is_none());
    }

    #[test]
    fn exec_body_accepts_command_or_argv() {
        assert_eq!(
            gateway_exec_body(&json!({"command":"uname -a","cwd":"/root"})).unwrap()["command"],
            "uname -a"
        );
        assert_eq!(
            gateway_exec_body(&json!({"argv":["/bin/sh","-lc","uname -a"],"cwd":"/"})).unwrap()["command"],
            "uname -a"
        );
        assert_eq!(
            gateway_exec_body(&json!({"argv":["/bin/echo","hello world"]})).unwrap()["command"],
            "/bin/echo 'hello world'"
        );
    }

    #[test]
    fn parse_create_handle_accepts_nested_or_flat_response() {
        let nested = parse_create_handle(&json!({
            "ok": true,
            "env": {
                "env_id": "a1b2c3d4e5f60789",
                "url": "http://env-gateway-proxy.example.com/ailab/sbx-1/"
            }
        }))
        .unwrap();
        assert_eq!(nested.env_id, "a1b2c3d4e5f60789");
        assert_eq!(
            nested.url,
            "http://env-gateway-proxy.example.com/ailab/sbx-1"
        );

        let flat = parse_create_handle(&json!({
            "env_id": "env-flat",
            "url": "https://gateway.example/env-flat"
        }))
        .unwrap();
        assert_eq!(flat.env_id, "env-flat");
    }

    #[test]
    fn oversized_http_response_is_rejected_before_body_completion() {
        for chunked in [false, true] {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            let address = listener.local_addr().unwrap();
            let (finished_tx, finished_rx) = std::sync::mpsc::channel();
            let server = thread::spawn(move || {
                let (mut stream, _) = listener.accept().unwrap();
                stream
                    .set_read_timeout(Some(Duration::from_secs(2)))
                    .unwrap();
                stream
                    .set_write_timeout(Some(Duration::from_secs(2)))
                    .unwrap();
                let mut request = Vec::new();
                let mut byte = [0_u8; 1];
                while !request.ends_with(b"\r\n\r\n") {
                    stream.read_exact(&mut byte).unwrap();
                    request.push(byte[0]);
                    assert!(request.len() < 16384);
                }
                assert!(request.starts_with(b"GET /envs/env-large HTTP/1.1\r\n"));
                if chunked {
                    write!(
                        stream,
                        "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n{:x}\r\n",
                        MAX_BODY * 4
                    )
                    .unwrap();
                } else {
                    write!(
                        stream,
                        "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                        MAX_BODY * 4
                    )
                    .unwrap();
                }
                stream.write_all(&vec![b'x'; MAX_BODY + 1]).unwrap();
                stream.flush().unwrap();
                // Do not finish the declared body or send a terminal chunk.
                // The size error must not depend on EOF or the request timeout.
                finished_rx.recv_timeout(Duration::from_secs(4)).unwrap();
            });
            let client = EnvGatewayClient::new(
                &format!("http://{address}"),
                String::new(),
                Duration::from_secs(2),
            )
            .unwrap();
            let result = client.get("env-large");
            finished_tx.send(()).unwrap();
            server.join().unwrap();
            assert_eq!(result.unwrap_err().code, "RESOURCE_EXHAUSTED");
        }
    }

    #[test]
    fn adapter_runs_the_complete_instance_http_lifecycle() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let server = thread::spawn(move || {
            for _ in 0..7 {
                let (mut stream, _) = listener.accept().unwrap();
                let mut request = [0_u8; 16384];
                let size = stream.read(&mut request).unwrap();
                let request = String::from_utf8_lossy(&request[..size]);
                let first = request.lines().next().unwrap_or_default();
                let body_start = request.find("\r\n\r\n").map(|index| index + 4).unwrap_or(0);
                let request_body = &request[body_start..];
                let (status, body) = if first.starts_with("POST /envs ") {
                    assert!(request_body.contains("\"env\":\"sandbox:latest\""));
                    assert!(request_body.contains("\"user\":\"alice\""));
                    assert!(!request_body.contains("\"image\""));
                    (
                        "200 OK",
                        json!({
                            "ok": true,
                            "env": {
                                "env_id": "env-1",
                                "url": format!("http://{address}/instance/env-1/"),
                                "status": "pending"
                            }
                        })
                        .to_string(),
                    )
                } else if first.starts_with("GET /envs/env-1 ") {
                    (
                        "200 OK",
                        json!({
                            "env_id": "env-1",
                            "status": "ready",
                            "url": format!("http://{address}/instance/env-1/")
                        })
                        .to_string(),
                    )
                } else if first.starts_with("GET /instance/env-1/health ") {
                    ("200 OK", json!({"ok": true}).to_string())
                } else if first.starts_with("POST /instance/env-1/exec ") {
                    assert!(request_body.contains("\"command\":\"echo hello\""));
                    assert!(!request_body.contains("\"argv\""));
                    (
                        "200 OK",
                        json!({"stdout":"hello\n","stderr":"","return_code":0}).to_string(),
                    )
                } else if first.starts_with("POST /instance/env-1/upload ") {
                    assert!(request_body.contains("\"target_path\":\"/tmp/a\""));
                    assert!(request_body.contains("\"content_b64\""));
                    assert!(!request_body.contains("\"content\":"));
                    (
                        "200 OK",
                        json!({"ok": true, "target_path": "/tmp/a"}).to_string(),
                    )
                } else if first.starts_with("POST /instance/env-1/download ") {
                    assert!(request_body.contains("\"source_path\":\"/tmp/a\""));
                    (
                        "200 OK",
                        json!({
                            "ok": true,
                            "source_path": "/tmp/a",
                            "content_b64": base64::engine::general_purpose::STANDARD.encode(b"hello")
                        })
                        .to_string(),
                    )
                } else if first.starts_with("DELETE /envs/env-1 ") {
                    (
                        "200 OK",
                        json!({"ok": true, "env_id": "env-1", "deleted": true}).to_string(),
                    )
                } else {
                    ("404 Not Found", "{}".to_owned())
                };
                write!(
                    stream,
                    "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                )
                .unwrap();
            }
        });
        let client = EnvGatewayClient::new(
            &format!("http://{address}"),
            "test-token".into(),
            Duration::from_secs(2),
        )
        .unwrap();
        let handle = client
            .create(&json!({
                "image": "sandbox:latest",
                "user": "alice",
                "cluster_name": "pbox",
                "ttl_seconds": 1800
            }))
            .unwrap();
        client
            .wait_ready(&handle, Duration::from_secs(2), || Ok(()))
            .unwrap();
        let exec = client
            .exec(
                &handle,
                &json!({"argv": ["/bin/sh", "-lc", "echo hello"], "cwd": "/root"}),
            )
            .unwrap();
        assert_eq!(exec["return_code"], 0);
        assert_eq!(exec["exit_code"], 0);
        assert_eq!(
            client.upload(&handle, "/tmp/a", b"hello").unwrap()["ok"],
            true
        );
        assert_eq!(client.download(&handle, "/tmp/a").unwrap(), b"hello");
        client.close(&handle, 1).unwrap();
        server.join().unwrap();
    }
}
