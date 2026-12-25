use std::{path::PathBuf, sync::Arc};

use anyhow::{Context, Result};
use axum::serve;
use clap::{Parser, Subcommand};
use paida::{VERSION, config::Config, engine::Engine, storage::Storage};
use tracing::info;
use tracing_subscriber::EnvFilter;

#[derive(Debug, Parser)]
#[command(name = "paida", version = VERSION, about = "Independent Persian-first web search engine")]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Debug, Subcommand)]
enum Command {
    /// Start the API and background index maintenance.
    Serve {
        #[arg(long, env = "PAIDA_LISTEN")]
        listen: Option<String>,
    },
    /// Create a verified backup of the Paida2 database.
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
            let engine = Arc::new(Engine::open(&config.data_dir, config.index_writer_memory)?);
            let listener = tokio::net::TcpListener::bind(config.listen)
                .await
                .with_context(|| format!("could not bind {}", config.listen))?;
            info!(version = VERSION, address = %config.listen, data_dir = %config.data_dir.display(), "Paida2 started");
            let maintenance =
                tokio::spawn(Arc::clone(&engine).run_index_maintenance(config.index_batch_size));
            let app = paida::api::router(Arc::clone(&engine));
            let result = serve(listener, app)
                .with_graceful_shutdown(shutdown_signal())
                .await;
            engine.stop();
            maintenance.abort();
            result.context("HTTP server failed")?;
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
