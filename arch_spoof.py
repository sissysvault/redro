"""
arch_spoof.py -- the CPU-architecture spoofing layer (Phase 3, piece 1).

Generates fake ARM /proc/cpuinfo + /proc/version from the device's real SoC and
an init service that bind-mounts them over the real (x86) ones at boot, so every
file-level read of the CPU returns arm64.  Deterministic; no runtime module.

(uname() syscall + framework Build.SUPPORTED_ABIS + property-read decoupling are
the next pieces -- this one handles the /proc file surface.)
"""
import json, os

ARMV8_FEATURES = ("fp asimd evtstrm aes pmull sha1 sha2 crc32 atomics fphp asimdhp "
                  "cpuid asimdrdm jscvt fcma lrcpc dcpop sha3 sm3 sm4 asimddp sha512 "
                  "asimdfhm dit uscat ilrcpc flagm ssbs sb paca pacg dcpodp flagm2 frint")

def load_socs(path):
    return json.load(open(path))

def gen_cpuinfo(profile, socs):
    soc = socs.get(profile.get("chipset") or profile.get("platform") or "", socs["_default"])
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
    return (
        "androidboot.hardware=" + board + " "
        "androidboot.boot_devices=14700000.ufs "
        "androidboot.bootloader=" + board + "-1.3-10604605 "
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

def gen_version(profile):
    # realistic Pixel/Android arm64 kernel version string for the claimed release
    rel = profile.get("release", "13")
    kver = {"11": "5.4.147", "12": "5.10.66", "13": "5.10.157", "14": "5.15.110", "15": "6.1.57"}.get(rel, "5.10.157")
    return (f"Linux version {kver}-android{rel}-4-00257-gb1ae3f8e0c2f-ab10550412 "
            f"(kleaf@build-host) (Android (10087095, +pgo, +bolt, +lto, +mlgo, "
            f"based on r487747c) clang version 17.0.4, LLD 17.0.4) #1 SMP PREEMPT "
            f"Thu Jan 1 00:00:00 UTC 2024\n")

INIT_RC = """\
# arch-spoof: bind fake ARM /proc files over the real x86 ones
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
# container markers
$MB rm -f /.dockerenv 2>/dev/null
"""

def files(profile, socs):
    """return {image_path: (content, mode)} to bake into the image."""
    return {
        "system/etc/archspoof/cpuinfo": (gen_cpuinfo(profile, socs), 0o644),
        "system/etc/archspoof/version": (gen_version(profile), 0o644),
        "system/etc/archspoof/cmdline": (gen_cmdline(profile), 0o644),
        "system/bin/archspoof.sh":      (SCRIPT, 0o755),
        "system/etc/init/zz_archspoof.rc": (INIT_RC, 0o644),
    }
