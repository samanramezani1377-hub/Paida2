use std::io::{self, Write};
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

use anyhow::{Context, Result};
use clap::{Parser, Subcommand};
use paida::{admin, api, backup, bench, engine, eval, index::SearchIndex, migrate, store::Store};

#[derive(Parser)]
#[command(about = "Paida: independent search engine", version = paida::VERSION)]
struct Cli {
    #[arg(long, default_value = "data")]
    data: PathBuf,
    #[command(subcommand)]
    cmd: Cmd,
}

#[derive(Subcommand)]
enum Cmd {
    /// Run search, the admin panel and the engine
    Serve {
        #[arg(long, default_value = "127.0.0.1:8080")]
        addr: SocketAddr,
    },
    /// Create the first administrator from a local SSH session
    AdminInit {
        username: String,
        /// Read the password from one line of standard input (for automation)
        #[arg(long)]
        password_stdin: bool,
    },
    /// Back up the data now (safe while the service runs)
    Backup,
    /// Replace the data with the backup (stop the service first)
    Restore,
    /// Copy and verify an existing Paida data directory into `--data`
    Migrate {
        #[arg(long)]
        from: PathBuf,
        #[arg(long)]
        images_db: Option<PathBuf>,
        #[arg(long)]
        admin_db: Option<PathBuf>,
    },
    /// Measure hit@10 and MRR on a TSV file: query<TAB>accepted URL parts (a|b)
    Eval {
        file: PathBuf,
        /// Rank without the bonus for inbound links, for comparison
        #[arg(long)]
        no_links: bool,
    },
    /// Load test with synthetic pages, in an empty data directory
    Bench {
        #[arg(long, default_value_t = 100_000)]
        pages: usize,
        #[arg(long, default_value_t = 300)]
        queries: usize,
    },
}

fn start_news_backfill(data: PathBuf) {
    tokio::spawn(async move {
        loop {
            let path = data.clone();
            match tokio::task::spawn_blocking(move || Store::backfill_news_batch(&path, 1_000))
                .await
            {
                Ok(Ok(true)) => break,
                Ok(Ok(false)) => tokio::time::sleep(Duration::from_millis(100)).await,
                Ok(Err(error)) => {
                    eprintln!("news classification paused; it will retry: {error:#}");
                    tokio::time::sleep(Duration::from_secs(2)).await;
                }
                Err(error) => {
                    eprintln!("news worker failed; it will retry: {error}");
                    tokio::time::sleep(Duration::from_secs(2)).await;
                }
            }
        }
    });
}

fn read_password(from_stdin: bool) -> Result<String> {
    let mut password = String::new();
    if from_stdin {
        io::stdin()
            .read_line(&mut password)
            .context("خواندن رمز عبور")?;
    } else {
        print!("رمز عبور مدیر (حداقل ۱۲ نویسه): ");
        io::stdout().flush()?;
        let hidden = Command::new("stty")
            .arg("-echo")
            .status()
            .context("برای ورود امن رمز، دستور stty و یک ترمینال SSH لازم است")?;
        if !hidden.success() {
            anyhow::bail!("ترمینال اجازه مخفی‌کردن رمز را نداد");
        }
        let read = io::stdin().read_line(&mut password);
        let _ = Command::new("stty").arg("echo").status();
        println!();
        read.context("خواندن رمز عبور")?;
    }
    Ok(password.trim_end_matches(['\r', '\n']).to_string())
}

async fn serve(data: &Path, addr: SocketAddr) -> Result<()> {
    // Held until the process ends.
    let _lock = backup::lock(data)?;
    let admin_db = admin::db_path(data);
    if backup::take_restore_request(data)? {
        println!("restoring the backup");
        backup::restore(data, &admin_db, &backup::default_dir(data))?;
    }
    admin::validate_setup(data)?;
    let admin_router = admin::router(data.to_path_buf())?;
    let mut router = api::router(data.to_path_buf())?;
    let _media_index_worker = paida::media_index::start_worker(data.to_path_buf())?;
    start_news_backfill(data.to_path_buf());
    if let Some(admin_addr) = admin::admin_addr()? {
        // The panel gets its own listener (the WireGuard address); the public
        // listener then does not serve /admin at all.
        anyhow::ensure!(
            admin_addr != addr,
            "PAIDA_ADMIN_ADDR باید با آدرس جست‌وجوی عمومی فرق کند"
        );
        let admin_listener = tokio::net::TcpListener::bind(admin_addr).await?;
        println!("admin panel listening on http://{admin_addr}");
        tokio::spawn(async move {
            let served = axum::serve(
                admin_listener,
                admin_router.into_make_service_with_connect_info::<SocketAddr>(),
            )
            .await;
            if let Err(e) = served {
                eprintln!("admin listener stopped: {e}");
            }
        });
    } else {
        router = router.merge(admin_router);
    }
    let listener = tokio::net::TcpListener::bind(addr).await?;
    println!("listening on http://{addr}");
    engine::spawn(data.to_path_buf(), admin_db)?;
    axum::serve(
        listener,
        router.into_make_service_with_connect_info::<SocketAddr>(),
    )
    .await?;
    Ok(())
}

#[tokio::main]
async fn main() -> Result<()> {
    let cli = Cli::parse();
    let data = cli.data;
    match cli.cmd {
        Cmd::Serve { addr } => serve(&data, addr).await?,
        Cmd::AdminInit {
            username,
            password_stdin,
        } => {
            let password = read_password(password_stdin)?;
            admin::init_first_manager(&data, &username, &password)?;
            println!("حساب مدیر کل ساخته شد. رمز را در محل امن نگه دارید.");
        }
        Cmd::Backup => {
            let dir = backup::default_dir(&data);
            backup::backup(&data, &admin::db_path(&data), &dir)?;
            println!("backup written to {}", dir.display());
        }
        Cmd::Restore => {
            let _lock = backup::lock(&data)?;
            backup::restore(&data, &admin::db_path(&data), &backup::default_dir(&data))?;
            println!("restored");
        }
        Cmd::Migrate {
            from,
            images_db,
            admin_db,
        } => {
            let _lock = backup::lock(&data)?;
            let sources = migrate::Sources {
                from,
                images_db,
                admin_db,
            };
            let report = migrate::migrate(&sources, &data, &admin::db_path(&data))?;
            println!("{}", serde_json::to_string_pretty(&report)?);
        }
        Cmd::Eval { file, no_links } => {
            let store = Store::open(&data)?;
            let mut index = SearchIndex::open_current(&data, &store)?;
            index.use_links = !no_links;
            let text = std::fs::read_to_string(file)?;
            println!("{}", eval::run(&index, &store, &text)?);
        }
        Cmd::Bench { pages, queries } => {
            let r = bench::run(&data, pages, queries)?;
            println!(
                "result pages={} insert_s={:.0} index_s={:.0} schedule_ms={:.0} \
                 query_p50_ms={:.1} query_p95_ms={:.1} page50_ms={:.1} disk_mb={}",
                r.pages,
                r.insert_secs,
                r.index_secs,
                r.schedule_ms,
                r.query_p50_ms,
                r.query_p95_ms,
                r.deep_page_ms,
                r.disk_bytes / 1_000_000
            );
        }
    }
    Ok(())
}
