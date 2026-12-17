//! Saved launcher state: phones, proxies and the device catalog.
//!
//! Everything lives in ~/.config/redro/launcher. A phone's Android data (apps,
//! logins, settings) is in ~/redroid-data/<name>, so it survives stop, start and
//! recreate; deleting a phone only wipes it when asked to.

use serde::{Deserialize, Serialize};
use std::fs;
use std::io::Write;
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

pub fn home() -> PathBuf {
    PathBuf::from(std::env::var("HOME").unwrap_or_else(|_| "/".into()))
}

pub fn redro_dir() -> PathBuf {
    std::env::var("REDRO_DIR").map(PathBuf::from).unwrap_or_else(|_| home().join("redro"))
}

pub fn conf_dir() -> PathBuf {
    home().join(".config/redro/launcher")
}

pub fn data_root() -> PathBuf {
    home().join("redroid-data")
}

pub fn now() -> i64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs() as i64).unwrap_or(0)
}

fn default_webcam() -> String {
    "auto".into()
}

fn yes() -> bool {
    true
}

#[derive(Serialize, Deserialize, Clone, Debug)]
pub struct Phone {
    pub name: String,
    /// Catalog device name, e.g. "Google Pixel 8 Pro".
    pub device: String,
    /// Proxy id; None means direct.
    pub proxy: Option<String>,
    pub port: u16,
    #[serde(default)]
    pub notes: String,
    /// IANA zone such as "America/Chicago"; empty follows the proxy's egress.
    #[serde(default)]
    pub timezone: String,
    #[serde(default = "default_webcam")]
    pub webcam: String,
    #[serde(default = "yes")]
    pub connectivity: bool,
    pub created: i64,
    #[serde(default)]
    pub total_secs: u64,
    #[serde(default)]
    pub last_run: Option<i64>,
    #[serde(default)]
    pub run_started: Option<i64>,
    /// Device, proxy or options changed: the container is rebuilt on next start.
    #[serde(default)]
    pub recreate: bool,
}

#[derive(Serialize, Deserialize, Clone, Debug)]
pub struct Proxy {
    pub id: String,
    pub label: String,
    pub url: String,
    #[serde(default)]
    pub check: Option<String>,
}

impl Proxy {
    /// ("HTTP", "host:port") without credentials.
    pub fn endpoint(&self) -> (String, String) {
        endpoint(&self.url)
    }
}

pub fn endpoint(url: &str) -> (String, String) {
    let (scheme, rest) = url.split_once("://").unwrap_or(("http", url));
    let rest = rest.rsplit_once('@').map(|(_, h)| h).unwrap_or(rest);
    let rest = rest.split('/').next().unwrap_or(rest);
    (scheme.to_uppercase(), rest.to_string())
}

pub fn valid_proxy_url(url: &str) -> bool {
    let (scheme, rest) = match url.split_once("://") {
        Some(v) => v,
        None => return false,
    };
    let host = endpoint(url).1;
    matches!(scheme, "http" | "https")
        && !rest.is_empty()
        && host.rsplit_once(':').map(|(h, p)| !h.is_empty() && p.parse::<u16>().is_ok()).unwrap_or(false)
        && !url.chars().any(|c| c.is_whitespace())
}

/// "Google Pixel 8 Pro" -> "pixel-8-pro" (brand dropped when there is more).
pub fn slug(device: &str) -> String {
    let words: Vec<String> = device
        .split(|c: char| !c.is_ascii_alphanumeric())
        .filter(|w| !w.is_empty())
        .map(|w| w.to_ascii_lowercase())
        .collect();
    let words = if words.len() > 1 { &words[1..] } else { &words[..] };
    let mut s = words.join("-");
    s.truncate(28);
    let s = s.trim_end_matches('-').to_string();
    if s.is_empty() { "phone".into() } else { s }
}

pub fn valid_name(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 32
        && name.chars().all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
        && name.chars().next().map(|c| c.is_ascii_alphanumeric()).unwrap_or(false)
        && !name.ends_with("-net")
}

#[derive(Default)]
pub struct Store {
    pub phones: Vec<Phone>,
    pub proxies: Vec<Proxy>,
}

impl Store {
    pub fn load() -> (Self, bool) {
        let dir = conf_dir();
        let phones_path = dir.join("phones.json");
        let first_run = !phones_path.exists();
        let phones = fs::read_to_string(&phones_path)
            .ok()
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_default();
        let proxies = fs::read_to_string(dir.join("proxies.json"))
            .ok()
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_default();
        (Store { phones, proxies }, first_run)
    }

    pub fn save(&self) {
        let dir = conf_dir();
        let _ = fs::create_dir_all(&dir);
        let _ = fs::set_permissions(&dir, fs::Permissions::from_mode(0o700));
        write_private(dir.join("phones.json"), &serde_json::to_string_pretty(&self.phones).unwrap_or_default());
        write_private(dir.join("proxies.json"), &serde_json::to_string_pretty(&self.proxies).unwrap_or_default());
    }

    pub fn proxy(&self, id: &Option<String>) -> Option<&Proxy> {
        id.as_ref().and_then(|id| self.proxies.iter().find(|p| &p.id == id))
    }

    pub fn phone_mut(&mut self, name: &str) -> Option<&mut Phone> {
        self.phones.iter_mut().find(|p| p.name == name)
    }

    pub fn free_port(&self) -> u16 {
        let mut port = 5801;
        while self.phones.iter().any(|p| p.port == port)
            || std::net::TcpListener::bind(("0.0.0.0", port)).is_err()
        {
            port += 1;
        }
        port
    }

    pub fn unique_name(&self, base: &str) -> String {
        if !self.phones.iter().any(|p| p.name == base) {
            return base.to_string();
        }
        (2..).map(|i| format!("{base}-{i}")).find(|n| !self.phones.iter().any(|p| &p.name == n)).unwrap()
    }

    pub fn new_proxy_id(&self) -> String {
        (1..).map(|i| format!("px{i}")).find(|id| !self.proxies.iter().any(|p| &p.id == id)).unwrap()
    }
}

/// Write a file only the user can read (proxy credentials live in it).
pub fn write_private(path: PathBuf, text: &str) {
    let tmp = path.with_extension("tmp");
    if let Ok(mut f) = fs::OpenOptions::new().create(true).write(true).truncate(true).open(&tmp) {
        let _ = fs::set_permissions(&tmp, fs::Permissions::from_mode(0o600));
        if f.write_all(text.as_bytes()).is_ok() {
            let _ = fs::rename(&tmp, &path);
        }
    }
}

#[derive(Clone, Debug)]
pub struct Device {
    pub name: String,
    pub code: String,
    pub model: String,
    pub chipset: String,
    pub gpu: String,
    pub ram_mb: u64,
    pub screen: String,
}

pub fn catalog() -> Vec<Device> {
    let path = redro_dir().join("mobile_fingerprints_a14.json");
    let items: Vec<serde_json::Value> =
        fs::read_to_string(path).ok().and_then(|s| serde_json::from_str(&s).ok()).unwrap_or_default();
    let s = |v: &serde_json::Value, k: &str| v.get(k).and_then(|x| x.as_str()).unwrap_or("").to_string();
    items
        .iter()
        .map(|v| Device {
            name: s(v, "name"),
            code: s(v, "device"),
            model: s(v, "model"),
            chipset: s(v, "chipset"),
            gpu: s(v, "webgl_renderer"),
            // ram_mb where the catalog has it, else redro's coarse value (device_memory GiB)
            ram_mb: v
                .get("ram_mb")
                .and_then(|x| x.as_u64())
                .or_else(|| v.get("device_memory").and_then(|x| x.as_f64()).map(|g| (g * 1024.0) as u64))
                .unwrap_or(0),
            screen: format!(
                "{}×{}",
                v.get("screen_width").and_then(|x| x.as_u64()).unwrap_or(0),
                v.get("screen_height").and_then(|x| x.as_u64()).unwrap_or(0)
            ),
        })
        .filter(|d| !d.name.is_empty())
        .collect()
}

pub fn fmt_duration(secs: u64) -> String {
    let (h, m, s) = (secs / 3600, secs / 60 % 60, secs % 60);
    if h > 0 {
        format!("{h}h {m}m")
    } else if m > 0 {
        format!("{m}m {s}s")
    } else {
        format!("{s}s")
    }
}

pub fn fmt_ago(ts: Option<i64>) -> String {
    let Some(ts) = ts else { return "never".into() };
    let d = (now() - ts).max(0) as u64;
    match d {
        0..=59 => "just now".into(),
        60..=3599 => format!("{}m ago", d / 60),
        3600..=86399 => format!("{}h ago", d / 3600),
        _ => format!("{}d ago", d / 86400),
    }
}

/// Launcher preferences (~/.config/redro/launcher/settings.json).
#[derive(Serialize, Deserialize, Clone, Debug, Default)]
pub struct Settings {
    /// "dark" or "light"; None follows the desktop.
    #[serde(default)]
    pub theme: Option<String>,
}

impl Settings {
    pub fn load() -> Self {
        fs::read_to_string(conf_dir().join("settings.json"))
            .ok()
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_default()
    }

    pub fn save(&self) {
        let _ = fs::create_dir_all(conf_dir());
        write_private(conf_dir().join("settings.json"), &serde_json::to_string_pretty(self).unwrap_or_default());
    }
}

/// Empty (automatic) or an IANA zone name such as "America/New_York".
pub fn valid_timezone(zone: &str) -> bool {
    zone.is_empty()
        || (zone.len() <= 64
            && zone.contains('/')
            && zone.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '/' | '_' | '+' | '-')))
}
