# redro — build-time device profiles for redroid

`redro` is an educational tool for Android app developers, QA engineers and
researchers. It configures a [redroid](https://github.com/remote-android/redroid-doc)
container to present a specific, coherent **real-device profile** — a chosen phone
model's build properties, display, CPU report, hardware services and sensors — by
building that profile into the image at build time.

Use it to:

- test how an app behaves across different device models and hardware feature sets,
- study how Android exposes device identity (build.prop across all partitions,
  `/proc`, VINTF/HAL services, sensors, battery, GPS, NFC),
- run a container that reports a consistent device profile instead of redroid's
  generic defaults.

Everything is built into the image / init layer, so the container simply *is* that
profile from first boot — deterministic and coherent across reboots, with no runtime
pieces to keep in sync.

## Usage

```sh
# list the device pool (native profiles, or a mobile_fingerprints.json)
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

Selection: profile `id`, model name, or `--random`. From a `--from` pool also by
list index.

## Layers (what each one emulates)

| Layer | Emulates | How |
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
(`--force` to override).

## ABI detail (`--abi-spoof`)

Fronts `arm64-v8a` across every `*.cpu.abilist*` prop and sets `ro.product.cpu.abi=
arm64-v8a`, so `Build.CPU_ABI` and `Build.SUPPORTED_ABIS[0]` report **arm64-v8a**,
and enables the native bridge (`libndk_translation`, already staged in the base) so
arm64 code runs. `x86_64` stays present in `abilist64` because the package manager
reads `Build.SUPPORTED_ABIS` to decide which system packages install — so this layer
reports arm64 first while keeping the system fully bootable. Reporting a *pure*
arm64 list (no x86_64 at all) is the per-process ABI-decoupling item on the roadmap
below — doable in software.

## Roadmap to a 100% real-device profile

Already built: identity (all partitions), boot state, CPU report, ABI, HAL rename,
display, container surfaces, serial/radio, GL renderer, and the sensors / battery /
GPS / NFC / lights hardware services.

Remaining items to make the profile indistinguishable from the real device — each
achievable in software, on the same x86 container, no special hardware needed:

- [ ] **Camera** — add a working camera through a v4l2-backed external-camera HAL fed
  by a loopback video source (`v4l2loopback` + a looping clip), or build the camera
  provider from AOSP.
- [ ] **Pure arm64 ABI report** — report `[arm64-v8a, armeabi-v7a, armeabi]` with no
  x86 by adding a per-process ABI-decoupling layer: the package manager keeps x86_64
  for installs while apps read an arm64-only list (framework `Build` + an app-scoped
  property view).
- [ ] **uname() / os.arch** — report arm64 to native code via a seccomp-notify
  supervisor that rewrites the `uname` syscall result, or a small bionic patch.
- [ ] **/proc/mounts** — present a phone-like mount table by running on a
  block-device-backed (non-overlay) rootfs image, or adding a per-process mount
  namespace.
- [ ] **GL identity finish** — patch the remaining Vulkan device-id and vendor fields
  in `vulkan.pastel.so` and report GL ES 3.2.
- [ ] **Sensor metadata** — real per-chip vendor / model strings and live-varying
  values (currently a generic reference set).
- [ ] **Auto device check-in** — bake an init service that completes Google device
  check-in automatically on first boot.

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
