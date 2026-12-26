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
#[command(name = "paida", version = VERSION, about = "Independent Persian-first hybrid search engine")]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Debug, Subcommand)]
enum Command {
    Serve {
        #[arg(long, env = "PAIDA_LISTEN")]
        listen: Option<String>,
    },
    Seed {
        #[arg(long)]
        url: String,
    },
    AdminInit,
    Backup {
        #[arg(long)]
        output: PathBuf,
    },
    Restore {
        #[arg(long)]
        source: PathBuf,
        #[arg(long, env = "PAIDA_RESTORE_DATABASE_URL")]
        database_url: String,
    },
    Check,
    Eval,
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

    match Cli::parse().command {
        Command::Serve { listen } => {
            let mut config = Config::from_env()?;
            if let Some(listen) = listen {
                config.listen = listen
                    .parse()
                    .context("--listen must be a socket address")?;
            }
            std::fs::create_dir_all(&config.data_dir)?;
            let engine = Arc::new(
                Engine::open(
                    &config.data_dir,
                    &config.database_url,
                    &config.vespa_url,
                    &config.embedding_url,
                    FetchLimits {
                        max_bytes: config.max_page_bytes,
                        timeout: Duration::from_secs(config.request_timeout_secs),
                        connect_timeout: Duration::from_secs(5),
                    },
                )
                .await?,
            );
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
            backupter.abort();
            let _ = crawler.await;
            result.context("HTTP server failed")?;
        }
        Command::Seed { url } => {
            let parsed = Url::parse(&url).context("--url must be an absolute URL")?;
            crawl::validate_url(&parsed)?;
            let host = parsed
                .host_str()
                .context("URL has no host")?
                .to_ascii_lowercase();
            let config = Config::from_env()?;
            let storage = Storage::open(&config.database_url).await?;
            let inserted = storage
                .enqueue(&url, &host, 0, 1.0, paida::engine::unix_now())
                .await?;
            println!(
                "{}: {url}",
                if inserted {
                    "seed queued"
                } else {
                    "seed already exists"
                }
            );
        }
        Command::AdminInit => {
            let config = Config::from_env()?;
            let token = initialize_token(&config.data_dir)?;
            println!("Administrator token (copy it now; it is not stored in plaintext):\n{token}");
            println!("Use it as Authorization: Bearer <token> for /admin API requests.");
        }
        Command::Backup { output } => {
            let config = Config::from_env()?;
            let storage = Storage::open(&config.database_url).await?;
            storage.backup_to(&output)?;
            println!("verified PostgreSQL backup created: {}", output.display());
        }
        Command::Restore {
            source,
            database_url,
        } => {
            Storage::restore_new(&source, &database_url)?;
            println!("verified Paida2 PostgreSQL dump restored into the empty target database");
        }
        Command::Check => {
            let config = Config::from_env()?;
            let storage = Storage::open(&config.database_url).await?;
            storage.integrity_check().await?;
            println!("{}", serde_json::to_string_pretty(&storage.stats().await?)?);
        }
        Command::Eval => println!("{}", serde_json::to_string_pretty(&run_synthetic_eval())?),
        Command::Bench { rows } => println!(
            "{}",
            serde_json::to_string_pretty(&run_synthetic_benchmark(rows))?
        ),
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
