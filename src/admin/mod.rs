use std::sync::atomic::{AtomicBool, Ordering};

#[derive(Default)]
pub struct EngineControl {
    running: AtomicBool,
}

impl EngineControl {
    pub fn is_running(&self) -> bool {
        self.running.load(Ordering::Acquire)
    }

    pub fn set_running(&self, running: bool) {
        self.running.store(running, Ordering::Release);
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
}
