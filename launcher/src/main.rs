//! redro Launcher: a native (GPUI / gpui-kit) manager for redro Android phones.
//!
//! Phones are redro containers: a catalog device identity, an optional proxy
//! (through `run --proxy`), and an Android data folder that persists. The
//! launcher creates, starts, stops, clones and deletes them, opens their screen
//! in scrcpy and installs apps; docker and redro do the work (src/ops.rs).

mod model;
mod ops;
mod smooth;

use gpui_kit::component::{
    ActiveTheme as _, Disableable as _, Icon, IconName, IconNamed, IndexPath, Selectable as _, Sizable as _,
    StyledExt as _, Theme, ThemeMode, WindowExt as _, h_flex, v_flex,
    button::{Button, ButtonVariants as _},
    dialog::DialogEntrance,
    input::{Input, InputState},
    notification::NotificationType,
    select::{SearchableVec, Select, SelectState},
    tooltip::Tooltip,
};
use gpui_kit::prelude::FluentBuilder as _;
use gpui_kit::component::InteractiveElementExt as _;
use gpui_kit::*;
use model::{Phone, Proxy, Store};
use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::rc::Rc;
use std::sync::{Arc, Mutex};
use std::time::Duration;

/// Lucide icons outside gpui-kit's default set, bundled from assets/icons.
#[derive(Clone, Copy)]
enum Extra {
    Smartphone,
    LayoutGrid,
    Monitor,
    PackagePlus,
    Pencil,
    Trash,
    Activity,
}

impl IconNamed for Extra {
    fn path(self) -> SharedString {
        match self {
            Extra::Smartphone => "icons/smartphone.svg",
            Extra::LayoutGrid => "icons/layout-grid.svg",
            Extra::Monitor => "icons/monitor.svg",
            Extra::PackagePlus => "icons/package-plus.svg",
            Extra::Pencil => "icons/pencil.svg",
            Extra::Trash => "icons/trash.svg",
            Extra::Activity => "icons/activity.svg",
        }
        .into()
    }
}

struct AppAssets;

const EXTRA_ICONS: &[(&str, &[u8])] = &[
    ("icons/smartphone.svg", include_bytes!("../assets/icons/smartphone.svg")),
    ("icons/layout-grid.svg", include_bytes!("../assets/icons/layout-grid.svg")),
    ("icons/monitor.svg", include_bytes!("../assets/icons/monitor.svg")),
    ("icons/package-plus.svg", include_bytes!("../assets/icons/package-plus.svg")),
    ("icons/pencil.svg", include_bytes!("../assets/icons/pencil.svg")),
    ("icons/trash.svg", include_bytes!("../assets/icons/trash.svg")),
    ("icons/activity.svg", include_bytes!("../assets/icons/activity.svg")),
];

impl AssetSource for AppAssets {
    fn load(&self, path: &str) -> anyhow::Result<Option<std::borrow::Cow<'static, [u8]>>> {
        if let Some((_, data)) = EXTRA_ICONS.iter().find(|(p, _)| *p == path) {
            return Ok(Some(std::borrow::Cow::Borrowed(*data)));
        }
        gpui_kit::assets::Assets.load(path)
    }

    fn list(&self, path: &str) -> anyhow::Result<Vec<SharedString>> {
        let mut all = gpui_kit::assets::Assets.list(path)?;
        all.extend(EXTRA_ICONS.iter().filter(|(p, _)| p.starts_with(path)).map(|(p, _)| SharedString::from(*p)));
        Ok(all)
    }
}

#[derive(Clone, Copy, PartialEq)]
enum Page {
    Phones,
    Proxies,
    Devices,
}

#[derive(Clone, Default)]
struct Live {
    running: bool,
    booted: bool,
    asleep: bool,
}

struct Snapshot {
    states: HashMap<String, String>,
    booted: HashMap<String, bool>,
    memory: (u64, u64),
    windows: Vec<u16>,
}

/// A light/dark fade in progress, advanced once per displayed frame.
struct Fade {
    start: std::time::Instant,
    frames: u32,
    from: serde_json::Value,
    to_value: serde_json::Value,
    to: gpui_kit::component::ThemeColor,
}

struct PhoneForm {
    edit: Option<String>,
    name: String,
    device: Option<String>,
    proxy_index: Option<usize>,
    new_proxy: String,
    webcam: String,
    notes: String,
    timezone: String,
    start: bool,
}

pub struct Launcher {
    page: Page,
    store: Store,
    catalog: Rc<Vec<model::Device>>,
    live: HashMap<String, Live>,
    busy: HashMap<String, SharedString>,
    errors: HashMap<String, SharedString>,
    proxy_busy: HashSet<String>,
    windows: ops::Windows,
    memory: (u64, u64),
    window_ports: Vec<u16>,
    search: Entity<InputState>,
    dark: bool,
    title_drag: bool,
    search_focused: bool,
    /// Where each text field and dropdown was laid out (see `focus_zone`).
    zones: FocusZones,
    device_scroll: UniformListScrollHandle,
    phone_scroll: ScrollHandle,
    proxy_scroll: ScrollHandle,
    smooth_devices: smooth::SmoothScroll,
    smooth_phones: smooth::SmoothScroll,
    smooth_proxies: smooth::SmoothScroll,
    fade: Option<Fade>,
    _poll: Task<()>,
    _subscriptions: Vec<Subscription>,
}

impl Launcher {
    fn new(window: &mut Window, cx: &mut Context<Self>) -> Self {
        let catalog = Rc::new(model::catalog());
        let (mut store, first_run) = Store::load();
        if first_run {
            import_existing(&mut store, &catalog);
            store.save();
        }
        let search = cx.new(|cx| InputState::new(window, cx).placeholder("Search phones"));
        let subscription = cx.observe(&search, |_, _, cx| cx.notify());
        let poll = cx.spawn(async move |this, cx| loop {
            let Ok(unbooted) = this.read_with(cx, |this, _| {
                this.store
                    .phones
                    .iter()
                    .filter(|p| !this.live.get(&p.name).map(|l| l.booted).unwrap_or(false))
                    .map(|p| p.name.clone())
                    .collect::<Vec<_>>()
            }) else {
                break;
            };
            let snapshot = cx
                .background_spawn(async move {
                    let states = ops::docker_states();
                    let booted = unbooted
                        .into_iter()
                        .filter(|n| states.get(n).map(|s| s == "running").unwrap_or(false))
                        .map(|n| {
                            let b = ops::booted(&n);
                            (n, b)
                        })
                        .collect();
                    Snapshot { states, booted, memory: ops::memory(), windows: ops::scrcpy_ports() }
                })
                .await;
            if this.update(cx, |this, cx| this.apply(snapshot, cx)).is_err() {
                break;
            }
            cx.background_executor().timer(Duration::from_secs(2)).await;
        });
        // Follow the desktop's light/dark preference, as libadwaita apps do.
        // The last choice made in the app wins; until there is one, follow the desktop.
        let dark = match model::Settings::load().theme.as_deref() {
            Some("dark") => true,
            Some("light") => false,
            _ => matches!(cx.window_appearance(), WindowAppearance::Dark | WindowAppearance::VibrantDark),
        };
        Theme::change(if dark { ThemeMode::Dark } else { ThemeMode::Light }, Some(window), cx);
        adwaita_fonts(cx);
        if std::env::var("REDRO_FPS").as_deref() == Ok("resize") {
            cx.spawn_in(window, async move |_, cx| {
                cx.background_executor().timer(Duration::from_millis(800)).await;
                let start = std::time::Instant::now();
                while start.elapsed() < Duration::from_secs(4) {
                    let t = start.elapsed().as_secs_f32();
                    let w = 1300. + 180. * (t * 3.0).sin();
                    let h = 800. + 90. * (t * 2.3).cos();
                    cx.update(|window, _| window.resize(size(px(w), px(h)))).ok();
                    cx.background_executor().timer(Duration::from_millis(4)).await;
                }
                cx.update(|_, cx| cx.quit()).ok();
            })
            .detach();
        }
        if std::env::var("REDRO_FPS").as_deref() == Ok("selftest") {
            cx.spawn_in(window, async move |this, cx| {
                for _ in 0..2 {
                    cx.background_executor().timer(Duration::from_millis(900)).await;
                    this.update_in(cx, |this, window, cx| this.set_theme(!this.dark, window, cx)).ok();
                }
                cx.background_executor().timer(Duration::from_millis(900)).await;
                cx.update(|_, cx| cx.quit()).ok();
            })
            .detach();
        }
        let device_scroll = UniformListScrollHandle::new();
        let device_base = device_scroll.0.borrow().base_handle.clone();
        let phone_scroll = ScrollHandle::new();
        let proxy_scroll = ScrollHandle::new();
        Self {
            page: Page::Phones,
            store,
            catalog,
            live: HashMap::new(),
            busy: HashMap::new(),
            errors: HashMap::new(),
            proxy_busy: HashSet::new(),
            windows: Arc::new(Mutex::new(HashMap::new())),
            memory: ops::memory(),
            window_ports: Vec::new(),
            search,
            dark,
            title_drag: false,
            search_focused: false,
            zones: Rc::new(std::cell::RefCell::new(Vec::new())),
            device_scroll: device_scroll.clone(),
            phone_scroll: phone_scroll.clone(),
            proxy_scroll: proxy_scroll.clone(),
            smooth_devices: smooth::SmoothScroll::new(device_base),
            smooth_phones: smooth::SmoothScroll::new(phone_scroll),
            smooth_proxies: smooth::SmoothScroll::new(proxy_scroll),
            fade: None,
            _poll: poll,
            _subscriptions: vec![subscription],
        }
    }

    /// Fold a status poll in: running state, boot state, and run-time bookkeeping.
    fn apply(&mut self, snap: Snapshot, cx: &mut Context<Self>) {
        let now = model::now();
        let mut changed = false;
        for phone in self.store.phones.iter_mut() {
            let state = snap.states.get(&phone.name).map(|s| s.as_str()).unwrap_or("");
            let running = state == "running";
            let asleep = state == "paused";
            let prev = self.live.get(&phone.name).cloned().unwrap_or_default();
            let booted = running && (prev.booted || snap.booted.get(&phone.name).copied().unwrap_or(false));
            self.live.insert(phone.name.clone(), Live { running, booted, asleep });
            match (running, phone.run_started) {
                (true, None) => {
                    phone.run_started = Some(now);
                    phone.last_run = Some(now);
                    changed = true;
                }
                (false, Some(started)) => {
                    phone.total_secs += (now - started).max(0) as u64;
                    phone.run_started = None;
                    changed = true;
                }
                _ => {}
            }
        }
        self.memory = snap.memory;
        self.window_ports = snap.windows;
        if changed {
            self.store.save();
        }
        cx.notify();
    }

    fn phone(&self, name: &str) -> Option<Phone> {
        self.store.phones.iter().find(|p| p.name == name).cloned()
    }

    fn window_title(&self, p: &Phone) -> String {
        let proxy = self.store.proxy(&p.proxy).map(|x| format!(", {}", x.label)).unwrap_or_default();
        format!("{} — {} (redro{})", p.name, p.device, proxy)
    }

    // ---------------------------------------------------------------- actions

    fn start_phone(&mut self, name: String, window: &mut Window, cx: &mut Context<Self>) {
        let Some(phone) = self.phone(&name) else { return };
        if self.busy.contains_key(&name) {
            return;
        }
        let url = match &phone.proxy {
            None => None,
            Some(_) => match self.store.proxy(&phone.proxy) {
                Some(p) => Some(p.url.clone()),
                None => {
                    window.push_notification(
                        (NotificationType::Error, "Its proxy was deleted: edit the phone first."),
                        cx,
                    );
                    return;
                }
            },
        };
        let asleep = self.live.get(&name).map(|l| l.asleep).unwrap_or(false);
        let label = if phone.recreate { "Rebuilding…" } else if asleep { "Waking…" } else { "Starting…" };
        self.busy.insert(name.clone(), label.into());
        self.errors.remove(&name);
        cx.notify();
        let title = self.window_title(&phone);
        let windows = self.windows.clone();
        cx.spawn_in(window, async move |this, cx| {
            let result = cx
                .background_spawn(async move {
                    ops::start(&phone, url)?;
                    ops::open_window(&phone, &title, &windows)
                })
                .await;
            this.update_in(cx, |this, window, cx| {
                this.busy.remove(&name);
                match result {
                    Ok(()) => {
                        if let Some(p) = this.store.phone_mut(&name) {
                            p.recreate = false;
                        }
                        this.store.save();
                        let live = this.live.entry(name.clone()).or_default();
                        live.running = true;
                        live.booted = true;
                    }
                    Err(e) => {
                        this.errors.insert(name.clone(), e.clone().into());
                        window.push_notification(
                            (NotificationType::Error, SharedString::from(format!("{name}: {e}"))),
                            cx,
                        );
                    }
                }
                cx.notify();
            })
            .ok();
        })
        .detach();
    }

    /// `shut_down` false: sleep (instant, wakes in a moment, keeps its memory);
    /// true: power off (frees its memory, next start is a boot).
    fn stop_phone(&mut self, name: String, shut_down: bool, window: &mut Window, cx: &mut Context<Self>) {
        if self.busy.contains_key(&name) {
            return;
        }
        self.busy.insert(name.clone(), if shut_down { "Shutting down…" } else { "Sleeping…" }.into());
        cx.notify();
        let n = name.clone();
        let windows = self.windows.clone();
        cx.spawn_in(window, async move |this, cx| {
            let result = cx
                .background_spawn(async move { if shut_down { ops::shut_down(&n) } else { ops::sleep(&n, &windows) } })
                .await;
            this.update_in(cx, |this, window, cx| {
                this.busy.remove(&name);
                if let Err(e) = result {
                    window.push_notification(
                        (NotificationType::Error, SharedString::from(format!("{name}: {e}"))),
                        cx,
                    );
                }
                cx.notify();
            })
            .ok();
        })
        .detach();
    }

    fn open_phone_window(&mut self, name: String, window: &mut Window, cx: &mut Context<Self>) {
        let Some(phone) = self.phone(&name) else { return };
        let title = self.window_title(&phone);
        let windows = self.windows.clone();
        cx.spawn_in(window, async move |this, cx| {
            let result = cx.background_spawn(async move { ops::open_window(&phone, &title, &windows) }).await;
            this.update_in(cx, |_, window, cx| {
                if let Err(e) = result {
                    window.push_notification((NotificationType::Error, SharedString::from(e)), cx);
                }
                cx.notify();
            })
            .ok();
        })
        .detach();
    }

    fn install_app(&mut self, name: String, window: &mut Window, cx: &mut Context<Self>) {
        let Some(phone) = self.phone(&name) else { return };
        if !self.live.get(&name).map(|l| l.booted).unwrap_or(false) {
            window.push_notification((NotificationType::Warning, "Start the phone first, then install."), cx);
            return;
        }
        let picked = cx.prompt_for_paths(PathPromptOptions {
            files: true,
            directories: false,
            multiple: true,
            prompt: Some("Install".into()),
        });
        cx.spawn_in(window, async move |this, cx| {
            let Ok(Ok(Some(paths))) = picked.await else { return };
            if paths.is_empty() {
                return;
            }
            this.update(cx, |this, cx| {
                this.busy.insert(name.clone(), "Installing…".into());
                cx.notify();
            })
            .ok();
            let paths: Vec<PathBuf> = paths;
            let result = cx.background_spawn(async move { ops::install(&phone, &paths) }).await;
            this.update_in(cx, |this, window, cx| {
                this.busy.remove(&name);
                match result {
                    Ok(msg) => window.push_notification(
                        (NotificationType::Success, SharedString::from(format!("{name}: {msg}"))),
                        cx,
                    ),
                    Err(e) => window.push_notification(
                        (NotificationType::Error, SharedString::from(format!("{name}: install failed: {e}"))),
                        cx,
                    ),
                }
                cx.notify();
            })
            .ok();
        })
        .detach();
    }

    fn clone_phone(&mut self, name: String, cx: &mut Context<Self>) {
        let Some(src) = self.phone(&name) else { return };
        let base = name.trim_end_matches(|c: char| c.is_ascii_digit() || c == '-').to_string();
        let new_name = self.store.unique_name(if base.is_empty() { &name } else { &base });
        let port = self.store.free_port();
        self.store.phones.push(Phone {
            name: new_name,
            port,
            created: model::now(),
            total_secs: 0,
            last_run: None,
            run_started: None,
            recreate: false,
            notes: String::new(),
            ..src
        });
        self.store.save();
        cx.notify();
    }

    fn confirm_delete(&mut self, name: String, window: &mut Window, cx: &mut Context<Self>) {
        let view = cx.entity().downgrade();
        window.open_dialog(cx, move |dialog, _, _| {
            let (keep_view, wipe_view) = (view.clone(), view.clone());
            let (keep_name, wipe_name) = (name.clone(), name.clone());
            dialog.title(format!("Delete {name}?")).w(px(470.)).entrance(DialogEntrance::FadeSlide).child(
                v_flex()
                    .gap_3()
                    .text_sm()
                    .child(
                        "Its containers are removed. Keep the Android data (apps, logins) to rebuild \
                         the phone later under the same name, or delete that too.",
                    )
                    .child(
                        h_flex()
                            .gap_2()
                            .justify_end()
                            .pt_2()
                            .child(Button::new("cancel").label("Cancel").on_click(|_, window, cx| window.close_dialog(cx)))
                            .child(Button::new("keep").label("Remove, keep data").on_click(move |_, window, cx| {
                                keep_view
                                    .update(cx, |this, cx| this.delete_phone(keep_name.clone(), false, window, cx))
                                    .ok();
                                window.close_dialog(cx);
                            }))
                            .child(Button::new("wipe").danger().label("Delete with data").on_click(
                                move |_, window, cx| {
                                    wipe_view
                                        .update(cx, |this, cx| this.delete_phone(wipe_name.clone(), true, window, cx))
                                        .ok();
                                    window.close_dialog(cx);
                                },
                            )),
                    ),
            )
        });
    }

    fn delete_phone(&mut self, name: String, wipe: bool, window: &mut Window, cx: &mut Context<Self>) {
        self.busy.insert(name.clone(), "Deleting…".into());
        cx.notify();
        let n = name.clone();
        cx.spawn_in(window, async move |this, cx| {
            let result = cx.background_spawn(async move { ops::remove(&n, wipe) }).await;
            this.update_in(cx, |this, window, cx| {
                this.busy.remove(&name);
                match result {
                    Ok(()) => {
                        this.store.phones.retain(|p| p.name != name);
                        this.live.remove(&name);
                        this.errors.remove(&name);
                        this.store.save();
                    }
                    Err(e) => window.push_notification(
                        (NotificationType::Error, SharedString::from(format!("{name}: {e}"))),
                        cx,
                    ),
                }
                cx.notify();
            })
            .ok();
        })
        .detach();
    }

    fn save_phone(&mut self, form: PhoneForm, window: &mut Window, cx: &mut Context<Self>) -> Result<(), String> {
        let device = form
            .device
            .filter(|d| self.catalog.iter().any(|c| &c.name == d))
            .ok_or_else(|| "Pick a device.".to_string())?;
        let proxy = if !form.new_proxy.trim().is_empty() {
            let url = form.new_proxy.trim().to_string();
            if !model::valid_proxy_url(&url) {
                return Err("The proxy must look like http://user:pass@host:port".into());
            }
            match self.store.proxies.iter().find(|p| p.url == url) {
                Some(p) => Some(p.id.clone()),
                None => {
                    let id = self.store.new_proxy_id();
                    let label = model::endpoint(&url).1.split(':').next().unwrap_or("proxy").to_string();
                    self.store.proxies.push(Proxy { id: id.clone(), label, url, check: None });
                    Some(id)
                }
            }
        } else {
            match form.proxy_index {
                None | Some(0) => None,
                Some(i) => self.store.proxies.get(i - 1).map(|p| p.id.clone()),
            }
        };
        let timezone = form.timezone.trim().to_string();
        if !model::valid_timezone(&timezone) {
            return Err("Time zone must look like America/Chicago, or be empty for automatic.".into());
        }
        let name = match &form.edit {
            Some(name) => {
                let p = self.store.phone_mut(name).ok_or_else(|| "This phone no longer exists.".to_string())?;
                if p.device != device || p.proxy != proxy || p.webcam != form.webcam || p.timezone != timezone {
                    p.recreate = true;
                }
                p.timezone = timezone;
                p.device = device;
                p.proxy = proxy;
                p.webcam = form.webcam;
                p.notes = form.notes;
                name.clone()
            }
            None => {
                let typed = form.name.trim().to_string();
                let name = if typed.is_empty() { self.store.unique_name(&model::slug(&device)) } else { typed };
                if !model::valid_name(&name) {
                    return Err("Name: letters, digits, - and _ only (max 32), not ending in -net.".into());
                }
                if self.store.phones.iter().any(|p| p.name == name) {
                    return Err(format!("A phone named {name} already exists."));
                }
                let port = self.store.free_port();
                self.store.phones.push(Phone {
                    name: name.clone(),
                    device,
                    proxy,
                    port,
                    notes: form.notes,
                    timezone,
                    webcam: form.webcam,
                    connectivity: true,
                    created: model::now(),
                    total_secs: 0,
                    last_run: None,
                    run_started: None,
                    recreate: false,
                });
                name
            }
        };
        self.store.save();
        if form.start {
            self.start_phone(name, window, cx);
        }
        cx.notify();
        Ok(())
    }

    fn open_phone_dialog(
        &mut self,
        edit: Option<String>,
        preset: Option<String>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let existing = edit.as_ref().and_then(|n| self.phone(n));
        let name_input = cx.new(|cx| InputState::new(window, cx).placeholder("Optional"));
        let devices: Vec<SharedString> =
            self.catalog.iter().map(|d| SharedString::from(d.name.clone())).collect();
        let wanted = existing.as_ref().map(|p| p.device.clone()).or(preset);
        let device_ix = wanted.and_then(|w| self.catalog.iter().position(|d| d.name == w));
        let device_select = cx.new(|cx| {
            SelectState::new(SearchableVec::new(devices), device_ix.map(IndexPath::new), window, cx)
                .searchable(true)
        });
        let mut proxies: Vec<SharedString> = vec!["None".into()];
        proxies.extend(self.store.proxies.iter().map(|p| {
            let users: Vec<&str> = self
                .store
                .phones
                .iter()
                .filter(|ph| ph.proxy.as_deref() == Some(p.id.as_str()) && Some(&ph.name) != edit.as_ref())
                .map(|ph| ph.name.as_str())
                .collect();
            let used = if users.is_empty() { String::new() } else { format!("  (used by {})", users.join(", ")) };
            SharedString::from(format!("{}{}", p.endpoint().1, used))
        }));
        let proxy_ix = existing
            .as_ref()
            .and_then(|p| p.proxy.as_ref())
            .and_then(|id| self.store.proxies.iter().position(|p| &p.id == id))
            .map(|i| i + 1)
            .unwrap_or(0);
        let proxy_select = cx.new(|cx| SelectState::new(proxies, Some(IndexPath::new(proxy_ix)), window, cx));
        let new_proxy = cx.new(|cx| InputState::new(window, cx).placeholder("http://user:password@host:port"));
        let webcams: Vec<SharedString> = WEBCAM_CHOICES.iter().map(|(label, _)| SharedString::from(*label)).collect();
        let webcam_ix = existing
            .as_ref()
            .and_then(|p| WEBCAM_CHOICES.iter().position(|(_, v)| *v == p.webcam))
            .unwrap_or(0);
        let webcam_select = cx.new(|cx| SelectState::new(webcams, Some(IndexPath::new(webcam_ix)), window, cx));
        let notes_text = existing.as_ref().map(|p| p.notes.clone()).unwrap_or_default();
        let notes = cx.new(|cx| InputState::new(window, cx).placeholder("Optional").default_value(notes_text));
        let zone_text = existing.as_ref().map(|p| p.timezone.clone()).unwrap_or_default();
        let zone = cx.new(|cx| InputState::new(window, cx).placeholder("Automatic").default_value(zone_text));
        let view = cx.entity().downgrade();
        let title = match &existing {
            Some(p) => format!("Edit {}", p.name),
            None => "New phone".to_string(),
        };

        let submit = {
            let edit = edit.clone();
            let (name_input, device_select, proxy_select, new_proxy, webcam_select, notes, zone) = (
                name_input.clone(),
                device_select.clone(),
                proxy_select.clone(),
                new_proxy.clone(),
                webcam_select.clone(),
                notes.clone(),
                zone.clone(),
            );
            Rc::new(move |start: bool, window: &mut Window, cx: &mut App| {
                let form = PhoneForm {
                    edit: edit.clone(),
                    name: name_input.read(cx).value().to_string(),
                    device: device_select.read(cx).selected_value().map(|v| v.to_string()),
                    proxy_index: proxy_select.read(cx).selected_index(cx).map(|ix| ix.row),
                    new_proxy: new_proxy.read(cx).value().to_string(),
                    webcam: webcam_select
                        .read(cx)
                        .selected_index(cx)
                        .and_then(|ix| WEBCAM_CHOICES.get(ix.row))
                        .map(|(_, v)| v.to_string())
                        .unwrap_or_else(|| "auto".into()),
                    notes: notes.read(cx).value().to_string(),
                    timezone: zone.read(cx).value().to_string(),
                    start,
                };
                match view.update(cx, |this, cx| this.save_phone(form, window, cx)) {
                    Ok(Ok(())) => window.close_dialog(cx),
                    Ok(Err(e)) => window.push_notification((NotificationType::Error, SharedString::from(e)), cx),
                    Err(_) => window.close_dialog(cx),
                }
            })
        };
        let editing = edit.is_some();
        let has_saved = !self.store.proxies.is_empty();
        let zones = self.zones.clone();

        window.open_dialog(cx, move |dialog, _, cx| {
            let (save, save_start) = (submit.clone(), submit.clone());
            let theme = cx.theme().clone();
            let z = |h: FocusHandle| (&zones, h);
            dialog
                .title(title.clone())
                .w(px(580.))
                .entrance(DialogEntrance::FadeSlide)
                .child(
                    v_flex()
                        .gap_5()
                        .child(form_group(
                            "Phone",
                            vec![
                                (!editing).then(|| {
                                    form_row("Name", None, Input::new(&name_input), z(name_input.focus_handle(cx)), &theme)
                                }),
                                Some(form_row(
                                    "Device",
                                    None,
                                    Select::new(&device_select).placeholder("Search 154 phones…"),
                                    z(device_select.focus_handle(cx)),
                                    &theme,
                                )),
                            ],
                            &theme,
                        ))
                        .child(form_group(
                            "Network",
                            vec![
                                Some(form_row(
                                    "Proxy",
                                    Some("Optional"),
                                    Input::new(&new_proxy),
                                    z(new_proxy.focus_handle(cx)),
                                    &theme,
                                )),
                                has_saved.then(|| {
                                    form_row("Saved proxy", None, Select::new(&proxy_select), z(proxy_select.focus_handle(cx)), &theme)
                                }),
                            ],
                            &theme,
                        ))
                        .child(form_group(
                            "Options",
                            vec![
                                Some(form_row(
                                    "Webcam",
                                    None,
                                    Select::new(&webcam_select),
                                    z(webcam_select.focus_handle(cx)),
                                    &theme,
                                )),
                                Some(form_row("Time zone", None, Input::new(&zone), z(zone.focus_handle(cx)), &theme)),
                                Some(form_row("Notes", None, Input::new(&notes), z(notes.focus_handle(cx)), &theme)),
                            ],
                            &theme,
                        ))
                        .child(
                            h_flex()
                                .gap_2()
                                .justify_end()
                                .child(
                                    Button::new("cancel")
                                        .ghost()
                                        .label("Cancel")
                                        .on_click(|_, window, cx| window.close_dialog(cx)),
                                )
                                .child(
                                    Button::new("save")
                                        .map(|b| if editing { b.primary() } else { b.outline() })
                                        .label(if editing { "Save" } else { "Create" })
                                        .on_click(move |_, window, cx| save(false, window, cx)),
                                )
                                .when(!editing, |el| {
                                    el.child(
                                        Button::new("create-start")
                                            .primary()
                                            .icon(IconName::Play)
                                            .label("Create and start")
                                            .on_click(move |_, window, cx| save_start(true, window, cx)),
                                    )
                                }),
                        ),
                )
        });
    }

    fn open_proxy_dialog(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let label = cx.new(|cx| InputState::new(window, cx).placeholder("Optional"));
        let url = cx.new(|cx| InputState::new(window, cx).placeholder("http://user:password@host:port"));
        let view = cx.entity().downgrade();
        let zones = self.zones.clone();
        window.open_dialog(cx, move |dialog, _, cx| {
            let (l2, u2, view) = (label.clone(), url.clone(), view.clone());
            let theme = cx.theme().clone();
            let z = |h: FocusHandle| (&zones, h);
            dialog.title("Add proxies").w(px(580.)).entrance(DialogEntrance::FadeSlide).child(
                v_flex()
                    .gap_5()
                    .child(form_group(
                        "Proxy",
                        vec![
                            Some(form_row("Label", None, Input::new(&label), z(label.focus_handle(cx)), &theme)),
                            Some(form_row("Address", None, Input::new(&url), z(url.focus_handle(cx)), &theme)),
                        ],
                        &theme,
                    ))
                    .child(
                        h_flex()
                            .gap_2()
                            .justify_end()
                            .child(Button::new("cancel").ghost().label("Cancel").on_click(|_, window, cx| window.close_dialog(cx)))
                            .child(Button::new("add").primary().label("Add").on_click(move |_, window, cx| {
                                let label = l2.read(cx).value().to_string();
                                let text = u2.read(cx).value().to_string();
                                match view.update(cx, |this, cx| this.add_proxies(label, text, cx)) {
                                    Ok(Ok(n)) => {
                                        window.close_dialog(cx);
                                        window.push_notification(
                                            (
                                                NotificationType::Success,
                                                SharedString::from(format!(
                                                    "{n} prox{} added",
                                                    if n == 1 { "y" } else { "ies" }
                                                )),
                                            ),
                                            cx,
                                        );
                                    }
                                    Ok(Err(e)) => {
                                        window.push_notification((NotificationType::Error, SharedString::from(e)), cx)
                                    }
                                    Err(_) => window.close_dialog(cx),
                                }
                            })),
                    ),
            )
        });
    }

    fn add_proxies(&mut self, label: String, text: String, cx: &mut Context<Self>) -> Result<usize, String> {
        let urls: Vec<String> = text.split_whitespace().map(|s| s.to_string()).collect();
        if urls.is_empty() {
            return Err("Paste at least one proxy URL.".into());
        }
        if let Some(bad) = urls.iter().find(|u| !model::valid_proxy_url(u)) {
            return Err(format!("Not a proxy URL: {}", model::endpoint(bad).1));
        }
        let mut added = 0;
        for (i, url) in urls.iter().enumerate() {
            if self.store.proxies.iter().any(|p| &p.url == url) {
                continue;
            }
            let id = self.store.new_proxy_id();
            let host = model::endpoint(url).1;
            let label = match (label.trim(), urls.len()) {
                ("", _) => host.split(':').next().unwrap_or("proxy").to_string(),
                (l, 1) => l.to_string(),
                (l, _) => format!("{l} {}", i + 1),
            };
            self.store.proxies.push(Proxy { id, label, url: url.clone(), check: None });
            added += 1;
        }
        self.store.save();
        cx.notify();
        Ok(added)
    }

    fn test_proxy(&mut self, id: String, window: &mut Window, cx: &mut Context<Self>) {
        let Some(url) = self.store.proxies.iter().find(|p| p.id == id).map(|p| p.url.clone()) else { return };
        self.proxy_busy.insert(id.clone());
        cx.notify();
        cx.spawn_in(window, async move |this, cx| {
            let result = cx.background_spawn(async move { ops::test_proxy(&url) }).await;
            this.update_in(cx, |this, window, cx| {
                this.proxy_busy.remove(&id);
                let text = match result {
                    Ok(s) => s,
                    Err(e) => {
                        window.push_notification(
                            (NotificationType::Error, SharedString::from(format!("Proxy check failed: {e}"))),
                            cx,
                        );
                        "check failed".to_string()
                    }
                };
                if let Some(p) = this.store.proxies.iter_mut().find(|p| p.id == id) {
                    p.check = Some(text);
                }
                this.store.save();
                cx.notify();
            })
            .ok();
        })
        .detach();
    }

    fn delete_proxy(&mut self, id: String, cx: &mut Context<Self>) {
        self.store.proxies.retain(|p| p.id != id);
        self.store.save();
        cx.notify();
    }

    /// Switch light/dark with a fade: every theme color moves from the old
    /// palette to the new one (mixed in OKLab) over THEME_FADE, eased in and out.
    fn set_theme(&mut self, dark: bool, window: &mut Window, cx: &mut Context<Self>) {
        if self.dark == dark {
            return;
        }
        self.dark = dark;
        let mut settings = model::Settings::load();
        settings.theme = Some(if dark { "dark" } else { "light" }.into());
        settings.save();
        let from = cx.theme().colors;
        Theme::change(if dark { ThemeMode::Dark } else { ThemeMode::Light }, Some(window), cx);
        adwaita_fonts(cx);
        let to = cx.theme().colors;
        let (Ok(from_v), Ok(to_v)) = (serde_json::to_value(from), serde_json::to_value(to)) else {
            cx.notify();
            return;
        };
        if cx.reduce_motion() {
            cx.notify();
            return;
        }
        Theme::update(cx, |theme| theme.colors = from);
        self.fade = Some(Fade { start: std::time::Instant::now(), frames: 0, from: from_v, to_value: to_v, to });
        window.refresh();
        cx.notify();
    }

    // ---------------------------------------------------------------- rendering

    fn query(&self, cx: &App) -> String {
        self.search.read(cx).value().to_lowercase()
    }

    fn nav_item(
        &self,
        id: &'static str,
        icon: impl Into<Icon>,
        label: &'static str,
        page: Page,
        count: usize,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let active = self.page == page;
        let theme = cx.theme().clone();
        h_flex()
            .id(id)
            .gap_2()
            .px_3()
            .py(px(8.))
            .mb(px(4.))
            .rounded(px(8.))
            .text_sm()
            .cursor_pointer()
            .when(active, |el| el.bg(theme.primary.opacity(0.14)).text_color(theme.primary).font_semibold())
            .when(!active, |el| el.text_color(theme.sidebar_foreground).hover(|s| s.bg(theme.sidebar_accent)))
            .child(Icon::new(icon).small())
            .child(div().flex_1().child(label))
            .child(div().text_xs().font_medium().text_color(theme.muted_foreground).child(count.to_string()))
            .on_click(cx.listener(move |this, _, window, cx| {
                if this.page != page {
                    this.page = page;
                    let hint = match page {
                        Page::Phones => "Search phones",
                        Page::Proxies => "Search proxies",
                        Page::Devices => "Search devices",
                    };
                    this.search.update(cx, |s, cx| {
                        s.set_value("", window, cx);
                        s.set_placeholder(hint, window, cx);
                    });
                }
                cx.notify();
            }))
    }

    fn render_sidebar(&self, cx: &mut Context<Self>) -> impl IntoElement {
        let theme = cx.theme().clone();
        let section = |text: &'static str| {
            div().px_3().pt_4().pb_2().text_xs().font_bold().text_color(theme.muted_foreground).child(text)
        };
        let (avail, total) = self.memory;
        let used = if total > 0 { 1.0 - avail as f32 / total as f32 } else { 0.0 };
        let bar = if used > 0.85 {
            theme.danger
        } else if used > 0.7 {
            theme.warning
        } else {
            theme.success
        };
        v_flex()
            .flex_1()
            .min_h(px(0.))
            .px_3()
            .pb_3()
            .child(section("Workspace"))
            .child(self.nav_item("nav-phones", Extra::Smartphone, "Phones", Page::Phones, self.store.phones.len(), cx))
            .child(self.nav_item("nav-proxies", IconName::Network, "Proxies", Page::Proxies, self.store.proxies.len(), cx))
            .child(section("Library"))
            .child(self.nav_item("nav-devices", Extra::LayoutGrid, "Devices", Page::Devices, self.catalog.len(), cx))
            .child(div().flex_1())
            .child(
                v_flex()
                    .gap_2()
                    .p_3()
                    .rounded(px(8.))
                    .border_1()
                    .border_color(theme.sidebar_border)
                    .child(
                        h_flex()
                            .justify_between()
                            .text_xs()
                            .text_color(theme.muted_foreground)
                            .child("Host memory")
                            .child(format!("{:.1} GB free", avail as f32 / 1024.0)),
                    )
                    .child(
                        div()
                            .h(px(6.))
                            .w_full()
                            .rounded_full()
                            .bg(theme.muted)
                            .child(div().h_full().rounded_full().bg(bar).w(relative(used.clamp(0.02, 1.0)))),
                    )
                    .child(
                        div()
                            .text_xs()
                            .text_color(theme.muted_foreground)
                            .child(format!("of {:.1} GB · a phone needs ~2 GB", total as f32 / 1024.0)),
                    ),
            )
            .child(
                h_flex()
                    .mt_3()
                    .gap_1()
                    .child(
                        Button::new("theme-light")
                            .ghost()
                            .small()
                            .icon(IconName::Sun)
                            .label("Light")
                            .selected(!self.dark)
                            .on_click(cx.listener(|this, _, window, cx| this.set_theme(false, window, cx))),
                    )
                    .child(
                        Button::new("theme-dark")
                            .ghost()
                            .small()
                            .icon(IconName::Moon)
                            .label("Dark")
                            .selected(self.dark)
                            .on_click(cx.listener(|this, _, window, cx| this.set_theme(true, window, cx))),
                    ),
            )
    }

    /// A libadwaita-style header bar (AdwHeaderBar): 47px, bold centered title,
    /// window controls drawn as 24px circles with alpha(currentColor) fills,
    /// placed where the desktop's button layout puts them.
    fn header_bar(&self, title: SharedString, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let theme = cx.theme().clone();
        let layout = cx.button_layout().unwrap_or_else(WindowButtonLayout::linux_default);
        let maximized = window.is_maximized();
        let fg = theme.foreground;
        let controls = move |side: &'static str, buttons: Vec<WindowButton>| {
            h_flex().gap(px(12.)).children(buttons.into_iter().map(move |b| {
                let (icon, area, name) = match b {
                    WindowButton::Minimize => (IconName::WindowMinimize, WindowControlArea::Min, "min"),
                    WindowButton::Maximize if maximized => (IconName::WindowRestore, WindowControlArea::Max, "max"),
                    WindowButton::Maximize => (IconName::WindowMaximize, WindowControlArea::Max, "max"),
                    WindowButton::Close => (IconName::WindowClose, WindowControlArea::Close, "close"),
                };
                div()
                    .id(SharedString::from(format!("wc-{side}-{name}")))
                    .size(px(24.))
                    .flex()
                    .items_center()
                    .justify_center()
                    .rounded_full()
                    .bg(fg.opacity(0.10))
                    .hover(|s| s.bg(fg.opacity(0.15)))
                    .active(|s| s.bg(fg.opacity(0.30)))
                    .text_color(fg)
                    .window_control_area(area)
                    .child(Icon::new(icon).size(px(16.)))
                    .on_mouse_down(MouseButton::Left, |_, window, cx| {
                        window.prevent_default();
                        cx.stop_propagation();
                    })
                    .on_click(move |_, window, _| match b {
                        WindowButton::Minimize => window.minimize_window(),
                        WindowButton::Maximize => window.zoom_window(),
                        WindowButton::Close => window.remove_window(),
                    })
            }))
        };
        let left: Vec<WindowButton> = layout.left.iter().flatten().copied().collect();
        let right: Vec<WindowButton> = layout.right.iter().flatten().copied().collect();
        h_flex()
            .id("header-bar")
            .relative()
            .h(px(47.))
            .w_full()
            .flex_shrink_0()
            .px(px(10.))
            .border_b_1()
            .border_color(theme.border)
            .window_control_area(WindowControlArea::Drag)
            .on_double_click(|_, window, _| window.zoom_window())
            .on_mouse_down(
                MouseButton::Left,
                cx.listener(|this, _, window, _| this.title_drag = !window.default_prevented()),
            )
            .on_mouse_up(MouseButton::Left, cx.listener(|this, _, _, _| this.title_drag = false))
            .on_mouse_move(cx.listener(|this, e: &MouseMoveEvent, window, _| {
                if e.pressed_button == Some(MouseButton::Left) && this.title_drag {
                    this.title_drag = false;
                    window.start_window_move();
                }
            }))
            .on_mouse_down(MouseButton::Right, |e, window, _| window.show_window_menu(e.position))
            .child(
                div()
                    .absolute()
                    .inset_0()
                    .flex()
                    .items_center()
                    .justify_center()
                    .text_size(px(14.7))
                    .font_bold()
                    .text_color(fg)
                    .child(title),
            )
            .child(controls("left", left))
            .child(div().flex_1())
            .child(controls("right", right))
    }

    /// A page fades in and settles 6px when it is opened (not on re-renders:
    /// the animation is keyed by the page). Off with reduced motion.
    fn page_transition(&self, page: AnyElement, cx: &App) -> AnyElement {
        let content = div().size_full().child(page);
        if cx.reduce_motion() {
            return content.into_any_element();
        }
        let id = match self.page {
            Page::Phones => "page-phones",
            Page::Proxies => "page-proxies",
            Page::Devices => "page-devices",
        };
        content
            .with_animation(
                id,
                Animation::new(Duration::from_millis(180)).with_easing(ease_out_quint()),
                |el, t| el.opacity(t).mt(px((1. - t) * 6.)),
            )
            .into_any_element()
    }

    fn stat(&self, label: &'static str, value: String, accent: bool, cx: &App) -> impl IntoElement {
        let theme = cx.theme();
        v_flex()
            .flex_1()
            .gap_1()
            .p_4()
            .rounded(px(8.))
            .border_1()
            .border_color(theme.border)
            .child(div().text_xs().font_semibold().text_color(theme.muted_foreground).child(label))
            .child(div().text_2xl().font_bold().when(accent, |el| el.text_color(theme.primary)).child(value))
    }

    fn header(&self, crumb: &'static str, cx: &App) -> impl IntoElement {
        let theme = cx.theme();
        // A GNOME-style search entry: a soft filled field, no hard outline;
        // only keyboard focus draws an accent ring.
        let focused = self.search_focused;
        let search = h_flex()
            .w(px(300.))
            .h(px(34.))
            .px_3()
            .gap_2()
            .rounded(px(9.))
            .bg(theme.foreground.opacity(0.06))
            .border_2()
            .border_color(if focused { theme.primary.opacity(0.55) } else { gpui::transparent_black() })
            .hover(|s| s.bg(theme.foreground.opacity(0.09)))
            .relative()
            .child(Icon::new(IconName::Search).small().text_color(theme.muted_foreground))
            .child(div().flex_1().child(Input::new(&self.search).appearance(false).cleanable(true)))
            .child(focus_zone(&self.zones, self.search.focus_handle(cx)));
        h_flex()
            .justify_between()
            .child(
                h_flex()
                    .gap_2()
                    .text_sm()
                    .child(div().text_color(theme.muted_foreground).child("Workspace"))
                    .child(Icon::new(IconName::ChevronRight).xsmall().text_color(theme.muted_foreground))
                    .child(div().font_medium().child(crumb)),
            )
            .child(search)
    }

    fn column(text: &'static str, width: Option<f32>, cx: &App) -> Div {
        let el = div()
            .text_xs()
            .font_semibold()
            .whitespace_nowrap()
            .overflow_hidden()
            .text_color(cx.theme().muted_foreground)
            .child(text);
        match width {
            Some(w) => el.w(px(w)).flex_shrink_0(),
            None => el.flex_1().min_w(px(140.)),
        }
    }

    fn table(
        &self,
        id: &'static str,
        head: Div,
        rows: Vec<AnyElement>,
        empty: &'static str,
        scroll: &ScrollHandle,
        smooth: &smooth::SmoothScroll,
        cx: &App,
    ) -> impl IntoElement {
        let theme = cx.theme();
        v_flex()
            .flex_1()
            .min_h(px(0.))
            .rounded(px(8.))
            .border_1()
            .border_color(theme.border)
            .child(head.px_4().py_3().gap_3().border_b_1().border_color(theme.border))
            .child(
                div()
                    .relative()
                    .flex_1()
                    .min_h(px(0.))
                    .child(
                        div()
                            .id(id)
                            .size_full()
                            .overflow_y_scroll()
                            .track_scroll(scroll)
                            .when(rows.is_empty(), |el| {
                                el.child(
                                    div().py_12().text_center().text_sm().text_color(theme.muted_foreground).child(empty),
                                )
                            })
                            .children(rows),
                    )
                    .child(smooth.layer()),
            )
    }

    fn status_of(&self, p: &Phone, cx: &App) -> (SharedString, Hsla) {
        let theme = cx.theme();
        if let Some(b) = self.busy.get(&p.name) {
            return (b.clone(), theme.info);
        }
        let live = self.live.get(&p.name).cloned().unwrap_or_default();
        if live.asleep {
            ("Sleeping".into(), theme.info)
        } else if live.booted {
            ("Running".into(), theme.success)
        } else if live.running {
            ("Booting…".into(), theme.warning)
        } else if self.errors.contains_key(&p.name) {
            ("Failed".into(), theme.danger)
        } else {
            ("Stopped".into(), theme.muted_foreground)
        }
    }

    fn render_phones(&self, cx: &mut Context<Self>) -> impl IntoElement {
        let q = self.query(cx);
        let running = self.live.values().filter(|l| l.running).count();
        let phones: Vec<Phone> = self
            .store
            .phones
            .iter()
            .filter(|p| {
                q.is_empty()
                    || p.name.to_lowercase().contains(&q)
                    || p.device.to_lowercase().contains(&q)
                    || p.notes.to_lowercase().contains(&q)
                    || self.store.proxy(&p.proxy).map(|x| x.label.to_lowercase().contains(&q)).unwrap_or(false)
            })
            .cloned()
            .collect();
        let rows: Vec<AnyElement> = phones.iter().map(|p| self.phone_row(p, cx).into_any_element()).collect();
        let head = h_flex()
            .child(Self::column("Name", Some(170.), cx))
            .child(Self::column("Status", Some(100.), cx))
            .child(Self::column("Proxy", Some(200.), cx))
            .child(Self::column("Device", None, cx))
            .child(Self::column("Run time", Some(64.), cx))
            .child(Self::column("Last run", Some(76.), cx))
            .child(Self::column("", Some(286.), cx));
        let empty = if self.store.phones.is_empty() {
            "No phones yet. Create one with New phone."
        } else {
            "Nothing matches the search."
        };
        v_flex()
            .size_full()
            .gap_5()
            .child(self.header("Phones", cx))
            .child(
                h_flex()
                    .gap_3()
                    .child(self.stat("Phones", self.store.phones.len().to_string(), true, cx))
                    .child(self.stat("Running", running.to_string(), false, cx))
                    .child(self.stat("Proxies", self.store.proxies.len().to_string(), false, cx))
                    .child(self.stat("Devices", self.catalog.len().to_string(), false, cx)),
            )
            .child(
                h_flex()
                    .justify_between()
                    .child(div().text_2xl().font_bold().child("Phones"))
                    .child(
                        Button::new("new-phone")
                            .primary()
                            .icon(IconName::Plus)
                            .label("New phone")
                            .on_click(cx.listener(|this, _, window, cx| this.open_phone_dialog(None, None, window, cx))),
                    ),
            )
            .child(self.table("phone-rows", head, rows, empty, &self.phone_scroll, &self.smooth_phones, cx))
    }

    fn phone_row(&self, p: &Phone, cx: &mut Context<Self>) -> impl IntoElement {
        let theme = cx.theme().clone();
        let (status, color) = self.status_of(p, cx);
        let live = self.live.get(&p.name).cloned().unwrap_or_default();
        let busy = self.busy.contains_key(&p.name);
        let device = self.catalog.iter().find(|d| d.name == p.device);
        let elapsed = p.total_secs + p.run_started.map(|s| (model::now() - s).max(0) as u64).unwrap_or(0);
        let proxy = self.store.proxy(&p.proxy);
        let window_open = ops::window_open(&self.windows, &p.name) || self.window_ports.contains(&p.port);
        let name = p.name.clone();
        let id = |what: &str| SharedString::from(format!("{what}-{name}"));
        let (n1, n2, n3, n4, n5, n6, n7) = (
            name.clone(),
            name.clone(),
            name.clone(),
            name.clone(),
            name.clone(),
            name.clone(),
            name.clone(),
        );
        let error = self.errors.get(&p.name).cloned();

        h_flex()
            .id(id("row"))
            .px_4()
            .py_3()
            .gap_3()
            .border_b_1()
            .border_color(theme.border)
            .hover(|s| s.bg(theme.muted.opacity(0.35)))
            .child(
                v_flex()
                    .w(px(170.))
                    .flex_shrink_0()
                    .child(div().text_sm().font_semibold().truncate().child(p.name.clone()))
                    .child(div().text_xs().text_color(theme.muted_foreground).child(format!(
                        "adb :{}{}",
                        p.port,
                        if p.recreate { " · rebuild pending" } else { "" }
                    ))),
            )
            .child(
                h_flex()
                    .id(id("status"))
                    .w(px(100.))
                    .flex_shrink_0()
                    .gap_2()
                    .text_xs()
                    .child({
                        let dot = div().size(px(7.)).rounded_full().bg(color);
                        let working = busy || (live.running && !live.booted);
                        if working && !cx.reduce_motion() {
                            dot.with_animation(
                                id("pulse"),
                                Animation::new(Duration::from_millis(1200))
                                    .repeat()
                                    .with_easing(pulsating_between(0.35, 1.0)),
                                |el, t| el.opacity(t),
                            )
                            .into_any_element()
                        } else {
                            dot.into_any_element()
                        }
                    })
                    .child(div().text_color(color).child(status))
                    .when_some(error, |el, e| el.tooltip(move |window, cx| Tooltip::new(e.clone()).build(window, cx))),
            )
            .child(
                h_flex()
                    .w(px(200.))
                    .flex_shrink_0()
                    .gap_2()
                    .text_xs()
                    .whitespace_nowrap()
                    .map(|el| match proxy {
                        Some(x) => {
                            let (kind, host) = x.endpoint();
                            el.child(
                                div()
                                    .px_1()
                                    .rounded(px(3.))
                                    .border_1()
                                    .border_color(theme.primary.opacity(0.5))
                                    .text_color(theme.primary)
                                    .child(kind),
                            )
                            .child(div().font_family("monospace").truncate().child(host))
                        }
                        None => el.child(div().text_color(theme.muted_foreground).child("Direct")),
                    }),
            )
            .child(
                v_flex()
                    .flex_1()
                    .min_w(px(140.))
                    .overflow_hidden()
                    .child(div().text_sm().truncate().child(p.device.clone()))
                    .child(
                        div()
                            .text_xs()
                            .truncate()
                            .text_color(theme.muted_foreground)
                            .child(device.map(|d| format!("{} · {}", d.model, d.gpu)).unwrap_or_default()),
                    ),
            )
            .child(div().w(px(64.)).flex_shrink_0().text_xs().whitespace_nowrap().child(model::fmt_duration(elapsed)))
            .child(
                div()
                    .w(px(76.))
                    .flex_shrink_0()
                    .text_xs()
                    .whitespace_nowrap()
                    .text_color(theme.muted_foreground)
                    .child(if live.running { "now".to_string() } else { model::fmt_ago(p.last_run) }),
            )
            .child(
                h_flex()
                    .w(px(286.))
                    .flex_shrink_0()
                    .gap_1()
                    .justify_end()
                    .child(if live.running && !busy {
                        Button::new(id("stop"))
                            .small()
                            .outline()
                            .icon(IconName::Pause)
                            .label("Sleep")
                            .tooltip("Freeze it now; it wakes in a moment")
                            .on_click(cx.listener(move |this, _, window, cx| this.stop_phone(n1.clone(), false, window, cx)))
                    } else {
                        Button::new(id("start"))
                            .small()
                            .primary()
                            .icon(IconName::Play)
                            .label(if live.asleep { "Wake" } else { "Start" })
                            .loading(busy)
                            .disabled(busy)
                            .on_click(cx.listener(move |this, _, window, cx| this.start_phone(n1.clone(), window, cx)))
                    })
                    .child(
                        Button::new(id("off"))
                            .small()
                            .ghost()
                            .icon(IconName::Square)
                            .tooltip("Shut down (frees its memory)")
                            .disabled(busy || !(live.running || live.asleep))
                            .on_click(cx.listener(move |this, _, window, cx| this.stop_phone(n7.clone(), true, window, cx))),
                    )
                    .child(
                        Button::new(id("window"))
                            .small()
                            .ghost()
                            .icon(Extra::Monitor)
                            .tooltip(if window_open { "Window is open" } else { "Open window" })
                            .disabled(!live.booted || window_open)
                            .on_click(cx.listener(move |this, _, window, cx| this.open_phone_window(n2.clone(), window, cx))),
                    )
                    .child(
                        Button::new(id("install"))
                            .small()
                            .ghost()
                            .icon(Extra::PackagePlus)
                            .tooltip("Install app (.apk, split APKs, .apkm, .xapk)")
                            .disabled(!live.booted || busy)
                            .on_click(cx.listener(move |this, _, window, cx| this.install_app(n3.clone(), window, cx))),
                    )
                    .child(
                        Button::new(id("edit"))
                            .small()
                            .ghost()
                            .icon(Extra::Pencil)
                            .tooltip("Edit")
                            .disabled(busy)
                            .on_click(cx.listener(move |this, _, window, cx| {
                                this.open_phone_dialog(Some(n4.clone()), None, window, cx)
                            })),
                    )
                    .child(
                        Button::new(id("clone"))
                            .small()
                            .ghost()
                            .icon(IconName::Copy)
                            .tooltip("Clone (same device and proxy, fresh data)")
                            .on_click(cx.listener(move |this, _, _, cx| this.clone_phone(n5.clone(), cx))),
                    )
                    .child(
                        Button::new(id("delete"))
                            .small()
                            .danger()
                            .icon(Extra::Trash)
                            .tooltip(if live.running || live.asleep { "Shut it down first" } else { "Delete" })
                            .disabled(busy || live.running || live.asleep)
                            .on_click(cx.listener(move |this, _, window, cx| this.confirm_delete(n6.clone(), window, cx))),
                    ),
            )
    }

    fn render_proxies(&self, cx: &mut Context<Self>) -> impl IntoElement {
        let q = self.query(cx);
        let theme = cx.theme().clone();
        let rows: Vec<AnyElement> = self
            .store
            .proxies
            .iter()
            .filter(|p| q.is_empty() || p.label.to_lowercase().contains(&q) || p.endpoint().1.to_lowercase().contains(&q))
            .map(|p| {
                let used = self.store.phones.iter().filter(|ph| ph.proxy.as_deref() == Some(p.id.as_str())).count();
                let (kind, host) = p.endpoint();
                let (id1, id2) = (p.id.clone(), p.id.clone());
                let busy = self.proxy_busy.contains(&p.id);
                h_flex()
                    .px_4()
                    .py_3()
                    .gap_3()
                    .border_b_1()
                    .border_color(theme.border)
                    .text_sm()
                    .child(div().w(px(200.)).flex_shrink_0().font_medium().truncate().child(p.label.clone()))
                    .child(
                        h_flex()
                            .w(px(280.))
                            .flex_shrink_0()
                            .gap_2()
                            .text_xs()
                            .child(
                                div()
                                    .px_1()
                                    .rounded(px(3.))
                                    .border_1()
                                    .border_color(theme.primary.opacity(0.5))
                                    .text_color(theme.primary)
                                    .child(kind),
                            )
                            .child(div().font_family("monospace").truncate().child(host)),
                    )
                    .child(
                        div()
                            .flex_1()
                            .min_w(px(0.))
                            .text_xs()
                            .truncate()
                            .text_color(theme.muted_foreground)
                            .child(p.check.clone().unwrap_or_else(|| "not checked".into())),
                    )
                    .child(
                        div()
                            .w(px(90.))
                            .flex_shrink_0()
                            .text_xs()
                            .child(format!("{used} phone{}", if used == 1 { "" } else { "s" })),
                    )
                    .child(
                        h_flex()
                            .w(px(170.))
                            .flex_shrink_0()
                            .gap_1()
                            .justify_end()
                            .child(
                                Button::new(SharedString::from(format!("test-{}", p.id)))
                                    .small()
                                    .outline()
                                    .icon(Extra::Activity)
                                    .label("Check")
                                    .loading(busy)
                                    .disabled(busy)
                                    .on_click(cx.listener(move |this, _, window, cx| this.test_proxy(id1.clone(), window, cx))),
                            )
                            .child(
                                Button::new(SharedString::from(format!("del-{}", p.id)))
                                    .small()
                                    .danger()
                                    .icon(Extra::Trash)
                                    .tooltip(if used > 0 { "In use by a phone" } else { "Delete" })
                                    .disabled(used > 0)
                                    .on_click(cx.listener(move |this, _, _, cx| this.delete_proxy(id2.clone(), cx))),
                            ),
                    )
                    .into_any_element()
            })
            .collect();
        let head = h_flex()
            .child(Self::column("Label", Some(200.), cx))
            .child(Self::column("Address", Some(280.), cx))
            .child(Self::column("Exits from", None, cx))
            .child(Self::column("Used by", Some(90.), cx))
            .child(Self::column("", Some(170.), cx));
        v_flex()
            .size_full()
            .gap_5()
            .child(self.header("Proxies", cx))
            .child(
                h_flex()
                    .justify_between()
                    .child(div().text_2xl().font_bold().child("Proxies"))
                    .child(
                        Button::new("add-proxies")
                            .primary()
                            .icon(IconName::Plus)
                            .label("Add proxies")
                            .on_click(cx.listener(|this, _, window, cx| this.open_proxy_dialog(window, cx))),
                    ),
            )
            .child(self.table(
                "proxy-rows",
                head,
                rows,
                "No proxies yet. Phones without one use this computer's connection.",
                &self.proxy_scroll,
                &self.smooth_proxies,
                cx,
            ))
    }

    fn device_row(&self, d: &model::Device, cx: &mut Context<Self>) -> AnyElement {
        let theme = cx.theme().clone();
        let name = d.name.clone();
        let ram = if d.ram_mb == 0 { "—".to_string() } else { format!("{} GB", (d.ram_mb + 512) / 1024) };
        h_flex()
            .w_full()
            .h(px(41.))
            .px_4()
            .gap_3()
            .border_b_1()
            .border_color(theme.border)
            .text_sm()
            .child(div().w(px(220.)).flex_shrink_0().font_semibold().truncate().child(d.name.clone()))
            .child(div().w(px(110.)).flex_shrink_0().text_xs().truncate().child(d.model.clone()))
            .child(
                div()
                    .w(px(170.))
                    .flex_shrink_0()
                    .text_xs()
                    .truncate()
                    .text_color(theme.muted_foreground)
                    .child(d.chipset.clone()),
            )
            .child(div().flex_1().min_w(px(140.)).text_xs().truncate().child(d.gpu.clone()))
            .child(div().w(px(70.)).flex_shrink_0().text_xs().child(ram))
            .child(div().w(px(90.)).flex_shrink_0().text_xs().text_color(theme.muted_foreground).child(d.screen.clone()))
            .child(
                h_flex().w(px(120.)).flex_shrink_0().justify_end().child(
                    Button::new(SharedString::from(format!("use-{}", d.name)))
                        .small()
                        .outline()
                        .icon(IconName::Plus)
                        .label("New phone")
                        .on_click(cx.listener(move |this, _, window, cx| {
                            this.open_phone_dialog(None, Some(name.clone()), window, cx)
                        })),
                ),
            )
            .into_any_element()
    }

    /// The catalog is rendered as a virtual list: only the rows on screen are
    /// built each frame, so scrolling stays smooth.
    fn render_devices(&self, cx: &mut Context<Self>) -> impl IntoElement {
        let q = self.query(cx);
        let theme = cx.theme().clone();
        let matches: Rc<Vec<usize>> = Rc::new(
            self.catalog
                .iter()
                .enumerate()
                .filter(|(_, d)| {
                    q.is_empty()
                        || d.name.to_lowercase().contains(&q)
                        || d.model.to_lowercase().contains(&q)
                        || d.chipset.to_lowercase().contains(&q)
                        || d.gpu.to_lowercase().contains(&q)
                })
                .map(|(i, _)| i)
                .collect(),
        );
        let head = h_flex()
            .child(Self::column("Device", Some(220.), cx))
            .child(Self::column("Model", Some(110.), cx))
            .child(Self::column("Chipset", Some(170.), cx))
            .child(Self::column("GPU", None, cx))
            .child(Self::column("RAM", Some(70.), cx))
            .child(Self::column("Screen", Some(90.), cx))
            .child(Self::column("", Some(120.), cx));
        let count = matches.len();
        let list = uniform_list(
            "device-rows",
            count,
            cx.processor(move |this, range: std::ops::Range<usize>, _, cx| {
                let catalog = this.catalog.clone();
                range.filter_map(|i| matches.get(i).map(|&ix| this.device_row(&catalog[ix], cx))).collect::<Vec<_>>()
            }),
        )
        .track_scroll(&self.device_scroll);
        v_flex()
            .size_full()
            .gap_5()
            .child(self.header("Devices", cx))
            .child(div().text_2xl().font_bold().child("Devices"))
            .child(
                v_flex()
                    .flex_1()
                    .min_h(px(0.))
                    .rounded(px(8.))
                    .border_1()
                    .border_color(theme.border)
                    .child(head.px_4().py_3().gap_3().border_b_1().border_color(theme.border))
                    .when(count == 0, |el| {
                        el.child(
                            div()
                                .py_12()
                                .text_center()
                                .text_sm()
                                .text_color(theme.muted_foreground)
                                .child("No device matches the search."),
                        )
                    })
                    .when(count > 0, |el| {
                        el.child(
                            div()
                                .relative()
                                .flex_1()
                                .min_h(px(0.))
                                .child(list.size_full())
                                .child(self.smooth_devices.layer()),
                        )
                    }),
            )
    }
}

impl Render for Launcher {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let render_start = std::time::Instant::now();
        let _probe = RenderProbe(render_start);
        self.search_focused = self.search.focus_handle(cx).is_focused(window);
        // Advance the theme fade on every frame the display shows (144 Hz here),
        // not on a timer.
        if let Some(fade) = &mut self.fade {
            fade.frames += 1;
            let t = (fade.start.elapsed().as_secs_f32() / THEME_FADE.as_secs_f32()).min(1.0);
            let eased = t * t * (3.0 - 2.0 * t);
            let colors = if t >= 1.0 { fade.to } else { mix_colors(&fade.from, &fade.to_value, eased).unwrap_or(fade.to) };
            Theme::update(cx, |theme| theme.colors = colors);
            if t >= 1.0 {
                if std::env::var_os("REDRO_FPS").is_some() {
                    let secs = fade.start.elapsed().as_secs_f32();
                    eprintln!("theme fade: {} frames in {:.3}s = {:.0} fps", fade.frames, secs, fade.frames as f32 / secs);
                }
                self.fade = None;
            } else {
                window.request_animation_frame();
            }
        }
        let page: AnyElement = match self.page {
            Page::Phones => self.render_phones(cx).into_any_element(),
            Page::Proxies => self.render_proxies(cx).into_any_element(),
            Page::Devices => self.render_devices(cx).into_any_element(),
        };
        let theme = cx.theme().clone();
        let header = self.header_bar("Redro".into(), window, cx);
        // The window surface (Root) paints the background and the rounded
        // corners. Nothing here paints over a corner: a second antialiased
        // shape on top of the first leaves a rough rim, so the panes are
        // separated by lines instead of fills.
        let zones = self.zones.clone();
        v_flex()
            .size_full()
            .text_color(theme.foreground)
            .font_family(theme.font_family.clone())
            .child(blur_on_outside_click(zones))
            .child(header)
            .child(
                h_flex()
                    .flex_1()
                    .min_h(px(0.))
                    .child(
                        v_flex()
                            .w(px(232.))
                            .h_full()
                            .flex_shrink_0()
                            .border_r_1()
                            .border_color(theme.sidebar_border)
                            .child(self.render_sidebar(cx)),
                    )
                    .child(div().flex_1().h_full().min_w(px(0.)).p_6().child(self.page_transition(page, cx))),
            )
    }
}

/// REDRO_FPS=resize: per-second frame count and mean render() time, printed
/// while the self-test resizes the window.
struct RenderProbe(std::time::Instant);

thread_local! {
    static PROBE: std::cell::RefCell<(std::time::Instant, u32, f64)> =
        std::cell::RefCell::new((std::time::Instant::now(), 0, 0.0));
}

impl Drop for RenderProbe {
    fn drop(&mut self) {
        if std::env::var("REDRO_FPS").as_deref() != Ok("resize") {
            return;
        }
        let spent = self.0.elapsed().as_secs_f64() * 1000.0;
        PROBE.with(|p| {
            let mut p = p.borrow_mut();
            p.1 += 1;
            p.2 += spent;
            if p.0.elapsed() >= Duration::from_secs(1) {
                eprintln!("renders/s {:>4}   view render() avg {:.2} ms", p.1, p.2 / p.1.max(1) as f64);
                *p = (std::time::Instant::now(), 0, 0.0);
            }
        });
    }
}

/// Webcam choices: label shown, value passed to `run --webcam`.
const WEBCAM_CHOICES: &[(&str, &str)] = &[("Automatic", "auto"), ("Always on", "on"), ("Off", "off")];

/// A titled group of rows in a rounded card, like an AdwPreferencesGroup.
fn form_group(title: &'static str, rows: Vec<Option<AnyElement>>, theme: &gpui_kit::component::Theme) -> Div {
    let rows: Vec<AnyElement> = rows.into_iter().flatten().collect();
    let count = rows.len();
    v_flex()
        .gap_2()
        .child(div().text_sm().font_semibold().child(title))
        .child(
            v_flex()
                .rounded(px(12.))
                .border_1()
                .border_color(theme.border)
                .bg(theme.foreground.opacity(0.025))
                .children(rows.into_iter().enumerate().map(move |(i, row)| {
                    div()
                        .px_4()
                        .py_3()
                        .when(i + 1 < count, |el| el.border_b_1().border_color(theme.border))
                        .child(row)
                })),
        )
}

/// One setting: label (and hint) on the left, its control on the right.
fn form_row(
    label: &'static str,
    hint: Option<&'static str>,
    control: impl IntoElement,
    focus: (&FocusZones, FocusHandle),
    theme: &gpui_kit::component::Theme,
) -> AnyElement {
    h_flex()
        .gap_4()
        .items_center()
        .child(
            v_flex()
                .w(px(120.))
                .flex_shrink_0()
                .gap_0p5()
                .child(div().text_sm().font_medium().child(label))
                .when_some(hint, |el, hint| el.child(div().text_xs().text_color(theme.muted_foreground).child(hint))),
        )
        .child(div().relative().flex_1().min_w(px(0.)).child(control).child(focus_zone(focus.0, focus.1)))
        .into_any_element()
}

type FocusZones = Rc<std::cell::RefCell<Vec<(FocusHandle, Bounds<Pixels>)>>>;

/// Records where a focusable control is drawn, each frame.
fn focus_zone(zones: &FocusZones, handle: FocusHandle) -> impl IntoElement {
    let zones = zones.clone();
    canvas(
        move |bounds, _, _| {
            let mut zones = zones.borrow_mut();
            match zones.iter_mut().find(|(h, _)| *h == handle) {
                Some(entry) => entry.1 = bounds,
                None => zones.push((handle, bounds)),
            }
        },
        |_, _, _, _| {},
    )
    .absolute()
    .top_0()
    .left_0()
    .size_full()
}

/// GTK-like focus: a click outside the focused text field or dropdown ends
/// its focus. GPUI keeps focus until another focusable element takes it, so
/// clicking empty space left the field highlighted. Window-wide (dialogs
/// too), in the capture phase; a control that is clicked focuses itself
/// afterwards as usual, and an open dropdown list has its own focus, so
/// picking from it is unaffected.
fn blur_on_outside_click(zones: FocusZones) -> impl IntoElement {
    canvas(
        |_, _, _| {},
        move |_, _, window, _| {
            let zones = zones.clone();
            window.on_mouse_event(move |e: &MouseDownEvent, phase, window, cx| {
                if phase != DispatchPhase::Capture {
                    return;
                }
                let Some(focused) = window.focused(cx) else { return };
                let outside = zones
                    .borrow()
                    .iter()
                    .find(|(h, _)| *h == focused)
                    .map(|(_, b)| !b.contains(&e.position))
                    .unwrap_or(false);
                if outside {
                    window.blur(cx);
                }
            });
        },
    )
    .absolute()
    .size_0()
}

const THEME_FADE: Duration = Duration::from_millis(450);

/// `amount` of the way from palette `a` to `b`, field by field (OKLab).
fn mix_colors(a: &serde_json::Value, b: &serde_json::Value, amount: f32) -> Option<gpui_kit::component::ThemeColor> {
    use gpui_kit::component::Colorize as _;
    let (a, b) = (a.as_object()?, b.as_object()?);
    let mut out = serde_json::Map::new();
    for (key, va) in a {
        let vb = b.get(key)?;
        let mixed = match (serde_json::from_value::<Hsla>(va.clone()), serde_json::from_value::<Hsla>(vb.clone())) {
            (Ok(ca), Ok(cb)) => serde_json::to_value(cb.mix_oklab(ca, amount)).ok()?,
            _ => vb.clone(),
        };
        out.insert(key.clone(), mixed);
    }
    serde_json::from_value(serde_json::Value::Object(out)).ok()
}

/// GNOME's UI font, Adwaita Sans, as static weights: the system copy is a
/// variable font, and GPUI on Linux draws a variable font at its default
/// weight only, so bold and semibold looked regular. assets/fonts holds
/// instances made with fontTools, renamed "Redro Sans" (SIL OFL, see LICENSE).
const FONTS: &[&[u8]] = &[
    include_bytes!("../assets/fonts/RedroSans-Regular.ttf"),
    include_bytes!("../assets/fonts/RedroSans-Medium.ttf"),
    include_bytes!("../assets/fonts/RedroSans-SemiBold.ttf"),
    include_bytes!("../assets/fonts/RedroSans-Bold.ttf"),
];

fn adwaita_fonts(cx: &mut App) {
    Theme::update(cx, |theme| {
        // A 15px corner and a translucent outline, as libadwaita windows have:
        // a longer curve and a low-contrast edge show their antialiasing
        // steps far less than a 12px corner with an opaque grey border.
        theme.window_radius = px(15.);
        theme.colors.window_border = if theme.mode.is_dark() {
            hsla(0., 0., 1., 0.08)
        } else {
            hsla(0., 0., 0., 0.14)
        };
        theme.font_family = "Redro Sans".into();
        theme.mono_font_family = "Adwaita Mono".into();
    });
}

/// First run: adopt phones redro made before the launcher (and their proxies).
fn import_existing(store: &mut Store, catalog: &[model::Device]) {
    for (mut phone, url) in ops::discover(catalog) {
        if store.phones.iter().any(|p| p.name == phone.name) {
            continue;
        }
        if let Some(url) = url {
            let id = match store.proxies.iter().find(|p| p.url == url) {
                Some(p) => p.id.clone(),
                None => {
                    let id = store.new_proxy_id();
                    let label = model::endpoint(&url).1.split(':').next().unwrap_or("proxy").to_string();
                    store.proxies.push(Proxy { id: id.clone(), label, url, check: None });
                    id
                }
            };
            phone.proxy = Some(id);
        }
        store.phones.push(phone);
    }
}

fn main() {
    // `redro-launcher --which-apks FILE...`: print what Install app would send to adb.
    let args: Vec<String> = std::env::args().collect();
    if args.get(1).map(|a| a == "--which-apks").unwrap_or(false) {
        let paths: Vec<PathBuf> = args[2..].iter().map(PathBuf::from).collect();
        let scratch = ops::scratch_dir(&format!("which-{}", std::process::id()));
        match ops::collect_apks(&paths, &scratch) {
            Ok(apks) => apks.iter().for_each(|a| println!("{}", a.display())),
            Err(e) => eprintln!("{e}"),
        }
        let _ = std::fs::remove_dir_all(&scratch);
        return;
    }
    gpui_kit::application().with_assets(AppAssets).run(move |cx| {
        gpui_kit::init(cx);
        cx.text_system()
            .add_fonts(FONTS.iter().map(|f| std::borrow::Cow::Borrowed(*f)).collect())
            .ok();
        let bounds = Bounds::centered(None, size(px(1440.), px(880.)), cx);
        let options = WindowOptions {
            window_bounds: Some(WindowBounds::Windowed(bounds)),
            titlebar: Some(TitlebarOptions {
                title: Some("redro Launcher".into()),
                appears_transparent: true,
                ..Default::default()
            }),
            window_decorations: Some(WindowDecorations::Client),
            // see-through outside the rounded frame and its shadow
            window_background: WindowBackgroundAppearance::Transparent,
            app_owns_titlebar_drag: true,
            app_id: Some("redro-launcher".into()),
            window_min_size: Some(size(px(1240.), px(660.))),
            ..Default::default()
        };
        gpui_kit::open_window(options, cx, |window, cx| cx.new(|cx| Launcher::new(window, cx)))
            .detach_and_log_err(cx);
    });
}
