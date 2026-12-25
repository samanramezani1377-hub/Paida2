use std::io::{Cursor, Read};

use anyhow::{Result, bail};
use flate2::read::GzDecoder;
use scraper::{Html, Selector};

const MAX_SITEMAP_UNCOMPRESSED_BYTES: usize = 10 * 1024 * 1024;
const MAX_SITEMAP_LOCATIONS: usize = 50_000;

fn decoded(bytes: &[u8]) -> Result<Vec<u8>> {
    if bytes.starts_with(&[0x1f, 0x8b]) {
        let decoder = GzDecoder::new(Cursor::new(bytes));
        let mut limited = decoder.take((MAX_SITEMAP_UNCOMPRESSED_BYTES + 1) as u64);
        let mut output = Vec::new();
        limited.read_to_end(&mut output)?;
        if output.len() > MAX_SITEMAP_UNCOMPRESSED_BYTES {
            bail!("decompressed sitemap exceeds the 10 MiB limit");
        }
        Ok(output)
    } else {
        if bytes.len() > MAX_SITEMAP_UNCOMPRESSED_BYTES {
            bail!("sitemap exceeds the 10 MiB limit");
        }
        Ok(bytes.to_vec())
    }
}

pub fn is_sitemap_index(bytes: &[u8]) -> bool {
    decoded(bytes)
        .ok()
        .and_then(|body| {
            let text = String::from_utf8_lossy(&body).to_ascii_lowercase();
            Some(text.contains("<sitemapindex"))
        })
        .unwrap_or(false)
}

pub fn parse_locations(bytes: &[u8]) -> Result<Vec<String>> {
    let body = decoded(bytes)?;
    let text = String::from_utf8_lossy(&body);
    let document = Html::parse_document(&text);
    let selector = Selector::parse("loc").expect("static sitemap selector");
    let mut locations = Vec::new();
    for node in document.select(&selector).take(MAX_SITEMAP_LOCATIONS) {
        let value = node.text().collect::<String>().trim().to_owned();
        if !value.is_empty() && value.len() <= 8_192 {
            locations.push(value);
        }
    }
    Ok(locations)
}

#[cfg(test)]
mod tests {
    use super::*;
    use flate2::{Compression, write::GzEncoder};
    use std::io::Write;

    #[test]
    fn extracts_page_urls_from_sitemap_xml() {
        let xml = br#"<?xml version="1.0"?><urlset><url><loc>https://example.test/a</loc></url><url><loc>https://example.test/b</loc></url></urlset>"#;
        assert_eq!(
            parse_locations(xml).unwrap(),
            vec![
                "https://example.test/a".to_owned(),
                "https://example.test/b".to_owned()
            ]
        );
        assert!(!is_sitemap_index(xml));
    }

    #[test]
    fn detects_nested_sitemap_index() {
        let xml = br#"<?xml version="1.0"?><sitemapindex><sitemap><loc>https://example.test/maps/1.xml</loc></sitemap></sitemapindex>"#;
        assert!(is_sitemap_index(xml));
    }

    #[test]
    fn reads_gzip_sitemaps_with_a_decompression_cap() {
        let xml = br#"<?xml version="1.0"?><urlset><url><loc>https://example.test/gzip</loc></url></urlset>"#;
        let mut encoder = GzEncoder::new(Vec::new(), Compression::default());
        encoder.write_all(xml).unwrap();
        let compressed = encoder.finish().unwrap();
        assert_eq!(
            parse_locations(&compressed).unwrap(),
            vec!["https://example.test/gzip"]
        );
    }
}
