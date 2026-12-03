# redro — built-in device identity for redroid

Make a redroid container present as a specific real phone by **baking the
identity into the image** instead of injecting it at runtime. No Magisk, no
Zygisk, no PIF — the lie is the ground truth, so there is no runtime hook for an
app to catch being spoofed.

## Why this exists

Runtime spoofing (Magisk + PIF/Zygisk modules) is itself a detection surface and
is fragile in a container (redroid's bootless Magisk doesn't even load zygisk
modules reliably). This project moves every spoof down into the image / init
layer where it's invisible and deterministic.

## Usage

```sh
# list the device pool (native profiles, or a mobile_fingerprints.json)
python3 redroid_identity.py list
python3 redroid_identity.py list --from mobile_fingerprints.json --sdk 33

# preview exactly what props a profile sets
python3 redroid_identity.py preview pixel7_a13

# bake an image (identity across all 8 build.prop partitions + arch-spoof layer)
python3 redroid_identity.py build pixel7_a13 --tag redroid-id:p7

# FULL STEALTH build (all layers): identity + abi + HAL rename + display rename +
# GL renderer + ported Cuttlefish HALs (sensors/battery/GPS/NFC/lights)
python3 redroid_identity.py build pixel7_a13 --tag redroid-id:full \
    --abi-spoof --hal-rename --disp-rename --gl-spoof \
    --sensors --health --gnss --nfc --lights

# launch (adds locked-bootloader boot args + profile display; match --disp-rename)
python3 redroid_identity.py run pixel7_a13 --image redroid-id:full --port 5799 --disp-rename
```

Selection: profile `id`, model name, or `--random`. From a `--from` pool also by
list index.

## Layers (what gets spoofed, where)

| Layer | Spoof | Where |
|---|---|---|
| **Identity** | brand/model/device/fingerprint/build-id/patch/tags/type across **all 8** partitions (system, product, system_ext, 3×dlkm, vendor, odm) | `build.prop` rewrite + token scrub |
| **Boot state** | verifiedbootstate=green, bootloader locked, verity enforcing | `androidboot.*` launch args |
| **Hardening** | `ro.debuggable=0`, release-keys, user build, selinux | `build.prop` |
| **CPU (files)** | fake ARM `/proc/cpuinfo` (real SoC topology) + arm64 `/proc/version` | `arch_spoof.py` → init bind-mount service |
| **ABI** (`--abi-spoof`) | `arm64-v8a` fronted in every `cpu.abilist*` + `ro.product.cpu.abi`; native bridge on | `build.prop` (x86_64 kept as secondary — see wall below) |
| **HAL** (`--hal-rename`) | `ro.hardware`=board, gralloc/hwcomposer HAL renamed `redroid`→board | HAL `.so` copy + entrypoint |
| **Display** (`--disp-rename`) | `ro.boot.redroid_{width,height,dpi,gpu_mode,…}`→`display_*` = **0 `redroid` in getprop** | same-length byte patch of vendor bins + rc; run passes `androidboot.display_*` |
| **Container** | fake `/proc/cmdline` (phone-like), `/proc/bus/input/devices` (touchscreen), drop `overlay` from `/proc/filesystems`, remove `/.dockerenv`, fake battery sysfs | `arch_spoof.py` → init bind-mounts |
| **Identity (gen)** | `ro.serialno` / `ro.bootloader` / `ro.baseband` / `ro.bootmode` — from the fingerprint file, else **auto-gen'd unique per device** (never a shared constant) | `build.prop` + `androidboot.*` |
| **GL** (`--gl-spoof`) | `GL_RENDERER` SwiftShader → real GPU (e.g. Mali-G710), from `webgl_renderer`/chipset | byte patch of `vulkan.pastel.so` |
| **Sensors** (`--sensors`) | 0 → 6 sensors (accel/gyro/mag/light/pressure/temp) | ported Cuttlefish AIDL sensors HAL |
| **Battery** (`--health`) | `present:false` → real battery (level/temp/Li-ion) via BatteryManager | ported Cuttlefish health HAL |
| **GPS** (`--gnss`) | no provider → a GPS location provider | ported Cuttlefish GNSS HAL + its libs |
| **NFC** (`--nfc`) | no NFC → `FEATURE_NFC`/hce/hcef + NFC HAL (Pixel-class) | ported Cuttlefish NFC HAL + permission xml |
| **Lights** (`--lights`) | no lights HAL → notification LED/backlight HAL | ported Cuttlefish lights HAL |

### Coherence guard
`build` refuses a profile whose `sdk` ≠ the base image's sdk — the real OS API
level can't be hidden from the framework, so an A14 fingerprint on an A13 base is
rejected (use `--force` to override).

## ABI spoof (`--abi-spoof`) — what it does and the wall

Fronts `arm64-v8a` across every `*.cpu.abilist*` prop and sets the singular
`ro.product.cpu.abi=arm64-v8a`, so `Build.CPU_ABI` and `Build.SUPPORTED_ABIS[0]`
read **arm64-v8a**. Also flips the native bridge on
(`ro.dalvik.vm.native.bridge=libnb.so`, isa map arm64→x86_64) — the arm64 runtime
(`libndk_translation`, `system/lib64/arm64/`) is already staged in the base.

**Verified: this boots.** The trick is to KEEP `x86_64` present in `abilist64`
(`arm64-v8a,x86_64`). `app_process64` is a native x86 ELF, so the primary zygote
must have x86_64 to run as; making arm64 the *only* 64-bit abi is what killed
zygote in the first attempt, not fronting it.

### Why x86_64 can't leave the list (proven, not assumed)

A real Pixel reports `[arm64-v8a, armeabi-v7a, armeabi]` with no x86. We tried to
hide x86 two ways and both hit hard walls on the box:

1. **arm64-only in the real props** → `System zygote died`. `app_process64` is a
   native x86 ELF; the primary zygote must have x86_64 to run as.
2. **Framework `Build` override** — patched `android.os.Build` (via baksmali/smali)
   so `SUPPORTED_ABIS`/`CPU_ABI` read arm64-only *spoof* props (`ro.abispoof.*`)
   while the real props keep x86_64. The patch *works* (ART auto-recompiles the
   boot image from the patched jar), but arm64-only still died — this time in
   `PackageManagerService: Required services extension package is missing`.
   **`Build.SUPPORTED_ABIS` is load-bearing**: the framework uses it to decide which
   system packages are installable, so dropping x86_64 makes PMS reject the x86
   `ExtServices` package → fatal. With x86_64 kept in the list it boots — i.e. no
   gain over the prop layer. The override is a dead end and is not shipped.

**Conclusion:** on x86 the system genuinely *is* x86 and must advertise x86_64 to
manage its own packages. `--abi-spoof` (arm64 fronted, x86_64 kept as secondary) is
the ceiling for the baked-in approach. A *pure* arm64 surface needs per-app
injection (Zygisk — violates the no-tools design) or genuine ARM hardware.

Other residuals:
- **Bridge execution**: arm64 is reported but still executes x86 until the
  native-bridge linker-namespace exposure is fixed (`libnb.so` load at zygote init).
- A native blob can still detect x86 by instruction behavior / timing — unbeatable
  from userspace.

On an **ARM host** all of this is moot: arm64, ARM `/proc/cpuinfo`, ARM kernel and
no bridge are genuinely real, and this tooling makes everything above coherent.

## Two hard-won gotchas (baked into the tooling)

1. **Container MTU** — needs a 1400-MTU docker network or all HTTPS (GMS check-in,
   Play Integrity) silently black-holes on a VPS.
2. **build.prop perms ≤ 0644** — init refuses to load a group/world-writable
   properties file, so edits silently vanish.

## Files

- `redroid_identity.py` — the baker (list / preview / build / run)
- `arch_spoof.py` — fake-ARM `/proc` layer
- `socs.json` — SoC → CPU core topology
- `profiles/` — native device profiles; also loads `mobile_fingerprints.json`

## Roadmap

1. ✅ Phase 1 — baked identity, all partitions
2. ⏳ Phase 2 — ukeystore-style keystore2 attestation (DEVICE/STRONG)
3. ✅ Phase 3 — arch + container + HAL layer: abi fronted to ceiling, HAL
   `ro.hardware` rename, display-prop rename (0 getprop leaks), `/proc` +
   container spoof (cmdline/input/filesystems/dockerenv/battery-sysfs),
   auto-gen serial/bootloader/baseband, GL renderer (SwiftShader→real GPU),
   and ported Cuttlefish HALs: **sensors** (0→6), **battery** (health HAL),
   **GPS** (gnss HAL), **NFC**, **lights**. ⏳ remaining: camera HAL (needs an
   AOSP build box -- no portable binary exists), deep GL ids (LLVM/0xC0DE),
   `uname`/native-CPU + `/proc/mounts` (silicon/structural floor on x86)
