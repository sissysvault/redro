//! Everything that touches the system: docker, redro, adb and scrcpy.
//! All functions block; the UI calls them on the background executor.

use crate::model::{self, Device, Phone};
use std::collections::HashMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// The redro layers every phone gets (the set the S24 Ultra / Pixel were launched with).
const LAYERS: &[&str] = &[
    "--gpu", "host", "--abi-decouple", "--uname-spoof", "--hal-rename", "--gl-spoof", "--sensors",
    "--health", "--gnss", "--nfc", "--vibrator", "--audio", "--widevine", "--fingerprint",
    "--camera-spoof",
];
const BASE_IMAGE: &str = "redro-base:35";
const POOL: &str = "mobile_fingerprints_a14.json";

pub type Windows = Arc<Mutex<HashMap<String, u32>>>;

fn sidecar(name: &str) -> String {
    format!("{name}-net")
}

fn last_line(text: &str) -> String {
    text.lines().rev().map(str::trim).find(|l| !l.is_empty()).unwrap_or("failed").to_string()
}

fn run(cmd: &mut Command) -> Result<String, String> {
    let out = cmd.stdin(Stdio::null()).output().map_err(|e| e.to_string())?;
    let stdout = String::from_utf8_lossy(&out.stdout).to_string();
    if out.status.success() {
        Ok(stdout)
    } else {
        Err(last_line(&format!("{}\n{}", stdout, String::from_utf8_lossy(&out.stderr))))
    }
}

fn docker(args: &[&str]) -> Result<String, String> {
    run(Command::new("docker").args(args))
}

fn adb_bin() -> String {
    ["/usr/bin/adb", "/usr/local/bin/adb"]
        .iter()
        .find(|p| Path::new(p).exists())
        .map(|s| s.to_string())
        .unwrap_or_else(|| "adb".into())
}

fn serial(p: &Phone) -> String {
    format!("127.0.0.1:{}", p.port)
}

/// name -> docker state ("running", "exited", "created", ...).
pub fn docker_states() -> HashMap<String, String> {
    docker(&["ps", "-a", "--format", "{{.Names}}\t{{.State}}"])
        .unwrap_or_default()
        .lines()
        .filter_map(|l| l.split_once('\t'))
        .map(|(n, s)| (n.to_string(), s.to_string()))
        .collect()
}

pub fn booted(name: &str) -> bool {
    docker(&["exec", name, "getprop", "sys.boot_completed"]).map(|s| s.trim() == "1").unwrap_or(false)
}

/// (available, total) host memory in MiB.
pub fn memory() -> (u64, u64) {
    let text = fs::read_to_string("/proc/meminfo").unwrap_or_default();
    let field = |k: &str| {
        text.lines()
            .find(|l| l.starts_with(k))
            .and_then(|l| l.split_whitespace().nth(1))
            .and_then(|v| v.parse::<u64>().ok())
            .unwrap_or(0)
            / 1024
    };
    (field("MemAvailable:"), field("MemTotal:"))
}

fn exists(name: &str) -> bool {
    docker(&["container", "inspect", "-f", "{{.State.Status}}", name]).is_ok()
}

fn proxy_file(name: &str) -> PathBuf {
    model::home().join(".config/redro/proxies").join(format!("{name}.url"))
}

fn log_path(name: &str) -> PathBuf {
    let dir = model::conf_dir().join("logs");
    let _ = fs::create_dir_all(&dir);
    dir.join(format!("{name}.log"))
}

/// Build the phone's containers with redro (data in ~/redroid-data/<name> is kept).
fn create(p: &Phone, proxy_url: Option<&str>) -> Result<(), String> {
    let _ = docker(&["rm", "-f", &p.name, &sidecar(&p.name)]);
    let log = fs::File::create(log_path(&p.name)).map_err(|e| e.to_string())?;
    let mut cmd = Command::new("python3");
    cmd.current_dir(model::redro_dir())
        .args(["redroid_identity.py", "run", "--from", POOL, &p.device, "--image", BASE_IMAGE])
        .args(["--name", &p.name, "--port", &p.port.to_string()])
        .args(LAYERS)
        .args(["--webcam", &p.webcam])
        // render at 60 fps (the catalog's default is 30); apps still see the device's own rate
        .args(["--render-fps", "60"]);
    if p.connectivity {
        cmd.arg("--connectivity");
    }
    if !p.timezone.is_empty() {
        cmd.args(["--timezone", &p.timezone]);
    }
    if let Some(url) = proxy_url {
        let file = proxy_file(&p.name);
        let _ = fs::create_dir_all(file.parent().unwrap());
        model::write_private(file.clone(), &format!("{url}\n"));
        cmd.arg("--proxy").arg(format!("@{}", file.display()));
    }
    let status = cmd
        .stdin(Stdio::null())
        .stdout(log.try_clone().map_err(|e| e.to_string())?)
        .stderr(log)
        .status()
        .map_err(|e| e.to_string())?;
    if status.success() {
        let stamp = stamp_path(&p.name);
        let _ = fs::create_dir_all(stamp.parent().unwrap());
        let _ = fs::write(stamp, base_image_id());
        Ok(())
    } else {
        Err(last_line(&fs::read_to_string(log_path(&p.name)).unwrap_or_default()))
    }
}

/// Records what a phone's containers were built from: the file holds the base image's id,
/// and its modification time is when they were built.
fn stamp_path(name: &str) -> PathBuf {
    model::conf_dir().join("built").join(name)
}

fn base_image_id() -> String {
    docker(&["image", "inspect", "-f", "{{.Id}}", BASE_IMAGE]).unwrap_or_default().trim().to_string()
}

/// True when the base image or redro's own sources changed after the containers were built,
/// so a plain `docker start` would bring back an outdated phone.
fn outdated(name: &str) -> bool {
    let stamp = stamp_path(name);
    let Ok(built) = fs::metadata(&stamp).and_then(|m| m.modified()) else { return true };
    if fs::read_to_string(&stamp).unwrap_or_default().trim() != base_image_id() {
        return true;
    }
    let Ok(sources) = fs::read_dir(model::redro_dir()) else { return false };
    sources.flatten().any(|entry| {
        let path = entry.path();
        let source = matches!(path.extension().and_then(|e| e.to_str()), Some("py" | "c" | "json"));
        source && entry.metadata().and_then(|m| m.modified()).map(|at| at > built).unwrap_or(false)
    })
}

/// Start (creating or rebuilding the containers when needed), wait for Android, connect adb.
/// A sleeping phone resumes as it is; an outdated one is rebuilt the next time it starts cold.
pub fn start(p: &Phone, proxy_url: Option<String>) -> Result<(), String> {
    let state = docker(&["container", "inspect", "-f", "{{.State.Status}}", &p.name]).unwrap_or_default();
    if state.trim() == "paused" && !p.recreate {
        // asleep: resume where it was
        docker(&["unpause", &p.name])?;
        let _ = run(Command::new(adb_bin()).args(["connect", &serial(p)]));
        return Ok(());
    }
    if state.trim() == "paused" {
        let _ = docker(&["unpause", &p.name]);
    }
    let has_side = exists(&sidecar(&p.name));
    let wants_side = proxy_url.is_some();
    if p.recreate || !exists(&p.name) || has_side != wants_side || outdated(&p.name) {
        create(p, proxy_url.as_deref())?;
    } else {
        if has_side {
            docker(&["start", &sidecar(&p.name)])?;
        }
        if docker(&["start", &p.name]).is_err() {
            // e.g. the sidecar was rebuilt and the old network namespace is gone
            create(p, proxy_url.as_deref())?;
        }
    }
    let deadline = Instant::now() + Duration::from_secs(240);
    loop {
        if booted(&p.name) {
            break;
        }
        let state = docker(&["container", "inspect", "-f", "{{.State.Status}}", &p.name]).unwrap_or_default();
        if state.trim() != "running" {
            return Err(format!("Android stopped while booting ({})", state.trim()));
        }
        if Instant::now() > deadline {
            return Err("Android did not finish booting in 4 minutes".into());
        }
        std::thread::sleep(Duration::from_millis(150));
    }
    authorize_adb(&p.name);
    let _ = run(Command::new(adb_bin()).args(["connect", &serial(p)]));
    Ok(())
}

/// Put this computer's adb key on the phone so adb connects without a prompt.
fn authorize_adb(name: &str) {
    let Ok(key) = fs::read_to_string(model::home().join(".android/adbkey.pub")) else { return };
    let present = docker(&["exec", name, "cat", "/data/misc/adb/adb_keys"]).unwrap_or_default();
    if present.contains(key.trim()) {
        return;
    }
    if let Ok(mut child) = Command::new("docker")
        .args(["exec", "-i", name, "sh", "-c",
               "cat >> /data/misc/adb/adb_keys && chown system:shell /data/misc/adb/adb_keys && chmod 640 /data/misc/adb/adb_keys"])
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
    {
        use std::io::Write;
        if let Some(mut stdin) = child.stdin.take() {
            let _ = stdin.write_all(format!("{}\n", key.trim()).as_bytes());
        }
        let _ = child.wait();
    }
}

/// Stop at once. Android's init (the container's PID 1) ignores SIGTERM, so
/// `docker stop` always sat out its whole timeout before killing; flush what
/// Android has written to disk first, then end it, and its proxy sidecar
/// (stateless) with it.
pub fn shut_down(name: &str) -> Result<(), String> {
    let _ = docker(&["unpause", name]);
    let _ = run(Command::new("timeout").args(["5", "docker", "exec", name, "sync"]));
    let killed = docker(&["kill", name]);
    if exists(&sidecar(name)) {
        let _ = docker(&["kill", &sidecar(name)]);
    }
    match killed {
        Err(e) if !e.contains("is not running") => Err(e),
        _ => Ok(()),
    }
}

/// Sleep: freeze the phone where it is (cgroup freezer). It takes ~50 ms, uses
/// no CPU while asleep, and `start` resumes it in ~100 ms instead of a boot;
/// its memory stays allocated (the kernel can swap it) until `shut_down`.
/// The launcher's own window for it is closed, since a frozen phone shows a
/// frozen picture.
pub fn sleep(name: &str, windows: &Windows) -> Result<(), String> {
    let _ = run(Command::new("timeout").args(["3", "docker", "exec", name, "sync"]));
    docker(&["pause", name])?;
    if let Some(pid) = windows.lock().unwrap().remove(name) {
        let _ = run(Command::new("kill").arg(pid.to_string()));
    }
    Ok(())
}

/// Remove the containers; with `wipe`, also the phone's Android data.
pub fn remove(name: &str, wipe: bool) -> Result<(), String> {
    let _ = docker(&["rm", "-f", name, &sidecar(name)]);
    let _ = fs::remove_file(proxy_file(name));
    if wipe && model::valid_name(name) {
        // Android's files belong to container uids; delete them from a container.
        let root = model::data_root();
        if root.join(name).exists() {
            docker(&["run", "--rm", "--security-opt", "label=disable", "-v",
                     &format!("{}:/p", root.display()), "alpine:latest", "rm", "-rf", &format!("/p/{name}")])?;
        }
    }
    Ok(())
}

pub fn window_open(windows: &Windows, name: &str) -> bool {
    let pid = windows.lock().unwrap().get(name).copied();
    pid.map(|pid| Path::new(&format!("/proc/{pid}")).exists()).unwrap_or(false)
}

/// Ports with a scrcpy window open, whoever started it.
pub fn scrcpy_ports() -> Vec<u16> {
    let mut ports = Vec::new();
    for entry in fs::read_dir("/proc").into_iter().flatten().flatten() {
        let Ok(cmdline) = fs::read(entry.path().join("cmdline")) else { continue };
        let args: Vec<String> = cmdline.split(|b| *b == 0).map(|a| String::from_utf8_lossy(a).to_string()).collect();
        if !args.first().map(|a| a.ends_with("scrcpy")).unwrap_or(false) {
            continue;
        }
        if let Some(i) = args.iter().position(|a| a == "-s") {
            if let Some(port) = args.get(i + 1).and_then(|s| s.rsplit_once(':')).and_then(|(_, p)| p.parse().ok()) {
                ports.push(port);
            }
        }
    }
    ports
}

/// Open the phone's screen in a scrcpy window (one per phone).
pub fn open_window(p: &Phone, title: &str, windows: &Windows) -> Result<(), String> {
    if window_open(windows, &p.name) || scrcpy_ports().contains(&p.port) {
        return Ok(());
    }
    let _ = run(Command::new(adb_bin()).args(["connect", &serial(p)]));
    let scrcpy = model::home().join("tools/scrcpy/scrcpy");
    let bin = if scrcpy.exists() { scrcpy } else { PathBuf::from("scrcpy") };
    let mut child = Command::new(bin)
        .env("ADB", adb_bin())
        .args(["-s", &serial(p), "--no-audio", "--max-size", "1280", "--window-title", title])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("scrcpy: {e}"))?;
    let pid = child.id();
    windows.lock().unwrap().insert(p.name.clone(), pid);
    let (windows, name) = (windows.clone(), p.name.clone());
    std::thread::spawn(move || {
        let _ = child.wait();
        let mut w = windows.lock().unwrap();
        if w.get(&name) == Some(&pid) {
            w.remove(&name);
        }
    });
    Ok(())
}

/// Unpacking space on disk (/tmp is often RAM-backed and app bundles are large).
pub fn scratch_dir(name: &str) -> PathBuf {
    model::home().join(".cache/redro/launcher-tmp").join(name)
}

const ABIS: &[&str] = &["x86_64", "arm64_v8a", "x86", "armeabi_v7a"];

/// The APKs to install from what the user picked: .apk files, folders of
/// split APKs, or .apkm / .xapk / .apks bundles (zips of split APKs). Of the
/// ABI splits, only the best one is kept (x86_64, else arm64 through the
/// phone's ARM translation).
pub fn collect_apks(paths: &[PathBuf], scratch: &Path) -> Result<Vec<PathBuf>, String> {
    let mut apks = Vec::new();
    for (i, path) in paths.iter().enumerate() {
        let ext = path.extension().and_then(|e| e.to_str()).unwrap_or("").to_lowercase();
        if path.is_dir() {
            let mut found: Vec<PathBuf> = fs::read_dir(path)
                .map_err(|e| e.to_string())?
                .filter_map(|e| e.ok().map(|e| e.path()))
                .filter(|p| p.extension().and_then(|e| e.to_str()).map(|e| e.eq_ignore_ascii_case("apk")).unwrap_or(false))
                .collect();
            found.sort();
            apks.extend(found);
        } else if ext == "apk" {
            apks.push(path.clone());
        } else if ["apkm", "xapk", "apks", "zip"].contains(&ext.as_str()) {
            let dir = scratch.join(format!("bundle{i}"));
            fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
            run(Command::new("unzip").args(["-qq", "-o"]).arg(path).arg("*.apk").arg("-d").arg(&dir))
                .map_err(|e| format!("could not unpack {}: {e}", path.display()))?;
            let mut found: Vec<PathBuf> = fs::read_dir(&dir)
                .map_err(|e| e.to_string())?
                .filter_map(|e| e.ok().map(|e| e.path()))
                .filter(|p| p.extension().and_then(|e| e.to_str()) == Some("apk"))
                .collect();
            found.sort();
            apks.extend(found);
        } else {
            return Err(format!("{} is not an APK, folder or .apkm/.xapk bundle", path.display()));
        }
    }
    let abi_of = |p: &PathBuf| {
        let n = p.file_name().and_then(|n| n.to_str()).unwrap_or("").replace('-', "_");
        ABIS.iter().find(|a| n.contains(&format!("config.{a}.")) || n.ends_with(&format!("{a}.apk"))).copied()
    };
    let present: Vec<&str> = apks.iter().filter_map(abi_of).collect();
    if let Some(best) = ABIS.iter().find(|a| present.contains(a)) {
        apks.retain(|p| abi_of(p).map(|a| a == *best).unwrap_or(true));
    }
    if apks.is_empty() {
        return Err("no APK found in the selection".into());
    }
    Ok(apks)
}

pub fn install(p: &Phone, paths: &[PathBuf]) -> Result<String, String> {
    let scratch = scratch_dir(&format!("install-{}-{}", p.name, std::process::id()));
    let _ = fs::remove_dir_all(&scratch);
    let result = (|| {
        let apks = collect_apks(paths, &scratch)?;
        let _ = run(Command::new(adb_bin()).args(["connect", &serial(p)]));
        let mut cmd = Command::new(adb_bin());
        cmd.args(["-s", &serial(p)]).arg(if apks.len() > 1 { "install-multiple" } else { "install" }).arg("-r");
        cmd.args(&apks);
        let out = run(&mut cmd)?;
        if !out.contains("Success") {
            return Err(last_line(&out));
        }
        Ok(format!("{} APK{} installed", apks.len(), if apks.len() == 1 { "" } else { "s" }))
    })();
    let _ = fs::remove_dir_all(&scratch);
    result
}

/// Egress through the proxy: "IP · City, CC".
pub fn test_proxy(url: &str) -> Result<String, String> {
    let out = run(Command::new("curl").args(["-s", "--max-time", "20", "-x", url, "https://ipinfo.io/json"]))?;
    let v: serde_json::Value = serde_json::from_str(&out).map_err(|_| "unexpected reply from ipinfo.io".to_string())?;
    let s = |k: &str| v.get(k).and_then(|x| x.as_str()).unwrap_or("?").to_string();
    Ok(format!("{} · {}, {}", s("ip"), s("city"), s("country")))
}

/// Containers made by redro before the launcher existed, as phones (plus their proxy URL).
pub fn discover(catalog: &[Device]) -> Vec<(Phone, Option<String>)> {
    let list = docker(&["ps", "-a", "--format", "{{.Names}}\t{{.Image}}"]).unwrap_or_default();
    let mut found = Vec::new();
    for (name, image) in list.lines().filter_map(|l| l.split_once('\t')) {
        if !image.starts_with("redro-base") || !model::valid_name(name) {
            continue;
        }
        let args = docker(&["inspect", "-f", "{{join .Args \" \"}}", name]).unwrap_or_default();
        let code = args
            .split_whitespace()
            .find_map(|a| a.strip_prefix("androidboot.hardware="))
            .unwrap_or("")
            .to_string();
        let device = catalog.iter().find(|d| d.code == code).map(|d| d.name.clone()).unwrap_or_default();
        if device.is_empty() {
            continue;
        }
        let side = sidecar(name);
        let port_of = |c: &str| {
            docker(&["inspect", "-f", "{{range $p, $b := .HostConfig.PortBindings}}{{(index $b 0).HostPort}}{{end}}", c])
                .ok()
                .and_then(|s| s.trim().parse::<u16>().ok())
        };
        let port = port_of(name).or_else(|| port_of(&side)).unwrap_or(0);
        if port == 0 {
            continue;
        }
        let url = fs::read_to_string(proxy_file(name)).ok().map(|s| s.trim().to_string()).filter(|s| !s.is_empty());
        found.push((
            Phone {
                name: name.to_string(),
                device,
                proxy: None,
                port,
                notes: String::new(),
                timezone: String::new(),
                webcam: "auto".into(),
                connectivity: url.is_some(),
                created: model::now(),
                total_secs: 0,
                last_run: None,
                run_started: None,
                recreate: false,
            },
            url,
        ));
    }
    found
}
