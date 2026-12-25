use std::{
    net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr},
    time::Duration,
};

use anyhow::{Context, Result, bail};
use futures_util::StreamExt;
use reqwest::{Client, StatusCode, redirect::Policy};
use serde::Serialize;
use tokio::net::lookup_host;
use url::Url;

pub const USER_AGENT: &str = "PaidaBot/0.2 (+https://github.com/samanramezani1377-hub/Paida2)";
const MAX_REDIRECTS: usize = 5;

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
            let port = current.port_or_known_default().context("URL has no port")?;
            let client = Client::builder()
                .no_proxy()
                .redirect(Policy::none())
                .connect_timeout(self.limits.connect_timeout)
                .timeout(self.limits.timeout)
                .user_agent(USER_AGENT)
                .resolve_to_addrs(host, &addresses)
                .build()
                .context("could not build safe HTTP client")?;

            let mut response = client
                .get(current.clone())
                .send()
                .await
                .with_context(|| format!("request failed for {current}"))?;
            let status = response.status();

            if is_redirect(status) {
                if redirects == MAX_REDIRECTS {
                    bail!("redirect limit exceeded");
                }
                let location = response
                    .headers()
                    .get(reqwest::header::LOCATION)
                    .context("redirect response has no Location header")?
                    .to_str()
                    .context("redirect Location is not valid text")?;
                let next = current.join(location).context("invalid redirect target")?;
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
                .is_some_and(|len| len > self.limits.max_bytes as u64)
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
    if let url::Host::Ipv4(ip) = host {
        if !is_public_ip(IpAddr::V4(ip)) {
            bail!("non-public destination address rejected");
        }
    }
    if let url::Host::Ipv6(ip) = host {
        if !is_public_ip(IpAddr::V6(ip)) {
            bail!("non-public destination address rejected");
        }
    }
    Ok(())
}

pub fn is_public_ip(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(ip) => public_v4(ip),
        IpAddr::V6(ip) => public_v6(ip),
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
        || (a == 192 && b == 0 && c == 0)
        || (a == 192 && b == 0 && c == 2)
        || (a == 198 && (b == 18 || b == 19))
        || (a == 198 && b == 51 && c == 100)
        || (a == 203 && b == 0 && c == 113))
}

fn public_v6(ip: Ipv6Addr) -> bool {
    if let Some(v4) = ip.to_ipv4() {
        return public_v4(v4);
    }
    let segments = ip.segments();
    let global_unicast = segments[0] & 0xe000 == 0x2000;
    let documentation = segments[0] == 0x2001 && segments[1] == 0x0db8;
    global_unicast
        && !documentation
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
    let addresses = lookup_host((host, port))
        .await
        .with_context(|| format!("DNS resolution failed for {host}"))?
        .collect::<Vec<_>>();
    if addresses.is_empty() {
        bail!("DNS returned no addresses for {host}");
    }
    if addresses.iter().any(|address| !is_public_ip(address.ip())) {
        bail!("DNS answer for {host} contains a non-public address");
    }
    Ok(addresses)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn blocks_private_and_special_ipv4_ranges() {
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
        ] {
            assert!(
                !is_public_ip(raw.parse().unwrap()),
                "{raw} should be rejected"
            );
        }
        assert!(is_public_ip("1.1.1.1".parse().unwrap()));
        assert!(is_public_ip("8.8.8.8".parse().unwrap()));
    }

    #[test]
    fn blocks_non_global_ipv6_ranges() {
        for raw in ["::1", "::", "fc00::1", "fe80::1", "ff02::1", "2001:db8::1"] {
            assert!(
                !is_public_ip(raw.parse().unwrap()),
                "{raw} should be rejected"
            );
        }
        assert!(is_public_ip("2606:4700:4700::1111".parse().unwrap()));
    }

    #[test]
    fn rejects_non_http_schemes_credentials_and_nonstandard_ports() {
        assert!(validate_url(&Url::parse("file:///etc/passwd").unwrap()).is_err());
        assert!(validate_url(&Url::parse("http://user:pass@example.com/").unwrap()).is_err());
        assert!(validate_url(&Url::parse("http://example.com:8080/").unwrap()).is_err());
        assert!(validate_url(&Url::parse("http://127.0.0.1/").unwrap()).is_err());
        assert!(validate_url(&Url::parse("https://example.com/").unwrap()).is_ok());
    }
}
