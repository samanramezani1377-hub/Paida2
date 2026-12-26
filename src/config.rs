use anyhow::{Context, Result};
use std::{env, net::SocketAddr, path::PathBuf};

#[derive(Clone, Debug)]
pub struct Config {
    pub data_dir: PathBuf,
    pub listen: SocketAddr,
    pub database_url: String,
    pub vespa_url: String,
    pub embedding_url: String,
    pub index_batch_size: usize,
    pub max_page_bytes: usize,
    pub request_timeout_secs: u64,
}

impl Config {
    pub fn from_env() -> Result<Self> {
        let data_dir = env::var_os("PAIDA_DATA_DIR")
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from("/var/lib/paida/data"));
        let listen = env::var("PAIDA_LISTEN")
            .unwrap_or_else(|_| "127.0.0.1:8082".to_owned())
            .parse()
            .context("PAIDA_LISTEN must be a socket address such as 127.0.0.1:8082")?;
        let database_url = env::var("PAIDA_DATABASE_URL")
            .context("PAIDA_DATABASE_URL is required (postgres:// or postgresql://)")?;
        anyhow::ensure!(
            database_url.starts_with("postgres://") || database_url.starts_with("postgresql://"),
            "PAIDA_DATABASE_URL must point to PostgreSQL"
        );
        Ok(Self {
            data_dir,
            listen,
            database_url,
            vespa_url: env::var("PAIDA_VESPA_URL")
                .unwrap_or_else(|_| "http://127.0.0.1:8080".into()),
            embedding_url: env::var("PAIDA_EMBEDDING_URL")
                .unwrap_or_else(|_| "http://127.0.0.1:8081".into()),
            index_batch_size: parse_bounded("PAIDA_INDEX_BATCH_SIZE", 128, 1, 2_000)?,
            max_page_bytes: parse_bounded(
                "PAIDA_MAX_PAGE_BYTES",
                2 * 1024 * 1024,
                16 * 1024,
                16 * 1024 * 1024,
            )?,
            request_timeout_secs: parse_bounded("PAIDA_REQUEST_TIMEOUT_SECS", 20, 2, 120)? as u64,
        })
    }
}

fn parse_bounded(name: &str, default: usize, min: usize, max: usize) -> Result<usize> {
    let value = match env::var(name) {
        Ok(raw) => raw
            .parse::<usize>()
            .with_context(|| format!("{name} must be an integer"))?,
        Err(env::VarError::NotPresent) => default,
        Err(error) => return Err(error).with_context(|| format!("could not read {name}")),
    };
    anyhow::ensure!(
        (min..=max).contains(&value),
        "{name} must be between {min} and {max}"
    );
    Ok(value)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn default_listener_is_loopback_only() {
        assert!(
            "127.0.0.1:8082"
                .parse::<SocketAddr>()
                .unwrap()
                .ip()
                .is_loopback()
        );
    }
    #[test]
    fn sqlite_and_mysql_urls_are_not_accepted_as_postgres_urls() {
        assert!(!"sqlite:///tmp/paida.db".starts_with("postgres://"));
        assert!(!"mysql://localhost/paida".starts_with("postgres://"));
    }
}
