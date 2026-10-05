//! Server configuration loaded via figment (defaults < YAML file < env vars).
//!
//! Environment variables use the `UENV_HUB_` prefix with `__` as the nesting
//! separator, e.g. `UENV_HUB_SERVER__PORT=8080`.

use figment::Figment;
use figment::providers::Env;
use figment::providers::Format;
use figment::providers::Serialized;
use figment::providers::Toml;
use figment::providers::Yaml;
use serde::Deserialize;
use serde::Serialize;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    pub server: ServerConfig,
    #[serde(default)]
    pub tls: Option<TlsConfig>,
    pub database: DatabaseConfig,
    pub rate_limit: RateLimitConfig,
    pub cors: CorsConfig,
    #[serde(default)]
    pub packages: PackagesConfig,
    #[serde(default)]
    pub images: ImagesConfig,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TlsConfig {
    pub certificate: std::path::PathBuf,
    pub private_key: std::path::PathBuf,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ServerConfig {
    pub host: String,
    pub port: u16,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DatabaseConfig {
    pub url: String,
    pub max_connections: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RateLimitConfig {
    pub enabled: bool,
    /// Max requests per second per client IP.
    pub requests_per_second: u64,
    pub burst: u32,
    /// Only these direct peers may supply X-Forwarded-For client addresses.
    #[serde(default)]
    pub trusted_proxies: Vec<std::net::IpAddr>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CorsConfig {
    /// Allowed origins; `["*"]` allows any origin.
    pub allow_origins: Vec<String>,
}

/// Content-addressed storage used by the unified package and data registry.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PackagesConfig {
    /// Hub administrator sets the directory; registry upload/download handlers use it.
    pub artifact_dir: String,
}

/// Hub-owned registry access. Dataset publishers never select an executable.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ImagesConfig {
    pub registry: String,
    pub platform: String,
}
impl Default for ImagesConfig {
    fn default() -> Self {
        Self {
            registry: String::new(),
            platform: "linux/amd64".into(),
        }
    }
}

impl Default for PackagesConfig {
    fn default() -> Self {
        Self {
            artifact_dir: "data/artifacts".into(),
        }
    }
}

impl Default for Config {
    fn default() -> Self {
        Self {
            tls: None,
            server: ServerConfig {
                host: "0.0.0.0".into(),
                port: 8080,
            },
            database: DatabaseConfig {
                url: "sqlite://uenv-hub.db".into(),
                max_connections: 16,
            },
            rate_limit: RateLimitConfig {
                enabled: true,
                requests_per_second: 50,
                burst: 100,
                trusted_proxies: Vec::new(),
            },
            cors: CorsConfig {
                allow_origins: vec!["*".into()],
            },
            packages: PackagesConfig::default(),
            images: ImagesConfig::default(),
        }
    }
}

impl Config {
    /// Load configuration, optionally from a YAML file path. Existing .toml deployments remain readable.
    pub fn load(path: Option<&str>) -> Result<Self, Box<figment::Error>> {
        let mut fig = Figment::from(Serialized::defaults(Config::default()));
        if let Some(path) = path {
            fig = if std::path::Path::new(path)
                .extension()
                .is_some_and(|ext| ext == "toml")
            {
                fig.merge(Toml::file(path))
            } else {
                fig.merge(Yaml::file(path))
            };
        }
        fig = fig.merge(
            Env::prefixed("UENV_HUB_")
                .ignore(&["CONFIG", "URL"])
                .split("__"),
        );
        let mut config: Self = fig.extract().map_err(Box::new)?;
        if let Some(root) = uenv_common::configuration::installation_root()
            .map_err(|e| Box::new(figment::Error::from(e.to_string())))?
        {
            config.resolve_paths(&root);
        }
        Ok(config)
    }

    pub fn resolve_paths(&mut self, root: &std::path::Path) {
        if let Some(tls) = &mut self.tls {
            uenv_common::configuration::resolve(root, &mut tls.certificate);
            uenv_common::configuration::resolve(root, &mut tls.private_key);
        }
        fn resolve(root: &std::path::Path, value: &mut String) {
            let mut path = std::path::PathBuf::from(&*value);
            uenv_common::configuration::resolve(root, &mut path);
            *value = path.to_string_lossy().into_owned();
        }
        resolve(root, &mut self.packages.artifact_dir);
        if let Some(file) = self.database.url.strip_prefix("sqlite://") {
            let (path, query) = file.split_once('?').unwrap_or((file, ""));
            if path != ":memory:" {
                if std::path::Path::new(path).is_relative() {
                    self.database.url = format!(
                        "sqlite://{}{}{}",
                        root.join(path).display(),
                        if query.is_empty() { "" } else { "?" },
                        query
                    );
                }
            }
        }
    }

    pub fn bind_addr(&self) -> String {
        let host = &self.server.host;
        if host.contains(':') && !host.starts_with('[') {
            format!("[{host}]:{}", self.server.port)
        } else {
            format!("{host}:{}", self.server.port)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn ipv6_listeners_are_valid_socket_addresses() {
        let mut config = Config::default();
        for host in ["::1", "[::1]", "::"] {
            config.server.host = host.into();
            let address: std::net::SocketAddr = config.bind_addr().parse().unwrap();
            assert!(address.is_ipv6());
            assert_eq!(address.port(), config.server.port);
        }
    }
    #[test]
    fn client_and_cli_environment_do_not_become_service_fields() {
        figment::Jail::expect_with(|jail| {
            jail.create_file("hub.yaml", "server:\n  port: 19120\n")?;
            jail.set_env("UENV_HUB_CONFIG", "hub.yaml");
            jail.set_env("UENV_HUB_URL", "https://hub.example.invalid");
            jail.set_env("UENV_HUB_SERVER__PORT", "19220");
            assert_eq!(Config::load(Some("hub.yaml")).unwrap().server.port, 19220);
            jail.create_file("retired.yaml", "auth: {}\n")?;
            assert!(Config::load(Some("retired.yaml")).is_err());
            jail.set_env("UENV_HUB_TYPO", "bad");
            assert!(Config::load(Some("hub.yaml")).is_err());
            Ok(())
        });
    }

    #[test]
    fn installation_root_is_independent_of_cwd_and_keeps_database_options() {
        figment::Jail::expect_with(|jail| {
            jail.create_file(
                "hub.yaml",
                "database:\n  url: sqlite://state/hub.db?mode=rwc\n",
            )?;
            jail.set_env("UENV_INSTALL_ROOT", "/srv/uenv-example");
            let config = Config::load(Some("hub.yaml")).unwrap();
            assert_eq!(
                config.database.url,
                "sqlite:///srv/uenv-example/state/hub.db?mode=rwc"
            );
            assert_eq!(
                config.packages.artifact_dir,
                "/srv/uenv-example/data/artifacts"
            );
            jail.set_env("UENV_HUB_DATABASE__URL", "sqlite::memory:");
            assert_eq!(
                Config::load(Some("hub.yaml")).unwrap().database.url,
                "sqlite::memory:"
            );
            jail.set_env("UENV_HUB_DATABASE__URL", "sqlite://:memory:?cache=shared");
            assert_eq!(
                Config::load(Some("hub.yaml")).unwrap().database.url,
                "sqlite://:memory:?cache=shared"
            );
            jail.set_env("UENV_INSTALL_ROOT", "relative");
            assert!(Config::load(Some("hub.yaml")).is_err());
            Ok(())
        });
    }

    #[test]
    fn yaml_and_legacy_toml_keep_defaults_and_environment_precedence() {
        figment::Jail::expect_with(|jail| {
            jail.create_file("hub.yaml", "# Local Hub\nserver:\n  port: 19120\n")?;
            jail.create_file("hub.toml", "[server]\nport = 19120\n")?;
            for path in ["hub.yaml", "hub.toml"] {
                let config = Config::load(Some(path)).unwrap();
                assert_eq!(config.server.port, 19120);
                assert_eq!(config.database.max_connections, 16);
            }
            jail.set_env("UENV_HUB_SERVER__PORT", "19220");
            assert_eq!(Config::load(Some("hub.yaml")).unwrap().server.port, 19220);
            jail.create_file("bad.yaml", "server:\n  port: not-a-number\n")?;
            assert!(Config::load(Some("bad.yaml")).is_ok()); // Env wins over the file.
            jail.create_file("bad.yaml", "database:\n  max_connections: not-a-number\n")?;
            assert!(Config::load(Some("bad.yaml")).is_err());
            Ok(())
        });
    }
}
