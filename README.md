# redro — any phone you want, built into one container

`redro` is a small, ambitious tool for Android app developers, QA engineers and
researchers. It turns a [redroid](https://github.com/remote-android/redroid-doc)
container into a specific, coherent **real device profile** — a chosen phone model's
build properties, display, CPU report, hardware services and sensors — baked into the
image at build time, so the container simply *is* that phone from the moment it boots.

The goal is simple and exciting: your entire test lab, any device, on demand — no
physical handsets required, and every surface an app can read accounted for.

Use it to:

- test how an app behaves across different device models and hardware feature sets,
- study how Android exposes device identity (build.prop across all partitions,
  `/proc`, VINTF/HAL services, sensors, battery, GPS, NFC),
- run containers that report a consistent, believable profile instead of redroid's
  generic defaults.

A profile is either built into its own image or applied at launch to one shared
base image. Either way it is deterministic and coherent across reboots: its files
are written before Android first starts, and nothing changes them afterwards.

## Built for testing

This project is for QA teams, app developers and researchers who want to exercise
device-dependent code paths — build properties, ABI reports, sensor data, camera
presence, radio/NFC state — on their own apps and images, in a repeatable container. It's a
small, focused tool with a lot of care put into making simulated device profiles feel
real, and a long roadmap ahead of it.

## Usage

```sh
# list the device pool (native profiles, or a 154-device mobile_fingerprints.json pool)
python3 redroid_identity.py list
python3 redroid_identity.py list --from mobile_fingerprints.json --sdk 33

# preview exactly what a profile sets
python3 redroid_identity.py preview pixel7_a13

# build a basic image (identity across all 8 build.prop partitions + /proc layer)
python3 redroid_identity.py build pixel7_a13 --tag redroid-id:p7

# build a full device profile (all layers): identity + ABI + HAL rename + display +
# GL renderer + hardware services (sensors / battery / GPS / NFC / lights / camera flags)
python3 redroid_identity.py build pixel7_a13 --tag redroid-id:full \
    --abi-decouple --uname-spoof --hal-rename --disp-rename --gl-spoof \
    --sensors --health --gnss --nfc --lights --camera-spoof

# launch (adds boot args + the profile's display)
python3 redroid_identity.py run pixel7_a13 --image redroid-id:full --port 5799

# build a GMS image with first-boot check-in retries (base must include GMS)
python3 redroid_identity.py build pixel7_a13 --base redroid-id:gms \
    --gms-checkin --tag redroid-id:p7-gms

# prepare a block-backed rootfs variant, then launch it without Docker overlayfs
python3 redroid_identity.py build pixel7_a13 --tag redroid-id:p7-ext4 --block-rootfs
python3 redroid_identity.py run pixel7_a13 --image redroid-id:p7-ext4 \
    --name pixel7-ext4 --port 5799 --block-rootfs
```

### One image for every profile

`base` builds one Android 14 image that holds only the machinery of every layer:
the patched framework, the renamed MediaDrm natives, the uname libc copies, the
`/proc/meminfo` server, the display rename and the native bridge setup. `run`
then writes a profile's files into each new container before it first starts:
build properties, `/proc` reports, GL libraries, the sensors HAL and the init
files. Choose layers at launch with the same options `build` takes.

```sh
python3 redroid_identity.py base --tag redro-base:34        # once
python3 redroid_identity.py run --from mobile_fingerprints_a14.json samsung_galaxy_s24_ultra \
    --image redro-base:34 --name s24u --port 5801 \
    --abi-decouple --uname-spoof --hal-rename --gl-spoof --sensors --health --gnss --nfc \
    --vibrator --audio --widevine --fingerprint --camera-spoof
```

### Host GPU, any profile (`run --gpu`)

`run --gpu auto|host|guest` (default `auto`: host when the machine has a render
node Mesa supports: Intel `i915`/`xe`, AMD `amdgpu`, `nouveau`, `virtio_gpu`, …)
renders on the host's GPU through the base image's Mesa and still reports the
**profile's** GPU. Nothing is rebuilt per profile. `run` writes into each new
container:

| file | what it is |
|---|---|
| `vendor/lib{,64}/egl/libEGL_<family>.so` | Mesa's EGL; its `liblog.so` dependency points to `libgsl.so`, a silent sink, so Mesa's log lines never reach an app's logcat |
| `vendor/lib{,64}/egl/libGLES{v2,v1_CM}_<family>.so` | `gpu_host_gles.c`: exports only `glGetString`/`glGetStringi`/`glGetIntegerv`, so all other GL calls go straight to Mesa. GL_VENDOR/RENDERER become the profile's; GL_VERSION keeps Mesa's real `ES x.y` with the family's driver suffix; GL_MESA_*/GL_INTEL_* extensions are hidden |
| `vendor/lib{,64}/hw/vulkan.<family>.so` | `gpu_host_vk.c`: a Vulkan HAL around the host's Mesa driver (chosen from the host DRM driver). vendorID/deviceID/deviceName/driverVersion and driverID/Name/Info are the profile's (driverVersion matches GL_VERSION's build), and VK_INTEL_*/VK_MESA_* are hidden. In Chromium GPU processes (`*:privileged_process*`) only, a device without `VK_ANDROID_external_memory_android_hardware_buffer` (Mesa here lacks it) is left out of `vkEnumeratePhysicalDevices`/`...Groups`. Chrome requires that extension but checks for it only after it has committed to Vulkan, which Mali profiles make it do; it then can't create a device, never falls back, and renders black pages. With no usable device it runs on GLES, as Chrome does on Mali phones whose Vulkan init fails. Other apps see the full Mali device |
| `vendor/lib{,64}/hw/gralloc.<board>.so` | `gpu_host_gralloc.c`: a front for the base's gbm gralloc (`gralloc.minigbm.so` without `--hal-rename`) that maps the formats gbm lacks (see below) |
| `ro.hardware.egl` / `ro.hardware.vulkan` | the family's real values: `adreno`, `mali`, `powervr` or `samsung` |

The two wrappers are generic binaries, built once with the host's gcc (no static
libc) and cached in `~/.cache/redroid/gpu_host`. Only their config block is
patched per launch. `audit` checks that the GL strings are the profile's and
carry no host-driver names (`GL strings free of host GPU driver tells`,
`GL_RENDERER is the profile's GPU`). The Vulkan API version stays what Mesa
implements on Android (1.1), the same level the base declares in
`android.hardware.vulkan.version`.

redroid's gbm gralloc only knows a few HAL formats: any other gets gbm fourcc 0
and a zero bytes-per-pixel, and the allocator dies dividing by it (SurfaceFlinger
probes `YCBCR_P010` at boot, so the stock allocator crashed once per boot and the
host's crash reporter showed it, because Android's `system` uid is the host user's
uid). The front copies the gbm module (its functions keep their state in the
module struct they are given) and wraps `alloc()`: `YCbCr_420_888` becomes YV12
(which gbm's `lock_ycbcr` serves), `BLOB` becomes contiguous linear RGBA rows,
`IMPLEMENTATION_DEFINED` becomes RGBA (YV12 for video encoders), and unmapped
formats fail with `-EINVAL`. `gralloc.gbm.so` also gets one branch byte changed
(`gpu_host.patch_gralloc`) as a second guard against the division.

### Desktop launcher (`launcher/`)

`launcher/` is a native app for managing phones without the command line. It
is written in Rust with GPUI and [gpui-kit](https://gpui-kit.com), has no
webview, and uses about 110 MB of memory. Run `cargo build --release` in
`launcher/` to build it. The project pins Rust 1.100.1 in
`rust-toolchain.toml`, and `launcher/syslibs/` holds link stubs to the system
libraries, so the `-devel` packages aren't needed. Then run
`target/release/redro-launcher`.

- **Phones**: one row per phone, showing its status (Stopped, Booting, Running),
  proxy, device, total run time and last run. The actions are:
  - **Start**: on first start, or after an edit, it builds the containers with
    `redroid_identity.py run`, using the same layers as the examples above. It
    then waits for boot, authorizes this computer's adb key and opens the scrcpy
    window.
  - **Stop**.
  - **Open window**.
  - **Install app**: accepts `.apk`, split APKs, `.apkm`, `.xapk` and `.apks`
    files. From a bundle, only the best ABI split is kept: x86_64, or else arm64
    through the ARM translation.
  - **Edit**: changes to the device, proxy or webcam rebuild the containers on
    the next start, and the Android data is kept.
  - **Clone**: the same device and proxy, with fresh data.
  - **Delete**: you choose whether to keep or wipe the data.
- **Proxies**: add one or several (`http(s)://user:pass@host:port`), check
  each proxy's egress, and see which phones use it. A phone's proxy goes to
  `run --proxy @file`, so the credentials never appear in a command line.
- **Devices**: the 154-device catalog, searchable, with a **New phone**
  action on each entry.

State is kept in `~/.config/redro/launcher/`: `phones.json`, and
`proxies.json` with mode 0600. Each phone's Android data stays in
`~/redroid-data/<name>`. On first run the launcher adopts containers that
`run` made before it existed, together with their proxies.

### All traffic through a proxy (`run --proxy URL`)

`--proxy http(s)://[user:pass@]host:port` starts a sidecar container,
`<name>-net`, from `redro-proxy:2` (Alpine with python3, iptables and nftables,
built on first use). The sidecar owns the instance's network namespace. The
Android container joins it with `--network container:<name>-net`, and the
sidecar publishes the adb port. `proxy_relay.py` runs inside the sidecar and
handles each kind of traffic like this:

- **TCP**: every connection is redirected to the relay. The relay opens it with
  `CONNECT <original ip:port>` through the proxy, using Basic auth.
- **DNS**: every UDP port 53 query is answered over DoH at 1.1.1.1, through the
  proxy. Names resolve from the proxy's side, and no lookup leaves from the host.
- **Everything else** is refused or dropped: QUIC and other UDP, ICMP, and IPv6
  (IPv6 is also disabled in the namespace). Apps fall back to TCP.

Unlike Android's global `http_proxy`, this needs no proxy credentials inside
Android, and apps can't bypass it.

The relay drops to uid 65534. Only its own sockets get out directly, and they
are identified twice: by an nft `meta skuid` mark, which the filter checks, and
by source ports 61000–64999, which the NAT rules skip. A container's namespace
can only use netfilter modules that are already loaded. On Fedora with Docker
that excludes `xt_owner`, `xt_mark`, `REDIRECT` and `REJECT`, so the rules use
native nft and iptables-nft `DNAT` instead.

The egress, looked up through the proxy, sets two things. `--connectivity`'s
SIM country follows it unless `--country` is given. The time zone follows it
through `persist.sys.timezone`, set at `post-fs-data`.

The URL, credentials included, is stored in
`~/.config/redro/proxies/<name>.url` with mode 0600 and mounted read-only. It
never appears in a docker command line or in `docker inspect`. To relaunch,
remove both containers: `docker rm -f <name> <name>-net`.

### Host webcam as the profile's cameras (`run --webcam`)

With `--camera-spoof` in host-GPU mode, `run` also stages a camera provider HAL
(`camera_hal/webcam_provider.cpp`, AIDL `ICameraProvider/internal/0`, built by
`camera_host.py`). `--webcam auto|on|off` (default `auto`: skip with a warning if
it cannot be built; `on` makes that an error).

- **With a webcam** (a capture-capable `/dev/video*` when the container starts),
  the profile's camera IDs are real Camera2 cameras: the first is the back camera
  (sensor orientation 90), the second the front one (270, preview mirrored by the
  framework, flash only on the back), at LIMITED level with phone-like stream
  sizes (preview up to 1920x1440, JPEG at the full pixel array). The webcam's
  upright view is cropped to portrait and rotated into a 4:3 landscape "sensor"
  frame, so apps that rotate by the sensor orientation show it upright, as on a
  phone. Frames are MJPEG 720p30 (YUYV fallback) decoded by the image's `libyuv`;
  preview is RGBA, ImageReader YUV is planar, and JPEG is encoded with the image's
  `libjpeg` with EXIF Make/Model from the profile. Exposure priority is turned off
  so the preview holds 30 fps.
- **Without a webcam** the provider lists no cameras, and the `--camera-spoof`
  fallback keeps reporting the profile's IDs, as before. The provider polls for
  the device and reports it present/absent to cameraserver.
- Per-camera values default to a 4000x3000 back camera and a 3648x2736 front
  camera; a profile can override them with `"camera_specs": {"<id>": {"facing":
  "back", "orientation": 90, "pixel_array": "4000x3000", "focal_length": 6.3,
  "aperture": 1.7, "physical_size": "9.8x7.4", "flash": 1}}`.

The first build downloads Android NDK r27c and build-tools 34 (the Android 14
`aidl`) from Google's repository and sparse-clones the frozen camera AIDL
interfaces, `camera_metadata` and `libjpeg-turbo` headers from AOSP
(`android14-release`) into `~/.cache/redroid`; the binary is cached by source
hash. The device libraries it uses are linked through generated stubs. A webcam
switched on or off while Android runs shows up in the privileged container's
`/dev`. The provider polls for it every 2 s and reports the cameras as present
or gone. Torch-status callbacks are sent from a separate thread, because
cameraserver calls `setTorchMode(false)` while holding its provider lock when
it adds a hot-plugged camera. A callback sent from inside that call deadlocks
cameraserver.

`mobile_fingerprints_a14.json` lists every catalog device as Android 14 (SDK 34),
so the one base serves all 154 profiles. `android14_catalog.py` generates it from
`mobile_fingerprints.json`; devices that did not ship Android 14 get synthetic
Android 14 build IDs, incrementals and patch levels in their brand's format.

The framework's display, camera, memory and Widevine hooks read the profile's
values from properties that only root can read. Zygote copies them into hidden
fields before it forks apps, so apps receive the values but cannot list the
properties. With `--block-rootfs`, each container receives its own sparse copy
of the base's ext4 root with the profile written in.

Selection: profile `id`, model name, or `--random` for a fresh device every time.
From a `--from` pool also by list index. Each instance gets its own generated
phone-style serial, derived from the profile and the container name, so parallel test containers stay fully independent — spin up a
whole fleet if you like.

Use the same catalog and profile when you build and launch an image:

```sh
python3 redroid_identity.py build --from mobile_fingerprints.json xiaomi_11t_pro \
    --camera-spoof --disp-rename
python3 redroid_identity.py run --from mobile_fingerprints.json xiaomi_11t_pro
```

`run` reads the display argument prefix from locally available images built
with `--disp-rename`. Pull a published image before running it to use its label.
Use `run --disp-rename` for older renamed images that have no label.

Builds select a [published redroid image](https://hub.docker.com/r/redroid/redroid)
by the profile's Android SDK. For SDK 32 (Android 12L), pass a matching custom
image with `--base`. The same option lets you select your own base for any SDK.

Set `"storage_gb": 128` in a profile to give a new guest a persistent 128 GB
ext4 data volume. Redro creates it as a sparse file in `~/.cache/redroid/data`
on the Docker host. Android sees the volume's capacity after filesystem
overhead. Actual writes still consume space on the host. Use `--data` to mount
an existing data directory, or choose a new guest name to provision a different
capacity.

Set `"ram_mb": 8192` to report 8 GiB through Android's
`ActivityManager.getMemoryInfo()`. This field is in MiB and overrides the
catalog's coarse `device_memory` value. Memory availability and thresholds
retain their proportions relative to the configured total. Builds with profile
RAM data need `baksmali` and `smali`. The same builds serve the profile's
`MemTotal`, with proportional memory fields, through `/proc/meminfo` to app and
shell UIDs; system UIDs read the guest's real values. This layer is a small
FUSE server compiled with `gcc` at build time and needs `/dev/fuse` in the
guest. Kernel memory accounting and process limits continue to reflect the
guest's actual resources.

## Layers (what each one simulates)

| Layer | Simulates | How |
|---|---|---|
| **Identity** | brand / model / device / fingerprint / build-id / patch / tags / type across **all 8** partitions (system, product, system_ext, 3×dlkm, vendor, odm) | `build.prop` rewrite + token normalisation |
| **Boot state** | verifiedbootstate=green, bootloader locked, verity enforcing | `androidboot.*` launch args |
| **Build posture** | `ro.debuggable=0`, release-keys, user build, selinux enforcing | `build.prop` |
| **CPU report** | ARM `/proc/cpuinfo` (chipset-specific core part numbers for mapped SoCs) + arm64 `/proc/version` | init bind-mount service |
| **ABI** (`--abi-spoof`) | Legacy mode: arm64 first in system ABI properties while retaining x86 execution ABIs; native bridge enabled | `build.prop` |
| **App ABI** (`--abi-decouple`) | App processes report `[arm64-v8a, armeabi-v7a, armeabi]` through `Build`; PackageManager retains the base image's real install ABI | Per-app framework hook + private properties |
| **Native architecture** (`--uname-spoof`) | App-process `uname()` and Java `os.arch` report `aarch64`; system services retain x86 | Patched bionic `libc.so`, framework hook, early-boot bind mount |
| **HAL** (`--hal-rename`) | `ro.hardware` = the device board; gralloc / hwcomposer HAL named after the board | HAL `.so` copy + entrypoint |
| **Display** (`--disp-rename`) | board-neutral `ro.boot.display_*` props; no residual container identifiers in `getprop` | same-length byte patch of vendor binaries + rc |
| **Display geometry** | The profile's width, height, and density | Supplied to the compositor at launch |
| **Display refresh profile** | The default internal display's Java APIs report the profile's active rate and supported modes | `refresh_hz` and optional `supported_refresh_hz` are applied to `framework.jar`; `render_fps` configures the actual composer rate |
| **Container** | phone-like `/proc/cmdline`, touchscreen in `/proc/bus/input/devices`, clean `/proc/filesystems`, battery sysfs | init bind-mounts |
| **Serial / radio** | `ro.serialno` / `ro.bootloader` / `ro.baseband` / `ro.bootmode` — from the fingerprint file, else auto-generated **unique per device** | `build.prop` + `androidboot.*` |
| **GL** (`--gl-spoof`) | GPU name and available Vulkan IDs, plus renderer and vendor strings on supported ANGLE builds | byte patches of `vulkan.pastel.so` and known `libGLESv2_angle.so` builds, plus `ro.opengles.version` when supplied |
| **Sensors** (`--sensors`) | Profile-specific sensor selection, characteristics, names, vendors, and samples | AOSP AIDL sensors HAL with profile-time ELF patching |
| **Battery** (`--health`) | A battery of the profile's `battery_mah` through BatteryManager that drains to a random 10–30%, charges to a random 80–90% (never full) and repeats, with matching voltage, current and temperature | Simulated `/sys/class/power_supply` read by the base image's own health HAL |
| **GPS presence** (`--gnss`) | `PackageManager` reports location and GPS features; no GNSS HAL, so no GPS location provider | Vendor permission XML |
| **NFC presence** (`--nfc`) | `FEATURE_NFC` / hce / hcef; no NFC HAL | Vendor permission XML |
| **Lights** (`--lights`) | No effect: the ported lights HAL failed on Android 14 and apps cannot detect one | — |
| **Vibrator** (`--vibrator`) | One software vibrator for Android's haptics APIs | Cuttlefish AIDL vibrator service |
| **Phone audio** (`--audio`) | Speaker and earpiece outputs with the primary mix's declared sample rates | Primary AudioPolicy device ports and routes |
| **Widevine ID** (`--widevine`) | `MediaDrm(WIDEVINE_UUID)` opens for apps and returns a per-container `deviceUniqueId` and CDM properties; no playback | Framework `MediaDrm` patch + renamed `libmedia_jni.so` natives |
| **Fingerprint presence** (`--fingerprint`) | `PackageManager` reports `FEATURE_FINGERPRINT`; no biometric HAL, so `FingerprintManager.isHardwareDetected()` stays false | Vendor permission XML |
| **Camera presence** (`--camera-spoof`) | PackageManager reports rear, front, and any camera. Apps receive IDs `0` and `1` when Camera2 would otherwise return an empty list. A profile can supply its own `camera_ids`. | Vendor permission XML and a framework enumeration fallback |
| **Mount table** (`--block-rootfs`) | Android starts from a loop-backed ext4 root; the Docker overlay root is detached before init | ext4 image + direct-I/O loop device + PID 1 `pivot_root` helper; Docker's `/data`, `/dev`, `/proc`, `/sys`, and resolver mounts are carried into the new root |
| **Data capacity** (`storage_gb`) | Android reports the capacity of the profile's own `/data` filesystem | Sparse ext4 image on a loop-backed Docker volume |
| **App memory** (`ram_mb`) | The profile's memory total and proportional memory state through `ActivityManager` and `/proc/meminfo` | App-UID framework override; UID-aware FUSE file bound over `/proc/meminfo` |
| **GMS check-in** (`--gms-checkin`) | retry first-boot GSF check-in until an Android ID is recorded | init service (requires GMS and validated network) |

The ported HALs are standard AOSP reference implementations extracted from a public
AOSP image with `lpextract.py` (a small, self-contained `liblp` parser included here).
`--vibrator` uses the Cuttlefish APEX's x86-64 vendor service and needs a base
that exposes `android.hardware.vibrator-V2-ndk.so` to vendor executables.
The original license notice is bundled with the asset.

`--audio` applies to bases that use Redroid's standalone primary audio policy.
It declares an earpiece on the existing primary output mix. Redroid's audio HAL
handles playback, and the speaker remains the default output.
[Android audio policy configuration](https://source.android.com/docs/core/audio/implement-policy)

Under each `sensor_metadata` entry, `max_range` and `resolution` use the Android
units for that sensor type. `power_ma` is in milliamps, and `min_delay_us` and
`max_delay_us` are in microseconds. Omitted fields retain the bundled HAL's
values. A zero configured delay can be reported to apps. The HAL waits at least
1 ms when its effective sampling period would otherwise be zero.

Profiles can provide `gpu_vendor_id`, `gpu_device_id`, and `opengles_version` for the
GL layer. The native Pixel 6/7 profiles include their Vulkan IDs; unknown GPU IDs are
left unchanged and reported during the build instead of being guessed.

### Coherence guard
`build` refuses a profile whose `sdk` ≠ the base image's sdk — the real OS API level
is visible to the framework, so an A14 profile on an A13 base is rejected
(`--force` to override). This keeps test results from mixing API levels.

## ABI detail

`--abi-spoof` is the older property-wide mode. It puts arm64 first while retaining
x86 execution ABIs in the properties used by the system.

`--abi-decouple` changes `Build.CPU_ABI`, `CPU_ABI2`, and the three
`SUPPORTED_*_ABIS` arrays only after an application process forks. PackageManager
and system services keep the base image's real x86 install ABI. This option does
not change Java `os.arch`; that is controlled independently by `--uname-spoof`.

`--uname-spoof` patches the base image's 32-bit and 64-bit bionic libc wrappers and
bind-mounts them before zygote starts. Calls through libc `uname()` return the real
kernel structure with only `machine` changed for app UIDs; Android services retain
the host architecture. Code issuing the raw uname syscall directly bypasses this
libc hook.

## Roadmap

Already built: identity (all partitions), boot state, CPU report, ABI, HAL rename,
display, container surfaces, serial/radio, GL renderer, camera feature checks, and
the sensors / battery / GPS / NFC / lights hardware services.

The remaining work is making every surface read as a real phone while keeping the
same x86 container and avoiding special hardware:

- [x] **Catalog build and launch** — select the base by profile SDK, pass the
  profile's display geometry and renderer FPS at launch, and forward its refresh
  rate and camera IDs to the framework patcher. The CLI regression test covers
  every catalog profile with Docker mocked.
- [x] **Catalog build fingerprints** — write the supplied fingerprint into the
  generated build properties for all 154 profiles. The serial, bootloader, and
  baseband generators retain their existing values.
- [x] **Profile refresh mode lists** — accept a per-profile list for the default
  display's Java APIs. The generated methods assemble at all six catalog SDK
  levels and passed an Android 13 runtime test with simulated display modes.
- [x] **Independent display reporting and frame cadence on Android 14** — the
  Galaxy S24 Ultra probe reported 120 Hz while receiving frame callbacks at
  approximately 15 FPS in the isolated guest.
- [x] **HDR in profile refresh modes** — the Android 14 mode patch retained the
  base mode's HDR types for both active and supported modes in a DEX fixture.
- [x] **Profile battery capacity** — use `battery_mah` for design capacity,
  full charge and the charge counter. Profiles that omit `battery_mah` use
  4,000 mAh.
- [x] **Live battery without a ported HAL** — `--health` publishes a simulated
  power supply that the base image's health HAL reads: the level drains about
  1% every 3 minutes to a random 10–30%, charges about 1% a minute to a
  random 80–90% and unplugs, never reaching 100%. The Cuttlefish health HAL,
  which needed Android 13 libraries, is no longer installed. On the Android
  14 Galaxy S24 Ultra guest an app read 80%, discharging, −251 mA, 4.109 V,
  32.2 °C and a 4,000,000 µAh counter for the 5,000 mAh profile.
- [x] **Android 14 HAL compatibility** — the ported sensors and vibrator
  services link interface libraries that Android 14 vendor processes lack, and
  crash-looped until boot stalled. Builds now add the Android 13
  `sensors-V1-ndk` library and copy the base's own `vibrator-V2-ndk` to
  `/vendor/lib64`. `--nfc` declares its features without the ported NFC HAL,
  and `--lights` installs nothing. With every layer enabled, the Android 14
  Galaxy S24 Ultra guest booted with no crash-looping service; an app saw
  15 sensors, a vibrator, the profile battery, display, camera, GLES and
  memory values.
- [x] **Render rate hidden from Display APIs** — guests render at 30 FPS by
  default while apps see the profile's `refresh_hz` (60 Hz when unset) in the
  refresh rate, modes, presentation deadline and the Android 15 vsync rate.
  With every layer enabled, the Galaxy S24 Ultra, Galaxy S23 FE, Pixel 8 Pro,
  vivo X100 and Moto G54 Android 14 guests reported 120 Hz and a 7.33 ms
  deadline while frame callbacks arrived every 33.3 ms, with no crash-looping
  service. Vulkan IDs now cover the Xclipse 920, Mali-G715 and
  Immortalis-G720.
- [x] **Vulkan device name** — `deviceName` follows the driver's name
  (`Adreno (TM) 750`, `Mali-G720-Immortalis`, `PowerVR B-Series BXM-8-256`)
  without SwiftShader's `(LLVM 10.0.0)` backend suffix. Names longer than
  SwiftShader's literal are loaded from an added read-only segment. The
  PowerVR BXM-8-256 uses vendor `0x1010` and device `0x35010101`.
  `cmd gpu vkjson` on the Android 14 vivo X100, Moto G54 and Galaxy S24 Ultra
  guests reported these names and IDs.
  [Vulkan report for a BXM-8-256 device](https://vulkan.gpuinfo.org/displayreport.php?id=36992)
- [x] **GPS feature** — `--gnss` declares the location and GPS features; an
  app on the Android 14 guest saw the GPS feature. The ported GNSS HAL, which
  failed to load on Android 14, is no longer installed.
- [x] **Catalog runtime verification** — from the one Android 14 base image, 14
  catalog profiles booted with every layer and the probe app matched each
  profile. They span every GPU family (Adreno, Mali, Xclipse, Immortalis,
  PowerVR) and a wide range of SoCs; each reported its chipset's real Cortex
  core topology, including the Helio G25 (8× Cortex-A53) and Dimensity 9000
  (Cortex-X2 + A710 + A510). Profiles that never shipped Android 14 (Redmi 9A,
  Pixel 6, Xiaomi 15) booted on their synthetic Android 14 values.
- [x] **Android 14 profile boot and app verification** — the stock Redroid
  Android 14 root filesystem built with the Galaxy S24 Ultra profile reached
  `sys.boot_completed=1` in a VM with IPv4 and IPv6 filter and mangle modules
  loaded. The benchmark APK confirmed camera enumeration, display geometry and
  refresh modes, and GLES vendor and renderer from an ordinary app process.
- [x] **Android 11 framework assembly** — built the Redmi 9A image from
  stock Redroid Android 11 after preserving the framework's `test-api`
  marker on the public camera, display, and memory methods.
- [x] **Android 11 profile boot and app verification** — the stock Redroid
  Android 11 root filesystem built with the Redmi 9A profile reached
  `sys.boot_completed=1` in the isolated VM. Builds that patch
  `framework.jar` on Android 11 start from the ART APEX boot image, because
  the system boot image extension still describes the original framework.
  An ordinary app received camera IDs `0` and `1` without camera
  permission, a 720 × 1600 display at 320 dpi and 60 Hz, 15 FPS frame
  callbacks, 2 GiB from `ActivityManager`, and the profile fingerprint. GLES
  reported SwiftShader because that build did not use `--gl-spoof`.
- [x] **Android 12L framework assembly** — rebuilt Google's SDK 32 x86-64
  test framework with the refresh, camera, memory, and ABI patches. Android
  12L still requires a compatible Docker base for launch.
  [Pinned Android 12L test image](https://android.googlesource.com/platform/tools/base/+/refs/heads/studio-ladybug-release/bazel/toplevel.WORKSPACE#140)
- [x] **Android 14 framework assembly** — the refresh, camera, and memory
  patches assembled together against the stock Redroid Android 14 framework
  with smali and baksmali 3.0.9.
- [x] **Android 15 framework assembly** — the refresh, camera, memory,
  and ABI patches rebuilt the stock SDK 35 framework with standalone
  DEX files. The build verifies that rebuilt DEX files retain their
  original class inventories. [Android DEX format](https://source.android.com/docs/core/runtime/dex-format)
- [x] **Android 15 profile boot and app verification** — the stock Redroid
  Android 15 root filesystem built with the OnePlus 13 profile reached
  `sys.boot_completed=1` in the isolated VM. The app verified camera IDs,
  display geometry and refresh modes, frame cadence, and GLES identity.
- [x] **Camera presence** — `PackageManager.hasSystemFeature()` reports rear, front,
  and any camera through `--camera-spoof`.
- [x] **Camera IDs on Android 13** — with `--camera-spoof`, a test app on the
  VPS received `0` and `1` from `CameraManager.getCameraIdList()` without
  camera permission. The fallback defaults to these IDs across the catalog
  and can be set with `camera_ids`. Camera characteristics and capture still
  depend on the base image's camera service.
- [x] **App-visible arm64-only ABI list** — return `[arm64-v8a, armeabi-v7a, armeabi]`
  to app-facing `Build` APIs with no x86 entry, via a per-process ABI-decoupling layer
  that leaves the package manager's install ABI unchanged.
- [x] **uname() / os.arch** — report arm64 to app native code with an app-scoped
  bionic patch and set Java `os.arch` for app processes.
- [x] **/proc/mounts** — `--block-rootfs` boots Android from a loop-backed ext4
  root; the app-visible mount table reports ext4 at `/` and no Docker overlay.
- [x] **QEMU properties on the Android 13 reference guest** — the VPS guest
  exposed no `qemu` or `qemud` property keys in `getprop`.
- [x] **Profile data capacity** — a guest configured with 128 GB reported about
  125.4 GB through Android's filesystem statistics after ext4 overhead.
- [x] **Profile RAM in Android apps** — the override assembled against the
  Android 13 framework class. The legacy and modern memory layouts passed
  Android Runtime fixture checks.
- [x] **Root binary** — every stock Redroid base ships a setuid
  `/system/xbin/su`. Android 13 to 15 bases keep `/system/xbin` at
  `750 root:shell`, so app UIDs cannot see it. Builds on bases that leave the
  directory traversable, such as Android 11 (`751`), close it to `750` during
  boot. On the Android 11 guest, an app UID received `Permission denied` for
  both `stat` and `exec` of `su`, while the shell UID still obtained root.
- [x] **Native bridge properties** — apps read `ro.dalvik.vm.native.bridge=0`,
  as on an ARM phone, and no `ro.dalvik.vm.isa.arm*` or
  `ro.enable.native.bridge.exec`. Zygote loads the bridge through its own
  `-XX:NativeBridge` option. The ISA properties move to a property area
  readable only by the root group, and `system_server` joins that group so it
  can still install ARM apps. On the Android 14 Galaxy S24 Ultra guest, an
  ARM64-only app installed as `arm64-v8a`, ran its ARM code, and saw none of
  these properties; the Android 11 Redmi 9A guest gave the same result. The
  stock Redroid 15 image names `libnb.so` but ships no ARM translator, so
  Android 15 builds keep the hidden properties and load no bridge; ARM-only
  apps need a base that includes one.
- [x] **Widevine DRM device ID** — `--widevine` lets app UIDs open
  `MediaDrm(WIDEVINE_UUID)` without a DRM HAL: scheme queries report Widevine,
  `deviceUniqueId` is a 32-byte value derived from the container's serial, and
  `vendor`, `version`, `securityLevel`, `systemId` and `description` read like
  a Widevine CDM. Sessions, keys and decryption remain unavailable. The
  property natives are renamed to equal-length names in `libmedia_jni.so` so
  Java wrappers can take their place. Each container now gets its own serial
  from its name, which init copies to `ro.serialno`. On the Android 14 Galaxy
  S24 Ultra guest, two serials gave different IDs and a reboot with the first
  serial gave the same ID again.
- [x] **Seed-derived per-instance identifiers** — `build`/`run` take `--seed`,
  and `seed_identity.py` expands it with HKDF-SHA256 under a distinct label per
  field (serial, `ANDROID_ID`, SSAID userkey, GAID, App Set ID, Firebase IID,
  MAC) so one seed reproduces the identity byte-for-byte and two seeds collide on
  nothing. The seed overrides the serial — which cascades into the Widevine
  `deviceUniqueId` — and a boot-completed init action in the per-run overlay runs
  `settings put secure android_id <seed value>` so `Settings.Secure.ANDROID_ID`
  is the seed-derived value. Boot-verified on the VPS: two instances with the
  same seed (fresh data each) reported the identical `ro.serialno` and
  `ANDROID_ID` equal to the derived values, and a different seed differed on
  both. The **Advertising ID (GAID)** is served without GMS by a tiny stub
  `com.google.android.gms` system app (`benchmarks/gms_stub`, shipped in the base
  as `/system/app/RedroGmsAdId`) that implements the `IAdvertisingIdService`
  contract `AdvertisingIdClient` binds, returning a GAID derived from
  `ro.serialno` — so it is seed-deterministic too. Boot-verified: an app reading
  the ad id through the normal bind path gets the seed-derived UUID (two seeds
  differ). The **eth0 MAC** is set at boot to the seed-derived value
  (`ip link set eth0 address …`) and boot-verified via `/sys/class/net/eth0/address`.
  **App Set ID** cannot be served without GMS: decompiling `play-services-appset`
  shows its client extends `GmsClient`, so it rides the signature-verified GMS
  handshake (`GoogleSignatureVerifier` requires `com.google.android.gms` to be
  Google-signed) — a self-signed stub is rejected. GAID worked only because the
  legacy `AdvertisingIdClient` is a plain bind with no signature check. The
  **Firebase installation ID** is minted inside each app's own SDK, so it too has
  no OS-level surface. Both remain derivation-only.
- [x] **Determinism / anti-tell audit gate** — `audit <profile> --name C --seed S
  [--probe app.apk]` (re)launches the probe and dumps every app-visible surface
  (getprop, `/proc/cpuinfo`, `/proc/version`, an app's `/proc/<pid>/maps`,
  `uname`, the HAL list via `lshal`, `dumpsys sensorservice`, GL strings, sensor
  count, Widevine props, `ro.serialno`, `ANDROID_ID`, Advertising ID). It asserts
  the seed-derived serial, `ANDROID_ID`, Widevine `deviceUniqueId` and GAID match
  expected, the `profile_probe` coherence invariants hold, and no container/
  emulator token leaks — exiting non-zero on any failure.
  Verified on the VPS: 22/22 checks pass on a seeded Galaxy S23 FE instance.
- [x] **Native bridge mappings** — the base build stages a neutrally-named copy
  of the translator (`libarm_compat_core.so`) plus renamed proxies and points
  the zygote's `-XX:NativeBridge` flag at it, so an ARM app's `/proc/self/maps`
  names no `libndk_translation` / `houdini` string while `libarm_compat_core.so`
  is mapped and `uname -m` stays `aarch64`. The DT_SONAME is kept so proxies and
  the ARM-exec runner still resolve the translator by soname; only library
  file-name strings change, never an exported symbol. Verified on the VPS (0
  translator tells in a booted app's maps). `/proc/sys/fs/binfmt_misc/arm64_exe`
  is world-readable and names the translator runner, and its registration is
  kernel-global (set by whichever redroid container booted first on the host), so
  our renamed entry can't take effect and unregistering would disturb the host.
  Instead the base masks the view: an init action mounts an empty tmpfs over
  `/proc/sys/fs/binfmt_misc` in the container's own mount namespace, so apps see
  no ARM-translation entries — exactly like a real ARM device. Container-local
  and non-destructive (the in-kernel registry is untouched, so arm64 code still
  executes), and host-independent: the view is empty regardless of what the host
  registered. Verified on the VPS: an app UID sees an empty `binfmt_misc` and
  `arm64_exe` reads "No such file".
- [x] **Brand build users and hosts** — `ro.build.user` and `ro.build.host`
  follow stock firmware formats for all 20 catalog brands, and
  Samsung's `ro.build.display.id` is `<build id>.<incremental>`. Hosts are
  derived from the profile so each device keeps a stable value. Current
  Samsung and other Android 12+ devices leave `ro.chipname` unset, as
  Redroid does.
- [x] **Brand display IDs** — Nothing profiles report Nothing OS versions such
  as `U2.6-241022-1830` built from the incremental's timestamp; Infinix and
  Tecno follow their stock `INFINIX-U-64-240301V223` and
  `CL8-H7578BES-U-OP-240115V857` formats with profile-derived numbers.
- [x] **SoC identity** — `ro.soc.manufacturer`, `ro.soc.model` and
  `ro.board.platform` come from `soc_identity.json` for 153 of the 154
  profiles; Android 11 profiles set only the platform, as `ro.soc.*` arrived
  in Android 12. The Galaxy S24 Ultra guest reported `QTI`, `SM8650` and
  `pineapple` with display, camera, GLES and memory checks unchanged.
  Values follow stock vendor properties; entries marked `verify` (Tensor G4,
  Snapdragon 7 Gen 3 and 7+ Gen 3, Dimensity 9300) are inferred, and the
  Dimensity 7030 profile has no confirmed value.
- [x] **Kernel memory view** — `/proc/meminfo` reports the profile's RAM to
  app and shell UIDs through a FUSE file bound over it. Other fields keep
  their real proportions, ARM profiles drop the x86 `DirectMap` lines and
  report the ARM64 vmalloc size, and system UIDs keep the real values for
  low-memory handling. On the Android 11 Redmi 9A guest, an app read
  2,097,152 kB, matching `ActivityManager`, while root read the guest's
  2,511,428 kB.
- [x] **Catalog CPU counts** — the generated ARM `/proc/cpuinfo` has the
  configured count for all 154 catalog entries, including the nine-core
  Tensor G3 and ten-core Exynos 2400e. Unmapped chipsets use generic core
  part numbers.
- [ ] **Phone hardware services** — the reference guest advertised Wi-Fi,
  Bluetooth, and audio output. Android registered phone, Wi-Fi, Bluetooth,
  audio, and vibrator services. The telephony and fingerprint feature flags
  were absent, and no fingerprint service was registered. The guest had `eth0`
  and `lo`, Wi-Fi and Bluetooth were off, the SIM state was empty, and the
  reported mobile network type was `Unknown`. Earpiece routing and radio
  behavior still need runtime verification.
- [x] **Fingerprint feature** — `--fingerprint` declares the fingerprint
  sensor feature. An app on the Android 14 Galaxy S24 Ultra guest received
  `true` from `hasSystemFeature(FEATURE_FINGERPRINT)`; no biometric HAL is
  installed, so enrollment and authentication are unavailable.
- [x] **Phone audio enumeration** — with `--audio`, an Android 15 app
  enumerated an earpiece and speaker. Both ports reported the primary mix's
  44.1 kHz sample rate.
- [x] **Vibrator HAL enumeration** — `--vibrator` adds the Cuttlefish
  software service. Its Android 13 Binder manager returned one vibrator
  on the VPS.
- [x] **Vibrator framework enumeration** — Android's framework manager
  returned ID `1` and loaded that controller's capabilities.
- [x] **Vibrator framework verification** — an ordinary app on the
  Android 13 VPS guest received `true` from `Vibrator.hasVibrator()` with
  the Cuttlefish service installed.
- [x] **Vulkan identity** — patch the vendor and device fields in
  `vulkan.pastel.so` when the profile's GPU IDs are available. Shared
  defaults cover the Adreno 735, 740, 750 and 830 plus Mali-G78 and Mali-G710.
- [x] **GLES context identity on the bundled Android 13 ANGLE build** — real
  32-bit and 64-bit GLES contexts report `ARM` and `Mali-G710` with the Pixel 7
  profile. Redro patches the supported libraries by digest.
- [x] **Graphics identity in stock Android 14 and 15 builds** — OnePlus
  Nord 3 and OnePlus 13 images built with x86 and x86-64 ANGLE and SwiftShader
  patches. Native fixtures verified the patched ANGLE vendor and renderer
  queries on both bases.
- [x] **GLES coverage across base versions** — `--gl-spoof` sets GL_VENDOR
  and GL_RENDERER to the catalog's recorded driver strings, such as
  `Adreno (TM) 750` and `Mali-G57 MC2`, for every catalog GPU. Android 11's
  SwiftShader GLES receives the strings through a new read-only segment, since
  names such as `Imagination Technologies` are longer than the originals, and
  its version strings drop the SwiftShader suffix. Ordinary apps read
  `Imagination Technologies` / `PowerVR Rogue GE8320` / `OpenGL ES 3.0` on the
  Android 11 Redmi 9A guest and `Qualcomm` / `Adreno (TM) 750` on the Android 14
  Galaxy S24 Ultra guest.
- [x] **UI rendering under a spoofed GL vendor** — Skia (in `libhwui` and
  SurfaceFlinger's RenderEngine) treats `GL_VENDOR` of `ARM`, `Qualcomm` or
  `Imagination Technologies` as a real mobile GPU driver and, unable to recognise
  Vulkan-backed ANGLE, enables client-side dynamic vertex/index buffers, which
  ANGLE-on-SwiftShader mishandles: HWUI frames showed streaks, wedges, and missing
  toolbars / search bar / status-bar clock, in system UI and apps alike. The base
  now makes Skia's own standalone vendor literals unmatchable (`ARM`→`ARm`,
  `Qualcomm`→`QualcomM`, `Imagination Technologies`→`Imagination TechnologieS`) in
  `libhwui.so` (64/32-bit) and `surfaceflinger`, leaving `gl_LastFragColorARM`
  intact. Apps still read the real vendor / renderer / version; Samsung (Xclipse)
  and Google already fall to Skia's generic path. Bisected on the VPS (stock
  redroid, each layer, each GL string, with/without the vendor), and verified
  across every GPU family — Adreno 750, Mali-G710, Immortalis-G720, Xclipse 920,
  PowerVR GE8322 — plus the real Reddit app, all rendering cleanly. Apps that
  bundle their own Skia/Impeller (Flutter) or Chromium (WebView GPU process) see
  the real vendor; those engines have their own driver tables and were not tested.
- [x] **GL version string** — GL_VERSION follows the GPU family's driver
  format (Adreno `V@…`, Mali `v1.r…`, PowerVR `build …`), generated per
  profile, while its ES number stays what the renderer implements so engines
  do not enable unsupported features. ANGLE's version and shading-language
  loads are redirected to strings in an added read-only segment. Apps read
  `OpenGL ES 3.0 build 1.14@5280093` on the Android 11 Redmi 9A guest and
  `OpenGL ES 3.1 V@0756.83 (GIT@…) (Date:11/30/24)` and
  `OpenGL ES 3.1 V@0831.13 …` on the Android 14 Galaxy S24 Ultra and
  Android 15 OnePlus 13 guests.
- [x] **Sensor metadata** — profile-specific chip/vendor names, device-specific sensor
  selection, and live-varying values for sensor-driven test scenarios.
- [x] **Sensor characteristics** — the Android 13 sensors HAL returned the
  configured range, resolution, power, and delays in `getSensorsList()`.
  The unconfigured sensor kept its HAL defaults.
- [x] **Automatic device check-in** — retry GSF check-in on first boot until the
  Android ID appears; the base image must include GMS and reach a validated network.

## Future roadmap

- [x] **Efficiency and build speed** — one `base` image per SDK replaces an
  image per profile, and `run` applies the profile at launch. On the VPS the
  Android 14 base built once in 5 min 55 s; each profile then launched in
  14 s, where a full profile build took 7.5–8 min, and wrote about 64 MB to
  its container instead of a 110 MB image layer. From that one base, the
  Galaxy S24 Ultra and the Redmi 9A (with `--block-rootfs`) booted with every
  layer, and the probe app matched each profile: display modes, camera IDs,
  memory, GLES, sensors, battery and Widevine. App UIDs saw none of the
  hidden profile properties.

These layers currently report realistic, profile-consistent values for
identity checks. They are not calibrated against measurements from physical
devices, so they are suitable for realism, not for workloads that depend on
accurate battery, sensor or CPU behavior.

- [ ] **Battery calibration** — verify battery values against measurements from
  physical devices, including charge, health and temperature over time.
- [ ] **Kernel hardware topology** — verify physical core ordering and
  model frequency policies, thermal zones, and GPU sysfs for each chipset.
- [ ] **Sensor calibration** — populate range, resolution, power, and delays
  from physical-device measurements for the catalog. The Pixel 7 profile uses
  Android-reported power values for its six modeled sensors. The Pixel 6a,
  Pixel 7a, and Pixel 9 profiles use measured resolution for their
  accelerometer, gyroscope, magnetometer, and pressure sensor.
  [Pixel 7 handset report](https://support.google.com/pixelphone/thread/275104522?hl=fr&msgid=275255171)
  [Physical-device measurements, tables II and V](https://www.ndss-symposium.org/wp-content/uploads/2025-92-paper.pdf)

Display refresh, camera ID enumeration, and app memory use `baksmali` and
`smali` at build time. Redro finds the affected classes in the selected base
image's framework DEX files. Some Android 14 and later framework files use
hidden API flags that smali 2.5 cannot read. Use a matching newer pair on `PATH`,
or set `REDRO_SMALI_JAR` and `REDRO_BAKSMALI_JAR` to executable (fat) JARs
from a release such as [smali 3.0.9](https://github.com/baksmali/smali/releases/tag/3.0.9).

Use a base with the same Android SDK as the selected profile. Display
reporting covers `Display.getRefreshRate()`, the active mode, supported mode
queries and `getPresentationDeadlineNanos()` from application UIDs. The
compositor renders at `render_fps`, 30 FPS by default; `refresh_hz` only sets
the reported rate, and profiles without it report 60 Hz so the render rate
never reaches these APIs. Frame callbacks, native (NDK) display queries and
system services still see the actual render rate.

`supported_refresh_hz` is an optional list of rates in Hz and must include
`refresh_hz`. A profile can set `"refresh_hz": 90`, `"supported_refresh_hz":
[60, 90]` and `"render_fps": 30` to report 60 and 90 Hz modes at the active
display's resolution, with 90 Hz active. A profile with only `refresh_hz` reports
one rate. Advertised rates can use decimals such as 59.94 Hz at Android's
float precision. The renderer rate `render_fps` uses whole frames per second.
Additional advertised modes are available in Java queries. Mode
switching and frame cadence are controlled by the compositor. On Android 14
and later, the reported modes retain the base mode's supported HDR types.
On Android 15 and later, they retain the base mode's synthetic-mode status and
report a vsync rate equal to the mode's refresh rate.
[Android Display.Mode source](https://android.googlesource.com/platform/frameworks/base/+/refs/tags/android-15.0.0_r5/core/java/android/view/Display.java)

The Pixel 6, Pixel 7, and Pixel 7a profiles advertise 60 and 90 Hz. The
standalone Pixel 7 Pro profile advertises 60 and 120 Hz. These profiles set
the renderer to 30 FPS and use sensor names and vendors reported by physical
handsets. [Pixel 6](https://www.deviceinfo.app/devices/google/pixel-6/)
· [Pixel 7](https://www.deviceinfo.app/devices/google/pixel-7/)
· [Pixel 7a](https://www.deviceinfo.app/devices/google/pixel-7a/)
· [Pixel 7 Pro](https://www.deviceinfo.app/devices/google/pixel-7-pro/)

The catalog spans SDK 27, 30, 32, 33, 34, and 35. The Camera2 enumeration and
display method signatures used by these patches were checked against AOSP
source at those levels. The Android 13 framework also assembled with the
Camera2 fallback. Source and assembly checks do not establish guest runtime
behavior on all six SDKs.

## App-facing profile checks

Build the test APK with a JDK and Android SDK Platform 36 and Build Tools
36.1.0 installed. Reuse the output directory to keep the APK's signing key
across builds.

```sh
ANDROID_SDK_ROOT=/path/to/Android/Sdk bash benchmarks/profile_probe/build.sh /tmp/redro-probe
adb install -r /tmp/redro-probe/profile-probe.apk
adb shell am start -W -n dev.redro.profileprobe/.ProbeActivity
adb logcat -d -v raw -s RedroProfileProbe:I
```

Run this after the guest reaches `sys.boot_completed=1` with the display
awake and unlocked. The latest JSON line records the app UID, camera
permission and feature flags, Camera2 IDs, default display geometry and
refresh modes, and `Vibrator.hasVibrator()`. On Android 14 and later it also
records the active mode's HDR types. Use the same profile and catalog that
built and started the guest to check the latest report. The check expects
`--camera-spoof` at build time and exits with a nonzero status for a mismatch.

```sh
adb logcat -d -v raw -s RedroProfileProbe:I |
  python3 benchmarks/profile_probe/verify.py "Galaxy S24 Ultra" --from mobile_fingerprints.json
```

To measure app callback cadence, leave the probe focused after launching it
with the extra below. Allow up to ten seconds for the JSON report.

```sh
adb shell am start -W -n dev.redro.profileprobe/.ProbeActivity --ez measure_frames true
```

The report adds the sample count, median interval, and longest interval between
Choreographer frame timestamps alongside the advertised refresh rate. A complete
sample contains 30 intervals. A timeout or loss of focus reports any intervals
collected so far. The probe draws a blue window and reports whether it acquired
window focus and how many callbacks arrived. These intervals measure app
callback timing under the current guest load.
[Android Choreographer API](https://developer.android.com/reference/android/view/Choreographer.FrameCallback)

The existing Android 13 Pixel 7 benchmark guest reported 15 Hz and completed a
30-interval sample. Both the median and longest intervals were 66.7 ms. This
run used the guest's existing framework and established a 15 Hz baseline.

To capture graphics identity from the app, enable the GLES check.

```sh
adb shell am start -W -n dev.redro.profileprobe/.ProbeActivity --ez measure_gles true
adb logcat -d -s RedroProfileProbe:I
```

The probe creates a 1 × 1 offscreen EGL surface and queries GLES for the
vendor, renderer, and version. The report includes the app process bitness
and the stage and error code if a graphics query fails.
[Android EGL14 API](https://developer.android.com/reference/android/opengl/EGL14)

The Android 14 Galaxy S24 Ultra VM used the profile's 15 FPS renderer setting.
An app process with UID 10087 and no camera permission saw IDs `0` and `1`
and all three camera feature flags. Its default display was on at 1440 × 3120
and 560 dpi, with 120 Hz active and rates of 10, 24, 30, 48, 60, 80, and 120 Hz
in both supported-rate queries. The 64-bit GLES context reported `Qualcomm`
and `Adreno 750`. Android's app memory API reported 12 GiB total and
advertised, while `/proc/meminfo` reported 3,477,316 KiB.

With the visible probe window focused, the Android 14 app received 31 frame
callbacks. The median and longest of the 30 intervals were both 66.7 ms,
consistent with the configured 15 FPS cadence. The app's display queries
reported the same 120 Hz mode. It also saw Wi-Fi and a Bluetooth adapter, with
Wi-Fi off in the isolated guest. It reported no telephony feature, Bluetooth
LE feature, or fingerprint hardware. Audio exposed a speaker output without
an explicit sample rate list. This run used the base image's hardware services.

The Android 15 OnePlus 13 VM used the same 15 FPS setting. Its ordinary app
process saw camera IDs `0` and `1` and all three camera feature flags with no
camera permission. It reported an active 1440 × 3168 display at 560 dpi, with
120 Hz active and 60, 90, and 120 Hz in both supported-rate queries. The
focused app measured 30 intervals of 66.7 ms and its 64-bit GLES context
reported `Qualcomm` and `Adreno 830`. The isolated test kernel needed loop
and device-mapper support for the base image's packaged APEX files.

An otherwise identical Android 15 run with `--audio` exposed two outputs
through `AudioManager.getDevices()`. Both the built-in earpiece and speaker
reported 44100 Hz. The baseline exposed only the speaker and supplied no
explicit rate list. The audio run's frame intervals had a median of 66.7 ms
and a maximum of 400 ms under the test VM's load.

To compare calibration data from a physical device and a guest, build and run
the same APK on both with the hardware extra. Run it again later for another
battery reading.

```sh
adb shell am start -W -n dev.redro.profileprobe/.ProbeActivity --ez measure_hardware true
adb logcat -d -s RedroProfileProbe:I RedroSensorProbe:I
```

The main JSON line includes the build fingerprint and the latest battery
readings. The verifier also checks the fingerprint when this field is present.
Unsupported battery properties appear as `null`. Match sensor
lines by type, name, and wake-up status. Range and resolution use each
sensor type's units. The probe requests Android's high sampling rate
permission so the platform reports the sensor's minimum delay without the
200 Hz cap. [BatteryManager](https://developer.android.com/reference/android/os/BatteryManager)
[Sensor](https://developer.android.com/reference/android/hardware/Sensor)

The hardware report also includes app-visible RAM and `StatFs` capacity for
the app data volume, in bytes. The verifier checks the app's total RAM and,
on Android 14 and later, its advertised RAM against the selected profile.
The `proc_memtotal_kib` value reports the app's kernel memory reading when
accessible and is `null` if the file cannot be read.
[Android memory API](https://developer.android.com/reference/android/app/ActivityManager.MemoryInfo)
[Android StatFs API](https://developer.android.com/reference/android/os/StatFs)

The `phone_hardware` object records app-visible telephony features and SIM
state, Wi-Fi status and the active network interface, Bluetooth adapter
availability, fingerprint feature and hardware detection, and the available
audio output types and sample rates. The probe uses ordinary app permissions
and leaves radio settings and audio routing alone.
[Android telephony API](https://developer.android.com/reference/android/telephony/TelephonyManager)
[Android audio API](https://developer.android.com/reference/android/media/AudioManager)

## Startup benchmarks

Run each phase separately on the Docker host with Python 3:

```sh
python3 -m benchmarks.startup prepare redroid-id:p7-ext4
python3 -m benchmarks.startup boot pixel7-ext4 --timeout 180
python3 -m benchmarks.startup launch pixel7-ext4 package.name/package.name.LauncherActivity --runs 5 --wake-display
python3 -m benchmarks.startup process pixel7-ext4 package.name/package.name.LauncherActivity --runs 5
```

Use an image without a prepared ext4 volume for first-run measurements. Reuse the
same image for cached preparation measurements. Boot timing starts a stopped
container and measures through `sys.boot_completed=1`. It also reports any boot
milestones available in Android's event log, even on a timeout. If the container
stops during boot, the benchmark reports Docker's exit code and OOM status.
Launch timing requires a
booted guest with the display awake and unlocked. `--wake-display` wakes the
display and dismisses the keyguard before each timed run. The runner force-stops the selected app
before each run and records Android's `TotalTime` only when Android reports a
successful cold launch. Keep the image, profile, app build, and host load
comparable when repeating measurements.

The `process` command measures from a guest log marker immediately before the
launch request to Android's matching `am_proc_start` event. This captures app
process creation separately from time to draw the first frame. It can report a
sample when the display is asleep, but that sample cannot verify UI launch.

After reproducing a black screen, capture the guest's boot status, focused
window, display wake state, and recent Android logs from the Docker host.

```sh
python3 -m benchmarks.startup diagnose CONTAINER > launch-diagnostics.json
```

An empty boot property suggests the guest is still starting. With boot
complete, check whether the focused window belongs to the app, then look at
the same timestamp in the logs for a crash, ANR, or graphics error. Compare
an `adb exec-out screencap -p` capture with the viewer to check the streaming
path. Secure windows can block screen capture.
[Android logcat](https://developer.android.com/tools/logcat)
[Android window flags](https://developer.android.com/reference/android/view/WindowManager.LayoutParams#FLAG_SECURE)

One comparison on a 4-vCPU VPS used two copies of the same Android 13 Pixel 7
image with fresh ext4 volumes:

| Ext4 preparation | Wall time |
|---|---:|
| Export to temporary tar, then extract | 92.311 s |
| Stream the export into the ext4 volume | 82.704 s |

The next container launch from the prepared volume took about 2 seconds to return
from Docker. Android had reached PackageManager, with the expected display and
camera features, but had not reported boot completion within the observation
window. These measurements establish a preparation improvement on that run.
An Android boot or app launch speedup has not been measured yet.

A runner check on the existing Pixel 7 guest used Reddit 2026.42.0. Three launch
commands returned in 7.944, 3.671, and 3.584 seconds. Android reported
`LaunchState: UNKNOWN` and supplied no `TotalTime` for those attempts, so the
runner recorded all three cold launch samples as missing.

A follow-up restarted the same disposable Pixel 7 guest three times and changed
only the ext4 loop device's read-ahead limit between runs. Loop reads are the
change in sectors read, converted to GiB.

| Run | Read-ahead | Docker start | Android boot complete | Loop reads |
|---|---:|---:|---:|---:|
| 1 | 128 KiB | — | Timed out at 100 s | 8.46 GiB |
| 2 | 32 KiB | 0.843 s | 42.118 s | 0.66 GiB |
| 3 | 128 KiB | 1.106 s | 36.562 s | 0.74 GiB |

Run 1 reached PackageManager and then restarted zygote. The runs shared the same
guest data, so the timed-out boot could have changed later runs' state. Host I/O
pressure also varied. These results do not establish a read-ahead speedup. The
original 128 KiB setting was restored.

A second comparison held the disposable guest's ext4 volume open with a
read-only mount in a separate Docker container across one restart. The guest
reused the same Pixel profile and data directory in all four runs.

| Run | Android boot complete |
|---|---:|
| Unmounted before start | 75.857 s |
| First boot with volume held open | 69.276 s |
| Restart with volume still held open | 32.322 s |
| Unmounted again before restart | 35.821 s |

The unmounted control also improved considerably by the last run, so this
sequence does not isolate the 3.5-second difference between the final two runs
from normal run-to-run variation. The Settings launch attempts yielded no valid
cold timings. The temporary mount was removed after the comparison.

On the same VPS, the loop setup phase was timed separately with four fresh
16 MiB backing files. The previous two-container setup took 4.756 and 3.976
seconds. Attaching the image and enabling direct I/O in the same helper
container took 1.835 and 1.917 seconds. All four devices reported direct I/O
enabled before being detached. This measures new loop attachments only.

The Pixel 7 guest was also tested with Android's Zygote process-pool flag set to
false, true, then false. The table gives the median request-to-process time
across three samples per app and condition.

| Flag | Settings | Reddit |
|---|---:|---:|
| False before | 111.5 ms | 114.1 ms |
| True | 159.8 ms | 96.7 ms |
| False after | 138.2 ms | 113.5 ms |

The property changed, but no pool processes were observed in the samples. This
does not establish a process-pool speedup. The original setting was restored.
After restoring it, the published runner measured 88.0 and 93.8 ms for
Settings, and 97.3 and 99.0 ms for Reddit. These are process-start samples.

## Files

- `redroid_identity.py` — the builder (list / preview / build / run)
- `arch_spoof.py` — the ARM `/proc` + container presentation layer
- `abi_framework.py` — per-app ABI and Java architecture hook in `framework.jar`
- `uname_spoof.py` — app-scoped bionic `uname()` patch for x86/x86_64 libc
- `gms_checkin.py` — first-boot GSF check-in trigger and retry service
- `sensor_metadata.py` — profile-aware sensor metadata, sensor selection, and live sample patching
- `block_rootfs.py` / `rootfs_pivot.c` — ext4 root image preparation and pre-init root switch
- `lpextract.py` — minimal `liblp` parser to extract a partition from a `super.img`
- `socs.json` — SoC → CPU core topology
- `profiles/` — native device profiles; also loads `mobile_fingerprints.json`
- `assets/` — the ported AOSP HAL binaries (sensors, vibrator) and the camera,
  fingerprint, GPS and NFC feature declarations

## Notes baked into the tooling

1. **Container MTU** — needs a 1400-MTU docker network, or Google-services HTTPS
   (device check-in) silently black-holes on a VPS.
2. **build.prop perms ≤ 0644** — init refuses to load a group/world-writable
   properties file, so edits otherwise vanish silently.
3. **File modes** — patched executables must keep `0755`, or an early-boot `exec`
   fails and graphics never come up.
