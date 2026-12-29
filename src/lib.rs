#![recursion_limit = "256"]

pub mod admin;
pub mod answer;
pub mod api;
pub mod bench;
pub mod config;
pub mod crawl;
pub mod engine;
pub mod direct_answer_eval;
pub mod eval;
pub mod index;
pub mod process;
pub mod rank;
pub mod scheduler;
pub mod storage;

pub const VERSION: &str = env!("CARGO_PKG_VERSION");
