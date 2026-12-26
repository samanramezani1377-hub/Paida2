pub mod sitemap;

use std::{
    collections::HashMap,
    net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr},
    sync::Arc,
    time::{Duration, Instant},
};

use anyhow::{Context, Result, bail};
use reqwest::{Client, StatusCode, redirect::Policy};
use serde::Serialize;
use sha2::{Digest, Sha256};
use tokio::{
    net::lookup_host,
    sync::{Mutex, OwnedMutexGuard},
    time::sleep_until,
};
use url::Url;

use crate::{
    process::{self, ExtractedMedia},
    storage::{LinkRecord, MediaRecord, PageRecord, Storage},
};

pub const USER_AGENT: &str = "PaidaBot/0.2 (+https://github.com/samanramezani1377-hub/Paida2)";
const MAX_REDIRECTS: usize = 5;
const MAX_CRAWL_DEPTH: u32 = 12;
const ROBOTS_TTL_SECS: i64 = 86_400;
const DEFAULT_CRAWL_DELAY: Duration = Duration::from_secs(1);

#[derive(Clone, Debug)]
pub struct FetchLimits {
    pub max_bytes: usize,
    pub timeout: Duration,
    pub connect_timeout: Duration,
}
impl Default for FetchLimits {
    fn default() -> Self {
        Self {
            max_bytes: 2 * 1024 * 1024,
            timeout: Duration::from_secs(20),
            connect_timeout: Duration::from_secs(5),
        }
    }
}

#[derive(Clone, Debug, Serialize)]
pub struct FetchMetadata {
    pub requested_url: String,
    pub final_url: String,
    pub status: u16,
    pub content_type: Option<String>,
    pub robots_header: Option<String>,
    pub bytes: usize,
    pub redirects: usize,
}
#[derive(Clone, Debug)]
pub struct FetchResponse {
    pub metadata: FetchMetadata,
    pub body: Vec<u8>,
}
#[derive(Clone)]
pub struct Fetcher {
    limits: FetchLimits,
}

impl Fetcher {
    pub fn new(limits: FetchLimits) -> Self {
        Self { limits }
    }

    pub async fn get(&self, url: &Url) -> Result<FetchResponse> {
        validate_url(url)?;
        let requested_url = url.to_string();
        let mut current = url.clone();

        for redirects in 0..=MAX_REDIRECTS {
            let addresses = resolve_public(&current).await?;
            let host = current.host_str().context("URL has no host")?;
            let client = Client::builder()
                .no_proxy()
                .redirect(Policy::none())
                .connect_timeout(self.limits.connect_timeout)
                .timeout(self.limits.timeout)
                .user_agent(USER_AGENT)
                .resolve_to_addrs(host, &addresses)
                .build()?;
            let mut response = client.get(current.clone()).send().await?;
            let status = response.status();

            if is_redirect(status) {
                if redirects == MAX_REDIRECTS {
                    bail!("redirect limit exceeded");
                }
                let location = response
                    .headers()
                    .get(reqwest::header::LOCATION)
                    .context("redirect response has no Location header")?
                    .to_str()?;
                let next = current.join(location)?;
                validate_url(&next)?;
                if current.scheme() == "https" && next.scheme() == "http" {
                    bail!("HTTPS-to-HTTP redirect downgrade rejected");
                }
                current = next;
                continue;
            }

            let content_type = response
                .headers()
                .get(reqwest::header::CONTENT_TYPE)
                .and_then(|v| v.to_str().ok())
                .map(str::to_owned);
            let robots_header = response
                .headers()
                .get("x-robots-tag")
                .and_then(|v| v.to_str().ok())
                .map(str::to_owned);
            if response
                .content_length()
                .is_some_and(|n| n > self.limits.max_bytes as u64)
            {
                bail!("response exceeds configured body limit");
            }
            let mut body = Vec::new();
            while let Some(chunk) = response.chunk().await? {
                if body.len().saturating_add(chunk.len()) > self.limits.max_bytes {
                    bail!("response exceeds configured body limit");
                }
                body.extend_from_slice(&chunk);
            }
            return Ok(FetchResponse {
                metadata: FetchMetadata {
                    requested_url,
                    final_url: current.to_string(),
                    status: status.as_u16(),
                    content_type,
                    robots_header,
                    bytes: body.len(),
                    redirects,
                },
                body,
            });
        }
        bail!("redirect loop ended unexpectedly")
    }
}

fn is_redirect(status: StatusCode) -> bool {
    matches!(status.as_u16(), 301 | 302 | 303 | 307 | 308)
}

pub fn validate_url(url: &Url) -> Result<()> {
    if !matches!(url.scheme(), "http" | "https") {
        bail!("only HTTP and HTTPS URLs are allowed");
    }
    if !url.username().is_empty() || url.password().is_some() {
        bail!("credentials in URLs are not allowed");
    }
    let host = url.host().context("URL has no host")?;
    let port = url.port_or_known_default().context("URL has no port")?;
    if !matches!(port, 80 | 443) {
        bail!("only HTTP and HTTPS standard ports are allowed");
    }
    match host {
        url::Host::Ipv4(ip) if !is_public_ip(IpAddr::V4(ip)) => {
            bail!("non-public destination address rejected")
        }
        url::Host::Ipv6(ip) if !is_public_ip(IpAddr::V6(ip)) => {
            bail!("non-public destination address rejected")
        }
        _ => {}
    }
    Ok(())
}

pub fn is_public_ip(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => public_v4(v4),
        IpAddr::V6(v6) => public_v6(v6),
    }
}
fn public_v4(ip: Ipv4Addr) -> bool {
    let [a, b, c, _] = ip.octets();
    !(ip.is_unspecified()
        || ip.is_loopback()
        || ip.is_private()
        || ip.is_link_local()
        || ip.is_broadcast()
        || ip.is_multicast()
        || a == 0
        || a >= 240
        || (a == 100 && (64..=127).contains(&b))
        || (a == 192 && b == 0 && (c == 0 || c == 2))
        || (a == 198 && (b == 18 || b == 19))
        || (a == 198 && b == 51 && c == 100)
        || (a == 203 && b == 0 && c == 113))
}
fn public_v6(ip: Ipv6Addr) -> bool {
    if let Some(v4) = ip.to_ipv4() {
        return public_v4(v4);
    }
    let s = ip.segments();
    (s[0] & 0xe000 == 0x2000)
        && !(s[0] == 0x2001 && s[1] == 0x0db8)
        && !ip.is_loopback()
        && !ip.is_unspecified()
        && !ip.is_multicast()
}
async fn resolve_public(url: &Url) -> Result<Vec<SocketAddr>> {
    let host = url.host_str().context("URL has no host")?;
    let port = url.port_or_known_default().context("URL has no port")?;
    if let Ok(ip) = host.parse::<IpAddr>() {
        if !is_public_ip(ip) {
            bail!("non-public destination address rejected");
        }
        return Ok(vec![SocketAddr::new(ip, port)]);
    }
    let addresses = lookup_host((host, port)).await?.collect::<Vec<_>>();
    if addresses.is_empty() || addresses.iter().any(|a| !is_public_ip(a.ip())) {
        bail!("DNS answer is empty or contains a non-public address");
    }
    Ok(addresses)
}

#[derive(Clone, Debug)]
struct Rule {
    allow: bool,
    pattern: String,
}
#[derive(Clone, Debug)]
struct RobotsPolicy {
    rules: Vec<Rule>,
    delay: Duration,
    sitemaps: Vec<String>,
}
impl RobotsPolicy {
    fn parse(body: &str) -> Self {
        let mut groups: Vec<(Vec<String>, Vec<Rule>, Option<Duration>)> = Vec::new();
        let (mut agents, mut rules, mut delay, mut has_rules) =
            (Vec::new(), Vec::new(), None, false);
        let mut sitemaps = Vec::new();
        for raw in body.lines() {
            let line = raw.split('#').next().unwrap_or("").trim();
            let Some((key, value)) = line.split_once(':') else {
                continue;
            };
            let key = key.trim().to_ascii_lowercase();
            let value = value.trim();
            match key.as_str() {
                "user-agent" => {
                    if has_rules {
                        groups.push((
                            std::mem::take(&mut agents),
                            std::mem::take(&mut rules),
                            delay.take(),
                        ));
                        has_rules = false;
                    }
                    if !value.is_empty() {
                        agents.push(value.to_ascii_lowercase());
                    }
                }
                "allow" | "disallow" if !agents.is_empty() && !value.is_empty() => {
                    rules.push(Rule {
                        allow: key == "allow",
                        pattern: value.to_owned(),
                    });
                    has_rules = true;
                }
                "sitemap" if !value.is_empty() => sitemaps.push(value.to_owned()),
                "crawl-delay" if !agents.is_empty() => {
                    if let Ok(value) = value.parse::<f64>()
                        && value.is_finite()
                        && value >= 0.0
                    {
                        delay = Some(Duration::from_secs_f64(value.min(3600.0)));
                        has_rules = true;
                    }
                }
                _ => {}
            }
        }
        if !agents.is_empty() {
            groups.push((agents, rules, delay));
        }

        let mut selected = Vec::new();
        let mut chosen_delay: Option<Duration> = None;
        for (agents, rules, delay) in groups {
            if agents.iter().any(|a| a == "*" || a.contains("paidabot")) {
                selected.extend(rules);
                if let Some(d) = delay {
                    chosen_delay = Some(chosen_delay.map_or(d, |old| old.max(d)));
                }
            }
        }
        Self {
            rules: selected,
            delay: chosen_delay
                .unwrap_or(DEFAULT_CRAWL_DELAY)
                .max(Duration::from_millis(250)),
            sitemaps,
        }
    }

    fn allows(&self, url: &Url) -> bool {
        let target = url
            .query()
            .map_or_else(|| url.path().to_owned(), |q| format!("{}?{q}", url.path()));
        let mut best: Option<(usize, bool)> = None;
        for rule in &self.rules {
            if !wildcard_match(&rule.pattern, &target) {
                continue;
            }
            let specificity = rule
                .pattern
                .trim_end_matches('$')
                .bytes()
                .filter(|b| *b != b'*')
                .count();
            if best.is_none_or(|(n, allow)| {
                specificity > n || (specificity == n && rule.allow && !allow)
            }) {
                best = Some((specificity, rule.allow));
            }
        }
        best.is_none_or(|(_, allow)| allow)
    }
}
fn wildcard_match(pattern: &str, value: &str) -> bool {
    let end = pattern.ends_with('$');
    let pattern = pattern.strip_suffix('$').unwrap_or(pattern);
    let mut rest = value;
    let mut first = true;
    for part in pattern.split('*').filter(|p| !p.is_empty()) {
        if first {
            let Some(next) = rest.strip_prefix(part) else {
                return false;
            };
            rest = next;
        } else if let Some(i) = rest.find(part) {
            rest = &rest[i + part.len()..];
        } else {
            return false;
        }
        first = false;
    }
    !end || rest.is_empty()
}

async fn load_robots(
    storage: &Storage,
    fetcher: &Fetcher,
    url: &Url,
    now: i64,
) -> Result<RobotsPolicy> {
    let origin = url.origin().ascii_serialization();
    let body = if let Some(body) = storage.robots(&origin, now).await? {
        body
    } else {
        let response = fetcher.get(&url.join("/robots.txt")?).await?;
        let body = match response.metadata.status {
            200..=299 => response.body,
            401 | 403 => b"User-agent: *\nDisallow: /".to_vec(),
            404 | 410 => Vec::new(),
            500..=599 => bail!(
                "temporary HTTP {} while fetching robots.txt",
                response.metadata.status
            ),
            status => bail!("unexpected HTTP {status} while fetching robots.txt"),
        };
        storage
            .save_robots(&origin, &body, now, now + ROBOTS_TTL_SECS)
            .await?;
        body
    };
    Ok(RobotsPolicy::parse(&String::from_utf8_lossy(&body)))
}

fn charset(content_type: Option<&str>) -> Option<&str> {
    content_type?.split(';').find_map(|part| {
        let (key, value) = part.trim().split_once('=')?;
        key.trim()
            .eq_ignore_ascii_case("charset")
            .then(|| value.trim().trim_matches('"').trim_matches('\''))
    })
}
fn robots_directive(html: &str, header: Option<&str>, directive: &str) -> bool {
    if header.is_some_and(|h| h.to_ascii_lowercase().contains(directive)) {
        return true;
    }
    let doc = scraper::Html::parse_document(html);
    let selector = scraper::Selector::parse("meta[name='robots'],meta[name='paidabot']")
        .expect("static selector");
    doc.select(&selector).any(|node| {
        node.value().attr("content").is_some_and(|value| {
            value
                .to_ascii_lowercase()
                .split(',')
                .any(|item| item.trim() == directive)
        })
    })
}
fn content_hash(title: &str, description: &str, body: &str) -> String {
    let mut hash = Sha256::new();
    hash.update(title.as_bytes());
    hash.update([0]);
    hash.update(description.as_bytes());
    hash.update([0]);
    hash.update(body.as_bytes());
    hash.finalize()
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}
fn retry_delay(attempts: u32, status: Option<u16>) -> i64 {
    if status == Some(429) {
        return 900;
    }
    3_i64.saturating_mul(1_i64 << attempts.min(10)).min(3600)
}
fn is_html(content_type: Option<&str>, body: &[u8]) -> bool {
    content_type
        .map(|v| {
            let v = v.to_ascii_lowercase();
            v.contains("text/html") || v.contains("application/xhtml+xml")
        })
        .unwrap_or_else(|| {
            body.starts_with(b"<html")
                || body.starts_with(b"<!doctype html")
                || body.starts_with(b"<!DOCTYPE html")
        })
}

async fn acquire_host_lock(
    locks: &Mutex<HashMap<String, Arc<Mutex<()>>>>,
    host: &str,
) -> OwnedMutexGuard<()> {
    let lock = {
        let mut locks = locks.lock().await;
        let lock = Arc::clone(
            locks
                .entry(host.to_owned())
                .or_insert_with(|| Arc::new(Mutex::new(()))),
        );
        // Keep only locks currently used by a worker when the map grows large.
        if locks.len() > 8_192 {
            locks.retain(|_, candidate| Arc::strong_count(candidate) > 1);
        }
        lock
    };
    lock.lock_owned().await
}

pub async fn crawl_batch(
    storage: &Storage,
    fetcher: &Fetcher,
    batch_size: usize,
    throttle: &Mutex<HashMap<String, Instant>>,
    host_locks: &Mutex<HashMap<String, Arc<Mutex<()>>>>,
) -> Result<usize> {
    let batch = storage.claim_due(unix_now(), batch_size).await?;
    let mut completed = 0;
    for item in batch {
        let url = match Url::parse(&item.url) {
            Ok(url) => url,
            Err(_) => {
                storage.finish_queue_item(&item.url).await?;
                completed += 1;
                continue;
            }
        };
        if validate_url(&url).is_err() || item.depth > MAX_CRAWL_DEPTH {
            storage.finish_queue_item(&item.url).await?;
            completed += 1;
            continue;
        }
        let host = url.host_str().unwrap_or_default().to_ascii_lowercase();
        // Serialize work per origin so concurrent workers do not stampede robots.txt
        // or claim multiple simultaneous fetches for the same host.
        let _host_guard = acquire_host_lock(host_locks, &host).await;
        let policy = match load_robots(storage, fetcher, &url, unix_now()).await {
            Ok(policy) => policy,
            Err(error) => {
                storage
                    .retry_queue_item(
                        &item.url,
                        unix_now() + retry_delay(item.attempts, None),
                        &error.to_string(),
                    )
                    .await?;
                continue;
            }
        };
        // Reserve a per-host request slot atomically. Multiple workers can operate
        // concurrently, but their request start times still respect robots crawl-delay.
        let request_start = {
            let mut gates = throttle.lock().await;
            let now = Instant::now();
            if gates.len() > 8_192 {
                gates.retain(|_, next| *next > now);
            }
            let start = gates.get(&host).copied().unwrap_or(now).max(now);
            gates.insert(host.clone(), start + policy.delay);
            start
        };
        sleep_until(request_start.into()).await;

        // Respect sitemap declarations. When absent, probe the two common index locations once.
        let mut sitemap_urls = policy.sitemaps.clone();
        if sitemap_urls.is_empty() {
            if let Ok(value) = url.join("/sitemap.xml") {
                sitemap_urls.push(value.to_string());
            }
            if let Ok(value) = url.join("/sitemap_index.xml") {
                sitemap_urls.push(value.to_string());
            }
        }
        for sitemap_url in sitemap_urls {
            let Ok(sitemap_url) = Url::parse(&sitemap_url) else {
                continue;
            };
            if validate_url(&sitemap_url).is_err() {
                continue;
            }
            let Some(sitemap_host) = sitemap_url.host_str() else {
                continue;
            };
            storage
                .enqueue_sitemap(
                    sitemap_url.as_str(),
                    &sitemap_host.to_ascii_lowercase(),
                    unix_now(),
                )
                .await?;
        }

        if !policy.allows(&url) {
            storage.finish_queue_item(&item.url).await?;
            completed += 1;
            continue;
        }

        if item.kind == "sitemap" {
            match fetcher.get(&url).await {
                Ok(response) if (200..300).contains(&response.metadata.status) => {
                    match sitemap::parse_locations(&response.body) {
                        Ok(locations) => {
                            let is_index = sitemap::is_sitemap_index(&response.body);
                            for location in locations {
                                let Some(canonical) = process::canonicalize_url(&location) else {
                                    continue;
                                };
                                let Ok(target) = Url::parse(&canonical) else {
                                    continue;
                                };
                                if validate_url(&target).is_err() {
                                    continue;
                                }
                                let Some(target_host) = target.host_str() else {
                                    continue;
                                };
                                if is_index
                                    || target.path().to_ascii_lowercase().ends_with(".xml")
                                    || target.path().to_ascii_lowercase().ends_with(".xml.gz")
                                {
                                    storage
                                        .enqueue_sitemap(
                                            target.as_str(),
                                            &target_host.to_ascii_lowercase(),
                                            unix_now(),
                                        )
                                        .await?;
                                } else {
                                    storage
                                        .enqueue(
                                            target.as_str(),
                                            &target_host.to_ascii_lowercase(),
                                            0,
                                            0.25,
                                            unix_now(),
                                        )
                                        .await?;
                                }
                            }
                            storage.finish_queue_item(&item.url).await?;
                            completed += 1;
                        }
                        Err(error) => {
                            storage
                                .retry_queue_item(
                                    &item.url,
                                    unix_now() + retry_delay(item.attempts, None),
                                    &error.to_string(),
                                )
                                .await?;
                        }
                    }
                }
                Ok(response)
                    if response.metadata.status == 429
                        || (500..600).contains(&response.metadata.status) =>
                {
                    storage
                        .retry_queue_item(
                            &item.url,
                            unix_now() + retry_delay(item.attempts, Some(response.metadata.status)),
                            &format!("Sitemap HTTP {}", response.metadata.status),
                        )
                        .await?;
                }
                Ok(_) => {
                    storage.finish_queue_item(&item.url).await?;
                    completed += 1;
                }
                Err(error) => {
                    storage
                        .retry_queue_item(
                            &item.url,
                            unix_now() + retry_delay(item.attempts, None),
                            &error.to_string(),
                        )
                        .await?;
                }
            }
            continue;
        }

        match fetcher.get(&url).await {
            Ok(response) => {
                let status = response.metadata.status;
                if (200..300).contains(&status)
                    && is_html(response.metadata.content_type.as_deref(), &response.body)
                {
                    let html = process::decode(
                        &response.body,
                        charset(response.metadata.content_type.as_deref()),
                    );
                    if robots_directive(
                        &html,
                        response.metadata.robots_header.as_deref(),
                        "noindex",
                    ) {
                        storage.finish_queue_item(&item.url).await?;
                        completed += 1;
                        continue;
                    }
                    let final_url = Url::parse(&response.metadata.final_url).unwrap_or(url);
                    let page = process::extract(&final_url, &html);
                    let final_host = final_url.host_str().unwrap_or(&host).to_ascii_lowercase();
                    let text = page.text.chars().take(100_000).collect::<String>();
                    let digest = content_hash(&page.title, &page.description, &text);
                    let persian = text.chars().any(|c| matches!(c as u32, 0x0600..=0x06ff));
                    storage
                        .save_page(&PageRecord {
                            url: response.metadata.final_url.clone(),
                            host: final_host,
                            canonical_url: page.canonical_url.clone(),
                            title: page.title,
                            description: page.description,
                            body: text,
                            language: if persian {
                                "fa".into()
                            } else {
                                page.language.clone()
                            },
                            content_hash: digest,
                            published_at: page.published_at,
                            fetched_at: unix_now(),
                            http_status: status,
                        })
                        .await?;
                    let mut links = Vec::new();
                    if !robots_directive(
                        &html,
                        response.metadata.robots_header.as_deref(),
                        "nofollow",
                    ) {
                        for link in &page.links {
                            let Ok(link_url) = Url::parse(&link.url) else {
                                continue;
                            };
                            let Some(link_host) = link_url.host_str() else {
                                continue;
                            };
                            links.push(LinkRecord {
                                url: link.url.clone(),
                                anchor: link.anchor.clone(),
                                host: link_host.to_ascii_lowercase(),
                                depth: item.depth.saturating_add(1),
                            });
                        }
                    }
                    let media = page.media.iter().map(media_record).collect::<Vec<_>>();
                    storage
                        .save_edges(&response.metadata.final_url, &links, &media, unix_now())
                        .await?;
                    storage.finish_queue_item(&item.url).await?;
                    completed += 1;
                } else if status == 429 || (500..600).contains(&status) {
                    storage
                        .retry_queue_item(
                            &item.url,
                            unix_now() + retry_delay(item.attempts, Some(status)),
                            &format!("HTTP {status}"),
                        )
                        .await?;
                } else {
                    storage.finish_queue_item(&item.url).await?;
                    completed += 1;
                }
            }
            Err(error) => {
                storage
                    .retry_queue_item(
                        &item.url,
                        unix_now() + retry_delay(item.attempts, None),
                        &error.to_string(),
                    )
                    .await?;
            }
        }
    }
    Ok(completed)
}
fn media_record(media: &ExtractedMedia) -> MediaRecord {
    MediaRecord {
        url: media.url.clone(),
        media_type: media.media_type.clone(),
        title: media.title.clone(),
        description: media.description.clone(),
        width: media.width,
        height: media.height,
    }
}
pub fn unix_now() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs() as i64
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rejects_private_special_and_non_global_addresses() {
        for raw in [
            "127.0.0.1",
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",
            "100.64.0.1",
            "192.0.2.1",
            "198.51.100.1",
            "203.0.113.1",
            "224.0.0.1",
            "::1",
            "::",
            "fc00::1",
            "fe80::1",
            "ff02::1",
            "2001:db8::1",
        ] {
            assert!(
                !is_public_ip(raw.parse().unwrap()),
                "{raw} should be rejected"
            );
        }
        assert!(is_public_ip("1.1.1.1".parse().unwrap()));
        assert!(is_public_ip("2606:4700:4700::1111".parse().unwrap()));
    }
    #[test]
    fn rejects_unsafe_schemes_credentials_and_ports() {
        assert!(validate_url(&Url::parse("file:///etc/passwd").unwrap()).is_err());
        assert!(validate_url(&Url::parse("http://user:pass@example.com/").unwrap()).is_err());
        assert!(validate_url(&Url::parse("http://example.com:8080/").unwrap()).is_err());
        assert!(validate_url(&Url::parse("http://127.0.0.1/").unwrap()).is_err());
        assert!(validate_url(&Url::parse("https://example.com/").unwrap()).is_ok());
    }
    #[test]
    fn robots_allow_wins_on_tie_and_longer_rule_wins() {
        let p = RobotsPolicy::parse(
            "User-agent: *\nDisallow: /private\nAllow: /private/public\nDisallow: /tmp$",
        );
        assert!(!p.allows(&Url::parse("https://example.test/private/file").unwrap()));
        assert!(p.allows(&Url::parse("https://example.test/private/public/page").unwrap()));
        assert!(!p.allows(&Url::parse("https://example.test/tmp").unwrap()));
        assert!(p.allows(&Url::parse("https://example.test/tmp-more").unwrap()));
    }
    #[test]
    fn robots_groups_and_wildcards_are_scoped_to_user_agent() {
        let p = RobotsPolicy::parse(
            "User-agent: OtherBot\nDisallow: /\n\nUser-agent: PaidaBot\nDisallow: /*?session=*\nAllow: /public",
        );
        assert!(!p.allows(&Url::parse("https://example.test/private?session=abc").unwrap()));
        assert!(p.allows(&Url::parse("https://example.test/public").unwrap()));
        assert!(p.allows(&Url::parse("https://example.test/private").unwrap()));
    }
}
