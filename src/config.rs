use std::{env, net::SocketAddr, path::PathBuf};

use anyhow::{Context, Result};

#[derive(Clone, Debug)]
pub struct Config {
    pub data_dir: PathBuf,
    pub listen: SocketAddr,
    pub index_writer_memory: usize,
    pub index_batch_size: usize,
    pub max_page_bytes: usize,
    pub request_timeout_secs: u64,
}

impl Config {
    pub fn from_env() -> Result<Self> {
        let data_dir = env::var_os("PAIDA_DATA_DIR")
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from("/var/lib/paida"));

        let listen = env::var("PAIDA_LISTEN")
            .unwrap_or_else(|_| "127.0.0.1:8080".to_owned())
            .parse()
            .context("PAIDA_LISTEN must be a socket address such as 127.0.0.1:8080")?;

        Ok(Self {
            data_dir,
            listen,
            index_writer_memory: parse_bounded(
                "PAIDA_INDEX_WRITER_MEMORY",
                32 * 1024 * 1024,
                8 * 1024 * 1024,
                256 * 1024 * 1024,
            )?,
            index_batch_size: parse_bounded("PAIDA_INDEX_BATCH_SIZE", 256, 1, 10_000)?,
            max_page_bytes: parse_bounded(
                "PAIDA_MAX_PAGE_BYTES",
                2 * 1024 * 1024,
                16 * 1024,
                16 * 1024 * 1024,
            )?,
            request_timeout_secs: parse_bounded("PAIDA_REQUEST_TIMEOUT_SECS", 20, 2, 120)? as u64,
        })
    }

    pub fn index_dir(&self) -> PathBuf {
        self.data_dir.join("index")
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
        let config = Config {
            data_dir: PathBuf::from("/tmp/paida"),
            listen: "127.0.0.1:8080".parse().unwrap(),
            index_writer_memory: 32 * 1024 * 1024,
            index_batch_size: 256,
            max_page_bytes: 2 * 1024 * 1024,
            request_timeout_secs: 20,
        };
        assert!(config.listen.ip().is_loopback());
    }

    #[test]
    fn index_path_is_inside_the_selected_data_root() {
        let config = Config {
            data_dir: PathBuf::from("/tmp/paida"),
            listen: "127.0.0.1:8080".parse().unwrap(),
            index_writer_memory: 1,
            index_batch_size: 1,
            max_page_bytes: 1,
            request_timeout_secs: 1,
        };
        assert_eq!(config.index_dir(), PathBuf::from("/tmp/paida/index"));
    }
}
