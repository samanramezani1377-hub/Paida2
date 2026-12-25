pub mod admin;
pub mod api;
pub mod config;
pub mod crawl;
pub mod engine;
pub mod index;
pub mod process;
pub mod rank;
pub mod storage;

pub const VERSION: &str = env!("CARGO_PKG_VERSION");
