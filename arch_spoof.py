"""
arch_spoof.py -- the ARM /proc + container presentation layer.

Generates an ARM /proc/cpuinfo + /proc/version from profile metadata and an
init service that bind-mounts them over the container defaults at boot, so every
file-level read of the CPU reports arm64.  Deterministic; built into the image.

The framework patch handles app-visible Build ABI arrays and Java os.arch. The
optional bionic patch handles app-process uname(); this module installs it before
zygote starts and supplies the /proc file surface.
"""
import re
import json, os
from health_profile import BATTERY_LEVEL, battery_capacity_mah, charge_values

ARMV8_FEATURES = ("fp asimd evtstrm aes pmull sha1 sha2 crc32 atomics fphp asimdhp "
                  "cpuid asimdrdm jscvt fcma lrcpc dcpop sha3 sm3 sm4 asimddp sha512 "
                  "asimdfhm dit uscat ilrcpc flagm ssbs sb paca pacg dcpodp flagm2 frint")

def load_socs(path):
    with open(path) as source:
        return json.load(source)

# Marketing tiers that raise clocks or the GPU but keep the CPU core topology, so a
# profile carrying one maps to the same cpuinfo as the base part.
_TIER_SUFFIXES = (" accelerated edition", " ultimate", " ultra", " pro", " max", " 5g", " 4g")


def soc_model_name(value):
    name = " ".join(value.casefold().replace("-", " ").split())
    for vendor in ("google", "qualcomm", "samsung", "mediatek", "unisoc"):
        name = name.removeprefix(vendor + " ")
    changed = True
    while changed:
        changed = False
        for suffix in _TIER_SUFFIXES:
            if name.endswith(suffix) and name != suffix.strip():
                name, changed = name[: -len(suffix)], True
    return name

def gen_cpuinfo(profile, socs):
    name = profile.get("chipset") or profile.get("platform") or ""
    models = {soc_model_name(model): specs for model, specs in socs.items()}
    soc = models.get(soc_model_name(name), socs["_default"])
    out, n = [], 0
    for part, count, _name in soc["cores"]:
        for _ in range(count):
            out.append("\n".join([
                f"processor\t: {n}",
                "BogoMIPS\t: 38.40",
                f"Features\t: {ARMV8_FEATURES}",
                f"CPU implementer\t: {soc['impl']}",
                f"CPU architecture: {soc['arch']}",
                "CPU variant\t: 0x1",
                f"CPU part\t: {part}",
                "CPU revision\t: 0",
            ]))
            n += 1
    return "\n\n".join(out) + "\n\n"

def gen_cmdline(profile):
    # A real Pixel's /proc/cmdline is androidboot.* + an Exynos/QC console -- never
    # the host's "BOOT_IMAGE=/vmlinuz-*-generic root=UUID=...". Craft a believable one
    # for the claimed board so a cmdline read looks like a phone, not a VPS/container.
    board = profile.get("board") or profile.get("device") or "panther"
    serial = profile.get("serialno", "")
    bootloader = profile.get("bootloader") or (board + "-1.0-0000000")
    return (
        "androidboot.hardware=" + board + " "
        "androidboot.boot_devices=14700000.ufs "
        "androidboot.bootloader=" + bootloader + " "
        "androidboot.verifiedbootstate=green "
        "androidboot.vbmeta.device_state=locked "
        "androidboot.vbmeta.avb_version=1.2 "
        "androidboot.veritymode=enforcing "
        "androidboot.slot_suffix=_a "
        "androidboot.force_normal_boot=1 "
        "androidboot.fstab_suffix=default "
        "androidboot.serialno=" + serial + " "
        "console=ttySAC0,115200n8 "
        "androidboot.console=ttySAC0 "
        "printk.devkmsg=on "
        "cma=0 loop.max_part=7 "
        "androidboot.boot_devices=14700000.ufs\n"
    )

def gen_input_devices(profile):
    # Real /proc/bus/input/devices: a touchscreen + buttons, NOT "QEMU QEMU USB
    # Tablet" / "AT Translated Set 2 keyboard" / "ImExPS/2 ... Mouse" (QEMU-host tell).
    board = profile.get("board") or profile.get("device") or "panther"
    return (
        'I: Bus=0018 Vendor=0000 Product=0000 Version=0000\n'
        'N: Name="' + board + '_touch"\n'
        'P: Phys=\n'
        'S: Sysfs=/devices/platform/10d60000.spi/spi_master/spi11/spi11.0/input/input0\n'
        'U: Uniq=\n'
        'H: Handlers=event0\n'
        'B: PROP=2\n'
        'B: EV=b\n'
        'B: KEY=400 0 0 0 0 0 0 0 0 0 0\n'
        'B: ABS=6f1800001000003\n'
        '\n'
        'I: Bus=0019 Vendor=0000 Product=0001 Version=0001\n'
        'N: Name="gpio-keys"\n'
        'P: Phys=gpio-keys/input0\n'
        'S: Sysfs=/devices/platform/gpio-keys/input/input1\n'
        'U: Uniq=\n'
        'H: Handlers=event1\n'
        'B: PROP=0\n'
        'B: EV=3\n'
        'B: KEY=10000000000000 0\n'
        '\n'
        'I: Bus=0000 Vendor=0000 Product=0000 Version=0000\n'
        'N: Name="' + board + '-snd-card Headset Jack"\n'
        'P: Phys=ALSA\n'
        'S: Sysfs=/devices/platform/snd-soc-dummy/sound/card0/input2\n'
        'U: Uniq=\n'
        'H: Handlers=event2\n'
        'B: PROP=0\n'
        'B: EV=21\n'
        'B: SW=14\n'
        '\n'
    )

def gen_version(profile):
    # realistic Pixel/Android arm64 kernel version string for the claimed release
    rel = profile.get("release", "13")
    kver = {"11": "5.4.147", "12": "5.10.66", "13": "5.10.157", "14": "5.15.110", "15": "6.1.57"}.get(rel, "5.10.157")
    return (f"Linux version {kver}-android{rel}-4-00257-gb1ae3f8e0c2f-ab10550412 "
            f"(kleaf@build-host) (Android (10087095, +pgo, +bolt, +lto, +mlgo, "
            f"based on r487747c) clang version 17.0.4, LLD 17.0.4) #1 SMP PREEMPT "
            f"Thu Jan 1 00:00:00 UTC 2024\n")

INIT_RC = """\
# arch-spoof: bind fake ARM /proc files over the real x86 ones + fake battery sysfs
service archspoof /system/bin/archspoof.sh
    user root
    group root root
    oneshot
    seclabel u:r:init:s0

on post-fs-data
    start archspoof
"""


SCRIPT = """\
#!/system/bin/sh
# make / rshared so the binds propagate into app mount namespaces, then bind the
# fake ARM /proc files + a phone-like cmdline over the real (x86/container) ones,
# and erase the Docker marker file.
MB=/system/bin/toybox
$MB mount --make-rshared / 2>/dev/null
$MB mount -o bind /system/etc/archspoof/cpuinfo /proc/cpuinfo
$MB mount -o bind /system/etc/archspoof/version  /proc/version
$MB mount -o bind /system/etc/archspoof/cmdline  /proc/cmdline
$MB mount -o bind /system/etc/archspoof/input_devices /proc/bus/input/devices
# container markers
$MB rm -f /.dockerenv 2>/dev/null
# /proc/filesystems: drop 'overlay' (a container/VM tell)
$MB sed '/overlay/d' /proc/filesystems > /dev/as_filesystems 2>/dev/null && \
    $MB mount -o bind /dev/as_filesystems /proc/filesystems 2>/dev/null
# battery sysfs (some apps read /sys/class/power_supply directly). NOTE: redroid's
# base health HAL is a no-battery container stub that does not surface
# /sys/class/power_supply, so the BatteryManager API path uses the AOSP health HAL
# (see --health). Match the bundled Cuttlefish service's fixed telemetry here.
BD=/dev/pwrsupply
$MB mkdir -p $BD/battery $BD/ac $BD/usb 2>/dev/null
for kv in "present 1" "status Charging" "capacity {level}" "health Good" "technology Li-ion" \\
          "voltage_now 3600000" "current_now 400000" "temp 350" "charge_counter {counter}" \\
          "charge_full {full}" "charge_full_design {full}" "cycle_count 32" \\
          "capacity_level Normal" "type Battery"; do
    set -- $kv; echo "$2" > $BD/battery/$1 2>/dev/null
done
echo 1 > $BD/ac/online 2>/dev/null; echo Mains > $BD/ac/type 2>/dev/null; echo 1 > $BD/ac/present 2>/dev/null
echo 1 > $BD/usb/online 2>/dev/null; echo USB > $BD/usb/type 2>/dev/null; echo 1 > $BD/usb/present 2>/dev/null
$MB mount -o bind $BD /sys/class/power_supply 2>/dev/null
# NOTE: /proc/mounts cannot be bind-faked from inside the image -- it is a per-process
# symlink to /proc/self/mounts, so the overlay/containerd rootfs line stays visible to
# apps. Hiding it needs a container-runtime change (non-overlay rootfs) or per-app
# mount-namespace injection -- tracked as a structural wall, not an image fix.
"""

_STATIC_BATTERY = re.compile(r"# battery sysfs.*?\$MB mount -o bind \$BD /sys/class/power_supply 2>/dev/null\n", re.S)


def files(profile, socs, proc_spoof=True, uname_spoof=False, static_battery=True):
    """Return the selected architecture files to bake into the image.

    static_battery=False leaves /sys/class/power_supply to the battery simulator."""
    assets = {}
    if proc_spoof:
        assets.update({
            "system/etc/archspoof/cpuinfo": (gen_cpuinfo(profile, socs), 0o644),
            "system/etc/archspoof/version": (gen_version(profile), 0o644),
            "system/etc/archspoof/cmdline": (gen_cmdline(profile), 0o644),
            "system/etc/archspoof/input_devices": (gen_input_devices(profile), 0o644),
        })
    if proc_spoof or uname_spoof:
        if proc_spoof:
            full, counter = charge_values(battery_capacity_mah(profile))
            script = SCRIPT.format(level=BATTERY_LEVEL, counter=counter, full=full)
            if not static_battery:
                script, removed = _STATIC_BATTERY.subn("", script)
                assert removed == 1
        else:
            script = """#!/system/bin/sh
MB=/system/bin/toybox
$MB mount --make-rshared / 2>/dev/null
"""
        if uname_spoof:
            script += """\
# Install the app-scoped bionic uname patch before zygote forks app processes.
[ -f /system/etc/archspoof/libc64.so ] && \\
    $MB mount -o bind /system/etc/archspoof/libc64.so /apex/com.android.runtime/lib64/bionic/libc.so
[ -f /system/etc/archspoof/libc32.so ] && \\
    $MB mount -o bind /system/etc/archspoof/libc32.so /apex/com.android.runtime/lib/bionic/libc.so
"""
        assets.update({
            "system/bin/archspoof.sh": (script, 0o755),
            "system/etc/init/zz_archspoof.rc": (INIT_RC, 0o644),
        })
    return assets
