//! Recognize structured external SWE Verified image refs and resolve them
//! through Hub DatasetImage records (`registry_image@sha256`).
//!
//! Mapping runs only when the inbound reference matches the configured
//! structure; all other images pass through unchanged.

use regex::Regex;
use serde_json::Value;
use serde_json::json;
use std::collections::HashMap;
use std::path::Path;
use std::sync::Arc;
use uenv_contracts::ControlError;
use uenv_contracts::Result;

/// Default tag shape for pjlab / SWE Verified dialect refs.
pub const DEFAULT_TAG_PATTERN: &str =
    r"^sweb-eval-x86-64-(?P<left>.+)-1776-(?P<right>.+)$";

/// Behavior when structure hits but catalog/Hub has no usable registry image.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Default)]
pub enum OnMiss {
    /// Rewrite Plan.image to the official SWE image name (never the inbound dialect).
    Official,
    /// Fail create with `INSTANCE_IMAGE_MAPPING_NOT_FOUND`.
    #[default]
    Reject,
}

impl OnMiss {
    pub fn parse(raw: &str) -> Option<Self> {
        match raw.trim() {
            "official" => Some(Self::Official),
            "reject" => Some(Self::Reject),
            _ => None,
        }
    }
}

#[derive(Clone, Debug)]
pub struct InstanceImageMapConfig {
    pub enabled: bool,
    pub match_prefixes: Vec<String>,
    pub tag_pattern: String,
    pub official_image_template: String,
    pub require_digest: bool,
    pub on_miss: OnMiss,
    /// Optional Hub resolve URL (`…/api/v1/images/resolve`). Empty disables HTTP.
    pub hub_resolve_url: Option<String>,
    /// Optional Hub ensure URL (`…/api/v1/images/ensure`). Pin+import on miss.
    pub hub_ensure_url: Option<String>,
    pub hub_platform: String,
    pub hub_bearer_token: Option<String>,
    /// Optional PEM trust root for Hub HTTPS (Hub CA may differ from Server CA).
    pub hub_ca_pem: Option<Vec<u8>>,
    /// Transitional DatasetImage catalog (JSON array or `{images:[…]}`).
    pub catalog_path: Option<std::path::PathBuf>,
}

impl Default for InstanceImageMapConfig {
    fn default() -> Self {
        Self {
            enabled: false,
            match_prefixes: Vec::new(),
            tag_pattern: DEFAULT_TAG_PATTERN.to_owned(),
            official_image_template:
                "swebench/sweb.eval.x86_64.{left}_1776_{right}:latest".to_owned(),
            require_digest: true,
            on_miss: OnMiss::Reject,
            hub_resolve_url: None,
            hub_ensure_url: None,
            hub_platform: "linux/amd64".to_owned(),
            hub_bearer_token: None,
            hub_ca_pem: None,
            catalog_path: None,
        }
    }
}

fn hub_http_client(timeout: std::time::Duration, ca_pem: Option<&[u8]>) -> Result<reqwest::blocking::Client> {
    let mut builder = reqwest::blocking::Client::builder().timeout(timeout);
    if let Some(pem) = ca_pem {
        let cert = reqwest::Certificate::from_pem(pem)
            .map_err(|_| ControlError::new("INSTANCE_IMAGE_MAPPING_UNAVAILABLE"))?;
        builder = builder.add_root_certificate(cert);
    }
    builder
        .build()
        .map_err(|_| ControlError::new("INSTANCE_IMAGE_MAPPING_UNAVAILABLE"))
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Recognition {
    pub original: String,
    pub left: String,
    pub right: String,
    pub instance_id: String,
    pub official_image: String,
}

fn recognition_from_parts(original: &str, left: &str, right: &str) -> Recognition {
    let instance_id = format!("{left}__{right}");
    let official_image = format!(
        "swebench/sweb.eval.x86_64.{}:latest",
        instance_id.to_ascii_lowercase().replace("__", "_1776_")
    );
    Recognition {
        original: original.to_owned(),
        left: left.to_owned(),
        right: right.to_owned(),
        instance_id,
        official_image,
    }
}

/// Official Docker Hub floating tag used by SWE Verified / AgentCompass.
/// Mapping must still run so Plan pins Hub `registry_image@sha256` instead of
/// asking Worker to pull Docker Hub (often unauthenticated / rate-limited).
fn recognize_official_swe(image: &str) -> Option<Recognition> {
    let pattern = Regex::new(
        r"^(?:docker\.io/)?swebench/sweb\.eval\.x86_64\.(?P<body>.+):latest$",
    )
    .ok()?;
    let caps = pattern.captures(image)?;
    let body = caps.name("body")?.as_str();
    let (left, right) = body.split_once("_1776_")?;
    if left.is_empty() || right.is_empty() {
        return None;
    }
    Some(recognition_from_parts(image, left, right))
}

/// Pure recognition: returns `None` when mapping must not run.
pub fn recognize(image: &str, config: &InstanceImageMapConfig) -> Result<Option<Recognition>> {
    if !config.enabled {
        return Ok(None);
    }
    let image = image.trim();
    if image.is_empty() {
        return Ok(None);
    }
    // Already a digest reference — do not re-map.
    if image.contains("@sha256:") {
        return Ok(None);
    }
    // Official floating tags bypass dialect prefixes; still resolve via Hub.
    if let Some(hit) = recognize_official_swe(image) {
        return Ok(Some(hit));
    }
    let Some(tag) = image.rsplit_once(':').map(|(_, tag)| tag) else {
        return Ok(None);
    };
    if !config.match_prefixes.is_empty() {
        let matched = config
            .match_prefixes
            .iter()
            .any(|prefix| image.starts_with(prefix.as_str()));
        if !matched {
            return Ok(None);
        }
    } else {
        // Without prefixes, only the tag shape can trigger — still require the
        // SWE dialect tag so ordinary `repo:tag` images are never remapped.
    }
    let pattern = Regex::new(&config.tag_pattern)
        .map_err(|_| ControlError::new("INSTANCE_IMAGE_MAP_PATTERN_INVALID"))?;
    let Some(caps) = pattern.captures(tag) else {
        return Ok(None);
    };
    let left = caps
        .name("left")
        .map(|m| m.as_str())
        .filter(|s| !s.is_empty())
        .ok_or_else(|| ControlError::new("INSTANCE_IMAGE_MAP_PATTERN_INVALID"))?
        .to_owned();
    let right = caps
        .name("right")
        .map(|m| m.as_str())
        .filter(|s| !s.is_empty())
        .ok_or_else(|| ControlError::new("INSTANCE_IMAGE_MAP_PATTERN_INVALID"))?
        .to_owned();
    let mut hit = recognition_from_parts(image, &left, &right);
    if config.official_image_template != "swebench/sweb.eval.x86_64.{left}_1776_{right}:latest" {
        hit.official_image = config
            .official_image_template
            .replace("{left}", &left.to_ascii_lowercase())
            .replace("{right}", &right.to_ascii_lowercase());
    }
    Ok(Some(hit))
}

fn registry_image_has_digest(registry_image: &str) -> bool {
    registry_image
        .rsplit_once('@')
        .is_some_and(|(_, digest)| digest.starts_with("sha256:") && digest.len() > "sha256:".len())
}

/// Look up Hub DatasetImage body for an official image key.
pub trait ImageCatalog: Send + Sync {
    fn lookup(&self, official_image: &str, platform: &str) -> Result<Option<Value>>;
}

#[derive(Default, Clone)]
pub struct MemoryImageCatalog {
    /// key: platform\0image → DatasetImage body
    entries: HashMap<String, Value>,
}

impl MemoryImageCatalog {
    pub fn from_dataset_images(images: impl IntoIterator<Item = Value>) -> Result<Self> {
        let mut entries = HashMap::new();
        for body in images {
            let image = body
                .get("image")
                .and_then(Value::as_str)
                .ok_or_else(|| ControlError::new("INSTANCE_IMAGE_MAP_CATALOG_INVALID"))?;
            let platform = body
                .get("platform")
                .and_then(Value::as_str)
                .unwrap_or("linux/amd64");
            let registry_image = body
                .get("registry_image")
                .and_then(Value::as_str)
                .ok_or_else(|| ControlError::new("INSTANCE_IMAGE_MAP_CATALOG_INVALID"))?;
            if registry_image.is_empty() {
                return Err(ControlError::new("INSTANCE_IMAGE_MAP_CATALOG_INVALID"));
            }
            entries.insert(format!("{platform}\0{image}"), body);
        }
        Ok(Self { entries })
    }

    pub fn load_path(path: &Path) -> Result<Self> {
        let raw = std::fs::read_to_string(path)
            .map_err(|_| ControlError::new("INSTANCE_IMAGE_MAP_CATALOG_UNAVAILABLE"))?;
        let value: Value = serde_json::from_str(&raw)
            .map_err(|_| ControlError::new("INSTANCE_IMAGE_MAP_CATALOG_INVALID"))?;
        let list = match value {
            Value::Array(items) => items,
            Value::Object(map) => map
                .get("images")
                .and_then(Value::as_array)
                .cloned()
                .ok_or_else(|| ControlError::new("INSTANCE_IMAGE_MAP_CATALOG_INVALID"))?,
            _ => return Err(ControlError::new("INSTANCE_IMAGE_MAP_CATALOG_INVALID")),
        };
        Self::from_dataset_images(list)
    }
}

impl ImageCatalog for MemoryImageCatalog {
    fn lookup(&self, official_image: &str, platform: &str) -> Result<Option<Value>> {
        Ok(self
            .entries
            .get(&format!("{platform}\0{official_image}"))
            .cloned())
    }
}

/// HTTP Hub lookup (`POST {url}` with `{"image","platform"}`).
pub struct HubHttpCatalog {
    pub resolve_url: String,
    pub bearer_token: Option<String>,
    pub client: reqwest::blocking::Client,
}

impl ImageCatalog for HubHttpCatalog {
    fn lookup(&self, official_image: &str, platform: &str) -> Result<Option<Value>> {
        let mut request = self.client.post(&self.resolve_url).json(&json!({
            "image": official_image,
            "platform": platform,
        }));
        if let Some(token) = &self.bearer_token {
            request = request.bearer_auth(token);
        }
        let response = request
            .send()
            .map_err(|_| ControlError::new("INSTANCE_IMAGE_MAPPING_UNAVAILABLE"))?;
        let status = response.status();
        if status.as_u16() == 404 {
            return Ok(None);
        }
        if !status.is_success() {
            return Err(ControlError::new("INSTANCE_IMAGE_MAPPING_UNAVAILABLE"));
        }
        let body: Value = response
            .json()
            .map_err(|_| ControlError::new("INSTANCE_IMAGE_MAPPING_UNAVAILABLE"))?;
        if body.get("registry_image").and_then(Value::as_str).is_none() {
            return Ok(None);
        }
        Ok(Some(body))
    }
}

pub struct CompositeCatalog {
    pub local: Option<MemoryImageCatalog>,
    pub hub: Option<HubHttpCatalog>,
}

impl ImageCatalog for CompositeCatalog {
    fn lookup(&self, official_image: &str, platform: &str) -> Result<Option<Value>> {
        if let Some(local) = &self.local
            && let Some(hit) = local.lookup(official_image, platform)?
        {
            return Ok(Some(hit));
        }
        if let Some(hub) = &self.hub {
            return hub.lookup(official_image, platform);
        }
        Ok(None)
    }
}

/// Hub `POST /images/ensure` (may run for many minutes on cold import).
pub struct HubHttpEnsure {
    pub ensure_url: String,
    pub bearer_token: Option<String>,
    pub client: reqwest::blocking::Client,
}

impl HubHttpEnsure {
    pub fn ensure(&self, image_ref: &str, platform: &str) -> Result<Value> {
        let mut request = self.client.post(&self.ensure_url).json(&json!({
            "ref": image_ref,
            "platform": platform,
        }));
        if let Some(token) = &self.bearer_token {
            request = request.bearer_auth(token);
        }
        let response = request
            .send()
            .map_err(|_| ControlError::new("INSTANCE_IMAGE_MAPPING_UNAVAILABLE"))?;
        if !response.status().is_success() {
            return Err(ControlError::new("INSTANCE_IMAGE_MAPPING_UNAVAILABLE"));
        }
        let body: Value = response
            .json()
            .map_err(|_| ControlError::new("INSTANCE_IMAGE_MAPPING_UNAVAILABLE"))?;
        if body.get("registry_image").and_then(Value::as_str).is_none() {
            return Err(ControlError::new("INSTANCE_IMAGE_MAPPING_NOT_FOUND"));
        }
        Ok(body)
    }
}

fn registry_image_from_body(body: &Value, require_digest: bool) -> Option<String> {
    let registry_image = body.get("registry_image").and_then(Value::as_str)?;
    if registry_image.is_empty() {
        return None;
    }
    if require_digest && !registry_image_has_digest(registry_image) {
        return None;
    }
    Some(registry_image.to_owned())
}

pub struct InstanceImageMapper {
    pub config: InstanceImageMapConfig,
    pub catalog: Arc<dyn ImageCatalog>,
    pub hub_ensure: Option<HubHttpEnsure>,
}

impl InstanceImageMapper {
    pub fn from_config(config: InstanceImageMapConfig) -> Result<Self> {
        let local = match &config.catalog_path {
            Some(path) => Some(MemoryImageCatalog::load_path(path)?),
            None => None,
        };
        let ca = config.hub_ca_pem.as_deref();
        let hub = match &config.hub_resolve_url {
            Some(url) if !url.trim().is_empty() => Some(HubHttpCatalog {
                resolve_url: url.clone(),
                bearer_token: config.hub_bearer_token.clone(),
                client: hub_http_client(std::time::Duration::from_secs(30), ca)?,
            }),
            _ => None,
        };
        let hub_ensure = match &config.hub_ensure_url {
            Some(url) if !url.trim().is_empty() => Some(HubHttpEnsure {
                ensure_url: url.clone(),
                bearer_token: config.hub_bearer_token.clone(),
                // Align with Hub import / SDK publication timeout.
                client: hub_http_client(std::time::Duration::from_secs(3700), ca)?,
            }),
            _ => None,
        };
        let has_supply = local.is_some() || hub.is_some() || hub_ensure.is_some();
        if config.enabled && !has_supply && config.on_miss == OnMiss::Reject {
            return Err(ControlError::new("INSTANCE_IMAGE_MAP_CATALOG_UNAVAILABLE"));
        }
        Ok(Self {
            config,
            catalog: Arc::new(CompositeCatalog { local, hub }),
            hub_ensure,
        })
    }

    fn resolve_plan_image(&self, recognized: &Recognition) -> Result<String> {
        let body = self
            .catalog
            .lookup(&recognized.official_image, &self.config.hub_platform)?;
        if let Some(body) = body
            && let Some(registry_image) =
                registry_image_from_body(&body, self.config.require_digest)
        {
            return Ok(registry_image);
        }
        if let Some(ensure) = &self.hub_ensure {
            match ensure.ensure(&recognized.official_image, &self.config.hub_platform) {
                Ok(body) => {
                    if let Some(registry_image) =
                        registry_image_from_body(&body, self.config.require_digest)
                    {
                        return Ok(registry_image);
                    }
                    return Err(ControlError::new("INSTANCE_IMAGE_MAPPING_NOT_FOUND"));
                }
                Err(error) if self.config.on_miss == OnMiss::Official => {
                    let _ = error;
                    return Ok(recognized.official_image.clone());
                }
                Err(error) => return Err(error),
            }
        }
        match self.config.on_miss {
            OnMiss::Official => Ok(recognized.official_image.clone()),
            OnMiss::Reject => Err(ControlError::new("INSTANCE_IMAGE_MAPPING_NOT_FOUND")),
        }
    }

    /// Rewrite `run_spec.instance.image` when recognition hits.
    pub fn apply_run_spec(&self, run_spec: &mut Value) -> Result<Option<Recognition>> {
        if run_spec.get("execution_kind").and_then(Value::as_str) != Some("instance_interaction") {
            return Ok(None);
        }
        let image = run_spec
            .pointer("/instance/image")
            .and_then(Value::as_str)
            .map(str::to_owned);
        let Some(image) = image else {
            return Ok(None);
        };
        let Some(recognized) = recognize(&image, &self.config)? else {
            return Ok(None);
        };
        let plan_image = self.resolve_plan_image(&recognized)?;
        let instance = run_spec
            .get_mut("instance")
            .and_then(Value::as_object_mut)
            .ok_or_else(|| ControlError::new("MISSING_INSTANCE_SPEC"))?;
        instance.insert("image".to_owned(), json!(plan_image));
        let mut extra = match instance.remove("extra_params") {
            Some(Value::Object(map)) => map,
            Some(Value::Null) | None => serde_json::Map::new(),
            Some(_) => return Err(ControlError::new("INVALID_EXTRA_PARAMS")),
        };
        extra.insert("original_image".to_owned(), json!(recognized.original));
        extra.insert("official_image".to_owned(), json!(recognized.official_image));
        extra.insert("mapped_registry_image".to_owned(), json!(plan_image));
        instance.insert("extra_params".to_owned(), Value::Object(extra));
        Ok(Some(recognized))
    }

    pub fn apply_batch(&self, batch: &mut Value) -> Result<()> {
        let Some(run) = batch.get_mut("run_spec") else {
            return Ok(());
        };
        self.apply_run_spec(run)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cfg(prefixes: &[&str]) -> InstanceImageMapConfig {
        InstanceImageMapConfig {
            enabled: true,
            match_prefixes: prefixes.iter().map(|s| (*s).to_owned()).collect(),
            ..InstanceImageMapConfig::default()
        }
    }

    #[test]
    fn recognize_pjlab_verified_tag() {
        let image = "registry.h.pjlab.org.cn/ailab-evalservice/swebench:sweb-eval-x86-64-django-1776-django-11400";
        let hit = recognize(image, &cfg(&["registry.h.pjlab.org.cn/ailab-evalservice/swebench:"]))
            .unwrap()
            .expect("hit");
        assert_eq!(hit.instance_id, "django__django-11400");
        assert_eq!(
            hit.official_image,
            "swebench/sweb.eval.x86_64.django_1776_django-11400:latest"
        );
    }

    #[test]
    fn recognize_official_dockerhub_floating_tag_without_dialect_prefix() {
        // Production match_prefixes only list pjlab dialect; official Hub tags
        // must still map so Worker does not pull Docker Hub anonymously.
        let c = cfg(&["registry.h.pjlab.org.cn/ailab-evalservice/swebench:"]);
        let image = "swebench/sweb.eval.x86_64.django_1776_django-13449:latest";
        let hit = recognize(image, &c).unwrap().expect("official hit");
        assert_eq!(hit.instance_id, "django__django-13449");
        assert_eq!(hit.official_image, image);
        assert_eq!(hit.original, image);
        let prefixed = "docker.io/swebench/sweb.eval.x86_64.astropy_1776_astropy-12907:latest";
        let hit = recognize(prefixed, &c).unwrap().expect("docker.io official");
        assert_eq!(hit.instance_id, "astropy__astropy-12907");
        assert_eq!(
            hit.official_image,
            "swebench/sweb.eval.x86_64.astropy_1776_astropy-12907:latest"
        );
    }

    #[test]
    fn recognize_left_with_hyphen() {
        let image = "registry.h.pjlab.org.cn/ailab-evalservice/swebench:sweb-eval-x86-64-sphinx-doc-1776-sphinx-8595";
        let hit = recognize(image, &cfg(&["registry.h.pjlab.org.cn/ailab-evalservice/swebench:"]))
            .unwrap()
            .expect("hit");
        assert_eq!(hit.instance_id, "sphinx-doc__sphinx-8595");
        assert_eq!(
            hit.official_image,
            "swebench/sweb.eval.x86_64.sphinx-doc_1776_sphinx-8595:latest"
        );
    }

    #[test]
    fn skips_ubuntu_and_digest_and_wrong_prefix() {
        let c = cfg(&["registry.h.pjlab.org.cn/ailab-evalservice/swebench:"]);
        assert!(recognize("docker.io/library/ubuntu:22.04", &c).unwrap().is_none());
        assert!(
            recognize(
                "registry.example/uenv/img@sha256:abcdef0123456789",
                &c
            )
            .unwrap()
            .is_none()
        );
        assert!(
            recognize(
                "docker.io/swebench:sweb-eval-x86-64-django-1776-django-11400",
                &c
            )
            .unwrap()
            .is_none()
        );
        assert!(
            recognize(
                "registry.h.pjlab.org.cn/ailab-evalservice/swebench:sweb-eval-x86-64-django-11400",
                &c
            )
            .unwrap()
            .is_none()
        );
    }

    #[test]
    fn disabled_never_triggers() {
        let mut c = cfg(&["registry.h.pjlab.org.cn/ailab-evalservice/swebench:"]);
        c.enabled = false;
        assert!(
            recognize(
                "registry.h.pjlab.org.cn/ailab-evalservice/swebench:sweb-eval-x86-64-django-1776-django-11400",
                &c
            )
            .unwrap()
            .is_none()
        );
    }

    #[test]
    fn apply_rewrites_and_rejects_miss() {
        let catalog = MemoryImageCatalog::from_dataset_images([json!({
            "image": "swebench/sweb.eval.x86_64.django_1776_django-11400:latest",
            "platform": "linux/amd64",
            "registry_image": "registry.example/uenv/django-11400@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
        })])
        .unwrap();
        let mapper = InstanceImageMapper {
            config: cfg(&["registry.h.pjlab.org.cn/ailab-evalservice/swebench:"]),
            catalog: Arc::new(catalog),
            hub_ensure: None,
        };
        let mut run = json!({
            "execution_kind": "instance_interaction",
            "instance": {
                "image": "registry.h.pjlab.org.cn/ailab-evalservice/swebench:sweb-eval-x86-64-django-1776-django-11400",
            }
        });
        mapper.apply_run_spec(&mut run).unwrap().unwrap();
        assert!(
            run["instance"]["image"]
                .as_str()
                .unwrap()
                .contains("@sha256:")
        );
        assert_eq!(
            run["instance"]["extra_params"]["original_image"],
            "registry.h.pjlab.org.cn/ailab-evalservice/swebench:sweb-eval-x86-64-django-1776-django-11400"
        );

        let mut miss = json!({
            "execution_kind": "instance_interaction",
            "instance": {
                "image": "registry.h.pjlab.org.cn/ailab-evalservice/swebench:sweb-eval-x86-64-django-1776-django-99999",
            }
        });
        let err = mapper.apply_run_spec(&mut miss).unwrap_err();
        assert_eq!(err.code, "INSTANCE_IMAGE_MAPPING_NOT_FOUND");
    }

    #[test]
    fn apply_miss_rewrites_to_official_when_on_miss_official() {
        let mut config = cfg(&["registry.h.pjlab.org.cn/ailab-evalservice/swebench:"]);
        config.on_miss = OnMiss::Official;
        let mapper = InstanceImageMapper {
            config,
            catalog: Arc::new(MemoryImageCatalog::default()),
            hub_ensure: None,
        };
        let mut run = json!({
            "execution_kind": "instance_interaction",
            "instance": {
                "image": "registry.h.pjlab.org.cn/ailab-evalservice/swebench:sweb-eval-x86-64-django-1776-django-99999",
            }
        });
        mapper.apply_run_spec(&mut run).unwrap().unwrap();
        assert_eq!(
            run["instance"]["image"],
            "swebench/sweb.eval.x86_64.django_1776_django-99999:latest"
        );
        assert_eq!(
            run["instance"]["extra_params"]["original_image"],
            "registry.h.pjlab.org.cn/ailab-evalservice/swebench:sweb-eval-x86-64-django-1776-django-99999"
        );
        assert_eq!(
            run["instance"]["extra_params"]["official_image"],
            "swebench/sweb.eval.x86_64.django_1776_django-99999:latest"
        );
        assert!(
            !run["instance"]["image"]
                .as_str()
                .unwrap()
                .contains("pjlab.org.cn")
        );
    }

    #[test]
    fn apply_leaves_ubuntu_unchanged() {
        let catalog = MemoryImageCatalog::default();
        let mapper = InstanceImageMapper {
            config: cfg(&["registry.h.pjlab.org.cn/ailab-evalservice/swebench:"]),
            catalog: Arc::new(catalog),
            hub_ensure: None,
        };
        let mut run = json!({
            "execution_kind": "instance_interaction",
            "instance": {"image": "docker.io/library/ubuntu:22.04"}
        });
        assert!(mapper.apply_run_spec(&mut run).unwrap().is_none());
        assert_eq!(run["instance"]["image"], "docker.io/library/ubuntu:22.04");
    }

    #[test]
    fn from_config_allows_official_without_catalog() {
        let mut config = cfg(&["registry.h.pjlab.org.cn/ailab-evalservice/swebench:"]);
        config.on_miss = OnMiss::Official;
        config.catalog_path = None;
        config.hub_resolve_url = None;
        InstanceImageMapper::from_config(config).unwrap();
    }
}
