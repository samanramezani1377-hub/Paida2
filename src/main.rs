use std::{path::PathBuf, sync::Arc, time::Duration};

use anyhow::{Context, Result};
use axum::serve;
use clap::{Parser, Subcommand};
use paida::{
    VERSION,
    admin::initialize_token,
    bench::run_synthetic_benchmark,
    config::Config,
    crawl::{self, FetchLimits},
    engine::Engine,
    eval::run_synthetic_eval,
    storage::Storage,
};
use tracing::info;
use tracing_subscriber::EnvFilter;
use url::Url;

#[derive(Debug, Parser)]
#[command(name = "paida", version = VERSION, about = "Independent Persian-first web search engine")]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Debug, Subcommand)]
enum Command {
    /// Start the API, indexer and crawler control loop.
    Serve {
        #[arg(long, env = "PAIDA_LISTEN")]
        listen: Option<String>,
    },
    /// Add a public HTTP(S) URL to the local crawl queue.
    Seed {
        #[arg(long)]
        url: String,
    },
    /// Create the first admin bearer token (shown once).
    AdminInit,
    /// Create and verify a local Paida2 database backup.
    Backup {
        #[arg(long)]
        output: PathBuf,
    },
    /// Restore a Paida2 backup into a new, empty data directory.
    Restore {
        #[arg(long)]
        source: PathBuf,
        #[arg(long)]
        data_dir: PathBuf,
    },
    /// Check database integrity and print local engine statistics.
    Check,
    /// Evaluate relevance on a synthetic corpus.
    Eval,
    /// Benchmark storage, indexing and search using synthetic documents.
    Bench {
        #[arg(long, default_value_t = 5_000)]
        rows: usize,
    },
}

#[tokio::main]
async fn main() -> Result<()> {
    tracing_subscriber::fmt()
        .with_env_filter(
            EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info")),
        )
        .init();

    let cli = Cli::parse();
    match cli.command {
        Command::Serve { listen } => {
            let mut config = Config::from_env()?;
            if let Some(listen) = listen {
                config.listen = listen
                    .parse()
                    .context("--listen must be a socket address")?;
            }
            std::fs::create_dir_all(&config.data_dir)?;
            let engine = Arc::new(Engine::open(
                &config.data_dir,
                config.index_writer_memory,
                FetchLimits {
                    max_bytes: config.max_page_bytes,
                    timeout: Duration::from_secs(config.request_timeout_secs),
                    connect_timeout: Duration::from_secs(5),
                },
            )?);
            let listener = tokio::net::TcpListener::bind(config.listen)
                .await
                .with_context(|| format!("could not bind {}", config.listen))?;
            info!(version = VERSION, address = %config.listen, data_dir = %config.data_dir.display(), "Paida2 started");
            let indexer =
                tokio::spawn(Arc::clone(&engine).run_index_maintenance(config.index_batch_size));
            let crawler = tokio::spawn(Arc::clone(&engine).run_crawler(10));
            let backupter = tokio::spawn(Arc::clone(&engine).run_backup_maintenance());
            let app = paida::api::router(Arc::clone(&engine));
            let result = serve(listener, app)
                .with_graceful_shutdown(shutdown_signal())
                .await;
            engine.shutdown();
            indexer.abort();
            crawler.abort();
            backupter.abort();
            result.context("HTTP server failed")?;
        }
        Command::Seed { url } => {
            let canonical =
                crawl::validate_url(&Url::parse(&url).context("--url must be an absolute URL")?)
                    .map(|_| url.clone());
            let url = canonical.map_err(|err| anyhow::anyhow!(err))?;
            let parsed = Url::parse(&url)?;
            let host = parsed
                .host_str()
                .context("URL has no host")?
                .to_ascii_lowercase();
            let config = Config::from_env()?;
            let storage = Storage::open(&config.data_dir)?;
            let inserted = storage.enqueue(&url, &host, 0, 1.0, paida::engine::unix_now())?;
            if inserted {
                println!("seed queued: {url}");
            } else {
                println!("seed already exists: {url}");
            }
        }
        Command::AdminInit => {
            let config = Config::from_env()?;
            let token = initialize_token(&config.data_dir)?;
            println!("Administrator token (copy it now; it is not stored in plaintext):\n{token}");
            println!("Use it as Authorization: Bearer <token> for /admin API requests.");
        }
        Command::Backup { output } => {
            let config = Config::from_env()?;
            let storage = Storage::open(&config.data_dir)?;
            storage.backup_to(&output)?;
            println!("verified backup created: {}", output.display());
        }
        Command::Restore { source, data_dir } => {
            Storage::restore_new(&source, &data_dir)?;
            println!(
                "verified backup restored to new data directory: {}",
                data_dir.display()
            );
        }
        Command::Check => {
            let config = Config::from_env()?;
            let storage = Storage::open(&config.data_dir)?;
            storage.integrity_check()?;
            println!("{}", serde_json::to_string_pretty(&storage.stats()?)?);
        }
        Command::Eval => {
            let report = run_synthetic_eval()?;
            println!("{}", serde_json::to_string_pretty(&report)?);
        }
        Command::Bench { rows } => {
            let report = run_synthetic_benchmark(rows)?;
            println!("{}", serde_json::to_string_pretty(&report)?);
        }
    }
    Ok(())
}

async fn shutdown_signal() {
    let ctrl_c = async {
        let _ = tokio::signal::ctrl_c().await;
    };
    #[cfg(unix)]
    let terminate = async {
        if let Ok(mut signal) =
            tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
        {
            signal.recv().await;
        }
    };
    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();
    tokio::select! { _ = ctrl_c => {}, _ = terminate => {} }
}
