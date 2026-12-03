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
python3 redroid_identity.py build --from mobile_fingerprints.json --random

# launch (adds locked-bootloader boot args + profile display)
python3 redroid_identity.py run pixel7_a13 --image redroid-id:p7 --port 5799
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

Two residuals remain on x86:
- **`x86_64`/`x86` are still visible** in the reported lists (they can't leave the
  *real* props — the linker executes against them). A real Pixel reports
  `[arm64-v8a, armeabi-v7a, armeabi]` only. Hiding x86 needs the **framework `Build`
  override** (patch `android.os.Build` to read arm64-only *spoof* props while the
  real props keep x86_64 for the linker) — the next layer.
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
3. ⏳ Phase 3 — arch layer (uname seccomp, abi decoupling, HAL `ro.hardware` rename),
   sensor HAL, GPU strings, humanized input
