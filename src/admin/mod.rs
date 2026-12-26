use std::{
    fs::{self, File, OpenOptions},
    io::{Read, Write},
    path::Path,
    sync::atomic::{AtomicBool, Ordering},
};

use anyhow::{Context, Result, bail};
use sha2::{Digest, Sha256};

#[derive(Default)]
pub struct EngineControl {
    desired_running: AtomicBool,
}

impl EngineControl {
    pub fn is_running(&self) -> bool {
        self.desired_running.load(Ordering::Acquire)
    }

    pub fn set_running(&self, running: bool) {
        self.desired_running.store(running, Ordering::Release);
    }
}

#[derive(Clone, Copy, Debug, serde::Serialize)]
pub struct EngineStatus {
    pub running: bool,
}

impl From<&EngineControl> for EngineStatus {
    fn from(control: &EngineControl) -> Self {
        Self {
            running: control.is_running(),
        }
    }
}

/// Generate a one-time administrator bearer token. Only its SHA-256 digest is stored.
pub fn initialize_token(data_dir: &Path) -> Result<String> {
    fs::create_dir_all(data_dir)?;
    let hash_path = data_dir.join("admin.token.sha256");
    if hash_path.exists() {
        bail!(
            "an administrator token is already initialized; rotate it explicitly instead of overwriting it"
        );
    }

    let mut random = [0u8; 32];
    File::open("/dev/urandom")
        .context("secure token generation requires /dev/urandom on this platform")?
        .read_exact(&mut random)?;
    let token = random
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect::<String>();
    let digest = token_digest(&token);

    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut file = options
        .open(&hash_path)
        .with_context(|| format!("could not create {}", hash_path.display()))?;
    writeln!(file, "{digest}")?;
    file.sync_all()?;
    Ok(token)
}

/// Generate a high-entropy one-time bearer secret and its stored digest.
pub fn generate_admin_token() -> Result<(String, String)> {
    let mut random = [0u8; 32];
    File::open("/dev/urandom")
        .context("secure token generation requires /dev/urandom on this platform")?
        .read_exact(&mut random)?;
    let token = random
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect::<String>();
    let digest = token_digest(&token);
    Ok((token, digest))
}

pub fn verify_token(data_dir: &Path, candidate: &str) -> bool {
    if candidate.len() < 32 || candidate.len() > 256 {
        return false;
    }
    let expected = match fs::read_to_string(data_dir.join("admin.token.sha256")) {
        Ok(value) => value.trim().to_ascii_lowercase(),
        Err(_) => return false,
    };
    constant_time_eq(expected.as_bytes(), token_digest(candidate).as_bytes())
}

pub fn token_digest(token: &str) -> String {
    Sha256::digest(token.as_bytes())
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

fn constant_time_eq(left: &[u8], right: &[u8]) -> bool {
    if left.len() != right.len() {
        return false;
    }
    let mut difference = 0u8;
    for (a, b) in left.iter().zip(right) {
        difference |= a ^ b;
    }
    difference == 0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn control_state_is_explicit_and_observable() {
        let state = EngineControl::default();
        assert!(!state.is_running());
        state.set_running(true);
        assert!(state.is_running());
        state.set_running(false);
        assert!(!state.is_running());
    }

    #[test]
    fn token_is_stored_as_digest_and_cannot_be_overwritten() {
        let dir = tempfile::tempdir().unwrap();
        let token = initialize_token(dir.path()).unwrap();
        assert!(verify_token(dir.path(), &token));
        assert!(!verify_token(
            dir.path(),
            "wrong-token-value-that-is-long-enough"
        ));
        let saved = fs::read_to_string(dir.path().join("admin.token.sha256")).unwrap();
        assert!(!saved.contains(&token));
        assert!(initialize_token(dir.path()).is_err());
    }
}
