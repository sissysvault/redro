#!/usr/bin/env python3
"""
redroid_identity.py  --  build a coherent real-device identity into a redroid
image across EVERY build.prop partition.  The identity is part of the image.

Covers all 8 build.prop files redroid ships (system, product, system_ext,
system_dlkm, vendor, odm, odm_dlkm, vendor_dlkm), sets each partition's
identity keys + the legacy/global keys, and scrubs any residual redroid
identity tokens from stray values (flavor, description, bootimage fp, ...).

It deliberately does NOT touch HAL/boot plumbing (ro.hardware=redroid,
ro.hardware.gralloc, ro.boot.redroid_*): those are load-bearing for graphics /
display and renaming them requires rebuilding redroid's HALs -> that's Phase 3.
`build` reports exactly which non-identity leaks remain.

Profiles: native JSON in ./profiles, OR a mobile_fingerprints.json pool
(--from file.json), selected by --name / --id / --index / --random.

Subcommands:
  list   [--from FILE] [--sdk N]
  preview <sel> [--from FILE]
  build   <sel> [--from FILE] [--base IMG] [--tag T] [--force]
  base    [--sdk N] [--base IMG] [--tag T]      one image; profiles are applied by run
  run     <sel> [--from FILE] [--image IMG] [--port P] [--name N] [--network NET]
"""
import argparse, json, os, re, subprocess, sys, random, tempfile, datetime, io, tarfile, struct, shutil
from pathlib import Path

import arch_spoof
import abi_framework
import audio_profile
import uname_spoof
import touch_profile
import tts_profile
import fp_profile
import attest_cert
import attest_rot
import gms_checkin
import gapps
import gles_profile
import gpu_host
import camera_host
import proxy_host
import boot_speed
import health_profile
import sensor_metadata
import block_rootfs
from camera_profile import camera_ids_for_profile
from display_profile import refresh_rate_bits
import memory_profile
import drm_profile
import seed_identity
import native_bridge as nbridge
import runtime_profile
import network_profile
from memory_profile import ram_mib

HERE = os.path.dirname(os.path.abspath(__file__))
PROFILE_DIR = os.path.join(HERE, "profiles")
SOCS = os.path.join(HERE, "socs.json")
SOC_IDENTITY = os.path.join(HERE, "soc_identity.json")
DISPLAY_PREFIX_LABEL = "io.redro.display-arg-prefix"
BASE_LABEL = "io.redro.base-sdk"   # a profile-independent base; profiles apply at launch
ANDROID_11_BOOT_IMAGE = "/apex/com.android.art/javalib/boot.art"
HIDE_ROOT_RC = "system/etc/init/zz_redro_hide_root.rc"
# The compositor renders at DEFAULT_RENDER_FPS unless a profile sets render_fps. Apps
# always see a phone refresh rate: the profile's refresh_hz, else DEFAULT_REFRESH_HZ,
# so the render rate never reaches the Display APIs.
DEFAULT_RENDER_FPS = 30
DEFAULT_REFRESH_HZ = 60
NATIVE_BRIDGE_PROP = "ro.dalvik.vm.native.bridge"
ZYGOTE_RCS = [f"system/etc/init/hw/init.zygote{v}.rc" for v in ("32", "64", "64_32", "32_64")]
PROPERTY_CONTEXTS = "system/etc/selinux/plat_property_contexts"
# Properties only system services need. They move to a property area that app
# UIDs cannot open, so apps see them as unset.
SYSTEM_ONLY_CONTEXT = "u:object_r:dalvik_isa_prop:s0"
SYSTEM_ONLY_PROPS = ("ro.dalvik.vm.isa.arm", "ro.enable.native.bridge.exec")
SYSTEM_ONLY_RC = "system/etc/init/zz_redro_system_props.rc"

# Published redroid releases by Android SDK. Android 12L (32) needs a custom base.
REDROID_RELEASES = {
    "27": "8.1.0",
    "28": "9.0.0",
    "29": "10.0.0",
    "30": "11.0.0",
    "31": "12.0.0",
    "33": "13.0.0",
    "34": "14.0.0",
    "35": "15.0.0",
    "36": "16.0.0",
}

# every build.prop redroid ships -> the partition it owns
PROP_FILES = {
    "system/build.prop": "system",
    "system/product/etc/build.prop": "product",
    "system/system_ext/etc/build.prop": "system_ext",
    "system/system_dlkm/etc/build.prop": "system_dlkm",
    "vendor/build.prop": "vendor",
    "vendor/odm/etc/build.prop": "odm",
    "vendor/odm_dlkm/etc/build.prop": "odm_dlkm",
    "vendor/vendor_dlkm/etc/build.prop": "vendor_dlkm",
}
REQUIRED = ["brand","manufacturer","device","model","product","release","sdk",
            "build_id","incremental","type","tags","security_patch","first_api_level"]

# ---------------- profile loading ----------------
def _parse_fp(fp):
    m = re.match(r"([^/]+)/([^/]+)/([^:]+):([^/]+)/([^/]+)/([^:]+):([^/]+)/(.+)", fp.strip())
    if not m:
        return None
    k = ["brand","product","device","release","build_id","incremental","type","tags"]
    return dict(zip(k, m.groups()))

def _from_mfp(e):
    """adapt a mobile_fingerprints.json entry to the internal atom set."""
    fp = e.get("build_fingerprint", "").strip()
    pf = _parse_fp(fp) or {}
    sdk = str(e.get("sdk_version", pf.get("sdk", "")))
    p = {
        "id": re.sub(r"[^a-z0-9]+", "_", e["name"].lower()).strip("_"),
        "marketname": e["name"],
        "brand": e.get("brand", pf.get("brand", "")),
        "manufacturer": e.get("manufacturer", e.get("brand", "")),
        "device": e.get("device", pf.get("device", "")),
        "model": e.get("model", ""),
        "product": e.get("product", pf.get("product", "")),
        "release": str(e.get("android_version", pf.get("release", ""))),
        "sdk": sdk,
        "build_id": e.get("build_id", pf.get("build_id", "")),
        "incremental": pf.get("incremental", ""),
        "type": pf.get("type", "user"),
        "tags": pf.get("tags", "release-keys"),
        "security_patch": e.get("security_patch", ""),
        "first_api_level": str(e.get("first_api_level", sdk)),   # mfp lacks it -> assume launch==current
        "board": e.get("device", pf.get("device", "")),
        "platform": e.get("chipset", ""),
        # extra layers (used by run / later phases)
        "width": e.get("screen_width"), "height": e.get("screen_height"),
        "dpi": e.get("density_dpi"), "cores": e.get("hardware_concurrency"),
        "touch_points": e.get("max_touch_points"),
        "memory": e.get("device_memory"), "webgl_vendor": e.get("webgl_vendor"),
        "webgl_renderer": e.get("webgl_renderer"), "chipset": e.get("chipset"),
        "gpu_vendor_id": e.get("gpu_vendor_id"), "gpu_device_id": e.get("gpu_device_id"),
        "opengles_version": e.get("opengles_version"),
    }
    if pf:
        p["build_fingerprint"] = fp
    for key in ("sensor_metadata", "sensors_disabled", "refresh_hz", "supported_refresh_hz", "render_fps",
                "battery_mah", "camera_ids", "storage_gb", "ram_mb"):
        if key in e:
            p[key] = e[key]
    return p

def load_pool(from_file):
    if from_file:
        with open(from_file) as source:
            data = json.load(source)
        return [_from_mfp(e) for e in data]
    pool = []
    for f in sorted(os.listdir(PROFILE_DIR)):
        if f.endswith(".json"):
            with open(os.path.join(PROFILE_DIR, f)) as source:
                pool.append(json.load(source))
    return pool

def select(pool, a):
    if getattr(a, "random", False):
        return random.choice(pool)
    sel = a.profile
    if sel is None:
        return None
    if sel.isdigit():
        return pool[int(sel)]
    for p in pool:
        if p.get("id") == sel or p.get("marketname", "").lower() == sel.lower() \
           or p.get("model", "").lower() == sel.lower():
            return p
    # fuzzy
    for p in pool:
        if sel.lower() in p.get("marketname", "").lower():
            return p
    sys.exit(f"no profile matching '{sel}' in pool")

def valid_refresh_rate(rate):
    return type(rate) in (int, float) and 1 <= rate <= 240


def validate(p):
    missing = [k for k in REQUIRED if not p.get(k)]
    if missing:
        sys.exit(f"profile {p.get('id')} missing/empty: {missing}")
    capacity = p.get("battery_mah")
    if capacity is not None and (type(capacity) is not int or not 101 <= capacity <= 99_999):
        sys.exit("profile battery_mah must be an integer between 101 and 99999")
    storage_gb = p.get("storage_gb")
    if storage_gb is not None and (type(storage_gb) is not int or not 1 <= storage_gb <= 4096):
        sys.exit("profile storage_gb must be an integer between 1 and 4096")
    profile_ram = p.get("ram_mb")
    if profile_ram is not None and (type(profile_ram) is not int or not 256 <= profile_ram <= 262_144):
        sys.exit("profile ram_mb must be an integer between 256 and 262144")
    rate = p.get("refresh_hz")
    if rate is not None and not valid_refresh_rate(rate):
        sys.exit("profile refresh_hz must be a number between 1 and 240")
    render_fps = p.get("render_fps")
    if render_fps is not None and (type(render_fps) is not int or not 1 <= render_fps <= 240):
        sys.exit("profile render_fps must be an integer between 1 and 240")
    rates = p.get("supported_refresh_hz")
    if rates is not None:
        if (not isinstance(rates, list) or not 1 <= len(rates) <= 16
                or any(not valid_refresh_rate(item) for item in rates)):
            sys.exit("profile supported_refresh_hz must contain 1 to 16 rates between 1 and 240")
        represented_rates = {refresh_rate_bits(item) for item in rates}
        if len(represented_rates) != len(rates):
            sys.exit("profile supported_refresh_hz must contain distinct rates at Android float precision")
        if rate is None or refresh_rate_bits(rate) not in represented_rates:
            sys.exit("profile supported_refresh_hz must include the active refresh_hz")
    camera_ids = p.get("camera_ids")
    if camera_ids is not None:
        if (not isinstance(camera_ids, list) or not 1 <= len(camera_ids) <= 16
                or any(not isinstance(i, str) or not re.fullmatch(r"[0-9]{1,4}", i)
                       for i in camera_ids)
                or len(set(camera_ids)) != len(camera_ids)):
            sys.exit("profile camera_ids must contain 1 to 16 distinct numeric strings")

# ---------------- identity computation ----------------
def fingerprint_from_fields(p):
    return (f"{p['brand']}/{p['product']}/{p['device']}:{p['release']}/"
            f"{p['build_id']}/{p['incremental']}:{p['type']}/{p['tags']}")


def fingerprint(p):
    return p.get("build_fingerprint") or fingerprint_from_fields(p)


def flavor(p):      return f"{p['product']}-{p['type']}"
def description(p): return f"{p['product']}-{p['type']} {p['release']} {p['build_id']} {p['incremental']} {p['tags']}"
def build_date(p):
    try: d = datetime.datetime.strptime(p["security_patch"], "%Y-%m-%d")
    except Exception: d = datetime.datetime(2023, 8, 5)
    return d.strftime("%a %b %-d %H:%M:%S UTC %Y"), str(int(d.timestamp()))

def identity_keys(path, part, p):
    fp = fingerprint(p); bdate, butc = build_date(p)
    d = {
        f"ro.product.{part}.brand": p["brand"],
        f"ro.product.{part}.device": p["device"],
        f"ro.product.{part}.manufacturer": p["manufacturer"],
        f"ro.product.{part}.model": p["model"],
        f"ro.product.{part}.name": p["product"],
        f"ro.product.{part}.marketname": p.get("marketname", p["model"]),
        f"ro.{part}.build.fingerprint": fp,
        f"ro.{part}.build.id": p["build_id"],
        f"ro.{part}.build.tags": p["tags"],
        f"ro.{part}.build.type": p["type"],
        f"ro.{part}.build.flavor": flavor(p),
        f"ro.{part}.build.version.release": p["release"],
        f"ro.{part}.build.version.release_or_codename": p["release"],
        f"ro.{part}.build.version.sdk": p["sdk"],
        f"ro.{part}.build.version.incremental": p["incremental"],
        f"ro.{part}.build.version.security_patch": p["security_patch"],
        f"ro.{part}.build.date": bdate, f"ro.{part}.build.date.utc": butc,
        f"ro.{part}.build.description": description(p),
    }
    if path == "system/build.prop":
        d.update({
            "ro.build.id": p["build_id"], "ro.build.display.id": p["build_id"],
            "ro.build.version.incremental": p["incremental"],
            "ro.build.version.release": p["release"],
            "ro.build.version.release_or_codename": p["release"],
            "ro.build.version.sdk": p["sdk"],
            "ro.build.version.security_patch": p["security_patch"],
            "ro.build.type": p["type"], "ro.build.tags": p["tags"],
            "ro.build.flavor": flavor(p), "ro.build.description": description(p),
            "ro.build.fingerprint": fp, "ro.build.date": bdate, "ro.build.date.utc": butc,
            "ro.build.product": p["device"], "ro.build.user": "android-build",
            "ro.build.host": "abfarm", "ro.product.model": p["model"],
            "ro.product.brand": p["brand"], "ro.product.name": p["product"],
            "ro.product.device": p["device"], "ro.product.manufacturer": p["manufacturer"],
            "ro.product.board": p.get("board", p["device"]),
            "ro.bootimage.build.fingerprint": fp,
        })
        d.update(brand_build_keys(p))
        # NOTE: do NOT bake ro.sf.lcd_density here. Setting it first-stage (build.prop,
        # before surfaceflinger) makes SurfaceFlinger SIGABRT in chooseEglConfig under
        # guest/angle EGL (bisected). The vendor rc maps ro.boot.display_dpi ->
        # ro.sf.lcd_density at early-init, which boots cleanly.
    if path == "vendor/build.prop":
        d.update({
            "ro.product.first_api_level": p["first_api_level"],
            "ro.board.first_api_level": p["first_api_level"],
            "ro.vendor.build.security_patch": p["security_patch"],
            "ro.bootimage.build.fingerprint": fp,
            # ro.serialno is left to init, which copies androidboot.serialno (unique per
            # container, see cmd_run) unless a build.prop has already set it.
            "ro.bootmode": "normal",
            # telephony reads gsm.version.baseband from build.prop; ro.baseband and
            # ro.bootloader are init-derived from ro.boot.* at first stage (default
            # "unknown"), so they're injected via androidboot.* in cmd_run instead.
            "gsm.version.baseband": p["baseband"],
        })
        d.update(soc_keys(p))
    return d

import hashlib

def soc_identity(chipset, table=None):
    """Look up a catalog chipset name, ignoring vendor prefixes and variant suffixes."""
    if table is None:
        with open(SOC_IDENTITY) as f:
            table = json.load(f)
    name = re.sub(r"^(Qualcomm|MediaTek|Samsung|Google|Unisoc)\s+", "", (chipset or "").strip())
    name = re.sub(r"\s+[45]G$", "", name)
    while name:
        if name in table and not name.startswith("_"):
            return table[name]
        shorter = re.sub(r"[\s-]+[^\s-]+$", "", name)  # "8100-Max" -> "8100", "G99 Ultimate" -> "G99"
        if shorter == name:
            break
        name = shorter
    return None

def soc_keys(p):
    """Vendor SoC properties; Android 12 introduced ro.soc.*, older releases set only the platform."""
    soc = soc_identity(p.get("chipset"))
    if soc is None:
        return {}
    keys = {"ro.board.platform": soc.get("platform_by_brand", {}).get(p["brand"].lower(), soc["platform"])}
    if int(p["sdk"]) >= 31 and soc.get("model"):
        keys.update({"ro.soc.manufacturer": soc["manufacturer"], "ro.soc.model": soc["model"]})
    return keys

def android_letter(p):
    """Dessert letter that OEM version strings use: R = Android 11 ... V = Android 15."""
    return {"30": "R", "31": "S", "32": "S", "33": "T", "34": "U", "35": "V"}.get(p["sdk"], "U")

def build_stamp(p):
    """yymmdd of the build: from an incremental that starts with one, else the build date."""
    m = re.match(r"(\d{6})", p["incremental"])
    if m and 1 <= int(m[1][2:4]) <= 12:
        return m[1]
    return datetime.datetime.fromtimestamp(int(build_date(p)[1]), datetime.timezone.utc).strftime("%y%m%d")

def brand_build_keys(p):
    """ro.build.user/host/display.id in the format each brand's stock firmware uses.

    Formats follow stock build.prop dumps. Brands without a recent stock sample keep
    the AOSP defaults set in identity_keys."""
    brand = p["brand"].lower()
    h = int(_h(p, "build-host"), 16)
    if brand == "samsung":
        return {"ro.build.user": "dpi", "ro.build.host": f"21DK{h % 0x10000:04X}",
                "ro.build.display.id": f"{p['build_id']}.{p['incremental']}"}
    if brand == "google":
        return {"ro.build.user": "android-build",
                "ro.build.host": f"abfarm-release-rbe-64-2004-{h % 10000:04d}"}
    if brand in ("xiaomi", "redmi", "poco"):
        return {"ro.build.user": "builder",
                "ro.build.host": f"m1-xm-ota-bd{h % 400 + 1:03d}.bj.idc.xiaomi.com"}
    if brand in ("vivo", "iqoo"):
        return {"ro.build.user": "compiler", "ro.build.host": f"compiler{h % 10000:04d}"}
    if brand == "motorola":
        suffix = "".join("abcdefghijklmnopqrstuvwxyz0123456789"[(h >> (5 * i)) % 36] for i in range(6))
        return {"ro.build.user": "hudsongc",
                "ro.build.host": f"gcbuilds-e2-32-128-def-{h % 900 + 100}-{suffix}"}
    if brand == "sony":
        return {"ro.build.user": "hudsonslave",
                "ro.build.host": f"ip-10-{h % 256}-{(h >> 8) % 256}-{(h >> 16) % 256}"}
    if brand in ("infinix", "tecno"):
        # Stock: INFINIX-S-64-220908V443 and CD6-H6211HJO-Q-OP-210322V292.
        letter, stamp = android_letter(p), build_stamp(p)
        serial = f"V{h % 900 + 100}"
        if brand == "infinix":
            display = f"INFINIX-{letter}-64-{stamp}{serial}"
        else:
            project = "".join("ABCDEFGHIJKLMNOPQRSTUVWXYZ"[(h >> (5 * i)) % 26] for i in range(3))
            code = fingerprint(p).split("/")[2].split(":")[0]   # TECNO/CL8/CL8:14/... -> CL8
            display = f"{code}-H{(h >> 20) % 9000 + 1000}{project}-{letter}-OP-{stamp}{serial}"
        return {"ro.build.user": "buildsrv-ci", "ro.build.host": f"buildsrv-{h % 900 + 10}",
                "ro.build.display.id": display}
    if brand == "nokia":
        return {"ro.build.user": "jenkins", "ro.build.host": f"{h % (1 << 48):012x}"}
    if brand == "nothing":
        # Stock: U2.6-240705-1617 = Android letter + Nothing OS version, then the
        # yymmddhhmm build stamp that the incremental also carries.
        stamp = p["incremental"] if re.fullmatch(r"\d{10}", p["incremental"]) else build_stamp(p) + f"{h % 2400:04d}"
        version = {"33": "T2.0", "34": "U2.6" if stamp[:4] >= "2407" else "U2.5", "35": "V3.0"}.get(p["sdk"], "U2.6")
        return {"ro.build.user": "nothing", "ro.build.host": f"NTSV-J8{h % 10000:04d}MR",
                "ro.build.display.id": f"{version}-{stamp[:6]}-{stamp[6:10]}"}
    if brand == "oneplus":
        return {"ro.build.user": "root",
                "ro.build.host": f"dg02-pool{h % 8 + 1:02d}-kvm{(h >> 8) % 400 + 1}"}
    if brand == "oppo":
        return {"ro.build.user": "root", "ro.build.host": f"CP-ubuntu-{h % 300 + 1}"}
    if brand == "realme":
        return {"ro.build.user": "root", "ro.build.host": f"ubuntu-{h % 20 + 1}-{(h >> 8) % 256}"}
    if brand == "honor":
        pod = f"{h % 10**22:022d}-{(h >> 80) % 16**9:09x}-"
        pod += "".join("abcdefghijklmnopqrstuvwxyz0123456789"[(h >> (5 * i)) % 36] for i in range(5))
        return {"ro.build.user": "test", "ro.build.host": f"cn-snxy1c-{pod}"}
    if brand in ("nubia", "zte"):
        return {"ro.build.user": "zte", "ro.build.host": f"scl-sh-baremetal-{h % 40 + 1}"}
    if brand == "asus":
        return {"ro.build.user": "builder2021", "ro.build.host": "builder2021-RS720-E9-RS8-G"}
    return {}

def _h(p, salt):
    # Keep generated identifiers stable when a catalog fingerprint differs from its fields.
    return hashlib.sha1((salt + fingerprint_from_fields(p)).encode()).hexdigest()

def gen_serial(p, instance=""):
    """Stable, plausible phone-style serial from the fingerprint and the container name,
    so containers of one profile do not share a serial (or IDs derived from it)."""
    alnum = "0123456789ACDEFGHJKLMNPRTUVWXY"
    n = int(_h(p, instance)[:16], 16); s = ""
    for _ in range(12):
        s += alnum[n % len(alnum)]; n //= len(alnum)
    return s

def identity_of(a):
    """The Identity resolver for this invocation: --identity overrides pin exact
    per-instance IDs, any omitted field falls back to --seed derivation. The
    --identity file is parsed once and cached back onto `a`."""
    overrides = a.__dict__.get("identity")
    if isinstance(overrides, str):
        try:
            overrides = seed_identity.load_identity(overrides)
        except (OSError, ValueError) as e:
            sys.exit(f"--identity: {e}")
        a.identity = overrides
    return seed_identity.Identity(a.__dict__.get("seed"), overrides or {})


def apply_seed(a, p):
    """Pin per-instance identifiers: an --identity override when given, else a
    --seed derivation (reproducible, collision-free). The serial cascades into the
    patched Widevine deviceUniqueId and the GAID stub unless those are pinned too."""
    serial = identity_of(a).serialno()
    if serial:
        p["serialno"] = serial

def apply_network(a, p, instance):
    """--connectivity: pick the SIM carrier for the egress IP's country (or --country)
    and the Wi-Fi identity; --seed, else the profile and instance, makes them repeat."""
    if not getattr(a, "connectivity", False):
        return
    country = a.country
    if not country:
        try:
            country = network_profile.detect_country(getattr(a, "network", None))
        except Exception as e:
            sys.exit(f"--connectivity: could not find the egress IP's country ({e}). Pass --country.")
    seed = a.__dict__.get("seed") or f"{p.get('id', '')}:{instance}"
    try:
        p["network"] = network_profile.values(seed, country)
    except ValueError as e:
        sys.exit(f"--connectivity: {e}. Pass --country with one of them.")
    mac_wlan0 = identity_of(a).pinned("mac_wlan0")
    if mac_wlan0:
        p["network"]["mac"] = mac_wlan0
    v = p["network"]
    print(f"[*] network : {v['operator_name']} ({v['operator_numeric']}, {v['country']}), "
          f"Wi-Fi {v['ssid']} {v['frequency']} MHz {v['rssi']} dBm")

SEED_SCRIPT = "system/bin/redro_seed_ids.sh"
SEED_RC = "system/etc/init/zz_redro_seed.rc"
SSAID_SCRIPT = "system/bin/redro_ssaid.sh"
SSAID_RC = "system/etc/init/zz_redro_ssaid.rc"


def ssaid_seed_files(userkey):
    """Seed the per-user SSAID key before SettingsProvider initializes, so every
    app's Settings.Secure.ANDROID_ID -- the app-visible ANDROID_ID on Android 8+,
    which is NOT the legacy global secure setting -- derives from this key. Written
    at post-fs-data (root, before system_server) into /data with system ownership
    and the correct SELinux label, so SettingsProvider reads the key, not a random one."""
    xml = seed_identity.ssaid_xml(userkey)
    script = ("#!/system/bin/sh\n"
              "D=/data/system/users/0\n"
              '/system/bin/mkdir -p "$D" 2>/dev/null\n'
              f'cat > "$D/settings_ssaid.xml" <<\'REDRO_SSAID_EOF\'\n{xml}REDRO_SSAID_EOF\n'
              '/system/bin/chown 1000:1000 /data/system/users "$D" "$D/settings_ssaid.xml" 2>/dev/null\n'
              '/system/bin/chmod 0600 "$D/settings_ssaid.xml" 2>/dev/null\n'
              '/system/bin/restorecon -R /data/system/users 2>/dev/null\n')
    rc = ("on post-fs-data\n"
          f"    exec_background - root root -- /{SSAID_SCRIPT}\n")
    return script, rc


def seed_boot_files(ident):
    """A boot-completed setter for identifiers that only exist once the frameworks
    are up. ANDROID_ID is a plain secure setting on these bases (not the SSAID
    key), writable with `settings put`; init runs the script once boot completes.
    Each value is pinned via --identity or derived from --seed; a line is emitted
    only for the values that are available. Both files are root-only so apps cannot
    read the value or see that it was injected. Returns (None, None) if nothing to set."""
    aid = ident.android_id()
    mac = ident.mac_address("eth0")
    gaid = ident.pinned("gaid")
    cmds = []
    if aid:
        cmds.append('/system/bin/settings put secure android_id "$1"')
    if mac:
        cmds.append('/system/bin/ip link set eth0 address "$2" 2>/dev/null')
    if gaid:
        # A pinned GAID goes into the GMS stub's own files dir (owned by its uid,
        # 0400) -- the app-UID stub can read it but no other app can, and it is no
        # app-visible prop. The stub prefers this file over its serial derivation.
        cmds += ['G=/data/data/com.google.android.gms',
                 '/system/bin/mkdir -p "$G/files" 2>/dev/null',
                 'echo "$3" > "$G/files/redro_gaid" 2>/dev/null',
                 'U=$(/system/bin/stat -c %u "$G" 2>/dev/null)',
                 '[ -n "$U" ] && /system/bin/chown "$U:$U" "$G/files" "$G/files/redro_gaid" 2>/dev/null',
                 '/system/bin/chmod 0400 "$G/files/redro_gaid" 2>/dev/null']
    if not cmds:
        return None, None
    # $1 = ANDROID_ID, $2 = eth0 MAC, $3 = pinned GAID; a block present only if set.
    script = "#!/system/bin/sh\n" + "\n".join(cmds) + "\n"
    rc = ("on property:sys.boot_completed=1\n"
          f'    exec_background - root shell -- /{SEED_SCRIPT} "{aid or ""}" "{mac or ""}" "{gaid or ""}"\n')
    return script, rc


NETMON_SCRIPT = "system/bin/redro_netmon_ua.sh"
NETMON_RC = "system/etc/init/zz_redro_netmon.rc"


def captive_portal_ua(p):
    """A phone User-Agent for Android's NetworkMonitor connectivity check. The AOSP
    default is built in system_server from the real host (Linux x86_64), leaking the
    x86 arch to the connectivity-check endpoints -- a network-level tell our app-scoped
    ABI spoof does not reach. Override it so even that system probe reads arm64/Android."""
    return (f"Mozilla/5.0 (Linux; Android {p.get('release', '14')}; {p.get('model', 'Pixel')}) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Mobile Safari/537.36")


def netmon_ua_files(p):
    """Set captive_portal_user_agent at boot so NetworkMonitor's probes use the phone
    UA instead of the x86 host default (NetworkMonitor re-reads it on each validation)."""
    script = ('#!/system/bin/sh\n'
              '/system/bin/settings put global captive_portal_user_agent "$1"\n')
    rc = ("on property:sys.boot_completed=1\n"
          f'    exec_background - root shell -- /{NETMON_SCRIPT} "{captive_portal_ua(p)}"\n')
    return script, rc

ADB_HARDEN_SCRIPT = "system/bin/redro_adb_harden.sh"
ADB_HARDEN_RC = "system/etc/init/zz_redro_adb_harden.rc"


def adb_harden_files():
    """Report USB debugging as off to apps while adb over TCP keeps working.
    Apps read Settings.Global.adb_enabled over Binder (no property interposer reaches
    it) and can browse adbd's `_adb._tcp` mDNS record. Once boot completes the script
    clears the setting; the framework answers that by stopping adbd, so init starts it
    again -- the setting only stops adbd on a change, and adbd on tcp:5555 does not
    depend on it. adbd registers its mDNS record with mdnsd each time it starts, so
    mdnsd is stopped shortly after every adbd start; the record goes with it and a
    later mdnsd (started on demand for an app's NSD query) comes up without it.
    Returns (script, rc)."""
    script = ('#!/system/bin/sh\n'
              '# $1 = "boot": clear the USB debugging setting (the framework rewrites it\n'
              '# from persist.sys.usb.config on every boot, so hold it for a while).\n'
              'if [ "$1" = boot ]; then\n'
              '    n=0\n'
              '    while [ $n -lt 15 ]; do\n'
              '        [ "$(/system/bin/settings get global adb_enabled 2>/dev/null)" = 0 ] || \\\n'
              '            /system/bin/settings put global adb_enabled 0\n'
              '        n=$((n + 1)); /system/bin/sleep 2\n'
              '    done\n'
              '    exit 0\n'
              'fi\n'
              '# adbd just started: let it register with mdnsd (it waits up to 2 s for the\n'
              '# daemon), then drop the daemon and adbd\'s `_adb._tcp` record with it.\n'
              '/system/bin/sleep 4\n'
              '/system/bin/setprop ctl.stop mdnsd\n')
    rc = ("on property:sys.boot_completed=1\n"
          f"    exec_background - root root -- /{ADB_HARDEN_SCRIPT} boot\n"
          "\n"
          "# The framework stops adbd when the setting goes off; adb over TCP stays up.\n"
          "on property:init.svc.adbd=stopped && property:sys.boot_completed=1\n"
          "    start adbd\n"
          "\n"
          "on property:init.svc.adbd=running && property:sys.boot_completed=1\n"
          f"    exec_background - root root -- /{ADB_HARDEN_SCRIPT} mdns\n")
    return script, rc

GPU_BY_CHIP = {
    "tensor g3": "Immortalis-G715", "tensor g2": "Mali-G710",
    "tensor g1": "Mali-G78", "tensor": "Mali-G710",
    "snapdragon 8 gen 3": "Adreno 750", "snapdragon 8 gen 2": "Adreno 740",
    "snapdragon 8 gen 1": "Adreno 730", "snapdragon 888": "Adreno 660",
    "snapdragon 870": "Adreno 650", "snapdragon 865": "Adreno 650",
    "dimensity 9200": "Immortalis-G715", "dimensity 9000": "Mali-G710",
    "dimensity 8": "Mali-G610", "dimensity": "Mali-G610",
    "exynos 2200": "Xclipse 920", "exynos 2100": "Mali-G78", "exynos": "Mali-G78",
}

# Defaults come from Android Vulkan reports for these GPU models. Profiles
# can override either ID for a device or driver variant.
GPU_VULKAN_IDS = {
    "adreno 735": (0x5143, 0x43030B00),
    "adreno 740": (0x5143, 0x43050A01),
    "adreno 750": (0x5143, 0x43051401),
    "adreno 830": (0x5143, 0x44050001),
    "mali-g78": (0x13B5, 0x92020010),
    "mali-g710": (0x13B5, 0xA8620004),
    "mali-g715": (0x13B5, 0xB8A20000),
    "immortalis-g720": (0x13B5, 0xC8700000),
    "xclipse 920": (0x144D, 0x000073A0),
    "samsung xclipse 920": (0x144D, 0x000073A0),
    # vulkan.gpuinfo.org report 36992 and driver logs: PowerVR BXM-8-256.
    "powervr b-series": (0x1010, 0x35010101),
    "powervr b-series bxm-8-256": (0x1010, 0x35010101),
    # vulkan.gpuinfo.org Android reports, one per GPU.
    "adreno 610": (0x5143, 0x06010000),   # report 54267
    "adreno 613": (0x5143, 0x06010300),   # report 53593
    "adreno 619": (0x5143, 0x06010900),   # report 54229
    "adreno 620": (0x5143, 0x06020001),   # report 53827
    "adreno 642l": (0x5143, 0x06030500),   # report 53290
    "adreno 644": (0x5143, 0x06060201),   # report 54268
    "adreno 650": (0x5143, 0x06050002),   # report 54269
    "adreno 660": (0x5143, 0x06060001),   # report 53920
    "adreno 710": (0x5143, 0x07010000),   # report 53832
    "adreno 720": (0x5143, 0x43020000),   # report 54130
    "adreno 725": (0x5143, 0x07030002),   # report 53767
    "adreno 730": (0x5143, 0x07030002),   # report 54222
    "adreno 732": (0x5143, 0x43030B00),   # report 54089
    "mali-g52": (0x13B5, 0x74021000),   # report 54243
    "mali-g57": (0x13B5, 0x90930010),   # report 54247
    "mali-g610": (0x13B5, 0xA8670000),   # report 52566
    "mali-g615": (0x13B5, 0xB8A31030),   # report 54143
    "mali-g68": (0x13B5, 0x92041010),   # report 54226
    "mali-g715-immortalis": (0x13B5, 0xB8A21020),   # report 51862
    "mali-g77": (0x13B5, 0x90800011),   # report 54045
    "powervr rogue ge8320": (0x1010, 0x22104018),   # report 54238
    "powervr rogue ge8322": (0x1010, 0x22104218),   # report 54257
    "xclipse 530": (0x144D, 0x01300100),   # report 53544
    "xclipse 940": (0x144D, 0x02600200),   # report 53986
}

# Vulkan names that differ from the GL renderer (vulkan.gpuinfo.org reports).
GPU_VULKAN_NAMES = {"immortalis-g720": "Mali-G720-Immortalis"}

def vulkan_device_name(p, gpu):
    """deviceName as the device's Vulkan driver reports it."""
    key = re.sub(r"\s+mc\d+$", "", gpu.lower()).strip()
    if key in GPU_VULKAN_NAMES:
        return GPU_VULKAN_NAMES[key]
    if key.startswith(("mali-", "immortalis-")):
        return gpu                                   # Mali drivers omit the core count
    return str(p.get("webgl_renderer") or gpu).strip()

def host_gpu_ident(p):
    """The profile GPU's GL/Vulkan identity for host-GPU mode, and its version seed."""
    gpu = gpu_name(p)
    renderer = str(p.get("webgl_renderer") or gpu).strip()
    built = datetime.datetime.fromtimestamp(int(build_date(p)[1]), datetime.timezone.utc)
    seed = int(_h(p, "gl-version"), 16)
    # Mesa implements ES 3.2; GL_VERSION keeps Mesa's real number, so format with 3.2.
    return dict(renderer=renderer, vendor=p.get("webgl_vendor"),
                gl_version=gles_profile.driver_version(renderer, "3.2", seed, built),
                vk_ids=gpu_vulkan_ids(p, gpu), vk_name=vulkan_device_name(p, gpu)), seed

def gpu_vulkan_ids(p, gpu):
    def parse(value):
        if value is None or value == "": return None
        return int(value, 0) if isinstance(value, str) else int(value)

    key = re.sub(r"\s+mc\d+$", "", gpu.lower()).strip()
    plain = key.replace("(tm) ", "").replace("samsung ", "")
    renderer = str(p.get("webgl_renderer") or "").lower().replace("(tm) ", "").replace("samsung ", "").strip()
    known = GPU_VULKAN_IDS.get(key) or GPU_VULKAN_IDS.get(plain) or GPU_VULKAN_IDS.get(renderer)
    key = plain
    vendor = parse(p.get("gpu_vendor_id"))
    device = parse(p.get("gpu_device_id"))
    if known:
        vendor = vendor if vendor is not None else known[0]
        device = device if device is not None else known[1]
    if vendor is None:
        if key.startswith(("mali-", "immortalis-")): vendor = 0x13B5
        elif key.startswith("adreno "): vendor = 0x5143
        elif key.startswith("xclipse "): vendor = 0x1002
        elif key.startswith("powervr "): vendor = 0x1010
    return (vendor, device) if vendor is not None and device is not None else None

def gpu_name(p):
    """Device GPU for GL_RENDERER: parse the fingerprint's webgl_renderer, else map
    the chipset, else a safe default."""
    wr = str(p.get("webgl_renderer") or "")
    m = re.search(r"(Immortalis-\S+|Mali-\S+|Adreno (?:\(TM\) )?\d+[A-Za-z]?|Xclipse \d+|PowerVR \S+)", wr)
    g = m.group(1).replace("(TM) ", "") if m else None
    if not g:
        chip = str(p.get("chipset") or "").lower()
        g = next((v for k, v in GPU_BY_CHIP.items() if k in chip), "Mali-G710")
    return g.strip()

def gen_bootloader(p):
    """Auto-gen a unique, plausible bootloader version (fingerprint file has none).
    Named after the SoC/platform codename, as real bootloaders are."""
    # prefer the device/board codename (e.g. panther, e3q) over the chipset marketing
    # name that --from stores in platform ("snapdragon 8 gen 3" is not a bootloader name)
    base = (p.get("board") or p.get("device") or "bootldr").lower().replace(" ", "")
    n = int(_h(p, "bl")[:8], 16) % 9000000 + 1000000
    return f"{base}-1.0-{n}"

def gen_baseband(p):
    """Auto-gen a unique, plausible baseband/radio version in the real per-vendor
    shape (fingerprint file has none). Date fields from the security patch."""
    sp = (p.get("security_patch") or "2023-01-01").replace("-", "")[2:]   # YYMMDD
    h = _h(p, "bb"); num = int(h[:8], 16) % 9000000 + 1000000
    chip = (str(p.get("chipset", "")) + str(p.get("platform", ""))).lower()
    if any(k in chip for k in ("snapdragon", "qualcomm", "sm", "msm", "qcom")):
        return f"MPSS.HI.{int(h[8:9],16)%4+1}.0-00{num%900+100}-STD.PROD-1"     # Qualcomm-style
    if any(k in chip for k in ("mediatek", "dimensity", "helio", "mt")):
        return f"MOLY.LR13.W{num%90+10}.MP.V{num%9+1}"                            # MediaTek-style
    modem = 5000 + int(h[10:12], 16) % 500
    return f"g{modem}g-{sp}-{sp}-B-{num}"                                         # Exynos/Tensor-style

def abi_keys(part, glob=False):
    # Front arm64 so Build.SUPPORTED_ABIS[0] / CPU_ABI report arm64, but KEEP
    # x86_64 in abilist64 so the x86 zygote (app_process64 is a native x86 ELF)
    # still boots -- the primary execution ISA cannot be made arm on x86 silicon.
    # The native bridge (libndk_translation, already staged in the base) is enabled
    # here so the arm64-v8a we advertise actually executes, translated, instead of
    # dlopen-failing on libnb.so and killing zygote (the earlier crash).
    abilist   = "arm64-v8a,armeabi-v7a,armeabi,x86_64,x86"
    abilist32 = "armeabi-v7a,armeabi,x86"
    abilist64 = "arm64-v8a,x86_64"
    d = {
        f"ro.{part}.product.cpu.abilist":   abilist,
        f"ro.{part}.product.cpu.abilist32": abilist32,
        f"ro.{part}.product.cpu.abilist64": abilist64,
    }
    if glob:
        d.update({
            "ro.product.cpu.abi":           "arm64-v8a",
            "ro.product.cpu.abilist":       abilist,
            "ro.product.cpu.abilist32":     abilist32,
            "ro.product.cpu.abilist64":     abilist64,
            "ro.dalvik.vm.native.bridge":   "libnb.so",   # flip bridge ON (base ships it off)
            "ro.dalvik.vm.isa.arm64":       "x86_64",
            "ro.dalvik.vm.isa.arm":         "x86",
            "ro.enable.native.bridge.exec": "1",
        })
    return d

def abi_app_keys(p):
    """Properties consumed only by the per-app Build override."""
    return {
        "ro.abispoof.enabled": "1",
        "ro.abispoof.abilist": p.get("app_abi_list", "arm64-v8a,armeabi-v7a,armeabi"),
        "ro.abispoof.abilist32": p.get("app_abi_list32", "armeabi-v7a,armeabi"),
        "ro.abispoof.abilist64": p.get("app_abi_list64", "arm64-v8a"),
        "ro.dalvik.vm.native.bridge": "libnb.so",
        "ro.dalvik.vm.isa.arm64": "x86_64",
        "ro.dalvik.vm.isa.arm": "x86",
        "ro.enable.native.bridge.exec": "1",
    }

def hardening_keys():
    # build.prop posture of a real locked user/release device
    return {
        "ro.debuggable": "0",       # userdebug -> user
        "ro.adb.secure": "1",
        "ro.secure": "1",
        "ro.build.selinux": "1",
    }

def apply_keys(text, kv):
    lines = text.splitlines()
    idx = {}
    for i, l in enumerate(lines):
        m = re.match(r"\s*([^#=\s][^=]*)=", l)
        if m: idx[m.group(1).strip()] = i
    for k, v in kv.items():
        if v is None or v == "": continue
        if k in idx: lines[idx[k]] = f"{k}={v}"
        else: lines.append(f"{k}={v}")
    return "\n".join(lines) + "\n"

def scrub_tokens(text, base, p):
    """replace redroid compound identity tokens in any residual value.
    Only compounds (never the bare word 'redroid') so HAL keys stay intact."""
    fp_new = fingerprint(p)
    repl = []
    if base.get("fingerprint"): repl.append((base["fingerprint"], fp_new))
    # longest-first so model (redroid13_x86_64) is replaced before device (redroid_x86_64)
    if base.get("model"):       repl.append((base["model"], p["model"]))
    if base.get("name"):        repl.append((base["name"], p["product"]))
    if base.get("device"):      repl.append((base["device"], p["device"]))
    if base.get("build_id"):    repl.append((base["build_id"], p["build_id"]))
    if base.get("incremental"): repl.append((base["incremental"], p["incremental"]))
    repl.append(("userdebug", p["type"])); repl.append(("test-keys", p["tags"]))
    out = []
    for line in text.splitlines():
        if line.startswith("ro.hardware") or "=" not in line or line.startswith("#"):
            out.append(line); continue
        k, _, v = line.partition("=")
        for a, b in repl:
            if a and a in v: v = v.replace(a, b)
        out.append(f"{k}={v}")
    return "\n".join(out) + "\n"

# ---------------- docker / base extraction ----------------
def extract(base, cid=None):
    """build.prop files of an image, or of the created container cid."""
    owned = cid is None
    if owned:
        cid = subprocess.run(["docker","create",base],check=True,text=True,capture_output=True).stdout.strip()
    out = {}
    try:
        for path in PROP_FILES:
            r = subprocess.run(["docker","cp",f"{cid}:/{path}","-"],capture_output=True)
            if r.returncode: continue
            tf = tarfile.open(fileobj=io.BytesIO(r.stdout))
            out[path] = tf.extractfile(tf.getmembers()[0]).read().decode("utf-8","replace")
    finally:
        if owned:
            subprocess.run(["docker","rm",cid],capture_output=True)
    return out

SDK_RELEASES = {30: "11", 31: "12", 32: "12", 33: "13", 34: "14", 35: "15"}


def base_atoms(propmap):
    t = propmap.get("system/build.prop","")
    def g(k):
        m = re.search(r"^"+re.escape(k)+r"=(.*)$", t, re.M); return m.group(1).strip() if m else ""
    fp = g("ro.system.build.fingerprint") or g("ro.build.fingerprint")
    pf = _parse_fp(fp) or {}
    return {"brand":g("ro.product.system.brand"),"model":g("ro.product.system.model"),
            "device":g("ro.product.system.device"),"name":g("ro.product.system.name"),
            "build_id":pf.get("build_id",""),"incremental":pf.get("incremental",""),
            "fingerprint":fp,"sdk":g("ro.system.build.version.sdk") or g("ro.build.version.sdk")}

# ---------------- commands ----------------
def cmd_list(a):
    pool = load_pool(a.__dict__.get("from"))
    for i, p in enumerate(pool):
        if a.sdk and str(p.get("sdk")) != str(a.sdk): continue
        print(f"[{i:3d}] {p.get('marketname','?'):26s} A{p.get('release','?'):>2}/sdk{p.get('sdk','?'):>2}  {fingerprint(p) if p.get('build_id') else '(incomplete)'}")

def cmd_preview(a):
    pool = load_pool(a.__dict__.get("from")); p = select(pool, a); validate(p)
    if not p.get("serialno"): p["serialno"] = gen_serial(p)
    if not p.get("bootloader"): p["bootloader"] = gen_bootloader(p)
    if not p.get("baseband"): p["baseband"] = gen_baseband(p)
    print(f"# {p['marketname']}  sdk {p['sdk']}\n# {fingerprint(p)}\n")
    for path, part in PROP_FILES.items():
        print(f"### /{path} ({part})")
        for k, v in identity_keys(path, part, p).items():
            print(f"{k}={v}")
        print()

# --- display-prop rename layer ---------------------------------------------
# redroid sets ro.boot.redroid_{width,height,dpi,gpu_mode,fps} and reads them in
# vendor binaries (hwcomposer/vncserver/uinputd) + rc/sh. The literal "redroid"
# in those prop names is a getprop tell. We rename the 8-byte token "redroid_"
# -> "display_" (same length -> no binary-offset shift, valid prop chars) across
# every producer and consumer, and the run cmd passes androidboot.display_* so
# init creates ro.boot.display_* instead. Verified: 0 redroid refs, display up.
DISP_FILES = [
    "vendor/bin/vncserver", "vendor/bin/uinputd", "vendor/bin/gpu_config.sh",
    "vendor/etc/init/redroid.common.rc", "vendor/etc/init/redroid.legacy.rc",
    "vendor/lib64/hw/hwcomposer.redroid.so", "vendor/lib/hw/hwcomposer.redroid.so",
]

def cp_bytes(cid, path):
    """Binary-safe single-file extract from a stopped container -> (bytes, mode).
    Mode must be preserved: gpu_config.sh/vncserver/uinputd are exec'd at boot and
    a 0644 copy (no +x) silently fails -> no egl -> SurfaceFlinger SIGABRT."""
    r = subprocess.run(["docker","cp",f"{cid}:/{path}","-"], capture_output=True)
    if r.returncode: return None, None
    tf = tarfile.open(fileobj=io.BytesIO(r.stdout))
    m = tf.getmembers()[0]
    return tf.extractfile(m).read(), (m.mode & 0o777)

def list_dir(cid, path):
    """Immediate file names in a container directory -> [(name, mode), ...]."""
    r = subprocess.run(["docker", "cp", f"{cid}:/{path}", "-"], capture_output=True)
    if r.returncode:
        return []
    base = os.path.basename(path.rstrip("/"))
    out = []
    for m in tarfile.open(fileobj=io.BytesIO(r.stdout)).getmembers():
        rel = m.name[len(base) + 1:] if m.name.startswith(base + "/") else ""
        if rel and "/" not in rel and m.isfile():
            out.append((rel, m.mode & 0o777))
    return out

def write_ctx_file(ctx, path, text, mode):
    dst = os.path.join(ctx, path)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(dst, "w") as target:
        target.write(text)
    os.chmod(dst, mode)

def hide_native_bridge(cid, ctx, copied):
    """Stage neutrally-named copies of the translator, its proxies and the ARM
    program runner so no 'ndk_translation' path shows in an app's /proc/self/maps.
    COPY-only: originals stay on disk but unopened. Returns the bridge file name
    the zygote should load."""
    libdir = next((f"system/{d}" for d in ("lib64", "lib")
                   if path_exists(cid, f"system/{d}/{nbridge.OLD_TRANSLATOR}")), None)
    if libdir is None:
        return None
    data, mode = cp_bytes(cid, f"{libdir}/{nbridge.OLD_TRANSLATOR}")
    _stage_file(ctx, f"{libdir}/{nbridge.NEW_TRANSLATOR}", nbridge.patch_translator(data), mode)
    copied.append(f"{libdir}/{nbridge.NEW_TRANSLATOR}")
    proxies = 0
    for name, fmode in list_dir(cid, libdir):
        if name.startswith("libndk_translation_proxy_"):
            pdata, _ = cp_bytes(cid, f"{libdir}/{name}")
            dest = f"{libdir}/{nbridge.rename_proxy(name)}"
            _stage_file(ctx, dest, pdata, fmode)
            copied.append(dest)
            proxies += 1
    for rname, rmode in list_dir(cid, "system/bin"):
        if rname.startswith(nbridge.RUNNER_OLD):
            rdata, _ = cp_bytes(cid, f"system/bin/{rname}")
            dest = f"system/bin/{nbridge.rename_runner(rname)}"
            _stage_file(ctx, dest, rdata, rmode)
            copied.append(dest)
    for ename, emode in list_dir(cid, "system/etc/binfmt_misc"):
        edata, _ = cp_bytes(cid, f"system/etc/binfmt_misc/{ename}")
        write_ctx_file(ctx, f"system/etc/binfmt_misc/{ename}",
                       nbridge.rewrite_binfmt(edata.decode()), emode)
        copied.append(f"system/etc/binfmt_misc/{ename}")
    # Mask the binfmt_misc view so apps never see arm64_exe/arm*_dyn (a real ARM
    # device has none). Host-independent: the host's kernel-global registration
    # can't be neutralized from inside non-destructively, so we hide the view.
    write_ctx_file(ctx, nbridge.BINFMT_MASK_RC, nbridge.BINFMT_MASK, 0o600)
    copied.append(nbridge.BINFMT_MASK_RC)
    print(f"    + native bridge hidden in maps: {nbridge.NEW_TRANSLATOR} + {proxies} proxies, "
          f"runner renamed, binfmt_misc view masked (empty)")
    return nbridge.NEW_TRANSLATOR

def health_service(cid):
    """Name of the base image's health HAL service, e.g. vendor.health-default."""
    r = subprocess.run(["docker", "cp", f"{cid}:/vendor/etc/init", "-"], capture_output=True)
    if r.returncode:
        return None
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as tar:
        for member in tar.getmembers():
            if member.isfile() and member.name.endswith(".rc") and "health" in member.name:
                text = tar.extractfile(member).read().decode(errors="replace")
                m = re.search(r"(?m)^service (\S+) /vendor/bin/hw/android\.hardware\.health\S*\s*$", text)
                if m:
                    return m[1]
    return None

def path_exists(cid, path):
    """True for any entry, including symlinks such as libnb.so -> libndk_translation.so."""
    return subprocess.run(["docker", "cp", f"{cid}:/{path}", "-"], capture_output=True).returncode == 0

def dir_mode(cid, path):
    """Permission bits of a directory in a stopped container, or None if absent."""
    r = subprocess.run(["docker","cp",f"{cid}:/{path}","-"], capture_output=True)
    if r.returncode: return None
    m = tarfile.open(fileobj=io.BytesIO(r.stdout)).getmembers()[0]
    return m.mode & 0o777 if m.isdir() else None

def patch_disp_token(path, old=b"redroid_", new=b"display_"):
    with open(path, "rb") as source:
        data = source.read()
    count = data.count(old)
    if count:
        with open(path, "wb") as target:
            target.write(data.replace(old, new))
    return count

ASSETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
# Sensors HAL: AOSP reference AIDL sensors service (self-contained fake sensors:
# accel/gyro/mag/light/pressure/ambient-temp), ported from a Cuttlefish A13 vendor
# image. redroid ships 0 sensors (a dead tell); all its deps are already in redroid
# and SELinux is disabled, so it drops in as 3 files. (binary is x86_64, A13 ABI.)
SENSOR_ASSETS = {
    "sensors/android.hardware.sensors-service.example":
        ("vendor/bin/hw/android.hardware.sensors-service.example", 0o755),
    "sensors/sensors-default.rc":   ("vendor/etc/init/sensors-default.rc", 0o644),
    "sensors/sensors-default.xml":  ("vendor/etc/vintf/manifest/sensors-default.xml", 0o644),
    # The service links the V1 sensors interface. Android 14 vendor processes only
    # have V2, so the Android 13 VNDK copy ships with it (it needs only common/fmq NDK).
    "sensors/android.hardware.sensors-V1-ndk.so":
        ("vendor/lib64/android.hardware.sensors-V1-ndk.so", 0o644),
}
# GPS presence: hasSystemFeature(FEATURE_LOCATION_GPS) is true; no GNSS HAL is installed.
GNSS_ASSETS = {
    "gnss/android.hardware.location.gps.xml":
        ("vendor/etc/permissions/android.hardware.location.gps.xml", 0o644),
}
# NFC presence: hasSystemFeature(FEATURE_NFC/_HCE/_HCEF) is true; no NFC HAL is installed.
NFC_ASSETS = {
    "nfc/android.hardware.nfc.xml":   ("vendor/etc/permissions/android.hardware.nfc.xml", 0o644),
}
VIBRATOR_ASSETS = {
    "vibrator/android.hardware.vibrator-service.example":
        ("vendor/bin/hw/android.hardware.vibrator-service.example", 0o755),
    "vibrator/vibrator-default.rc": ("vendor/etc/init/vibrator-default.rc", 0o644),
    "vibrator/android.hardware.vibrator.xml":
        ("vendor/etc/vintf/manifest/android.hardware.vibrator.xml", 0o644),
}

# Camera-presence spoof: PackageManager reports rear, front, and any camera.
# This does not attach a capture device or claim that camera frames work.
CAMERA_ASSETS = {
    "camera/android.hardware.camera.xml":
        ("vendor/etc/permissions/android.hardware.camera.xml", 0o644),
}

# Fingerprint presence: hasSystemFeature(FEATURE_FINGERPRINT) is true. No biometric
# HAL is installed, so enrollment and authentication are unavailable.
FINGERPRINT_ASSETS = {
    "fingerprint/android.hardware.fingerprint.xml":
        ("vendor/etc/permissions/android.hardware.fingerprint.xml", 0o644),
}

GL_FILES = ["vendor/lib64/hw/vulkan.pastel.so", "vendor/lib/hw/vulkan.pastel.so"]
GLES_FILES = ["vendor/lib64/egl/libGLESv2_angle.so", "vendor/lib/egl/libGLESv2_angle.so",
              "system/lib64/libGLESv2_angle.so", "system/lib/libGLESv2_angle.so",
              "vendor/lib64/egl/libGLESv2_swiftshader.so", "vendor/lib/egl/libGLESv2_swiftshader.so"]
# Newer SwiftShader builds load the IDs from rodata and store the
# device type separately. Offsets point to the IDs and the store's immediate.
SWIFTSHADER_SPLIT_PROPERTIES = {
    "940f12a2692cffd3d75fe02b43a3618cc777619c86628950e0309ea6edfa02ca": (0xCB4F8, 0x61EC7D),
    "4c7aa93ce19a6c44949734503f0f13a7688024f74ee9e4f93f967d5e512c5553": (0xC8718, 0x659979),
    "ffd5047931afda41fe0bbae1c6ac18fd0b6ac81b4a7052d9c5149fbd6d2605ef": (0x102DB8, 0x79D97D),
    "376109c0b25e1f02d59c8670935f0f45266d673264333b1d2eb98adde99184db": (0xEE18, 0x73568C),
}


def patch_gl(path, gpu, p):
    """Patch SwiftShader Vulkan names and property IDs without changing ELF layout."""
    with open(path, "rb") as source:
        b = source.read()
    id_hits = 0
    ids = gpu_vulkan_ids(p, gpu)
    if ids:
        # VkPhysicalDeviceProperties starts with vendorID, deviceID and
        # deviceType. SwiftShader reports (0x1AE0, 0xC0DE, CPU=4); mobile GPUs
        # are integrated (type=1). Match the whole record to avoid changing
        # unrelated occurrences of the vendor value in code or metadata.
        old = struct.pack("<III", 0x1AE0, 0xC0DE, 4)
        id_hits = b.count(old)
        new = struct.pack("<III", ids[0], ids[1], 1)
        if id_hits:
            b = b.replace(old, new)
        else:
            offsets = SWIFTSHADER_SPLIT_PROPERTIES.get(hashlib.sha256(b).hexdigest())
            if offsets is None:
                sys.exit(f"GL identity: could not find SwiftShader Vulkan property record in {path}")
            identity, device_type = offsets
            if b[identity:identity + 8] + b[device_type:device_type + 4] != old:
                sys.exit(f"GL identity: unexpected SwiftShader Vulkan property fields in {path}")
            b = bytearray(b)
            b[identity:identity + 8] = new[:8]
            b[device_type:device_type + 4] = new[8:]
            id_hits = 1

    string_hits = 0
    # VkPhysicalDeviceProperties.deviceName comes from one literal; longer real names
    # (e.g. "Mali-G720-Immortalis") are loaded from an added segment instead.
    name = vulkan_device_name(p, gpu).encode()
    if len(name) > len(b"SwiftShader Device"):
        redirected = gles_profile.redirect_string(b, b"SwiftShader Device", name)
        if redirected is not None:
            b, string_hits = redirected, 1
    elif b"SwiftShader Device" in b:
        string_hits = b.count(b"SwiftShader Device")
        b = b.replace(b"SwiftShader Device", name.ljust(len(b"SwiftShader Device"), b"\x00"))
    unsuffixed = gles_profile.drop_backend_suffix(b)
    if unsuffixed is not None:
        b = unsuffixed
    for old in (b"SwiftShader Device", b"SwiftShader driver", b"Swiftshader Pastel"):
        hits = b.count(old)
        if hits:
            new = gpu.encode()[:len(old)].ljust(len(old), b"\x00")
            b = b.replace(old, new)
            string_hits += hits

    with open(path, "wb") as target:
        target.write(b)
    return string_hits, id_hits, ids

def cmd_build(a):
    pool = load_pool(a.__dict__.get("from")); p = select(pool, a); validate(p)
    profile_sdk = str(p["sdk"])
    if a.base is None:
        release = REDROID_RELEASES.get(profile_sdk)
        if release is None:
            sys.exit(f"No default redroid image for SDK {profile_sdk}. "
                     f"Use --base with an SDK {profile_sdk} image.")
        a.base = f"redroid/redroid:{release}-latest"
    apply_seed(a, p)
    if not p.get("serialno"): p["serialno"] = gen_serial(p)
    apply_network(a, p, "")
    if not p.get("bootloader"): p["bootloader"] = gen_bootloader(p)
    if not p.get("baseband"): p["baseband"] = gen_baseband(p)
    print(f"[*] base    : {a.base}")
    print(f"[*] profile : {p['marketname']}  {fingerprint(p)}")
    propmap = extract(a.base)
    if not propmap: sys.exit("no build.prop extracted from base")
    print(f"[*] found {len(propmap)} build.prop files in base")
    base = base_atoms(propmap)
    if base["sdk"] and base["sdk"] != profile_sdk and not a.force:
        sys.exit(f"COHERENCE ABORT: base is sdk {base['sdk']}, profile is sdk {p['sdk']}.\n"
                 f"    The real OS API level can't be hidden. Pick an sdk-{base['sdk']} profile or --force.")
    with tempfile.TemporaryDirectory(prefix="redroid-id-") as ctx:
        _build_image(a, p, propmap, base, ctx)


def _stage_file(ctx, path, data, mode):
    dst = os.path.join(ctx, path)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(dst, "wb") as target:
        target.write(data)
    os.chmod(dst, mode)
    return dst


def _build_image(a, p, propmap, base, ctx, mode="build", cid=None):
    """Stage an image's files in ctx.

    mode "build": one image with the profile baked in. "base": only the
    profile-independent machinery, for every layer; profiles are applied at
    launch. "profile": the per-container files for a base image, read from the
    created container cid; returns the boot arguments they need."""
    machinery, profile = mode != "profile", mode != "base"
    owned = cid is None
    if owned:
        cid = subprocess.run(["docker", "create", a.base], check=True, text=True, capture_output=True).stdout.strip()
    try:
        return _stage(a, p, propmap, base, ctx, mode, machinery, profile, cid)
    finally:
        if owned:
            subprocess.run(["docker", "rm", cid], capture_output=True)


def _stage(a, p, propmap, base, ctx, mode, machinery, profile, cid):
    copied = []
    df = []
    boot = {}
    api = int(base["sdk"] or (p or {}).get("sdk") or 0)
    native_bridge = None
    hw = (p.get("board") or p["device"]) if profile else None   # real ro.hardware for this device
    if mode == "base":
        # The base enables the app ABI layer, which turns the bridge on.
        native_bridge = abi_app_keys({})[NATIVE_BRIDGE_PROP]
    if profile:
        extra_vendor = {"ro.hardware.gralloc": hw} if a.hal_rename else {}
        host_gpu = None
        if getattr(a, "host_gpu", False):
            ident, seed = host_gpu_ident(p)
            host_gpu = gpu_host.stage(lambda f, d, m: _stage_file(ctx, f, d, m),
                                      lambda f: cp_bytes(cid, f), hw, a.hal_rename, ident, seed)
            extra_vendor.update(host_gpu[0])
        if a.camera_spoof and getattr(a, "host_gpu", False) and getattr(a, "webcam", "auto") != "off":
            # the webcam HAL writes into host-GPU (gbm) buffers through gpu_host_gralloc.c
            try:
                for line in camera_host.stage(lambda f, d, m: _stage_file(ctx, f, d, m), p,
                                              camera_ids_for_profile(p)):
                    print("    " + line)
            except Exception as e:
                if getattr(a, "webcam", "auto") == "on":
                    raise
                print(f"    ! webcam camera HAL skipped ({e}); --camera-spoof IDs only")
        for line in proxy_host.stage(lambda f, d, m: _stage_file(ctx, f, d, m),
                                     getattr(a, "proxy_timezone", None)):
            print("    " + line)
        for path, part in PROP_FILES.items():
            if path not in propmap: continue
            txt = scrub_tokens(propmap[path], base, p)
            txt = apply_keys(txt, identity_keys(path, part, p))
            if path == "system/build.prop":
                txt = apply_keys(txt, hardening_keys())
                gles_version = p.get("opengles_version")
                if a.gl_spoof and gles_version is not None:
                    txt = apply_keys(txt, {"ro.opengles.version": str(gles_version)})
                if api == 30:
                    # Android 11 zygote aborts when the system boot image extension
                    # no longer matches the patched framework.jar. Start from the ART
                    # APEX image so the remaining boot jars load from their DEX files.
                    txt = apply_keys(txt, {"dalvik.vm.boot-image": ANDROID_11_BOOT_IMAGE})
                    print(f"    + dalvik.vm.boot-image={ANDROID_11_BOOT_IMAGE} (patched framework)")
            if path == "vendor/build.prop" and extra_vendor:
                txt = apply_keys(txt, extra_vendor)
            if a.abi_spoof and not a.abi_decouple:
                txt = apply_keys(txt, abi_keys(part, glob=(path == "system/build.prop")))
            if a.abi_decouple and path == "system/build.prop":
                txt = apply_keys(txt, abi_app_keys(p))
            if a.uname_spoof and path == "system/build.prop":
                txt = apply_keys(txt, {"ro.unamespoof.enabled": "1"})
            bridge = re.search(rf"(?m)^{re.escape(NATIVE_BRIDGE_PROP)}=(.+)$", txt)
            if bridge and bridge[1].strip() != "0":
                # Zygote receives the library as a runtime option instead (see below).
                native_bridge = bridge[1].strip()
                txt = apply_keys(txt, {NATIVE_BRIDGE_PROP: "0"})
            # init refuses group/world-writable prop files
            _stage_file(ctx, path, txt.encode(), 0o644)
            copied.append(path); print(f"    + /{path}")
        # /proc and native uname layers share the early-boot architecture service.
        if not a.no_arch_spoof or a.uname_spoof:
            socs = arch_spoof.load_socs(SOCS)
            for path, (content, file_mode) in arch_spoof.files(
                p, socs, proc_spoof=not a.no_arch_spoof, uname_spoof=a.uname_spoof,
                static_battery=not a.health,
            ).items():
                write_ctx_file(ctx, path, content, file_mode)
                copied.append(path)
                print(f"    + /{path} (arch-spoof)")

    framework_copies = []
    architecture = a.abi_decouple or a.uname_spoof
    profile_ram = ram_mib(p) if profile else None
    if profile:
        # The framework reads these at boot; an init file only root can read sets them.
        props = runtime_profile.properties(
            refresh_hz=p.get("refresh_hz") or DEFAULT_REFRESH_HZ,
            supported_refresh_hz=p.get("supported_refresh_hz"),
            camera_ids=camera_ids_for_profile(p) if a.camera_spoof else None,
            ram_mib=profile_ram, widevine_profile=p if a.widevine else None,
            network=network_profile.properties(p["network"]) if p.get("network") else None)
        # --identity override props read on-device: the Widevine patch returns a
        # pinned deviceUniqueId directly; GAID is programmed for a GMS integration.
        ident = identity_of(a)
        if ident.widevine_device_id():
            props[runtime_profile.WIDEVINE_DEVICE_ID] = ident.widevine_device_id()
        if ident.pinned("gaid"):
            props[runtime_profile.GAID] = ident.pinned("gaid")
        write_ctx_file(ctx, runtime_profile.RC, runtime_profile.rc(props), runtime_profile.RC_MODE)
        copied.append(runtime_profile.RC)
        print(f"    + /{runtime_profile.RC} ({len(props)} hidden profile values)")
        if p.get("network"):
            for path, (content, file_mode) in network_profile.overlay_files(p["network"]).items():
                write_ctx_file(ctx, path, content, file_mode)
                copied.append(path)
            print(f"    + telephony features and gsm.* properties ({p['network']['operator_name']})")
        ident = identity_of(a)
        if ident.active():
            script, rc = seed_boot_files(ident)
            if script:
                write_ctx_file(ctx, SEED_SCRIPT, script, 0o755)
                write_ctx_file(ctx, SEED_RC, rc, 0o600)
                copied += [SEED_SCRIPT, SEED_RC]
                print(f"    + /{SEED_RC} (sets ANDROID_ID / eth0 MAC at boot)")
            userkey = ident.ssaid_userkey()
            if userkey:
                s_script, s_rc = ssaid_seed_files(userkey)
                write_ctx_file(ctx, SSAID_SCRIPT, s_script, 0o755)
                write_ctx_file(ctx, SSAID_RC, s_rc, 0o600)
                copied += [SSAID_SCRIPT, SSAID_RC]
                print(f"    + /{SSAID_RC} (seeds the app-visible ANDROID_ID / SSAID key)")
        if a.abi_decouple or a.uname_spoof:
            # The NetworkMonitor connectivity-check UA leaks the x86 host; override it
            # so that system probe (the one non-app x86 tell on the wire) reads arm64.
            n_script, n_rc = netmon_ua_files(p)
            write_ctx_file(ctx, NETMON_SCRIPT, n_script, 0o755)
            write_ctx_file(ctx, NETMON_RC, n_rc, 0o600)
            copied += [NETMON_SCRIPT, NETMON_RC]
            print(f"    + /{NETMON_RC} (connectivity-check UA -> Android, no x86 host leak)")
    if machinery:
        everything = mode == "base"
        framework, file_mode = cp_bytes(cid, "system/framework/framework.jar")
        if framework is None:
            sys.exit("App profile overrides require system/framework/framework.jar in the base image")
        dst = _stage_file(ctx, "system/framework/framework.jar", framework, file_mode)
        try:
            abi_framework.patch_framework_jar(
                dst, api=api or int(p["sdk"]),
                architecture=everything or architecture, display=True,
                camera=everything or a.camera_spoof, memory=everything or profile_ram is not None,
                widevine=everything or a.widevine,
                telephony=everything or a.connectivity,
                system_server_root_group=bool(native_bridge),
                screenshots=True,
            )
        except Exception as e:
            sys.exit(f"App profile framework patch failed: {e}")
        framework_copies.append("COPY system/framework/framework.jar /system/framework/framework.jar")
        print("    + /system/framework/framework.jar (app profile hooks)")
        if everything or a.connectivity:
            # Wi-Fi and connectivity live in their APEX jars (flattened on these bases).
            for jar, patches in ((network_profile.WIFI_JAR, network_profile.WIFI_PATCHES),
                                 (network_profile.CONNECTIVITY_JAR, network_profile.CONNECTIVITY_PATCHES)):
                data, file_mode = cp_bytes(cid, jar)
                if data is None:
                    sys.exit(f"--connectivity needs /{jar} in the base image (a flattened APEX)")
                dst = _stage_file(ctx, jar, data, file_mode)
                try:
                    abi_framework.patch_jar(dst, api or int(p["sdk"]), network_profile.pending(patches))
                except Exception as e:
                    sys.exit(f"--connectivity patch of /{jar} failed: {e}")
                framework_copies.append(f"COPY {jar} /{jar}")
                print(f"    + /{jar} (reports Wi-Fi to apps)")
        if everything or a.widevine:
            # MediaDrm's property natives are renamed; libmedia_jni registers them by name.
            for lib in drm_profile.MEDIA_JNI:
                data, file_mode = cp_bytes(cid, lib)
                if data is None:
                    continue
                try:
                    data = drm_profile.patch_media_jni(data)
                except RuntimeError as e:
                    sys.exit(f"Widevine identity: {e}")
                _stage_file(ctx, lib, data, file_mode)
                framework_copies.append(f"COPY {lib} /{lib}")
                print(f"    + /{lib} (MediaDrm property natives renamed for Widevine identity)")
        if everything or a.uname_spoof:
            # Inert until the architecture service binds them over the runtime's libc.
            for arch, source in (
                ("libc64.so", "system/apex/com.android.runtime/lib64/bionic/libc.so"),
                ("libc32.so", "system/apex/com.android.runtime/lib/bionic/libc.so"),
                # The arm64 guest libc the translator runs: its uname() is a direct
                # syscall (not proxied to the host), so apps read the host kernel
                # unless this copy is patched too. Optional: only present when the
                # image ships a translator.
                ("libc_arm64.so", "system/lib64/arm64/libc.so"),
            ):
                libc, file_mode = cp_bytes(cid, source)
                if libc is None:
                    if arch == "libc_arm64.so":
                        continue      # no arm64 translator in this base; nothing to patch
                    sys.exit(f"uname spoofing requires {source} in the base image")
                try:
                    # every profile of a base image shares its Android release
                    libc = uname_spoof.patch_libc_bytes(
                        libc, arch_spoof.kernel_release((p or {}).get("release") or SDK_RELEASES.get(api)),
                        arch_spoof.KERNEL_VERSION)
                except Exception as e:
                    sys.exit(f"uname libc patch failed for {source}: {e}")
                _stage_file(ctx, f"system/etc/archspoof/{arch}", libc, file_mode)
                copied.append(f"system/etc/archspoof/{arch}")
                print(f"    + /system/etc/archspoof/{arch} (app-scoped uname)")
        if everything or profile_ram is not None:
            binary = os.path.join(ctx, memory_profile.MEMINFO_BINARY)
            os.makedirs(os.path.dirname(binary), exist_ok=True)
            try:
                memory_profile.build_meminfo_helper(binary)
            except Exception as e:
                sys.exit(f"/proc/meminfo layer failed: {e}")
            copied.append(memory_profile.MEMINFO_BINARY)
            print(f"    + /{memory_profile.MEMINFO_BINARY} (/proc/meminfo server)")
    if profile and profile_ram is not None:
        write_ctx_file(ctx, memory_profile.MEMINFO_RC,
                       memory_profile.meminfo_rc(profile_ram, arm64=not a.no_arch_spoof), 0o644)
        copied.append(memory_profile.MEMINFO_RC)
        print(f"    + /{memory_profile.MEMINFO_RC} (/proc/meminfo reports {profile_ram} MiB to apps)")
    if profile and not a.no_arch_spoof and p.get("width") and p.get("height"):
        binary = os.path.join(ctx, touch_profile.BINARY)
        os.makedirs(os.path.dirname(binary), exist_ok=True)
        try:
            touch_profile.build_helper(binary)
        except Exception as e:
            sys.exit(f"touch panel layer failed: {e}")
        copied.append(touch_profile.BINARY)
        write_ctx_file(ctx, touch_profile.RC, touch_profile.rc(p), 0o644)
        copied.append(touch_profile.RC)
        print(f"    + /{touch_profile.BINARY} (touchscreen input device {touch_profile.device_name(p)})")
    if profile and not a.no_arch_spoof:
        # A library preloaded into zygote: ARM-style NaNs (fp_nan.c) and the profile's
        # CPU ABI properties for native readers in app processes (prop_view.c).
        try:
            with tempfile.TemporaryDirectory(prefix="redro-fp-") as tmp:
                for path, built in fp_profile.build(tmp).items():
                    with open(built, "rb") as source:
                        _stage_file(ctx, path, source.read(), 0o644)
                    copied.append(path)
            zygotes = 0
            for rc in ZYGOTE_RCS:
                data, file_mode = cp_bytes(cid, rc)
                if data is None:
                    continue
                write_ctx_file(ctx, rc, fp_profile.preload(data.decode()), file_mode)
                copied.append(rc)
                zygotes += 1
            if not zygotes:
                raise RuntimeError("the base has no init.zygote*.rc")
            print(f"    + /{fp_profile.PATHS['x86_64']} (preloaded into zygote: floating-point NaNs as on ARM, "
                  "native property reads in apps follow the profile's ABI)")
        except Exception as e:
            sys.exit(f"ARM NaN layer failed: {e}")
    if profile and not getattr(a, "no_attest_fix", False):
        # The software key-attestation chain: re-issue the expired EC intermediate
        # (and its root) so attestation no longer fails CertificateExpiredException.
        if not attest_cert.available():
            sys.exit("attestation fix needs the 'cryptography' module; install it or pass --no-attest-fix")
        try:
            seed = a.__dict__.get("seed") or f"{p.get('id', '')}:{a.__dict__.get('name') or ''}"
            for path in attest_cert.stage(lambda c, f: cp_bytes(c, f),
                                          lambda f, d, m: _stage_file(ctx, f, d, m), cid, seed):
                copied.append(path)
                print(f"    + /{path} (software attestation EC chain re-issued, not expired)")
        except Exception as e:
            sys.exit(f"attestation chain fix failed: {e}")
    if profile and not getattr(a, "no_attest_fix", False):
        # The software keymaster mints every attestation leaf's RootOfTrust as
        # unlocked/unverified/zero; rewrite it to Verified/locked/non-zero so the
        # attested boot state matches the (locked) boot properties. TEE stays a
        # software security level -- this does not touch it.
        try:
            seed = a.__dict__.get("seed") or f"{p.get('id', '')}:{a.__dict__.get('name') or ''}"
            for path in attest_rot.stage(lambda c, f: cp_bytes(c, f),
                                         lambda f, d, m: _stage_file(ctx, f, d, m), cid, seed):
                copied.append(path)
                print(f"    + /{path} (attestation RootOfTrust: Verified, locked, non-zero)")
        except Exception as e:
            sys.exit(f"attestation root-of-trust fix failed: {e}")
    if profile and not getattr(a, "no_tts", False):
        try:
            for path, (data, file_mode) in tts_profile.files(tts_profile.fetch()).items():
                _stage_file(ctx, path, data, file_mode)
                copied.append(path)
            print(f"    + /{tts_profile.APP_DIR} (text-to-speech engine, so apps and browsers list voices)")
        except Exception as e:      # offline on first use: the phone works, without voices
            print(f"[!] no text-to-speech engine staged ({e}); speech voices stay empty")
    if profile and a.health:
        service = health_service(cid)
        if service is None:
            sys.exit("--health needs the base image's health HAL service (vendor/etc/init/*health*.rc)")
        for path, (content, file_mode) in health_profile.simulator_files(p, service).items():
            write_ctx_file(ctx, path, content, file_mode)
            copied.append(path)
        print(f"    + battery simulator for {service} ({health_profile.battery_capacity_mah(p)} mAh)")
    gapps_staged = False
    if machinery and not getattr(a, "no_gapps", False):
        archive = gapps.find_zip(getattr(a, "gapps_zip", None))
        if archive:
            try:
                payload = gapps.stage(archive)
            except Exception as e:
                sys.exit(f"GApps staging failed: {e}")
            for path, (data, file_mode) in payload.items():
                _stage_file(ctx, path, data, file_mode)
                copied.append(path)
            gapps_staged = True
            print(f"    + MindTheGapps from {os.path.basename(archive)} (Phonesky, GmsCore, GSF; RedroGmsAdId stub disabled)")
        elif getattr(a, "gapps_zip", None):
            sys.exit(f"GApps zip not found: {a.gapps_zip}")
        else:
            print("[i] no MindTheGapps zip in ~/.cache/redroid/gapps or REDRO_GAPPS_ZIP; keeping the non-GMS Advertising ID stub")
    if machinery:
        # Non-GMS Advertising ID provider: a stub com.google.android.gms system
        # app answering AdvertisingIdClient with a serial-derived (so seed-derived)
        # GAID. Stock bases have no GMS, so apps otherwise get nothing.  When
        # MindTheGapps is baked in, the real Google-signed GmsCore services the
        # advertising ID and this stub must not shadow it.
        if not gapps_staged:
            stub = os.path.join(HERE, "benchmarks", "gms_stub", "gms-stub.apk")
            if os.path.isfile(stub):
                dest = "system/app/RedroGmsAdId/RedroGmsAdId.apk"
                with open(stub, "rb") as f:
                    _stage_file(ctx, dest, f.read(), 0o644)
                copied.append(dest)
                print("    + /system/app/RedroGmsAdId (non-GMS Advertising ID provider)")
        # gl-spoof reports GL_VENDOR "ARM"/"Qualcomm"/"Imagination Technologies"; keep
        # Skia (HWUI, SurfaceFlinger) from treating ANGLE-on-SwiftShader as that driver
        # and enabling client-side dynamic buffers, which corrupts rendering.
        if a.gl_spoof:
            for f in gles_profile.SKIA_FILES:
                data, file_mode = cp_bytes(cid, f)
                if data is None:
                    continue
                try:
                    patched, vendors = gles_profile.neutralize_skia_vendors(data)
                except RuntimeError as e:
                    sys.exit(f"gl-spoof: /{f}: {e}")
                if not vendors:
                    print(f"    ! /{f}: no Skia GL_VENDOR literals found; rendering may break under a spoofed vendor")
                    continue
                _stage_file(ctx, f, patched, file_mode)
                copied.append(f)
                print(f"    + /{f} (Skia generic GL path; neutralized {', '.join(vendors)})")
        # Redroid ships a setuid su in /system/xbin. Android 13+ bases keep that
        # directory closed to app UIDs; close it on bases where apps can traverse it.
        xbin = dir_mode(cid, "system/xbin")
        if xbin is not None and xbin & 0o007:
            write_ctx_file(ctx, HIDE_ROOT_RC,
                           "# Hide /system/xbin/su from app UIDs, as Android 13+ Redroid bases do.\n"
                           "on post-fs-data\n    chmod 0750 /system/xbin\n", 0o644)
            copied.append(HIDE_ROOT_RC)
            print(f"    + /{HIDE_ROOT_RC} (/system/xbin {xbin:o} -> 750)")
        # USB debugging reads as off to apps (setting + mDNS record); adb over TCP stays up.
        h_script, h_rc = adb_harden_files()
        write_ctx_file(ctx, ADB_HARDEN_SCRIPT, h_script, 0o700)
        write_ctx_file(ctx, ADB_HARDEN_RC, h_rc, 0o600)
        copied += [ADB_HARDEN_SCRIPT, ADB_HARDEN_RC]
        print(f"    + /{ADB_HARDEN_RC} (adb_enabled -> 0, no _adb._tcp mDNS record; adbd tcp kept up)")
        bridge_present = native_bridge and any(
            path_exists(cid, f"system/{lib}/{native_bridge}") for lib in ("lib64", "lib"))
        if native_bridge:
            # Stock Redroid 15 names libnb.so but ships no translator; load nothing there.
            bridge_load = (hide_native_bridge(cid, ctx, copied) if bridge_present else None) or native_bridge
            zygotes = 0
            for rc in ZYGOTE_RCS if bridge_present else ():
                data, file_mode = cp_bytes(cid, rc)
                if data is None:
                    continue
                text = data.decode()
                patched = text.replace(" -Xzygote ", f" -Xzygote -XX:NativeBridge={bridge_load} ")
                if patched == text:
                    sys.exit(f"Native bridge hiding: /{rc} has no -Xzygote option")
                write_ctx_file(ctx, rc, patched, file_mode)
                copied.append(rc)
                zygotes += 1
            if bridge_present and not zygotes:
                sys.exit("Native bridge hiding: the base has no init.zygote*.rc")
        # The native bridge configuration and the framework's profile values live in a
        # property area that app UIDs cannot open, so apps see them as unset.
        contexts, file_mode = cp_bytes(cid, PROPERTY_CONTEXTS)
        if contexts is None:
            sys.exit(f"Hidden properties: the base has no /{PROPERTY_CONTEXTS}")
        decoded = contexts.decode()
        if native_bridge:
            # The x86/x86_64 dex2oat ISA props carry *exact* context entries in the
            # base (dalvik_config_prop); an exact match always beats an appended
            # prefix, so relabel those lines in place to the system-only area.
            decoded, relabelled = re.subn(
                r"(?m)^(dalvik\.vm\.isa\.x86(?:_64)?\.(?:variant|features)[ \t]+)u:object_r:\w+:s0",
                r"\g<1>" + SYSTEM_ONLY_CONTEXT, decoded)
            if not relabelled:
                sys.exit("Hidden ISA props: no exact dalvik.vm.isa.x86* entries in " + PROPERTY_CONTEXTS)
        names = (SYSTEM_ONLY_PROPS if native_bridge else ()) + (runtime_profile.PREFIX,)
        lines = "".join(f"{name} {SYSTEM_ONLY_CONTEXT}\n" for name in names)
        write_ctx_file(ctx, PROPERTY_CONTEXTS,
                       decoded.rstrip("\n") + "\n# Redro: system-only properties\n" + lines, file_mode)
        copied.append(PROPERTY_CONTEXTS)
        # Android 14 and later also keep an appcompat copy of every property area.
        areas = [f"/dev/__properties__/{SYSTEM_ONLY_CONTEXT}",
                 f"/dev/__properties__/appcompat_override/{SYSTEM_ONLY_CONTEXT}"]
        write_ctx_file(ctx, SYSTEM_ONLY_RC,
                       "# Keep native bridge configuration readable by root only (bionic requires a root group).\non early-init\n"
                       + "".join(f"    chown root root {area}\n    chmod 0440 {area}\n" for area in areas), 0o644)
        copied.append(SYSTEM_ONLY_RC)
        if native_bridge:
            loading = "via zygote option" if bridge_present else "absent from base, not loaded"
            print(f"    + native bridge {native_bridge} {loading}; {NATIVE_BRIDGE_PROP}=0; "
                  f"{', '.join(SYSTEM_ONLY_PROPS)}, dalvik.vm.isa.x86* system-only")
    if profile and a.audio:
        source = audio_profile.PRIMARY_POLICY
        config, file_mode = cp_bytes(cid, source)
        if config is None:
            sys.exit(f"--audio requires /{source} in the base image")
        try:
            policy = audio_profile.patch_primary_policy(config)
        except ValueError as error:
            sys.exit(f"Audio policy patch failed: {error}")
        if policy != config:
            _stage_file(ctx, source, policy, file_mode)
            copied.append(source)
            print(f"    + /{source} (phone audio output ports)")
    df += [f"FROM {a.base}"] + [f"COPY {c} /{c}" for c in copied] + framework_copies
    # HAL rename layer: ro.hardware=redroid -> the device's real board name
    if profile and a.hal_rename:
        hal_libs = ["vendor/lib64/hw/gralloc.redroid.so", "vendor/lib64/hw/hwcomposer.redroid.so",
                    "vendor/lib/hw/gralloc.redroid.so", "vendor/lib/hw/hwcomposer.redroid.so"]
        for lib in hal_libs:
            # A base image's hwcomposer already carries the display rename.
            data, _ = cp_bytes(cid, lib)
            if data is None: continue
            newname = lib.replace("redroid", hw)
            _stage_file(ctx, newname, data, 0o644)
            df.append(f"COPY {newname} /{newname}")
            print(f"    + /{newname} (hal-rename)")
        if host_gpu:
            gpu_host.stage_gralloc(lambda f, d, m: _stage_file(ctx, f, d, m),
                                   lambda path: cp_bytes(cid, path), hw)
        # init reads ro.hardware from the boot argument
        df.append(f'ENTRYPOINT ["/init","qemu=1","androidboot.hardware={hw}"]')
        boot["androidboot.hardware"] = hw
        print(f"    + androidboot.hardware={hw}")
    # display-prop rename layer: ro.boot.redroid_* -> ro.boot.display_*
    if machinery and a.disp_rename:
        for f in DISP_FILES:
            data, file_mode = cp_bytes(cid, f)
            if data is None: continue
            dst = _stage_file(ctx, f, data, file_mode)
            n = patch_disp_token(dst)
            df.append(f"COPY {f} /{f}"); print(f"    + /{f} (disp-rename, {n} hit, mode {file_mode:o})")
        # the HAL-renamed hwcomposer copies are already staged in ctx -> patch in place
        if profile and a.hal_rename:
            for lib in (f"vendor/lib64/hw/hwcomposer.{hw}.so", f"vendor/lib/hw/hwcomposer.{hw}.so"):
                pth = os.path.join(ctx, lib)
                if os.path.exists(pth): print(f"    ~ /{lib} (disp-rename, {patch_disp_token(pth)} hit)")
        df.append(f'LABEL {DISPLAY_PREFIX_LABEL}="display"')
    # Patch Vulkan's identity. ANGLE can incorporate it into its separate GLES strings.
    if profile and a.gl_spoof:
        gpu = gpu_name(p)
        # GL_RENDERER / GL_VENDOR as the device's driver reports them (the catalog records
        # them from WebGL), e.g. "Adreno (TM) 750"; gpu_name() keys the Vulkan ID table.
        gl_renderer = str(p.get("webgl_renderer") or gpu).strip()
        gl_vendor = p.get("webgl_vendor")
        # GL_VERSION in the driver family's format; the ES version stays what the
        # base's renderer implements (ANGLE 3.1, SwiftShader 3.0).
        built = datetime.datetime.fromtimestamp(int(build_date(p)[1]), datetime.timezone.utc)
        seed = int(_h(p, "gl-version"), 16)
        for f in GL_FILES:
            data, file_mode = cp_bytes(cid, f)
            if data is None: continue
            dst = _stage_file(ctx, f, data, file_mode)
            strings, ids, vk_ids = patch_gl(dst, gpu, p)
            df.append(f"COPY {f} /{f}")
            print(f"    + /{f} (gl-spoof -> {gpu}, {strings} strings, {ids} Vulkan ID records)")
            if not vk_ids:
                print(f"    ! no Vulkan IDs known for {gpu}; add gpu_vendor_id and gpu_device_id to the profile")
        for f in GLES_FILES:
            data, file_mode = cp_bytes(cid, f)
            if data is None:
                continue
            es = "3.0" if "swiftshader" in f else "3.1"
            gl_version = gles_profile.driver_version(gl_renderer, es, seed, built)
            patched = (gles_profile.patch_swiftshader_identity(data, gl_renderer, gl_vendor, gl_version)
                       if "swiftshader" in f
                       else gles_profile.patch_angle_identity(data, gl_renderer, gl_vendor, gl_version))
            if patched is None:
                print(f"    ! GLES identity unavailable for /{f} and {gl_renderer}")
                continue
            _stage_file(ctx, f, patched, file_mode)
            df.append(f"COPY {f} /{f}")
            print(f"    + /{f} (GLES {gl_vendor or 'vendor'} / {gl_renderer})")
    if profile and getattr(a, "host_gpu", False) and host_gpu:
        for line in host_gpu[1]:
            print(f"    {line}")
    # HAL layers: inject ported Cuttlefish HALs (sensors/health/gnss) as assets
    hal_sets = []
    if profile and a.sensors: hal_sets.append(("sensors", SENSOR_ASSETS))
    if profile and a.gnss:    hal_sets.append(("gnss", GNSS_ASSETS))
    if profile and a.nfc:     hal_sets.append(("nfc", NFC_ASSETS))
    if profile and a.lights:  print("    ! --lights installs nothing: the ported lights HAL failed on Android 14 and apps cannot detect it")
    if profile and a.vibrator: hal_sets.append(("vibrator", VIBRATOR_ASSETS))
    if machinery and a.vibrator:
        # The service links vibrator-V2-ndk; Android 14 ships it only under /system,
        # which vendor processes cannot load. Copy the base's own library to /vendor.
        lib = "android.hardware.vibrator-V2-ndk.so"
        if not path_exists(cid, f"vendor/lib64/{lib}"):
            data, _ = cp_bytes(cid, f"system/lib64/{lib}")
            if data is None:
                sys.exit(f"--vibrator needs {lib} in the base image")
            _stage_file(ctx, f"vendor/lib64/{lib}", data, 0o644)
            df.append(f"COPY vendor/lib64/{lib} /vendor/lib64/{lib}")
            print(f"    + /vendor/lib64/{lib} (vibrator interface for vendor processes)")
    if profile and a.camera_spoof: hal_sets.append(("camera", CAMERA_ASSETS))
    if profile and a.fingerprint: hal_sets.append(("fingerprint", FINGERPRINT_ASSETS))
    for label, assets in hal_sets:
        for asset, (dest, file_mode) in assets.items():
            src = os.path.join(ASSETS_DIR, asset)
            if not os.path.exists(src):
                print(f"    ! missing asset {asset} -- skipping {label} layer"); break
            with open(src, "rb") as source:
                data = source.read()
            if label == "sensors" and asset.endswith("sensors-service.example"):
                try:
                    data, changed = sensor_metadata.patch_sensor_metadata(data, p)
                except Exception as e:
                    sys.exit(f"Sensor metadata patch failed: {e}")
                if changed:
                    print(f"    ~ sensor metadata: {', '.join(changed)}")
                else:
                    print("    ! generic sensor metadata retained; profile may set sensor_metadata")
            _stage_file(ctx, dest, data, file_mode)
            df.append(f"COPY {dest} /{dest}"); print(f"    + /{dest} ({label}, {file_mode:o})")
    if profile and a.gms_checkin:
        for path, (content, file_mode) in gms_checkin.files().items():
            write_ctx_file(ctx, path, content, file_mode)
            df.append(f"COPY {path} /{path}")
            print(f"    + /{path} (first-boot GSF check-in)")
    if machinery and a.block_rootfs:
        helper = block_rootfs.build_pivot_helper()
        dest = "system/bin/redroid-rootfs-pivot"
        staged = os.path.join(ctx, dest)
        os.makedirs(os.path.dirname(staged), exist_ok=True)
        shutil.copyfile(helper, staged)
        os.chmod(staged, 0o755)
        df.append(f"COPY {dest} /{dest}")
        df.append('LABEL io.redro.block-rootfs="true"')
        print("    + /system/bin/redroid-rootfs-pivot (static ext4 root switch)")
    if profile and a.block_rootfs:
        rc_asset = os.path.join(ASSETS_DIR, "blockroot/zz_fb_permissions.rc")
        rc_dest = "system/etc/init/zz_fb_permissions.rc"
        if not os.path.isfile(rc_asset):
            sys.exit("--block-rootfs init rules are missing")
        rc_staged = os.path.join(ctx, rc_dest)
        os.makedirs(os.path.dirname(rc_staged), exist_ok=True)
        shutil.copyfile(rc_asset, rc_staged)
        os.chmod(rc_staged, 0o644)
        df.append(f"COPY {rc_dest} /{rc_dest}")
        print(f"    + /{rc_dest} (ext4 framebuffer permissions)")
    if mode == "profile":
        return boot
    if mode == "base":
        df.append(f'LABEL {BASE_LABEL}="{api}"')
    with open(os.path.join(ctx, "Dockerfile"), "w") as target:
        target.write("\n".join(df) + "\n")
    tag = a.tag or (f"redroid-id:{p['id']}" if profile else f"redro-base:{api}")
    if subprocess.run(["docker","build","-t",tag,ctx],text=True).returncode: sys.exit("build failed")
    print(f"[+] image : {tag}")
    if mode == "base":
        print(f"[i] base image: launch any SDK {api} profile from it with `run --image {tag}`.")
    elif not (a.hal_rename and a.disp_rename):
        # report residual non-identity leaks the image build CANNOT fix (HAL/display)
        print(f"[i] residual redroid refs remain -> add --hal-rename (ro.hardware) and --disp-rename (ro.boot.redroid_*) for 0 getprop leaks.")
    else:
        print("[i] full-spoof build: identity + abi + HAL rename + display rename.")

# The machinery of every layer; profiles choose their layers at launch.
BASE_LAYERS = ("abi_decouple", "uname_spoof", "hal_rename", "disp_rename", "gl_spoof", "sensors",
               "health", "gnss", "nfc", "vibrator", "audio", "widevine", "fingerprint",
               "camera_spoof", "connectivity", "block_rootfs")
PROFILE_LAYERS = tuple(layer for layer in BASE_LAYERS if layer != "disp_rename") + (
    "abi_spoof", "gms_checkin", "lights")


def cmd_base(a):
    """One image for every profile of an SDK: the patched framework and libraries, no profile."""
    if a.base is None:
        release = REDROID_RELEASES.get(str(a.sdk))
        if release is None:
            sys.exit(f"No default redroid image for SDK {a.sdk}. Use --base with an SDK {a.sdk} image.")
        a.base = f"redroid/redroid:{release}-latest"
    for layer in BASE_LAYERS:
        setattr(a, layer, True)
    a.abi_spoof = a.no_arch_spoof = a.lights = a.gms_checkin = False
    print(f"[*] base    : {a.base}")
    propmap = extract(a.base)
    if not propmap: sys.exit("no build.prop extracted from base")
    base = base_atoms(propmap)
    if base["sdk"] and base["sdk"] != str(a.sdk):
        sys.exit(f"{a.base} is SDK {base['sdk']}, not {a.sdk}")
    with tempfile.TemporaryDirectory(prefix="redroid-base-") as ctx:
        _build_image(a, None, propmap, base, ctx, mode="base")
    # The patched jars invalidate the image's precompiled framework; rebuild it.
    try:
        boot_speed.optimize(a.tag or f"redro-base:{a.sdk}", a.base, BOOT_IMAGE_POOL)
    except RuntimeError as e:
        print(f"[!] boot image not rebuilt ({e}); phones boot ~5 s slower. Retry with `optimize`.")


BOOT_IMAGE_POOL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mobile_fingerprints_a14.json")


def cmd_optimize(a):
    """Rebuild an existing base image's boot image and add the netd wrappers (see boot_speed.py)."""
    labels = (block_rootfs.inspect_image(a.image).get("Config") or {}).get("Labels") or {}
    sdk = labels.get(BASE_LABEL)
    if not sdk:
        sys.exit(f"{a.image} is not a redro base image")
    upstream = a.base or (f"redroid/redroid:{REDROID_RELEASES[sdk]}-latest" if sdk in REDROID_RELEASES else None)
    if not upstream:
        sys.exit(f"No default redroid image for SDK {sdk}. Pass --base, the image {a.image} was built from.")
    try:
        boot_speed.optimize(a.image, upstream, BOOT_IMAGE_POOL, force=a.force)
    except RuntimeError as e:
        sys.exit(f"optimize: {e}")


def overlay_tar(ctx):
    """The staged files as a root-owned tar. Directories are left out, so existing
    directories keep their ownership and modes."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for root, _dirs, files in os.walk(ctx):
            for name in sorted(files):
                path = os.path.join(root, name)
                info = tar.gettarinfo(path, arcname=os.path.relpath(path, ctx))
                info.uid = info.gid = 0
                info.uname = info.gname = "root"
                with open(path, "rb") as source:
                    tar.addfile(info, source)
    return buffer.getvalue()


def render_profile(a, p, image, cid=None):
    """The profile's files for a base image as a tar, read from container cid or a temporary one."""
    a.base = image
    owned = cid is None
    if owned:
        cid = subprocess.run(["docker", "create", image], check=True, text=True, capture_output=True).stdout.strip()
    try:
        propmap = extract(image, cid)
        if not propmap: sys.exit(f"no build.prop found in {image}")
        with tempfile.TemporaryDirectory(prefix="redroid-profile-") as ctx:
            _build_image(a, p, propmap, base_atoms(propmap), ctx, mode="profile", cid=cid)
            return overlay_tar(ctx)
    finally:
        if owned:
            subprocess.run(["docker", "rm", cid], capture_output=True)


def apply_profile(a, p, cid, image):
    """Write the profile's files into the created, not yet started, container."""
    overlay = render_profile(a, p, image, cid)
    r = subprocess.run(["docker", "cp", "-", f"{cid}:/"], input=overlay, capture_output=True)
    if r.returncode:
        sys.exit(f"profile copy failed: {r.stderr.decode(errors='replace').strip()}")
    print(f"[*] profile : {len(overlay) // 1024} KiB copied into {cid[:12]}")


# Tokens that betray a container/emulator rather than a phone; none may surface
# to an app in getprop, /proc/cpuinfo, or an app process's /proc/self/maps.
EMULATOR_TOKENS = ("redroid", "goldfish", "ranchu", "ndk_translation", "houdini", "vbox86", "genymotion")
# Desktop/software GPU stack names that must not surface in the reported GL identity.
HOST_GPU_TOKENS = ("mesa", "intel", "gallium", "iris", "radeon", "amd", "nvidia", "nouveau",
                   "llvmpipe", "swiftshader", "virgl", "virtio")


def _guest(container, *cmd, app_uid=False):
    """Run a command in the guest, optionally from an app UID (10087)."""
    full = ["docker", "exec", container]
    if app_uid:
        full += ["/system/xbin/su", "10087,10087,3003"]
    return subprocess.run(full + list(cmd), text=True, capture_output=True).stdout


def _tells(text):
    return sorted({t for t in EMULATOR_TOKENS if t in (text or "")})


def audit_surfaces(c, p, ident, app, probe=None):
    """Collect an instance's app-visible surfaces and return a list of
    (ok, name, detail) checks. Split out so tests can drive it with a stub
    guest. The probe is (re)launched to read API-only surfaces (GL strings,
    sensor count, Widevine identity, coherence)."""
    results = []
    def check(name, ok, detail=""):
        results.append((bool(ok), name, detail))

    check("container booted", _guest(c, "getprop", "sys.boot_completed").strip() == "1")

    # --- shell surfaces (getprop, /proc, uname, HAL list, ANDROID_ID) ---
    serial = _guest(c, "getprop", "ro.serialno").strip()
    if ident.serialno():
        want = ident.serialno()
        check("ro.serialno is seed-derived", serial == want, f"{serial!r} vs {want!r}")

    arch = _guest(c, "uname", "-m", app_uid=True).strip()
    check("uname reports aarch64", arch == "aarch64", arch)

    props = _guest(c, "getprop", app_uid=True)
    check("getprop (app UID) free of emulator tells", not _tells(props), ",".join(_tells(props)))
    check("no app-visible ro.redro.* properties", "ro.redro." not in props)
    # A real ARM phone exposes no x86 dex2oat ISA props; an anti-fraud read of
    # dalvik.vm.isa.x86* must come back unset, not x86_64 (contradicting arm64 Build).
    isa_x86 = sorted(l for l in props.splitlines() if "dalvik.vm.isa.x86" in l)
    check("x86 ISA props hidden from apps", not isa_x86, ",".join(isa_x86))

    for proc in ("/proc/cpuinfo", "/proc/version"):
        text = _guest(c, "cat", proc, app_uid=True)
        check(f"{proc} free of emulator tells", not _tells(text), ",".join(_tells(text)))

    hal = _guest(c, "lshal", "--neat", "-i") or _guest(c, "lshal")
    check("HAL list free of emulator tells", not _tells(hal), ",".join(_tells(hal)))

    sensors = _guest(c, "dumpsys", "sensorservice")
    check("sensor service free of emulator tells", not _tells(sensors), ",".join(_tells(sensors)))

    # A real ARM device has no ARM-translation binfmt_misc entries; the masked
    # view must show none (and none naming the translator), host-independently.
    binfmt = _guest(c, "ls", "/proc/sys/fs/binfmt_misc/", app_uid=True)
    arm_entries = [e for e in binfmt.split() if e in ("arm64_exe", "arm64_dyn", "arm_exe", "arm_dyn")]
    check("binfmt_misc view free of ARM-translation entries", not arm_entries and not _tells(binfmt),
          ",".join(arm_entries + _tells(binfmt)))

    aid = _guest(c, "settings", "get", "secure", "android_id").strip()
    if ident.android_id():
        want_aid = ident.android_id()
        check("ANDROID_ID is seed-derived", aid == want_aid, f"{aid} vs {want_aid}")
    else:
        check("ANDROID_ID present", bool(aid) and aid.lower() not in ("null", "9774d56d682e549c"), aid)

    if ident.mac_address("eth0"):
        mac = _guest(c, "cat", "/sys/class/net/eth0/address").strip()
        want_mac = ident.mac_address("eth0")
        check("eth0 MAC is seed-derived", mac == want_mac, f"{mac} vs {want_mac}")

    # --- app-API surfaces via the probe ---
    if probe:
        _guest(c, "mkdir", "-p", "/data/local/tmp")
        subprocess.run(["docker", "cp", probe, f"{c}:/data/local/tmp/probe.apk"], capture_output=True)
        # Uninstall first: a stale, differently-signed probe in persistent /data
        # makes `pm install -r` fail on the signature and keep the old build.
        _guest(c, "pm", "uninstall", app)
        _guest(c, "pm", "install", "-r", "/data/local/tmp/probe.apk")
    _guest(c, "logcat", "-c")
    _guest(c, "am", "start", "-W", "-n", f"{app}/.ProbeActivity",
           "--ez", "measure_hardware", "true", "--ez", "measure_gles", "true")
    # The probe may retry the Advertising ID bind (provider cold start), so poll
    # for the report rather than assuming a fixed delay.
    import time as _t
    report = None
    for _ in range(25):
        _t.sleep(2)
        for line in _guest(c, "logcat", "-d", "-s", "RedroProfileProbe:I").splitlines():
            stripped = line.split("RedroProfileProbe: ", 1)[-1].strip()
            if stripped.startswith("{"):
                try:
                    report = json.loads(stripped)
                except ValueError:
                    pass
        if report is not None:
            break

    pid = _guest(c, "pidof", app).strip().split()
    if pid:
        maps = _guest(c, "cat", f"/proc/{pid[0]}/maps")
        check(f"{app} /proc/self/maps free of translator/emulator tells", not _tells(maps), ",".join(_tells(maps)))
        check("neutral native bridge is mapped (apps still run)", "libarm_compat_core" in maps)
    else:
        check(f"app {app} running (pass --probe to install it)", False)

    if report is None:
        check("probe report captured (GL/sensors/Widevine)", False)
        return results

    sys.path.insert(0, os.path.join(HERE, "benchmarks", "profile_probe"))
    import verify as probe_verify
    check("coherence invariants hold", not probe_verify.check_report(p, report),
          "; ".join(probe_verify.check_report(p, report)[:3]))

    gles = report.get("gles", {}) or {}
    gl_text = " ".join(str(gles.get(k, "")) for k in ("vendor", "renderer", "version"))
    check("GL strings present", bool(gles.get("renderer")), str(gles)[:80])
    check("GL strings free of emulator tells", not _tells(gl_text), ",".join(_tells(gl_text)))
    host_tells = sorted({t for t in HOST_GPU_TOKENS if t in gl_text.lower()})
    check("GL strings free of host GPU driver tells", not host_tells, ",".join(host_tells))
    renderer = str(p.get("webgl_renderer") or gpu_name(p)).strip()
    check("GL_RENDERER is the profile's GPU", gles.get("renderer") == renderer,
          f"{gles.get('renderer')!r} != {renderer!r}")

    check("sensor list present", isinstance(report.get("sensor_count"), int) and report["sensor_count"] > 0,
          str(report.get("sensor_count")))

    wv = report.get("widevine", {}) or {}
    check("Widevine identity present", bool(wv.get("systemId")) and bool(wv.get("device_unique_id")))
    check("Widevine CDM props coherent (Google vendor + security level)",
          wv.get("vendor") == "Google" and bool(wv.get("securityLevel")),
          f"vendor={wv.get('vendor')} level={wv.get('securityLevel')}")
    wv_text = " ".join(str(v) for v in wv.values())
    check("Widevine props free of emulator tells", not _tells(wv_text), ",".join(_tells(wv_text)))
    if ident.active() and serial:
        salt = runtime_profile.widevine_salt(p)
        want_id = ident.widevine_device_id() or hashlib.sha256(f"{salt}:{serial}".encode()).hexdigest()
        check("Widevine deviceUniqueId is seed-derived",
              wv.get("device_unique_id") == want_id, f"{wv.get('device_unique_id')} vs {want_id}")
        # GAID: the stub returns a pinned value (from its own files dir) when
        # --identity set one, else it derives from the serial.
        want_gaid = ident.pinned("gaid") or seed_identity.gaid_from_serial(serial)
        check("Advertising ID (GAID) is seed-derived (non-GMS stub)",
              report.get("advertising_id") == want_gaid, f"{report.get('advertising_id')} vs {want_gaid}")
    return results


def cmd_audit(a):
    """Boot-time regression gate: dump an instance's app-visible surfaces and
    assert the seed identity holds, coherence invariants hold, and no
    container/emulator tell leaks."""
    pool = load_pool(a.__dict__.get("from")); p = select(pool, a); validate(p)
    results = audit_surfaces(a.name, p, identity_of(a), a.app, probe=a.__dict__.get("probe"))
    print(f"[*] audit {a.name} ({p['marketname']}" + (f", seed={a.seed}" if a.seed else "") + ")")
    for ok, name, detail in results:
        print(f"    {'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not ok else ""))
    failed = [name for ok, name, _ in results if not ok]
    if failed:
        sys.exit(f"[!] audit FAILED: {len(failed)} check(s): {', '.join(failed)}")
    print(f"[+] audit passed: {len(results)} checks")


def selinux_shim():
    """On an SELinux-enforcing host, Docker's spc_t has no binder permissions, so
    Android can't boot. ~/redroid-fedora's shim (or $REDRO_SELINUX_SHIM's dir)
    fixes that with no host changes. Returns its paths, or None if not needed."""
    try:
        enforcing = open("/sys/fs/selinux/enforce").read().strip() == "1"
    except OSError:
        enforcing = False
    root = os.environ.get("REDRO_SELINUX_SHIM") or os.path.expanduser("~/redroid-fedora")
    paths = {"shim": os.path.join(root, "shim", "redroid-shim"),
             "seccomp": os.path.join(root, "seccomp-xattr.json")}
    if not enforcing:
        return None
    if not all(os.path.exists(v) for v in paths.values()):
        print(f"[!] SELinux is enforcing but no shim at {root}; Android will likely hang at boot")
        return None
    return paths

def cmd_run(a):
    if getattr(a, "render_fps", None) is not None and not 1 <= a.render_fps <= 240:
        sys.exit("--render-fps must be between 1 and 240")
    pool = load_pool(a.__dict__.get("from")); p = select(pool, a); validate(p)
    image = a.image or f"redroid-id:{p['id']}"; name = a.name or f"id_{p['id']}"
    apply_seed(a, p)
    if not p.get("serialno"): p["serialno"] = gen_serial(p, name)
    if getattr(a, "proxy", None):
        if a.proxy.startswith("@"):     # @file: keeps credentials out of argv
            with open(os.path.expanduser(a.proxy[1:])) as f:
                a.proxy = f.read().strip()
        try:
            a.network = proxy_host.start(name, a.proxy, a.port)
            egress = proxy_host.egress(a.network)
        except RuntimeError as e:
            sys.exit(f"--proxy: {e}")
        print(f"[*] proxy   : egress {egress.get('ip')} ({egress.get('city')}, {egress['country'].upper()}, "
              f"{egress.get('org')}), time zone {egress.get('timezone')}")
        a.proxy_timezone = egress.get("timezone")
        if not a.country and egress["country"]:
            a.country = egress["country"]
    if getattr(a, "timezone", None):
        a.proxy_timezone = a.timezone
    apply_network(a, p, name)
    if not p.get("bootloader"): p["bootloader"] = gen_bootloader(p)
    if not p.get("baseband"): p["baseband"] = gen_baseband(p)
    image_info = {}
    try:
        image_info = block_rootfs.inspect_image(image)
    except RuntimeError as e:
        if a.block_rootfs:
            sys.exit(str(e))
        # Keep Docker's normal auto-pull behavior for images absent locally.
    config = image_info.get("Config") or {}
    labels = config.get("Labels") or {}
    base_sdk = labels.get(BASE_LABEL)
    entrypoint = config.get("Entrypoint")
    if base_sdk:
        if base_sdk != str(p["sdk"]) and not a.force:
            sys.exit(f"COHERENCE ABORT: {image} is an SDK {base_sdk} base, the profile is SDK {p['sdk']} "
                     f"(--force to override).")
        entrypoint = list(entrypoint or ["/init", "qemu=1", "androidboot.hardware=redroid"])
        if a.hal_rename:
            # ro.boot.hardware is read-only once set, so replace the image's value.
            hw = p.get("board") or p["device"]
            entrypoint = [f"androidboot.hardware={hw}" if arg.startswith("androidboot.hardware=") else arg
                          for arg in entrypoint]
    else:
        ignored = [layer for layer in PROFILE_LAYERS if getattr(a, layer, False) and layer != "block_rootfs"]
        if ignored:
            print(f"[!] {image} is not a redro base image; its layers are fixed at build time. "
                  f"Ignored: {', '.join('--' + layer.replace('_', '-') for layer in ignored)}")
    rootfs_volume = None
    if a.block_rootfs:
        if labels.get("io.redro.block-rootfs") != "true":
            sys.exit(f"{image} was not built with --block-rootfs")
        if not entrypoint or not entrypoint[0].startswith("/"):
            sys.exit(f"{image} needs an absolute entrypoint for --block-rootfs")
        try:
            if base_sdk:
                # Android boots from the ext4 root, so the profile is written there.
                overlay = render_profile(a, p, image)
                rootfs_volume = block_rootfs.prepare_container(image, name, overlay, image_info=image_info)
                print(f"[*] profile : {len(overlay) // 1024} KiB written to {rootfs_volume}")
            else:
                rootfs_volume = block_rootfs.prepare(image, image_info=image_info)
        except Exception as e:
            sys.exit(f"block-rootfs preparation failed: {e}")
    data = a.data or os.path.expanduser(f"~/redroid-data/{name}")
    if a.data is None and p.get("storage_gb") is not None:
        if os.path.isdir(data) and os.listdir(data):
            sys.exit(f"Existing guest data at {data}. Use --data to keep it or choose a new guest name.")
        try:
            data = block_rootfs.prepare_data(name, p["storage_gb"])
        except (RuntimeError, OSError) as e:
            sys.exit(f"Profile storage preparation failed: {e}")
    else:
        os.makedirs(data, exist_ok=True)
    a.host_gpu = False
    if a.gpu in ("host", "auto"):
        if not base_sdk:
            if a.gpu == "host":
                sys.exit(f"--gpu host needs a redro base image (the profile's GPU files are written at launch)")
        elif a.block_rootfs:
            if a.gpu == "host":
                sys.exit("--gpu host is not supported with --block-rootfs yet")
        elif gpu_host.available():
            a.host_gpu = True
        elif a.gpu == "host":
            sys.exit(f"--gpu host: no supported host render node (DRM driver {gpu_host.host_drm_driver()!r})")
    print(f"[*] gpu     : {'host (' + str(gpu_host.host_drm_driver()) + ', Mesa)' if a.host_gpu else 'guest (software)'}")
    w = int(p.get("width") or 720)
    h = int(p.get("height") or 1280)
    dpi = p.get("dpi") or 320
    renamed_display = a.disp_rename or labels.get(DISPLAY_PREFIX_LABEL) == "display"
    d = "display" if renamed_display else "redroid"
    args = [f"androidboot.{d}_width={w}", f"androidboot.{d}_height={h}",
            f"androidboot.{d}_dpi={dpi}", f"androidboot.{d}_gpu_mode={'host' if a.host_gpu else 'guest'}",
            "androidboot.use_memfd=true",
            "androidboot.verifiedbootstate=green", "androidboot.vbmeta.device_state=locked",
            "androidboot.flash.locked=1", "androidboot.veritymode=enforcing",
            f"androidboot.serialno={p['serialno']}", "androidboot.mode=normal",
            f"androidboot.bootloader={p['bootloader']}", f"androidboot.baseband={p['baseband']}"]
    args.append(f"androidboot.{d}_fps={getattr(a, 'render_fps', None) or p.get('render_fps') or DEFAULT_RENDER_FPS}")
    if base_sdk and not getattr(a, "no_attest_fix", False):
        # Match the attested verifiedBootHash the keymaster RootOfTrust patch writes,
        # so a locked/Verified root of trust is self-consistent with the runtime digest.
        rot_seed = a.__dict__.get("seed") or f"{p.get('id', '')}:{a.__dict__.get('name') or ''}"
        args.append(f"androidboot.vbmeta.digest={attest_rot.vbmeta_digest(rot_seed)}")
    # A base image's container gets its profile files before it first starts.
    cmd = ["docker", "create", "-it"] if base_sdk else ["docker", "run", "-itd"]
    cmd += ["--privileged", "--name", name]
    # sched_getaffinity must agree with the phone's core count (see arch_spoof.gen_cpu_tree)
    cores = arch_spoof.core_count(p, arch_spoof.load_socs(SOCS))
    if not getattr(a, "no_arch_spoof", False) and cores < (os.cpu_count() or 0):
        cmd += ["--cpuset-cpus", f"0-{cores - 1}"]
    if a.network: cmd += ["--network", a.network]
    # a joined network namespace (the --proxy sidecar) publishes the adb port itself
    publish = [] if (a.network or "").startswith("container:") else ["-p", f"{a.port}:5555"]
    shim = None if a.block_rootfs else selinux_shim()
    if shim:
        # SELinux-enforcing host (Fedora): run Android in container_runtime_t via
        # ~/redroid-fedora's shim; it mounts /state/data as Android's /data.
        print(f"[*] selinux : enforcing host, booting through {shim['shim']}")
        cmd += ["--security-opt", "label=disable", "--security-opt", f"seccomp={shim['seccomp']}",
                "-v", f"{shim['shim']}:/redroid-shim:ro", "--entrypoint", "/redroid-shim",
                "-v", f"{data}:/state", *publish, image]
        cmd += list(entrypoint or ["/init", "qemu=1", "androidboot.hardware=redroid"]) + args
    else:
        if a.block_rootfs:
            cmd += ["--entrypoint", "/system/bin/redroid-rootfs-pivot",
                    "-v", f"{rootfs_volume}:/redroid-rootfs"]
        elif base_sdk:
            cmd += ["--entrypoint", entrypoint[0]]
        cmd += ["-v", f"{data}:/data", *publish, image]
        if a.block_rootfs:
            cmd += ["/redroid-rootfs"] + entrypoint + args
        elif base_sdk:
            cmd += entrypoint[1:] + args
        else:
            cmd += args
    print("[*]", " ".join(cmd))
    r = subprocess.run(cmd, text=True, capture_output=True)
    if r.returncode:
        sys.exit(r.stderr.strip() or r.stdout.strip() or "docker run failed")
    if base_sdk:
        cid = r.stdout.strip()
        try:
            if not a.block_rootfs:
                apply_profile(a, p, cid, image)
        except BaseException:
            subprocess.run(["docker", "rm", cid], capture_output=True)
            raise
        r = subprocess.run(["docker", "start", cid], text=True, capture_output=True)
        if r.returncode:
            sys.exit(r.stderr.strip() or "docker start failed")
        print(cid)
        return
    print(r.stdout.strip())

def add_layer_flags(s, image_flags=True):
    """Profile layers: baked in by `build`, applied at launch by `run` on a base image."""
    s.add_argument("--no-arch-spoof", action="store_true", help="skip fake /proc/cpuinfo layer")
    s.add_argument("--no-tts", action="store_true", help="do not install the text-to-speech engine")
    s.add_argument("--no-attest-fix", action="store_true", help="skip re-issuing the expired software key-attestation EC chain")
    s.add_argument("--hal-rename", action="store_true", help="rename gralloc/hwcomposer HAL + ro.hardware to the device board")
    s.add_argument("--abi-spoof", action="store_true", help="report arm64 ABI props (keeps x86 execution via native bridge)")
    s.add_argument("--abi-decouple", action="store_true", help="show arm64-only Build ABI arrays in apps while preserving the package-manager ABI")
    s.add_argument("--uname-spoof", action="store_true", help="report aarch64 from app-process uname() and Java os.arch")
    s.add_argument("--gl-spoof", action="store_true", help="patch Vulkan GPU identity and report the profile's GLES version")
    s.add_argument("--sensors", action="store_true", help="inject profile-specific sensors with chip metadata and varying samples")
    s.add_argument("--health", action="store_true", help="simulate a battery (profile mAh) that drains and charges, read by the base health HAL")
    s.add_argument("--gnss", action="store_true", help="report a GPS feature (presence only, no GNSS HAL)")
    s.add_argument("--nfc", action="store_true", help="report NFC and host card emulation features (presence only, no NFC HAL)")
    s.add_argument("--lights", action="store_true", help="no effect; kept so existing commands still parse")
    s.add_argument("--vibrator", action="store_true", help="add the software vibrator HAL on compatible Android bases")
    s.add_argument("--audio", action="store_true", help="declare phone speaker and earpiece output ports")
    s.add_argument("--widevine", action="store_true",
                           help="answer Widevine MediaDrm identity queries (deviceUniqueId) without a DRM HAL")
    s.add_argument("--fingerprint", action="store_true",
                           help="report a fingerprint sensor feature (presence only, no biometric HAL)")
    s.add_argument("--camera-spoof", action="store_true",
                           help="declare camera features and use profile IDs if Camera2 reports none")
    s.add_argument("--gms-checkin", action="store_true", help="retry GSF check-in on first boot (requires GMS in the base image)")
    s.add_argument("--connectivity", action="store_true",
                   help="report Wi-Fi as the active network and a SIM on a carrier of the egress IP's country")
    s.add_argument("--country", help="ISO country for --connectivity's carrier instead of looking up the egress IP")
    if image_flags:
        s.add_argument("--disp-rename", action="store_true", help="rename ro.boot.redroid_* display props -> ro.boot.display_* (kills the getprop 'redroid' tell)")
        s.add_argument("--block-rootfs", action="store_true", help="build an ext4 root and pivot into it at launch (hides Docker overlay from /proc/mounts)")

def add_gapps_flags(s):
    s.add_argument("--gapps-zip", metavar="ZIP",
                   help="MindTheGapps zip to bake into the image (default: $REDRO_GAPPS_ZIP or ~/.cache/redroid/gapps/*.zip)")
    s.add_argument("--no-gapps", action="store_true",
                   help="do not bake MindTheGapps; keep the non-GMS RedroGmsAdId stub")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("base", help="build the profile-independent image that `run` applies any profile to")
    s.add_argument("--sdk", default="34", help="Android SDK of the base (default 34)")
    s.add_argument("--base", help="redroid image to start from (defaults to redroid for --sdk)")
    s.add_argument("--tag")
    add_gapps_flags(s)
    s.set_defaults(fn=cmd_base)
    s = sub.add_parser("optimize", help="rebuild a base image's precompiled framework so phones boot in ~3.5 s, not ~8 s")
    s.add_argument("--image", default="redro-base:34")
    s.add_argument("--base", help="the redroid image it was built from (default: redroid for its SDK)")
    s.add_argument("--force", action="store_true", help="rebuild even if it is up to date")
    s.set_defaults(fn=cmd_optimize)
    s = sub.add_parser("audit", help="boot-time regression gate: assert seed identity holds and no emulator tell leaks")
    s.add_argument("--from", dest="from", help="mobile_fingerprints.json pool")
    s.add_argument("profile", nargs="?", help="id / model / index, or --random")
    s.add_argument("--random", action="store_true")
    s.add_argument("--name", required=True, help="running container to inspect")
    s.add_argument("--seed", help="seed the instance was launched with (checks derived identifiers)")
    s.add_argument("--identity", help="identity file the instance was launched with (checks pinned identifiers)")
    s.add_argument("--app", default="dev.redro.profileprobe", help="probe app package whose API surfaces and /proc/<pid>/maps are checked")
    s.add_argument("--probe", help="probe APK to install before auditing (else assumed already installed)")
    s.set_defaults(fn=cmd_audit)
    for n, fn in (("list",cmd_list),("preview",cmd_preview),("build",cmd_build),("run",cmd_run)):
        s = sub.add_parser(n)
        s.add_argument("--from", dest="from", help="mobile_fingerprints.json pool")
        if n != "list":
            s.add_argument("profile", nargs="?", help="id / model / index, or --random")
            s.add_argument("--random", action="store_true")
        if n == "list": s.add_argument("--sdk")
        if n == "build":
            s.add_argument("--base", help="base Docker image (defaults to redroid for the profile's SDK)")
            s.add_argument("--tag"); s.add_argument("--force", action="store_true")
            add_gapps_flags(s)
            s.add_argument("--seed", help="derive per-instance identifiers (serial, Widevine id, ANDROID_ID) from this seed")
            s.add_argument("--identity", help="JSON file pinning exact per-instance IDs (serialno, android_id, "
                           "ssaid_userkey, gaid, mac_wlan0, mac_eth0, widevine_device_id); omitted fields use --seed")
            add_layer_flags(s)
        if n == "run":
            s.add_argument("--image"); s.add_argument("--name"); s.add_argument("--data")
            s.add_argument("--port", default="5799"); s.add_argument("--network")
            s.add_argument("--render-fps", type=int, metavar="N",
                           help="frames per second the compositor really renders, 1-240, instead of the "
                                "profile's render_fps (30 in the catalog); apps still see the profile's refresh rate")
            s.add_argument("--proxy", metavar="URL",
                           help="send all of the instance's traffic through this http(s)://[user:pass@]host:port (or @file holding it) "
                                "proxy (TCP via CONNECT, DNS via DoH through it, anything else blocked); "
                                "--connectivity's country and the time zone follow its egress")
            s.add_argument("--timezone", metavar="ZONE",
                           help="the phone's time zone (e.g. America/Chicago) instead of the one looked up "
                                "for the proxy's egress; geo-IP databases disagree, and a site compares the "
                                "phone's zone with its own database's")
            s.add_argument("--webcam", choices=("auto", "on", "off"), default="auto",
                           help="with --camera-spoof and the host GPU: stream the host webcam into the "
                                "profile's cameras while one is present (auto = skip if it cannot be built)")
            s.add_argument("--gpu", choices=("auto", "host", "guest"), default="auto",
                           help="render on the host GPU (Mesa) while reporting the profile's GPU, "
                                "or in software; auto = host when a supported render node exists")
            s.add_argument("--block-rootfs", action="store_true", help="use the ext4 root prepared for an image built with --block-rootfs")
            s.add_argument("--disp-rename", action="store_true",
                           help="pass androidboot.display_* for older renamed images without a build label")
            s.add_argument("--force", action="store_true", help="launch a profile whose SDK differs from the base image's")
            s.add_argument("--seed", help="derive per-instance identifiers (serial, Widevine id, ANDROID_ID) from this seed")
            s.add_argument("--identity", help="JSON file pinning exact per-instance IDs (serialno, android_id, "
                           "ssaid_userkey, gaid, mac_wlan0, mac_eth0, widevine_device_id); omitted fields use --seed")
            add_layer_flags(s, image_flags=False)
        s.set_defaults(fn=fn)
    a = ap.parse_args(); a.fn(a)

if __name__ == "__main__":
    main()
