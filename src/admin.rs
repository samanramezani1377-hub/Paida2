//! Secure administration plane: accounts, the engine switch, backups and search statistics.
use anyhow::{Context, Result, bail};
use axum::{
    Json, Router,
    body::Body,
    extract::{ConnectInfo, Path as AxumPath, Query, Request, State},
    http::{HeaderMap, HeaderValue, StatusCode, header},
    middleware::{self, Next},
    response::{Html, IntoResponse, Response},
    routing::{get, post, put},
};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    fs::{self, File},
    io::Read,
    net::{IpAddr, SocketAddr},
    path::{Path, PathBuf},
    sync::{
        Mutex, OnceLock,
        atomic::{AtomicI64, Ordering},
        mpsc,
    },
    time::Duration,
};

static ADMIN_DB: OnceLock<PathBuf> = OnceLock::new();

/// The admin database lives in the data directory unless configured otherwise.
pub fn db_path(data: &Path) -> PathBuf {
    std::env::var_os("PAIDA_ADMIN_DB")
        .map(PathBuf::from)
        .unwrap_or_else(|| data.join("admin.db"))
}
const SESSION_COOKIE: &str = "paida_admin_session";
const CSRF_COOKIE: &str = "paida_admin_csrf";
const SESSION_TTL: i64 = 30 * 24 * 60 * 60;
const RAW_TTL: i64 = 30 * 24 * 60 * 60;
const PBKDF2_ROUNDS: u32 = 310_000;
const TERMS_TTL: i64 = 90 * 24 * 60 * 60;
const DAILY_TTL: i64 = 730 * 24 * 60 * 60;
const LOGIN_MAX_FAILS: u32 = 5;
const LOGIN_WINDOW: i64 = 10 * 60;
type FailMap = HashMap<String, (u32, i64)>;
static LOGIN_FAILS: Mutex<Option<FailMap>> = Mutex::new(None);
static SEARCH_QUEUE: OnceLock<mpsc::SyncSender<SearchEvent>> = OnceLock::new();
static LAST_CLEANUP: AtomicI64 = AtomicI64::new(0);
/// Cookies need `Secure` unless the panel is served only on a private (WireGuard)
/// address, where the tunnel already encrypts the traffic. See `validate_setup`.
fn secure_attr() -> &'static str {
    static SECURE: OnceLock<bool> = OnceLock::new();
    let secure = SECURE
        .get_or_init(|| !std::env::var("PAIDA_ADMIN_COOKIE_SECURE").is_ok_and(|v| v == "false"));
    if *secure { " Secure;" } else { "" }
}
fn throttle_keys(ip: IpAddr, username: &str) -> [String; 2] {
    [
        format!("ip:{ip}"),
        format!("user:{}", username.trim().to_lowercase()),
    ]
}
/// Seconds left on a login lockout, or 0 when the attempt may proceed.
fn login_blocked(keys: &[String; 2]) -> i64 {
    let Ok(guard) = LOGIN_FAILS.lock() else {
        return 0;
    };
    let Some(map) = guard.as_ref() else {
        return 0;
    };
    keys.iter()
        .filter_map(|k| map.get(k))
        .filter(|(n, _)| *n >= LOGIN_MAX_FAILS)
        .map(|(_, until)| until - now())
        .max()
        .unwrap_or(0)
        .max(0)
}
/// Records a failed login; true when this failure started a lockout.
fn login_failed(keys: &[String; 2]) -> bool {
    let Ok(mut guard) = LOGIN_FAILS.lock() else {
        return false;
    };
    let map = guard.get_or_insert_with(HashMap::new);
    let t = now();
    if map.len() > 10_000 {
        map.retain(|_, (_, until)| *until > t);
    }
    let mut locked = false;
    for k in keys {
        let e = map.entry(k.clone()).or_insert((0, 0));
        if e.1 <= t {
            e.0 = 0;
        }
        e.0 += 1;
        e.1 = t + LOGIN_WINDOW;
        if e.0 == LOGIN_MAX_FAILS {
            locked = true;
        }
    }
    locked
}
fn login_succeeded(keys: &[String; 2]) {
    let Ok(mut guard) = LOGIN_FAILS.lock() else {
        return;
    };
    if let Some(map) = guard.as_mut() {
        for k in keys {
            map.remove(k);
        }
    }
}
/// A hash to verify against when the user does not exist, so the answer takes
/// the same time either way.
fn dummy_hash() -> &'static str {
    static DUMMY: OnceLock<String> = OnceLock::new();
    DUMMY.get_or_init(|| password_hash("paida-dummy-password-for-timing").unwrap_or_default())
}
fn private_ip(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(a) => a.is_private() || a.is_loopback(),
        IpAddr::V6(a) => a.is_loopback() || (a.segments()[0] & 0xfe00) == 0xfc00,
    }
}
/// Separate address for the admin panel (e.g. the WireGuard IP). When it is set,
/// the public listener does not serve `/admin` at all.
pub fn admin_addr() -> Result<Option<SocketAddr>> {
    let Ok(raw) = std::env::var("PAIDA_ADMIN_ADDR") else {
        return Ok(None);
    };
    let raw = raw.trim();
    if raw.is_empty() {
        return Ok(None);
    }
    let addr: SocketAddr = raw
        .parse()
        .context("PAIDA_ADMIN_ADDR باید به شکل IP:port باشد")?;
    if addr.ip().is_unspecified() {
        bail!("PAIDA_ADMIN_ADDR نباید 0.0.0.0 باشد؛ IP اینترفیس WireGuard را بدهید")
    }
    Ok(Some(addr))
}
#[derive(Clone)]
struct Cidr {
    network: IpAddr,
    prefix: u8,
}
impl Cidr {
    fn parse(value: &str) -> Option<Self> {
        let (address, prefix) = value.trim().split_once('/')?;
        let network: IpAddr = address.parse().ok()?;
        let prefix: u8 = prefix.parse().ok()?;
        (prefix <= if network.is_ipv4() { 32 } else { 128 }).then_some(Self { network, prefix })
    }
    fn contains(&self, address: IpAddr) -> bool {
        match (self.network, address) {
            (IpAddr::V4(a), IpAddr::V4(b)) => {
                let m = if self.prefix == 0 {
                    0
                } else {
                    u32::MAX << (32 - self.prefix)
                };
                u32::from(a) & m == u32::from(b) & m
            }
            (IpAddr::V6(a), IpAddr::V6(b)) => {
                let m = if self.prefix == 0 {
                    0
                } else {
                    u128::MAX << (128 - self.prefix)
                };
                u128::from(a) & m == u128::from(b) & m
            }
            _ => false,
        }
    }
}
#[derive(Clone, Debug, Serialize)]
struct User {
    id: i64,
    username: String,
    role: String,
}
#[derive(Deserialize)]
struct Login {
    username: String,
    password: String,
}
#[derive(Deserialize)]
struct PasswordChange {
    current_password: String,
    new_password: String,
}
#[derive(Deserialize)]
struct NewUser {
    username: String,
    password: String,
    role: String,
}
#[derive(Deserialize)]
struct ListQuery {
    #[serde(default)]
    limit: Option<u32>,
    #[serde(default)]
    offset: Option<u32>,
    #[serde(default)]
    days: Option<u32>,
    #[serde(default)]
    q: Option<String>,
}
fn now() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |d| d.as_secs() as i64)
}
fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}
fn unhex(s: &str) -> Result<Vec<u8>> {
    if !s.len().is_multiple_of(2) {
        bail!("invalid hex")
    }
    (0..s.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&s[i..i + 2], 16).context("invalid hex"))
        .collect()
}
fn random_hex(n: usize) -> Result<String> {
    let mut b = vec![0; n];
    File::open("/dev/urandom")?.read_exact(&mut b)?;
    Ok(hex(&b))
}
fn hmac(key: &[u8], msg: &[u8]) -> [u8; 32] {
    let mut k = [0u8; 64];
    if key.len() > 64 {
        k[..32].copy_from_slice(&Sha256::digest(key))
    } else {
        k[..key.len()].copy_from_slice(key)
    }
    let mut i = [0x36u8; 64];
    let mut o = [0x5cu8; 64];
    for n in 0..64 {
        i[n] ^= k[n];
        o[n] ^= k[n]
    }
    let mut inner = Sha256::new();
    inner.update(i);
    inner.update(msg);
    let ih = inner.finalize();
    let mut outer = Sha256::new();
    outer.update(o);
    outer.update(ih);
    outer.finalize().into()
}
fn pbkdf2(password: &[u8], salt: &[u8], rounds: u32) -> [u8; 32] {
    let mut first = salt.to_vec();
    first.extend_from_slice(&1u32.to_be_bytes());
    let mut u = hmac(password, &first);
    let mut out = u;
    for _ in 1..rounds {
        u = hmac(password, &u);
        for i in 0..32 {
            out[i] ^= u[i]
        }
    }
    out
}
fn ct_eq(a: &[u8], b: &[u8]) -> bool {
    a.len() == b.len() && a.iter().zip(b).fold(0u8, |d, (x, y)| d | (x ^ y)) == 0
}
fn valid_password(p: &str) -> bool {
    let length = p.chars().count();
    (12..=128).contains(&length) && !p.chars().any(char::is_control)
}
fn password_hash(p: &str) -> Result<String> {
    if !valid_password(p) {
        bail!("رمز عبور باید بین ۱۲ تا ۱۲۸ نویسه باشد")
    }
    let salt = random_hex(16)?;
    let digest = pbkdf2(p.as_bytes(), &unhex(&salt)?, PBKDF2_ROUNDS);
    Ok(format!(
        "{}pbkdf2-sha256{}{}{}{}{}{}",
        "$",
        "$",
        PBKDF2_ROUNDS,
        "$",
        salt,
        "$",
        hex(&digest)
    ))
}
fn password_verify(p: &str, stored: &str) -> bool {
    let mut s = stored.split('$');
    if s.next() != Some("") || s.next() != Some("pbkdf2-sha256") {
        return false;
    }
    let Some(rounds) = s.next().and_then(|v| v.parse::<u32>().ok()) else {
        return false;
    };
    let Some(salt) = s.next() else { return false };
    let Some(expected) = s.next() else {
        return false;
    };
    if s.next().is_some() || !(100_000..=1_000_000).contains(&rounds) {
        return false;
    }
    let (Ok(salt), Ok(expected)) = (unhex(salt), unhex(expected)) else {
        return false;
    };
    if salt.len() != 16 || expected.len() != 32 {
        return false;
    }
    ct_eq(&pbkdf2(p.as_bytes(), &salt, rounds), &expected)
}
fn valid_username(u: &str) -> bool {
    (3..=32).contains(&u.len())
        && u.bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.'))
}
fn device_type(ua: &str) -> &'static str {
    let s = ua.to_ascii_lowercase();
    if s.contains("ipad") || s.contains("tablet") {
        "tablet"
    } else if s.contains("mobile") || s.contains("android") || s.contains("iphone") {
        "mobile"
    } else {
        "computer"
    }
}
fn cookie<'a>(h: &'a HeaderMap, name: &str) -> Option<&'a str> {
    h.get(header::COOKIE)?
        .to_str()
        .ok()?
        .split(';')
        .find_map(|p| {
            let (k, v) = p.trim().split_once('=')?;
            (k == name).then_some(v)
        })
}
fn csrf_ok(h: &HeaderMap) -> bool {
    let Some(c) = cookie(h, CSRF_COOKIE) else {
        return false;
    };
    let Some(v) = h.get("x-paida-csrf").and_then(|v| v.to_str().ok()) else {
        return false;
    };
    ct_eq(c.as_bytes(), v.as_bytes())
}
#[allow(clippy::too_many_arguments)]
fn audit(
    c: &Connection,
    user: Option<&User>,
    actor: &str,
    action: &str,
    result: &str,
    component: &str,
    object: Option<&str>,
    summary: &str,
    before: Option<&Value>,
    after: Option<&Value>,
) -> Result<()> {
    c.execute("INSERT INTO admin_audit(occurred_at,actor_id,actor_username,action,result,component,object_id,summary,before_json,after_json) VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10)",
        params![now(),user.map(|u|u.id),actor,action,result,component,object,summary,before.map(Value::to_string),after.map(Value::to_string)])?;
    Ok(())
}
fn auth(s: &AdminState, h: &HeaderMap) -> Result<User, StatusCode> {
    let t = cookie(h, SESSION_COOKIE).ok_or(StatusCode::UNAUTHORIZED)?;
    if t.len() != 64 || !t.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(StatusCode::UNAUTHORIZED);
    }
    let c = s.connect().map_err(|_| StatusCode::INTERNAL_SERVER_ERROR)?;
    let hash = hex(&Sha256::digest(t.as_bytes()));
    let u=c.query_row("SELECT u.id,u.username,u.role FROM admin_sessions a JOIN admin_users u ON u.id=a.user_id WHERE a.token_hash=?1 AND a.revoked_at IS NULL AND a.expires_at>?2 AND u.active=1",
        params![hash,now()],|r|Ok(User{id:r.get(0)?,username:r.get(1)?,role:r.get(2)?})).optional().map_err(|_|StatusCode::INTERNAL_SERVER_ERROR)?.ok_or(StatusCode::UNAUTHORIZED)?;
    c.execute(
        "UPDATE admin_sessions SET last_seen_at=?2 WHERE token_hash=?1 AND revoked_at IS NULL",
        params![hash, now()],
    )
    .map_err(|_| StatusCode::INTERNAL_SERVER_ERROR)?;
    Ok(u)
}
fn manager(u: &User) -> Result<(), StatusCode> {
    if u.role == "manager" {
        Ok(())
    } else {
        Err(StatusCode::FORBIDDEN)
    }
}
fn operator(u: &User) -> Result<(), StatusCode> {
    if matches!(u.role.as_str(), "manager" | "operator") {
        Ok(())
    } else {
        Err(StatusCode::FORBIDDEN)
    }
}
async fn network_guard(State(s): State<AdminState>, r: Request<Body>, next: Next) -> Response {
    let ip = r
        .extensions()
        .get::<ConnectInfo<SocketAddr>>()
        .map(|ConnectInfo(a)| a.ip());
    if ip.is_some_and(|ip| s.allows(ip)) {
        next.run(r).await
    } else {
        (
            StatusCode::FORBIDDEN,
            "Admin access is restricted to configured private networks",
        )
            .into_response()
    }
}
fn set_cookie(r: &mut Response, v: &str) {
    if let Ok(v) = HeaderValue::from_str(v) {
        r.headers_mut().append(header::SET_COOKIE, v);
    }
}
async fn page() -> impl IntoResponse {
    (
        [
            (
                header::CONTENT_SECURITY_POLICY,
                "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
            ),
            (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
            (header::X_FRAME_OPTIONS, "DENY"),
            (header::REFERRER_POLICY, "no-referrer"),
            (header::CACHE_CONTROL, "no-store"),
        ],
        Html(include_str!("admin.html")),
    )
}
async fn csrf() -> Response {
    let t = match random_hex(32) {
        Ok(t) => t,
        Err(_) => return StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    };
    let mut r = Json(json!({"csrfToken":t})).into_response();
    set_cookie(
        &mut r,
        &format!(
            "{CSRF_COOKIE}={t}; Path=/admin; Max-Age=1800;{} SameSite=Strict",
            secure_attr()
        ),
    );
    r
}
async fn login(
    State(s): State<AdminState>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    h: HeaderMap,
    Json(b): Json<Login>,
) -> Response {
    if !csrf_ok(&h) {
        return StatusCode::FORBIDDEN.into_response();
    }
    let username = b.username.trim().to_string();
    if username.len() > 32 || b.password.chars().count() > 128 {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    let keys = throttle_keys(peer.ip(), &username);
    let wait = login_blocked(&keys);
    if wait > 0 {
        let mut r = (
            StatusCode::TOO_MANY_REQUESTS,
            Json(json!({"error":"تلاش‌های ناموفق زیاد بود؛ چند دقیقه بعد دوباره تلاش کنید"})),
        )
            .into_response();
        if let Ok(v) = HeaderValue::from_str(&wait.to_string()) {
            r.headers_mut().insert(header::RETRY_AFTER, v);
        }
        return r;
    }
    let c = match s.connect() {
        Ok(c) => c,
        Err(_) => return StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    };
    let row=c.query_row("SELECT id,username,password_hash,role,active FROM admin_users WHERE username=?1 COLLATE NOCASE",[&username],
        |r|Ok((r.get::<_,i64>(0)?,r.get::<_,String>(1)?,r.get::<_,String>(2)?,r.get::<_,String>(3)?,r.get::<_,i64>(4)?))).optional().ok().flatten();
    let stored = row.as_ref().map_or_else(
        || dummy_hash().to_string(),
        |(_, _, hash, _, _)| hash.clone(),
    );
    let password = b.password.clone();
    // 310k PBKDF2 rounds must not run on the async threads that also serve searches.
    let verified = tokio::task::spawn_blocking(move || password_verify(&password, &stored))
        .await
        .unwrap_or(false);
    let ok = verified
        && row
            .as_ref()
            .is_some_and(|(_, _, _, _, active)| *active == 1);
    if !ok {
        let locked = login_failed(&keys);
        let actor = if valid_username(&username) {
            username.as_str()
        } else {
            "unknown"
        };
        let _ = audit(
            &c,
            None,
            actor,
            "login",
            "failed",
            "auth",
            None,
            "تلاش ناموفق ورود",
            None,
            None,
        );
        if locked {
            let _ = audit(
                &c,
                None,
                actor,
                "login_lockout",
                "blocked",
                "auth",
                None,
                "قفل موقت ورود پس از تلاش‌های ناموفق متعدد",
                None,
                None,
            );
        }
        return StatusCode::UNAUTHORIZED.into_response();
    }
    login_succeeded(&keys);
    let (id, name, _, role, _) = row.unwrap();
    let token = match random_hex(32) {
        Ok(t) => t,
        Err(_) => return StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    };
    let time = now();
    let exp = time + SESSION_TTL;
    let device = h
        .get(header::USER_AGENT)
        .and_then(|v| v.to_str().ok())
        .map(device_type)
        .unwrap_or("computer");
    if c.execute("INSERT INTO admin_sessions(user_id,token_hash,device_type,created_at,expires_at,last_seen_at) VALUES(?1,?2,?3,?4,?5,?4)",
        params![id,hex(&Sha256::digest(token.as_bytes())),device,time,exp]).is_err(){return StatusCode::INTERNAL_SERVER_ERROR.into_response()}
    let user = User {
        id,
        username: name.clone(),
        role,
    };
    if audit(
        &c,
        Some(&user),
        &name,
        "login",
        "success",
        "auth",
        None,
        "ورود موفق",
        None,
        None,
    )
    .is_err()
    {
        return StatusCode::INTERNAL_SERVER_ERROR.into_response();
    }
    let mut r =
        Json(json!({"ok":true,"user":user,"expiresAt":exp,"sessionDays":30})).into_response();
    set_cookie(
        &mut r,
        &format!(
            "{SESSION_COOKIE}={token}; Path=/admin; Max-Age={SESSION_TTL};{} HttpOnly; SameSite=Strict",
            secure_attr()
        ),
    );
    r
}
async fn logout(State(s): State<AdminState>, h: HeaderMap) -> Response {
    if !csrf_ok(&h) {
        return StatusCode::FORBIDDEN.into_response();
    }
    let u = match auth(&s, &h) {
        Ok(u) => u,
        Err(e) => return e.into_response(),
    };
    let Some(t) = cookie(&h, SESSION_COOKIE) else {
        return StatusCode::UNAUTHORIZED.into_response();
    };
    let c = match s.connect() {
        Ok(c) => c,
        Err(_) => return StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    };
    if c.execute(
        "UPDATE admin_sessions SET revoked_at=?2 WHERE token_hash=?1 AND revoked_at IS NULL",
        params![hex(&Sha256::digest(t.as_bytes())), now()],
    )
    .is_err()
        || audit(
            &c,
            Some(&u),
            &u.username,
            "logout",
            "success",
            "auth",
            None,
            "خروج از نشست",
            None,
            None,
        )
        .is_err()
    {
        return StatusCode::INTERNAL_SERVER_ERROR.into_response();
    }
    let mut r = Json(json!({"ok":true})).into_response();
    set_cookie(
        &mut r,
        &format!(
            "{SESSION_COOKIE}=; Path=/admin; Max-Age=0;{} HttpOnly; SameSite=Strict",
            secure_attr()
        ),
    );
    r
}
async fn me(State(s): State<AdminState>, h: HeaderMap) -> Response {
    match auth(&s, &h) {
        Ok(u) => Json(json!({"user":u,"sessionTtlDays":30})).into_response(),
        Err(e) => e.into_response(),
    }
}
async fn change_password(
    State(s): State<AdminState>,
    h: HeaderMap,
    Json(b): Json<PasswordChange>,
) -> Response {
    if !csrf_ok(&h) {
        return StatusCode::FORBIDDEN.into_response();
    }
    let u = match auth(&s, &h) {
        Ok(u) => u,
        Err(e) => return e.into_response(),
    };
    if b.current_password == b.new_password || !valid_password(&b.new_password) {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"رمز جدید باید متفاوت و حداقل ۱۲ نویسه باشد"})),
        )
            .into_response();
    }
    let mut c = match s.connect() {
        Ok(c) => c,
        Err(_) => return StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    };
    let hash: String = match c.query_row(
        "SELECT password_hash FROM admin_users WHERE id=?1 AND active=1",
        [u.id],
        |r| r.get(0),
    ) {
        Ok(v) => v,
        Err(_) => return StatusCode::UNAUTHORIZED.into_response(),
    };
    if !password_verify(&b.current_password, &hash) {
        let _ = audit(
            &c,
            Some(&u),
            &u.username,
            "password_change",
            "failed",
            "auth",
            None,
            "رمز فعلی نامعتبر بود",
            None,
            None,
        );
        return StatusCode::UNAUTHORIZED.into_response();
    }
    let new_hash = match password_hash(&b.new_password) {
        Ok(v) => v,
        Err(_) => return StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    };
    let Some(t) = cookie(&h, SESSION_COOKIE) else {
        return StatusCode::UNAUTHORIZED.into_response();
    };
    let current = hex(&Sha256::digest(t.as_bytes()));
    let tx = match c.transaction() {
        Ok(tx) => tx,
        Err(_) => return StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    };
    if tx.execute("UPDATE admin_users SET password_hash=?2,updated_at=?3 WHERE id=?1",params![u.id,new_hash,now()]).is_err()
      ||tx.execute("UPDATE admin_sessions SET revoked_at=?2 WHERE user_id=?1 AND token_hash<>?3 AND revoked_at IS NULL",params![u.id,now(),current]).is_err()
      ||audit(&tx,Some(&u),&u.username,"password_change","success","auth",None,"تغییر رمز؛ سایر نشست‌ها باطل شدند",None,None).is_err()
      ||tx.commit().is_err(){return StatusCode::INTERNAL_SERVER_ERROR.into_response()}
    Json(json!({"ok":true,"message":"رمز تغییر کرد؛ نشست فعلی فعال ماند و سایر نشست‌ها باطل شدند"}))
        .into_response()
}
#[derive(Serialize)]
struct SessionView {
    id: i64,
    device_type: String,
    created_at: i64,
    last_seen_at: i64,
    expires_at: i64,
    current: bool,
}
async fn sessions(State(s): State<AdminState>, h: HeaderMap) -> Response {
    let u = match auth(&s, &h) {
        Ok(u) => u,
        Err(e) => return e.into_response(),
    };
    let current = cookie(&h, SESSION_COOKIE).map(|v| hex(&Sha256::digest(v.as_bytes())));
    let c = match s.connect() {
        Ok(c) => c,
        Err(_) => return StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    };
    let mut q=match c.prepare("SELECT id,device_type,created_at,last_seen_at,expires_at,token_hash FROM admin_sessions WHERE user_id=?1 AND revoked_at IS NULL AND expires_at>?2 ORDER BY created_at DESC"){Ok(q)=>q,Err(_)=>return StatusCode::INTERNAL_SERVER_ERROR.into_response()};
    let rows = q.query_map(params![u.id, now()], |r| {
        let hash: String = r.get(5)?;
        Ok(SessionView {
            id: r.get(0)?,
            device_type: r.get(1)?,
            created_at: r.get(2)?,
            last_seen_at: r.get(3)?,
            expires_at: r.get(4)?,
            current: current.as_deref() == Some(hash.as_str()),
        })
    });
    match rows {
        Ok(rows) => match rows.collect::<rusqlite::Result<Vec<_>>>() {
            Ok(items) => Json(json!({"sessions":items})).into_response(),
            Err(_) => StatusCode::INTERNAL_SERVER_ERROR.into_response(),
        },
        Err(_) => StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    }
}
async fn revoke_session(
    State(s): State<AdminState>,
    h: HeaderMap,
    AxumPath(id): AxumPath<i64>,
) -> Response {
    if !csrf_ok(&h) {
        return StatusCode::FORBIDDEN.into_response();
    }
    let u = match auth(&s, &h) {
        Ok(u) => u,
        Err(e) => return e.into_response(),
    };
    let c = match s.connect() {
        Ok(c) => c,
        Err(_) => return StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    };
    match c.execute(
        "UPDATE admin_sessions SET revoked_at=?3 WHERE id=?1 AND user_id=?2 AND revoked_at IS NULL",
        params![id, u.id, now()],
    ) {
        Ok(0) => StatusCode::NOT_FOUND.into_response(),
        Ok(_) => {
            let _ = audit(
                &c,
                Some(&u),
                &u.username,
                "session_revoke",
                "success",
                "auth",
                Some(&id.to_string()),
                "ابطال یک نشست",
                None,
                None,
            );
            Json(json!({"ok":true})).into_response()
        }
        Err(_) => StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    }
}
async fn list_users(State(s): State<AdminState>, h: HeaderMap) -> Response {
    let u = match auth(&s, &h) {
        Ok(u) => u,
        Err(e) => return e.into_response(),
    };
    if manager(&u).is_err() {
        return StatusCode::FORBIDDEN.into_response();
    }
    let c = match s.connect() {
        Ok(c) => c,
        Err(_) => return StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    };
    let mut q = match c.prepare(
        "SELECT id,username,role,active,created_at,updated_at FROM admin_users ORDER BY id",
    ) {
        Ok(q) => q,
        Err(_) => return StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    };
    let rows=q.query_map([],|r|Ok(json!({"id":r.get::<_,i64>(0)?,"username":r.get::<_,String>(1)?,"role":r.get::<_,String>(2)?,"active":r.get::<_,i64>(3)?==1,"createdAt":r.get::<_,i64>(4)?,"updatedAt":r.get::<_,i64>(5)?})));
    match rows {
        Ok(rows) => match rows.collect::<rusqlite::Result<Vec<_>>>() {
            Ok(items) => Json(json!({"users":items})).into_response(),
            Err(_) => StatusCode::INTERNAL_SERVER_ERROR.into_response(),
        },
        Err(_) => StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    }
}
async fn create_user(
    State(s): State<AdminState>,
    h: HeaderMap,
    Json(b): Json<NewUser>,
) -> Response {
    if !csrf_ok(&h) {
        return StatusCode::FORBIDDEN.into_response();
    }
    let actor = match auth(&s, &h) {
        Ok(u) => u,
        Err(e) => return e.into_response(),
    };
    if manager(&actor).is_err() {
        return StatusCode::FORBIDDEN.into_response();
    }
    if !valid_username(&b.username)
        || !matches!(b.role.as_str(), "manager" | "operator" | "support")
        || !valid_password(&b.password)
    {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error":"نام کاربری، نقش یا رمز عبور معتبر نیست"})),
        )
            .into_response();
    }
    let hash = match password_hash(&b.password) {
        Ok(v) => v,
        Err(_) => return StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    };
    let c = match s.connect() {
        Ok(c) => c,
        Err(_) => return StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    };
    match c.execute("INSERT INTO admin_users(username,password_hash,role,active,created_at,updated_at) VALUES(?1,?2,?3,1,?4,?4)",params![b.username.trim(),hash,b.role,now()]){
        Ok(_)=>{let id=c.last_insert_rowid();let _=audit(&c,Some(&actor),&actor.username,"user_create","success","accounts",Some(&id.to_string()),"ساخت حساب مدیریتی",None,Some(&json!({"username":b.username.trim(),"role":b.role})));Json(json!({"ok":true,"id":id})).into_response()},
        Err(_)=>(StatusCode::CONFLICT,Json(json!({"error":"نام کاربری تکراری یا حساب قابل ایجاد نیست"}))).into_response()
    }
}
async fn disable_user(
    State(s): State<AdminState>,
    h: HeaderMap,
    AxumPath(id): AxumPath<i64>,
) -> Response {
    if !csrf_ok(&h) {
        return StatusCode::FORBIDDEN.into_response();
    }
    let actor = match auth(&s, &h) {
        Ok(u) => u,
        Err(e) => return e.into_response(),
    };
    if manager(&actor).is_err() || actor.id == id {
        return StatusCode::FORBIDDEN.into_response();
    }
    let c = match s.connect() {
        Ok(c) => c,
        Err(_) => return StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    };
    let name: Option<String> = c
        .query_row(
            "SELECT username FROM admin_users WHERE id=?1 AND active=1",
            [id],
            |r| r.get(0),
        )
        .optional()
        .unwrap_or(None);
    let Some(name) = name else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let tx = match c.unchecked_transaction() {
        Ok(tx) => tx,
        Err(_) => return StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    };
    if tx
        .execute(
            "UPDATE admin_users SET active=0,updated_at=?2 WHERE id=?1",
            params![id, now()],
        )
        .is_err()
        || tx
            .execute(
                "UPDATE admin_sessions SET revoked_at=?2 WHERE user_id=?1 AND revoked_at IS NULL",
                params![id, now()],
            )
            .is_err()
        || audit(
            &tx,
            Some(&actor),
            &actor.username,
            "user_disable",
            "success",
            "accounts",
            Some(&id.to_string()),
            "غیرفعال‌سازی حساب",
            None,
            Some(&json!({"username":name})),
        )
        .is_err()
        || tx.commit().is_err()
    {
        return StatusCode::INTERNAL_SERVER_ERROR.into_response();
    }
    Json(json!({"ok":true})).into_response()
}
fn recent_search_percentiles(c: &Connection, since: i64) -> (Option<i64>, Option<i64>, usize) {
    let mut values = Vec::new();
    let samples = c.prepare(
        "SELECT latency_ms FROM search_events WHERE occurred_at >= ?1 ORDER BY occurred_at DESC LIMIT 2000",
    ).and_then(|mut statement| {
        statement
            .query_map([since], |r| r.get::<_, i64>(0))?
            .collect::<rusqlite::Result<Vec<_>>>()
    });
    if let Ok(rows) = samples {
        values = rows;
    }
    if values.is_empty() {
        return (None, None, 0);
    }
    values.sort_unstable();
    let at = |p: f64| -> i64 {
        let index = ((values.len() as f64 * p).ceil() as usize)
            .saturating_sub(1)
            .min(values.len() - 1);
        values[index]
    };
    (Some(at(0.50)), Some(at(0.95)), values.len())
}
#[derive(Serialize)]
struct Daily {
    day: String,
    device_type: String,
    searches: i64,
    zero_results: i64,
    average_latency_ms: f64,
}
fn date_ago(days: u32) -> String {
    day_string(now() - i64::from(days) * 86_400)
}
async fn search_stats(
    State(s): State<AdminState>,
    h: HeaderMap,
    Query(q): Query<ListQuery>,
) -> Response {
    let u = match auth(&s, &h) {
        Ok(u) => u,
        Err(e) => return e.into_response(),
    };
    if operator(&u).is_err() {
        return StatusCode::FORBIDDEN.into_response();
    }
    let days = q.days.unwrap_or(30).clamp(1, 365);
    let c = match s.connect() {
        Ok(c) => c,
        Err(_) => return StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    };
    let mut st=match c.prepare("SELECT day,device_type,searches,zero_results,CASE WHEN searches>0 THEN CAST(total_latency_ms AS REAL)/searches ELSE 0 END FROM search_daily WHERE day>=?1 ORDER BY day,device_type"){Ok(v)=>v,Err(_)=>return StatusCode::INTERNAL_SERVER_ERROR.into_response()};
    let rows = st.query_map([date_ago(days)], |r| {
        Ok(Daily {
            day: r.get(0)?,
            device_type: r.get(1)?,
            searches: r.get(2)?,
            zero_results: r.get(3)?,
            average_latency_ms: r.get(4)?,
        })
    });
    match rows{Ok(rows)=>match rows.collect::<rusqlite::Result<Vec<_>>>(){Ok(items)=>Json(json!({"days":days,"items":items,"followUpSearches":null,"followUpExplanation":"برای حفظ حریم خصوصی هیچ زنجیره یا شناسه موقت جست‌وجو ذخیره نمی‌شود؛ این شاخص بدون پیوند بین جست‌وجوها قابل محاسبه نیست."})).into_response(),Err(_)=>StatusCode::INTERNAL_SERVER_ERROR.into_response()},Err(_)=>StatusCode::INTERNAL_SERVER_ERROR.into_response()}
}
async fn search_terms(
    State(s): State<AdminState>,
    h: HeaderMap,
    Query(q): Query<ListQuery>,
) -> Response {
    let u = match auth(&s, &h) {
        Ok(u) => u,
        Err(e) => return e.into_response(),
    };
    if operator(&u).is_err() {
        return StatusCode::FORBIDDEN.into_response();
    }
    let days = q.days.unwrap_or(30).clamp(1, 365);
    let limit = q.limit.unwrap_or(50).clamp(1, 100);
    let c = match s.connect() {
        Ok(c) => c,
        Err(_) => return StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    };
    let mut st=match c.prepare("SELECT query_text,SUM(searches),SUM(zero_results) FROM search_terms_daily WHERE day>=?1 GROUP BY query_text ORDER BY SUM(searches) DESC LIMIT ?2"){Ok(v)=>v,Err(_)=>return StatusCode::INTERNAL_SERVER_ERROR.into_response()};
    let rows=st.query_map(params![date_ago(days),limit],|r|Ok(json!({"query":r.get::<_,String>(0)?,"searches":r.get::<_,i64>(1)?,"zeroResults":r.get::<_,i64>(2)?})));
    match rows {
        Ok(rows) => match rows.collect::<rusqlite::Result<Vec<_>>>() {
            Ok(items) => Json(json!({"days":days,"items":items})).into_response(),
            Err(_) => StatusCode::INTERNAL_SERVER_ERROR.into_response(),
        },
        Err(_) => StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    }
}
async fn raw_searches(
    State(s): State<AdminState>,
    h: HeaderMap,
    Query(q): Query<ListQuery>,
) -> Response {
    let u = match auth(&s, &h) {
        Ok(u) => u,
        Err(e) => return e.into_response(),
    };
    if manager(&u).is_err() {
        return StatusCode::FORBIDDEN.into_response();
    }
    let limit = q.limit.unwrap_or(100).clamp(1, 200);
    let offset = q.offset.unwrap_or(0).min(100_000);
    let c = match s.connect() {
        Ok(c) => c,
        Err(_) => return StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    };
    let mut st=match c.prepare("SELECT occurred_at,query_text,device_type,result_count,latency_ms FROM search_events ORDER BY occurred_at DESC LIMIT ?1 OFFSET ?2"){Ok(v)=>v,Err(_)=>return StatusCode::INTERNAL_SERVER_ERROR.into_response()};
    let rows=st.query_map(params![limit,offset],|r|Ok(json!({"occurredAt":r.get::<_,i64>(0)?,"query":r.get::<_,String>(1)?,"device":r.get::<_,String>(2)?,"resultCount":r.get::<_,i64>(3)?,"latencyMs":r.get::<_,i64>(4)?})));
    match rows {
        Ok(rows) => match rows.collect::<rusqlite::Result<Vec<_>>>() {
            Ok(items) => Json(json!({"items":items,"retentionDays":30})).into_response(),
            Err(_) => StatusCode::INTERNAL_SERVER_ERROR.into_response(),
        },
        Err(_) => StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    }
}
struct SearchEvent {
    at: i64,
    query: String,
    device: &'static str,
    count: i64,
    latency_ms: i64,
}
/// UTC day as YYYY-MM-DD, computed here instead of starting a `date` process.
fn day_string(ts: i64) -> String {
    let z = ts.div_euclid(86_400) + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = yoe + era * 400 + i64::from(m <= 2);
    format!("{y:04}-{m:02}-{d:02}")
}
/// Phone numbers, e-mail addresses and similar private text are counted but not stored.
fn sensitive_query(q: &str) -> bool {
    q.contains('@') || q.chars().filter(|c| c.is_numeric()).count() >= 7
}
/// Queues one search statistic. The search itself never waits for the database.
pub(crate) fn record_search(query: &str, ua: &str, count: usize, latency: u128) -> Result<()> {
    if query.is_empty() || query.len() > 500 {
        return Ok(());
    }
    let event = SearchEvent {
        at: now(),
        query: if sensitive_query(query) {
            "[hidden]".to_string()
        } else {
            query.to_string()
        },
        device: device_type(ua),
        count: count.min(i64::MAX as usize) as i64,
        latency_ms: latency.min(i64::MAX as u128) as i64,
    };
    let sender = SEARCH_QUEUE.get_or_init(|| {
        let (tx, rx) = mpsc::sync_channel(2048);
        let _ = std::thread::Builder::new()
            .name("paida-search-stats".into())
            .spawn(move || search_writer(&rx));
        tx
    });
    // Losing a statistic is better than slowing a search down.
    let _ = sender.try_send(event);
    Ok(())
}
fn search_writer(rx: &mpsc::Receiver<SearchEvent>) {
    let mut conn: Option<Connection> = None;
    while let Ok(first) = rx.recv() {
        std::thread::sleep(Duration::from_secs(1));
        let mut batch = vec![first];
        while batch.len() < 1000 {
            let Ok(event) = rx.try_recv() else {
                break;
            };
            batch.push(event);
        }
        if write_search_batch(&mut conn, &batch).is_err() {
            conn = None;
        }
    }
}
fn write_search_batch(conn: &mut Option<Connection>, batch: &[SearchEvent]) -> Result<()> {
    let Some(path) = ADMIN_DB.get() else {
        return Ok(());
    };
    if !path.exists() {
        return Ok(());
    }
    if conn.is_none() {
        let c = Connection::open(path)?;
        c.busy_timeout(Duration::from_secs(5))?;
        c.execute_batch("PRAGMA synchronous=NORMAL;")?;
        *conn = Some(c);
    }
    let Some(c) = conn.as_mut() else {
        return Ok(());
    };
    let tx = c.transaction()?;
    for e in batch {
        let day = day_string(e.at);
        let zero = i64::from(e.count == 0);
        tx.execute("INSERT INTO search_events(occurred_at,query_text,device_type,result_count,latency_ms) VALUES(?1,?2,?3,?4,?5)",params![e.at,e.query,e.device,e.count,e.latency_ms])?;
        tx.execute("INSERT INTO search_daily(day,device_type,searches,zero_results,total_latency_ms) VALUES(?1,?2,1,?3,?4) ON CONFLICT(day,device_type) DO UPDATE SET searches=searches+1,zero_results=zero_results+excluded.zero_results,total_latency_ms=total_latency_ms+excluded.total_latency_ms",params![day,e.device,zero,e.latency_ms])?;
        tx.execute("INSERT INTO search_terms_daily(day,query_text,searches,zero_results) VALUES(?1,?2,1,?3) ON CONFLICT(day,query_text) DO UPDATE SET searches=searches+1,zero_results=zero_results+excluded.zero_results",params![day,e.query,zero])?;
    }
    let t = now();
    if t - LAST_CLEANUP.load(Ordering::Relaxed) > 3600 {
        LAST_CLEANUP.store(t, Ordering::Relaxed);
        tx.execute(
            "DELETE FROM search_events WHERE occurred_at<?1",
            [t - RAW_TTL],
        )?;
        tx.execute(
            "DELETE FROM search_terms_daily WHERE day<?1",
            [day_string(t - TERMS_TTL)],
        )?;
        tx.execute(
            "DELETE FROM search_daily WHERE day<?1",
            [day_string(t - DAILY_TTL)],
        )?;
    }
    tx.commit()?;
    Ok(())
}
async fn audit_events(
    State(s): State<AdminState>,
    h: HeaderMap,
    Query(q): Query<ListQuery>,
) -> Response {
    let u = match auth(&s, &h) {
        Ok(u) => u,
        Err(e) => return e.into_response(),
    };
    if manager(&u).is_err() {
        return StatusCode::FORBIDDEN.into_response();
    }
    let (l, o) = (
        q.limit.unwrap_or(100).clamp(1, 200),
        q.offset.unwrap_or(0).min(100000),
    );
    let filter = q.q.map(|v| v.chars().take(80).collect::<String>());
    let c = match s.connect() {
        Ok(c) => c,
        Err(_) => return StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    };
    let mut st=match c.prepare("SELECT id,occurred_at,actor_username,action,result,component,object_id,summary,before_json,after_json FROM admin_audit WHERE (?1 IS NULL OR action LIKE '%'||?1||'%' OR summary LIKE '%'||?1||'%') ORDER BY occurred_at DESC,id DESC LIMIT ?2 OFFSET ?3"){Ok(v)=>v,Err(_)=>return StatusCode::INTERNAL_SERVER_ERROR.into_response()};
    let rows=st.query_map(params![filter,l,o],|r|Ok(json!({"id":r.get::<_,i64>(0)?,"occurredAt":r.get::<_,i64>(1)?,"actor":r.get::<_,String>(2)?,"action":r.get::<_,String>(3)?,"result":r.get::<_,String>(4)?,"component":r.get::<_,String>(5)?,"objectId":r.get::<_,Option<String>>(6)?,"summary":r.get::<_,String>(7)?,"before":r.get::<_,Option<String>>(8)?,"after":r.get::<_,Option<String>>(9)?})));
    match rows {
        Ok(rows) => match rows.collect::<rusqlite::Result<Vec<_>>>() {
            Ok(items) => Json(json!({"items":items,"appendOnly":true})).into_response(),
            Err(_) => StatusCode::INTERNAL_SERVER_ERROR.into_response(),
        },
        Err(_) => StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    }
}
fn schema(c: &Connection) -> Result<()> {
    c.execute_batch(
    "CREATE TABLE IF NOT EXISTS admin_users(id INTEGER PRIMARY KEY,username TEXT UNIQUE COLLATE NOCASE NOT NULL,password_hash TEXT NOT NULL,role TEXT NOT NULL CHECK(role IN('manager','operator','support')),active INTEGER NOT NULL DEFAULT 1,created_at INTEGER NOT NULL,updated_at INTEGER NOT NULL);
     CREATE TABLE IF NOT EXISTS admin_sessions(id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES admin_users(id),token_hash TEXT UNIQUE NOT NULL,device_type TEXT NOT NULL,created_at INTEGER NOT NULL,expires_at INTEGER NOT NULL,last_seen_at INTEGER NOT NULL,revoked_at INTEGER);
     CREATE INDEX IF NOT EXISTS sessions_by_user ON admin_sessions(user_id,revoked_at);
     CREATE TABLE IF NOT EXISTS admin_audit(id INTEGER PRIMARY KEY,occurred_at INTEGER NOT NULL,actor_id INTEGER,actor_username TEXT NOT NULL,action TEXT NOT NULL,result TEXT NOT NULL,component TEXT NOT NULL,object_id TEXT,summary TEXT NOT NULL,before_json TEXT,after_json TEXT);
     CREATE INDEX IF NOT EXISTS audit_time ON admin_audit(occurred_at DESC);
     CREATE TRIGGER IF NOT EXISTS admin_audit_no_update
       BEFORE UPDATE ON admin_audit
       BEGIN SELECT RAISE(ABORT, 'admin_audit is append-only'); END;
     CREATE TRIGGER IF NOT EXISTS admin_audit_no_delete
       BEFORE DELETE ON admin_audit
       BEGIN SELECT RAISE(ABORT, 'admin_audit is append-only'); END;
     CREATE TABLE IF NOT EXISTS admin_settings(key TEXT PRIMARY KEY,value TEXT NOT NULL,updated_at INTEGER NOT NULL,updated_by INTEGER);
     CREATE TABLE IF NOT EXISTS search_events(id INTEGER PRIMARY KEY,occurred_at INTEGER NOT NULL,query_text TEXT NOT NULL,device_type TEXT NOT NULL,result_count INTEGER NOT NULL,latency_ms INTEGER NOT NULL);
     CREATE INDEX IF NOT EXISTS search_events_time ON search_events(occurred_at DESC);
     CREATE TABLE IF NOT EXISTS search_daily(day TEXT NOT NULL,device_type TEXT NOT NULL,searches INTEGER NOT NULL DEFAULT 0,zero_results INTEGER NOT NULL DEFAULT 0,total_latency_ms INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(day,device_type));
     CREATE TABLE IF NOT EXISTS search_terms_daily(day TEXT NOT NULL,query_text TEXT NOT NULL,searches INTEGER NOT NULL DEFAULT 0,zero_results INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(day,query_text));
     PRAGMA user_version=1;")?;
    Ok(())
}
#[derive(Clone)]
struct AdminState {
    db: PathBuf,
    data: PathBuf,
    networks: Vec<Cidr>,
}

impl AdminState {
    fn new(data: PathBuf) -> Result<Self> {
        let db = db_path(&data);
        let networks = std::env::var("PAIDA_ADMIN_ALLOWED_CIDRS")
            .unwrap_or_default()
            .split(',')
            .filter_map(Cidr::parse)
            .collect();
        let state = Self { db, data, networks };
        schema(&state.connect()?)?;
        Ok(state)
    }
    fn connect(&self) -> Result<Connection> {
        if let Some(parent) = self.db.parent() {
            fs::create_dir_all(parent)?;
        }
        let conn = Connection::open(&self.db)?;
        conn.busy_timeout(Duration::from_secs(5))?;
        conn.execute_batch(
            "PRAGMA journal_mode=WAL;PRAGMA synchronous=FULL;PRAGMA foreign_keys=ON;",
        )?;
        Ok(conn)
    }
    fn allows(&self, ip: IpAddr) -> bool {
        self.networks.iter().any(|net| net.contains(ip))
    }
}

/// Signed-in manager or operator, with a valid CSRF token.
fn writer(s: &AdminState, h: &HeaderMap) -> Result<User, StatusCode> {
    if !csrf_ok(h) {
        return Err(StatusCode::FORBIDDEN);
    }
    let u = auth(s, h)?;
    operator(&u)?;
    Ok(u)
}

fn note(s: &AdminState, u: &User, action: &str, summary: &str) {
    if let Ok(c) = s.connect() {
        let _ = audit(
            &c,
            Some(u),
            &u.username,
            action,
            "success",
            "engine",
            None,
            summary,
            None,
            None,
        );
    }
}

async fn status(State(s): State<AdminState>, h: HeaderMap) -> Response {
    if let Err(e) = auth(&s, &h) {
        return e.into_response();
    }
    let latency = s
        .connect()
        .ok()
        .map(|c| recent_search_percentiles(&c, now() - 3600));
    let (p50, p95) = latency.map_or((None, None), |(p50, p95, _)| (p50, p95));
    let data = s.data.clone();
    match tokio::task::spawn_blocking(move || crate::engine::status(&data)).await {
        Ok(engine) => Json(json!({
            "version": crate::VERSION,
            "engine": engine,
            "searchP50Ms": p50,
            "searchP95Ms": p95,
        }))
        .into_response(),
        Err(_) => StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    }
}

#[derive(Deserialize)]
struct EngineSwitch {
    enabled: bool,
}

async fn switch_engine(
    State(s): State<AdminState>,
    h: HeaderMap,
    Json(b): Json<EngineSwitch>,
) -> Response {
    let u = match writer(&s, &h) {
        Ok(u) => u,
        Err(e) => return e.into_response(),
    };
    if crate::engine::set_enabled(&s.data, b.enabled).is_err() {
        return StatusCode::INTERNAL_SERVER_ERROR.into_response();
    }
    let summary = if b.enabled {
        "روشن کردن موتور"
    } else {
        "توقف موتور"
    };
    note(&s, &u, "engine_switch", summary);
    Json(json!({"ok": true})).into_response()
}

async fn backup_now(State(s): State<AdminState>, h: HeaderMap) -> Response {
    let u = match writer(&s, &h) {
        Ok(u) => u,
        Err(e) => return e.into_response(),
    };
    let (data, db) = (s.data.clone(), s.db.clone());
    let done = tokio::task::spawn_blocking(move || {
        crate::backup::backup(&data, &db, &crate::backup::default_dir(&data))
    })
    .await;
    match done {
        Ok(Ok(())) => {
            note(&s, &u, "backup", "ساخت بک‌آپ دستی");
            Json(json!({"ok": true})).into_response()
        }
        other => {
            eprintln!("backup failed: {other:?}");
            (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(json!({"error": "بک‌آپ ناموفق بود؛ لاگ سرویس را ببینید"})),
            )
                .into_response()
        }
    }
}

/// The restore runs at the next start, before any database is opened. The
/// process exits with an error code so that systemd starts it again.
async fn restore(State(s): State<AdminState>, h: HeaderMap) -> Response {
    let u = match writer(&s, &h) {
        Ok(u) => u,
        Err(e) => return e.into_response(),
    };
    if manager(&u).is_err() {
        return StatusCode::FORBIDDEN.into_response();
    }
    if crate::backup::request_restore(&s.data).is_err() {
        return (
            StatusCode::CONFLICT,
            Json(json!({"error": "بک‌آپی برای بازیابی وجود ندارد"})),
        )
            .into_response();
    }
    note(&s, &u, "restore", "درخواست بازیابی بک‌آپ");
    tokio::spawn(async {
        tokio::time::sleep(Duration::from_secs(1)).await;
        std::process::exit(75);
    });
    Json(json!({"ok": true})).into_response()
}

pub fn router(data: PathBuf) -> Result<Router> {
    let s = AdminState::new(data)?;
    let _ = ADMIN_DB.set(s.db.clone());
    Ok(Router::new()
        .route("/admin", get(page))
        .route("/admin/", get(page))
        .route("/admin/api/csrf", get(csrf))
        .route("/admin/api/login", post(login))
        .route("/admin/api/logout", post(logout))
        .route("/admin/api/me", get(me))
        .route("/admin/api/password", put(change_password))
        .route("/admin/api/sessions", get(sessions))
        .route("/admin/api/sessions/{id}", post(revoke_session))
        .route("/admin/api/users", get(list_users).post(create_user))
        .route("/admin/api/users/{id}/disable", post(disable_user))
        .route("/admin/api/status", get(status))
        .route("/admin/api/engine", post(switch_engine))
        .route("/admin/api/backup", post(backup_now))
        .route("/admin/api/restore", post(restore))
        .route("/admin/api/search-stats", get(search_stats))
        .route("/admin/api/search-terms", get(search_terms))
        .route("/admin/api/search-events", get(raw_searches))
        .route("/admin/api/audit", get(audit_events))
        .layer(middleware::from_fn_with_state(s.clone(), network_guard))
        .with_state(s))
}

pub fn init_first_manager(data: &Path, username: &str, password: &str) -> Result<()> {
    if !valid_username(username) {
        bail!("نام کاربری باید ۳ تا ۳۲ نویسه و شامل حروف لاتین، عدد، نقطه، خط تیره یا زیرخط باشد")
    }
    let hash = password_hash(password)?;
    let path = db_path(data);
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).context("ساخت پوشه داده")?
    }
    let c = Connection::open(&path)?;
    c.busy_timeout(Duration::from_secs(5))?;
    c.execute_batch("PRAGMA journal_mode=WAL;PRAGMA synchronous=FULL;")?;
    schema(&c)?;
    let count: i64 = c.query_row("SELECT COUNT(*) FROM admin_users", [], |r| r.get(0))?;
    if count != 0 {
        bail!("حساب اولیه قبلاً ایجاد شده است؛ ساخت مدیر دوباره مجاز نیست")
    }
    let tx = c.unchecked_transaction()?;
    tx.execute("INSERT INTO admin_users(username,password_hash,role,active,created_at,updated_at) VALUES(?1,?2,'manager',1,?3,?3)",params![username,hash,now()])?;
    tx.execute("INSERT INTO admin_audit(occurred_at,actor_username,action,result,component,summary) VALUES(?1,?2,'bootstrap','success','auth','ساخت نخستین مدیر از CLI محلی')",params![now(),username])?;
    tx.commit()?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600))?;
    }
    Ok(())
}

pub fn validate_setup(data: &Path) -> Result<()> {
    if std::env::var("PAIDA_ADMIN_COOKIE_SECURE").is_ok_and(|v| v == "false") {
        match admin_addr()? {
            Some(a) if private_ip(a.ip()) => {}
            _ => bail!(
                "کوکی بدون Secure فقط وقتی مجاز است که PAIDA_ADMIN_ADDR روی یک IP خصوصی (مثلاً WireGuard) تنظیم شده باشد"
            ),
        }
    }
    let path = db_path(data);
    if !path.exists() {
        bail!("مدیر اولیه ایجاد نشده است؛ از SSH دستور admin-init را اجرا کنید")
    }
    let c = Connection::open(path)?;
    schema(&c)?;
    let count: i64 = c.query_row(
        "SELECT COUNT(*) FROM admin_users WHERE role='manager' AND active=1",
        [],
        |r| r.get(0),
    )?;
    if count == 0 {
        bail!("هیچ مدیر کل فعالی وجود ندارد")
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn cidr_is_exact() {
        let c = Cidr::parse("10.77.0.0/24").unwrap();
        assert!(c.contains("10.77.0.8".parse().unwrap()));
        assert!(!c.contains("10.77.1.8".parse().unwrap()));
    }
    #[test]
    fn password_hash_has_salt_and_verifies() {
        let a = password_hash("این-یک-رمز-قوی-123").unwrap();
        let b = password_hash("این-یک-رمز-قوی-123").unwrap();
        assert_ne!(a, b);
        assert!(password_verify("این-یک-رمز-قوی-123", &a));
        assert!(!password_verify("رمز-نادرست", &a));
    }
    #[test]
    fn device_type_is_coarse() {
        assert_eq!(device_type("Android Mobile"), "mobile");
        assert_eq!(device_type("iPad"), "tablet");
        assert_eq!(device_type("X11 Linux"), "computer");
    }
    #[test]
    fn admin_schema_does_not_include_crawler_tables() {
        let c = Connection::open_in_memory().unwrap();
        schema(&c).unwrap();
        let names = c
            .prepare("SELECT name FROM sqlite_master WHERE type='table'")
            .unwrap()
            .query_map([], |r| r.get::<_, String>(0))
            .unwrap()
            .collect::<rusqlite::Result<Vec<_>>>()
            .unwrap();
        assert!(names.contains(&"admin_users".into()));
        assert!(names.contains(&"search_daily".into()));
        assert!(!names.contains(&"urls".into()));
    }
}
