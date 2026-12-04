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

Everything is built into the image / init layer, so the profile is deterministic and
coherent across reboots — no runtime pieces to keep in sync, nothing to drift.

## Built for testing

This project is for QA teams, app developers and researchers who want to exercise
device-dependent code paths — build properties, ABI reports, sensor and camera input,
radio/NFC state — on their own apps and images, in a repeatable container. It's a
small, focused tool with a lot of care put into making simulated device profiles feel
real, and a long roadmap ahead of it.

## Usage

```sh
# list the device pool (native profiles, or a 155-device mobile_fingerprints.json pool)
python3 redroid_identity.py list
python3 redroid_identity.py list --from mobile_fingerprints.json --sdk 33

# preview exactly what a profile sets
python3 redroid_identity.py preview pixel7_a13

# build a basic image (identity across all 8 build.prop partitions + /proc layer)
python3 redroid_identity.py build pixel7_a13 --tag redroid-id:p7

# build a full device profile (all layers): identity + ABI + HAL rename + display +
# GL renderer + hardware services (sensors / battery / GPS / NFC / lights)
python3 redroid_identity.py build pixel7_a13 --tag redroid-id:full \
    --abi-spoof --hal-rename --disp-rename --gl-spoof \
    --sensors --health --gnss --nfc --lights

# launch (adds boot args + the profile's display)
python3 redroid_identity.py run pixel7_a13 --image redroid-id:full --port 5799 --disp-rename
```

Selection: profile `id`, model name, or `--random` for a fresh device every time.
From a `--from` pool also by list index. Each instance gets its own generated
phone-style serial, so parallel test containers stay fully independent — spin up a
whole fleet if you like.

## Layers (what each one simulates)

| Layer | Simulates | How |
|---|---|---|
| **Identity** | brand / model / device / fingerprint / build-id / patch / tags / type across **all 8** partitions (system, product, system_ext, 3×dlkm, vendor, odm) | `build.prop` rewrite + token normalisation |
| **Boot state** | verifiedbootstate=green, bootloader locked, verity enforcing | `androidboot.*` launch args |
| **Build posture** | `ro.debuggable=0`, release-keys, user build, selinux enforcing | `build.prop` |
| **CPU report** | ARM `/proc/cpuinfo` (real SoC core topology) + arm64 `/proc/version` | init bind-mount service |
| **ABI** (`--abi-spoof`) | `arm64-v8a` fronted in every `cpu.abilist*` + `ro.product.cpu.abi` (so `Build.CPU_ABI` / `SUPPORTED_ABIS[0]` = arm64-v8a); native bridge enabled so arm64 code runs | `build.prop` |
| **HAL** (`--hal-rename`) | `ro.hardware` = the device board; gralloc / hwcomposer HAL named after the board | HAL `.so` copy + entrypoint |
| **Display** (`--disp-rename`) | board-neutral `ro.boot.display_*` props; no residual container identifiers in `getprop` | same-length byte patch of vendor binaries + rc |
| **Container** | phone-like `/proc/cmdline`, touchscreen in `/proc/bus/input/devices`, clean `/proc/filesystems`, battery sysfs | init bind-mounts |
| **Serial / radio** | `ro.serialno` / `ro.bootloader` / `ro.baseband` / `ro.bootmode` — from the fingerprint file, else auto-generated **unique per device** | `build.prop` + `androidboot.*` |
| **GL** (`--gl-spoof`) | `GL_RENDERER` = the device GPU (e.g. Mali-G710), from `webgl_renderer` / chipset | byte patch of `vulkan.pastel.so` |
| **Sensors** (`--sensors`) | 6 sensors: accel / gyro / mag / light / pressure / temp | AOSP AIDL sensors HAL |
| **Battery** (`--health`) | a real battery via BatteryManager (level / temp / Li-ion) | AOSP health HAL |
| **GPS** (`--gnss`) | a GPS location provider | AIDL GNSS HAL + its libs |
| **NFC** (`--nfc`) | `FEATURE_NFC` / hce / hcef + NFC HAL (Pixel-class) | NFC HAL + permission xml |
| **Lights** (`--lights`) | notification LED / backlight HAL | lights HAL |

The ported HALs are standard AOSP reference implementations extracted from a public
AOSP image with `lpextract.py` (a small, self-contained `liblp` parser included here).

### Coherence guard
`build` refuses a profile whose `sdk` ≠ the base image's sdk — the real OS API level
is visible to the framework, so an A14 profile on an A13 base is rejected
(`--force` to override). This keeps test results from mixing API levels.

## ABI detail (`--abi-spoof`)

Fronts `arm64-v8a` across every `*.cpu.abilist*` prop and sets `ro.product.cpu.abi=
arm64-v8a`, so `Build.CPU_ABI` and `Build.SUPPORTED_ABIS[0]` report **arm64-v8a**,
and enables the native bridge (`libndk_translation`, already staged in the base) so
arm64 code runs. `x86_64` stays present in `abilist64` because the package manager
reads `Build.SUPPORTED_ABIS` to decide which system packages install — so this layer
reports arm64 first while keeping the system fully bootable. Reporting a *pure*
arm64 list (no x86_64 at all) requires the per-process ABI-decoupling item below: the
package manager keeps x86_64 for installs while app-visible APIs return an arm64-only
list.

## Roadmap

Already built: identity (all partitions), boot state, CPU report, ABI, HAL rename,
display, container surfaces, serial/radio, GL renderer, and the sensors / battery /
GPS / NFC / lights hardware services.

The next stretch is making every remaining surface read as a real phone — each item
achievable in software on the same x86 container, no special hardware needed:

- [ ] **Camera input** — a working camera through a v4l2-backed external-camera HAL
  fed by a test video source (`v4l2loopback` + a looping clip), or built from AOSP,
  so camera-dependent app flows run without a physical camera.
- [ ] **App-visible arm64-only ABI list** — return `[arm64-v8a, armeabi-v7a, armeabi]`
  to app-facing `Build` APIs with no x86 entry, via a per-process ABI-decoupling layer
  that leaves the package manager's install ABI unchanged.
- [ ] **uname() / os.arch** — report arm64 to native code via a seccomp-notify
  supervisor that rewrites the `uname` result, or a small bionic patch, for testing
  native libraries that branch on architecture.
- [ ] **/proc/mounts** — present a phone-like mount table by running on a
  block-device-backed (non-overlay) rootfs image, or adding a per-process mount
  namespace, for apps that read mount state.
- [ ] **GL identity finish** — patch the remaining Vulkan device-id and vendor fields
  in `vulkan.pastel.so` and report GL ES 3.2.
- [ ] **Sensor metadata** — per-chip vendor / model strings and live-varying values
  (currently a generic reference set) for sensor-driven test scenarios.
- [ ] **Automatic device check-in** — bake an init service that completes Google
  device check-in on first boot so GMS-dependent test apps initialize normally.

## Files

- `redroid_identity.py` — the builder (list / preview / build / run)
- `arch_spoof.py` — the ARM `/proc` + container presentation layer
- `lpextract.py` — minimal `liblp` parser to extract a partition from a `super.img`
- `socs.json` — SoC → CPU core topology
- `profiles/` — native device profiles; also loads `mobile_fingerprints.json`
- `assets/` — the ported AOSP HAL binaries (sensors / health / gnss / nfc / lights)

## Notes baked into the tooling

1. **Container MTU** — needs a 1400-MTU docker network, or Google-services HTTPS
   (device check-in) silently black-holes on a VPS.
2. **build.prop perms ≤ 0644** — init refuses to load a group/world-writable
   properties file, so edits otherwise vanish silently.
3. **File modes** — patched executables must keep `0755`, or an early-boot `exec`
   fails and graphics never come up.