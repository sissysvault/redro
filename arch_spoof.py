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
    soc = _soc(profile, socs)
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

KERNEL_VERSION = "#1 SMP PREEMPT Thu Jan 1 00:00:00 UTC 2024"


def kernel_release(release):
    """The GKI kernel release claimed for an Android release (uname -r)."""
    rel = str(release or "13")
    kver = {"11": "5.4.147", "12": "5.10.66", "13": "5.10.157", "14": "5.15.110", "15": "6.1.57"}.get(rel, "5.10.157")
    return f"{kver}-android{rel}-4-00257-gb1ae3f8e0c2f-ab10550412"


def gen_version(profile):
    # Realistic Pixel/Android arm64 kernel version string for the claimed release.
    # The builder token deliberately omits the "user@host" '@': Duck's Kernel Check
    # flags any "@word" in the identity (maintainer-style mention) as a hard signal,
    # and it reads /proc/version in-process, so a literal kleaf@build-host trips it.
    return (f"Linux version {kernel_release(profile.get('release'))} "
            f"(kleaf.build-host) (Android (10087095, +pgo, +bolt, +lto, +mlgo, "
            f"based on r487747c) clang version 17.0.4, LLD 17.0.4) {KERNEL_VERSION}\n")


# Typical top clock (kHz) and relative per-clock throughput of each core type. The
# catalog has no per-SoC clock table, so a core reads the usual figure for its type.
CORE_CLOCKS = {
    "Cortex-A53": (1800000, 1.0), "Cortex-A55": (1804800, 1.2), "Cortex-A510": (1804800, 1.5),
    "Cortex-A520": (2016000, 1.6), "Cortex-A73": (2208000, 2.0), "Cortex-A75": (2000000, 2.3),
    "Cortex-A76": (2208000, 2.8), "Cortex-A77": (2419200, 3.2), "Cortex-A78": (2400000, 3.4),
    "Cortex-A710": (2496000, 3.5), "Cortex-A715": (2803200, 3.7), "Cortex-A720": (2956800, 3.9),
    "Cortex-X1": (2841600, 4.0), "Cortex-X2": (2995200, 4.4), "Cortex-X3": (3187200, 4.8),
    "Cortex-X4": (3302400, 5.2),
}
_CPUFREQ_DRIVERS = (("snapdragon", "qcom-cpufreq-hw"), ("dimensity", "mtk-cpufreq-hw"),
                    ("helio", "mtk-cpufreq-hw"))


def _soc(profile, socs):
    name = profile.get("chipset") or profile.get("platform") or ""
    models = {soc_model_name(model): specs for model, specs in socs.items()}
    return models.get(soc_model_name(name), socs["_default"])


def core_count(profile, socs):
    return sum(count for _part, count, _name in _soc(profile, socs)["cores"])


def _cpu_list(cpus):
    return f"{cpus[0]}-{cpus[-1]}" if len(cpus) > 1 else str(cpus[0])


def _cpu_mask(cpus):
    return format(sum(1 << cpu for cpu in cpus), "x")


def gen_cpu_tree(profile, socs):
    """The phone's /sys/devices/system/cpu, relative path -> content.

    The host's tree lists every host thread with Intel frequency drivers; libc's
    processor count (and so Runtime.availableProcessors and a browser's
    navigator.hardwareConcurrency) is read from its `possible` file."""
    soc = _soc(profile, socs)
    chipset = (profile.get("chipset") or profile.get("platform") or "").casefold()
    driver = next((name for key, name in _CPUFREQ_DRIVERS if key in chipset), None)
    clusters, first = [], 0
    for _part, count, name in soc["cores"]:
        clusters.append((list(range(first, first + count)), *CORE_CLOCKS.get(name, (2000000, 2.0))))
        first += count
    every = list(range(first))
    strongest = max(khz * weight for _cpus, khz, weight in clusters)
    tree = {"possible": _cpu_list(every), "present": _cpu_list(every), "online": _cpu_list(every),
            "offline": "", "isolated": "", "kernel_max": "31"}
    for index, (cpus, khz, weight) in enumerate(clusters):
        floor = 300000 if khz < 2100000 else 600000
        policy = {
            "affected_cpus": " ".join(map(str, cpus)), "related_cpus": " ".join(map(str, cpus)),
            "cpuinfo_max_freq": khz, "cpuinfo_min_freq": floor, "cpuinfo_transition_latency": 0,
            "scaling_available_governors": "performance schedutil", "scaling_governor": "schedutil",
            "scaling_cur_freq": floor, "scaling_max_freq": khz, "scaling_min_freq": floor,
        }
        if driver:
            policy["scaling_driver"] = driver
        capacity = round(1024 * khz * weight / strongest)
        for name, value in policy.items():
            tree[f"cpufreq/policy{cpus[0]}/{name}"] = value
        for cpu in cpus:
            for name, value in policy.items():
                tree[f"cpu{cpu}/cpufreq/{name}"] = value
            tree[f"cpu{cpu}/online"] = 1
            tree[f"cpu{cpu}/cpu_capacity"] = capacity
            for name, value in (
                ("core_id", cpu), ("physical_package_id", 0), ("cluster_id", index),
                ("thread_siblings", _cpu_mask([cpu])), ("thread_siblings_list", cpu),
                ("core_cpus", _cpu_mask([cpu])), ("core_cpus_list", cpu),
                ("cluster_cpus", _cpu_mask(cpus)), ("cluster_cpus_list", _cpu_list(cpus)),
                ("core_siblings", _cpu_mask(every)), ("core_siblings_list", _cpu_list(every)),
                ("package_cpus", _cpu_mask(every)), ("package_cpus_list", _cpu_list(every)),
            ):
                tree[f"cpu{cpu}/topology/{name}"] = value
    return {path: f"{value}\n" for path, value in tree.items()}


def touch_features(points):
    """PackageManager touch features for a panel tracking `points` fingers.

    Chromium derives navigator.maxTouchPoints from these: jazzhand is 5, the
    plain touchscreen feature alone is 1."""
    names = ["android.hardware.touchscreen.multitouch"]
    if points >= 2:
        names.append("android.hardware.touchscreen.multitouch.distinct")
    if points >= 5:
        names.append("android.hardware.touchscreen.multitouch.jazzhand")
    rows = "".join(f'    <feature name="{name}" />\n' for name in names)
    return f'<?xml version="1.0" encoding="utf-8"?>\n<permissions>\n{rows}</permissions>\n'


TOUCH_FEATURES = "vendor/etc/permissions/android.hardware.touchscreen.multitouch.xml"

# The host's block devices would show the laptop's NVMe disk.
PARTITIONS = "major minor  #blocks  name\n\n"

HOST_MASK = """\
# Host hardware the kernel shares with the container: the CPU tree (thread count,
# Intel frequency driver), the kernel release, the disk list, and the firmware,
# DMI (laptop vendor and model), thermal, hwmon and input-device trees.
[ -f /system/etc/archspoof/cpu/possible ] && \\
    $MB mount -o bind /system/etc/archspoof/cpu /sys/devices/system/cpu
$MB mount -o bind /system/etc/archspoof/osrelease /proc/sys/kernel/osrelease
$MB mount -o bind /system/etc/archspoof/kversion /proc/sys/kernel/version
$MB mount -o bind /system/etc/archspoof/partitions /proc/partitions
for d in /sys/firmware /sys/class/dmi /sys/devices/virtual/dmi /sys/class/thermal \\
         /sys/devices/virtual/thermal /sys/class/hwmon /sys/class/powercap /sys/class/input; do
    [ -d $d ] && $MB mount -t tmpfs -o ro,nosuid,nodev,noexec,size=4k,mode=555 tmpfs $d
done
"""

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
            "system/etc/archspoof/osrelease": (kernel_release(profile.get("release")) + "\n", 0o644),
            "system/etc/archspoof/kversion": (KERNEL_VERSION + "\n", 0o644),
            "system/etc/archspoof/partitions": (PARTITIONS, 0o644),
            TOUCH_FEATURES: (touch_features(int(profile.get("touch_points") or 5)), 0o644),
        })
        for path, content in gen_cpu_tree(profile, socs).items():
            assets[f"system/etc/archspoof/cpu/{path}"] = (content, 0o644)
    if proc_spoof or uname_spoof:
        if proc_spoof:
            full, counter = charge_values(battery_capacity_mah(profile))
            script = SCRIPT.format(level=BATTERY_LEVEL, counter=counter, full=full) + HOST_MASK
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
[ -f /system/etc/archspoof/libc_arm64.so ] && \\
    $MB mount -o bind /system/etc/archspoof/libc_arm64.so /system/lib64/arm64/libc.so
"""
        assets.update({
            "system/bin/archspoof.sh": (script, 0o755),
            "system/etc/init/zz_archspoof.rc": (INIT_RC, 0o644),
        })
    return assets
