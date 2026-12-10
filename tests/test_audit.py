"""audit: the boot-time determinism / anti-tell regression gate.

WHY: items 1-2 only hold if a booted instance really shows the seed identity,
coherent values, and no container/emulator tell across every app-visible surface.
This gate is what catches a regression; these tests pin that it passes a clean
guest and fails a dirty one (serial or Widevine id off the seed, a translator
string in app maps, an emulator token in getprop/HAL, or a coherence mismatch).
"""
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import redroid_identity as redro
import runtime_profile
import seed_identity

CATALOG = Path(redro.HERE, "mobile_fingerprints_a14.json")
PROFILE = "Google Pixel 8 Pro"
SEED = "demo-seed-42"
APP = "dev.redro.profileprobe"
GOOD_MAPS = ("7f00-7f01 r-xp /system/lib64/libarm_compat_core.so\n"
             "7f02-7f03 r-xp /system/lib64/libarm_compat_core_proxy_libc.so\n"
             "7f04-7f05 r-xp /system/lib64/libc.so\n")


def _profile():
    return redro.select(redro.load_pool(str(CATALOG)), type("A", (), {"profile": PROFILE, "random": False})())


def _good_report(serial):
    salt = runtime_profile.widevine_salt(_profile())
    wv_id = hashlib.sha256(f"{salt}:{serial}".encode()).hexdigest()
    return {
        "advertising_id": seed_identity.gaid_from_serial(serial),
        "gles": {"vendor": "Qualcomm", "renderer": "Adreno (TM) 750", "version": "OpenGL ES 3.2"},
        "sensor_count": 7,
        "widevine": {"vendor": "Google", "systemId": "4321", "device_unique_id": wv_id,
                     "securityLevel": "L1", "description": "Widevine CDM"},
    }


def guest(report=None, serial=None, arch="aarch64", props="ro.product.model=Pixel 8 Pro\n",
          cpuinfo="CPU part\t: 0xd05\n", version="Linux version 5.15.0-android13\n",
          sensors="Sensor 0: Accelerometer\n", hal="android.hardware.health@2.1::IHealth/default\n",
          aid=None, mac=None, binfmt="", maps=None, pid="2055"):
    serial = serial or seed_identity.serialno(SEED)
    aid = seed_identity.android_id(SEED) if aid is None else aid
    mac = seed_identity.mac_address(SEED, "eth0") if mac is None else mac
    report = _good_report(serial) if report is None else report
    maps = GOOD_MAPS if maps is None else maps
    log = f"12-10 00:00:00.0  100  100 I RedroProfileProbe: {json.dumps(report)}\n" if report else ""

    def run(cmd, **_kw):
        if cmd[:2] == ["docker", "cp"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        tail = " ".join(cmd[3:]) if cmd[:2] == ["docker", "exec"] else " ".join(cmd)
        out = ""
        if "sys.boot_completed" in tail: out = "1\n"
        elif "ro.serialno" in tail: out = serial + "\n"
        elif "uname" in tail: out = arch + "\n"
        elif "/proc/cpuinfo" in tail: out = cpuinfo
        elif "/proc/version" in tail: out = version
        elif "dumpsys sensorservice" in tail: out = sensors
        elif tail.rstrip().endswith("getprop"): out = props
        elif tail.startswith("lshal") or " lshal" in tail: out = hal
        elif "settings get secure android_id" in tail: out = aid + "\n"
        elif "/sys/class/net/eth0/address" in tail: out = mac + "\n"
        elif "binfmt_misc" in tail: out = binfmt + "\n"
        elif "logcat -d" in tail: out = log
        elif "logcat -c" in tail: out = ""
        elif "am start" in tail: out = ""
        elif "pidof" in tail: out = (pid + "\n") if pid else "\n"
        elif "maps" in tail: out = maps
        return subprocess.CompletedProcess(cmd, 0, out, "")
    return run


def run_audit(run_fn, mismatches=()):
    argv = ["redroid_identity.py", "audit", PROFILE, "--from", str(CATALOG), "--name", "phone-a", "--seed", SEED]
    sys.path.insert(0, os.path.join(redro.HERE, "benchmarks", "profile_probe"))
    import verify
    with (patch("sys.argv", argv),
          patch("time.sleep"),
          patch.object(verify, "check_report", return_value=list(mismatches)),
          patch.object(redro.subprocess, "run", side_effect=run_fn),
          contextlib.redirect_stdout(io.StringIO()) as out):
        try:
            redro.main(); code = 0
        except SystemExit as e:
            code = e.code
    return code, out.getvalue()


class AuditGate(unittest.TestCase):
    def test_clean_guest_passes(self):
        code, text = run_audit(guest())
        self.assertEqual(code, 0, text)
        self.assertIn("audit passed", text)
        # the heavy surfaces are actually asserted, not skipped
        for surface in ("GL strings", "sensor list", "sensor service", "Widevine deviceUniqueId",
                        "Advertising ID (GAID)", "eth0 MAC", "binfmt_misc view", "Widevine CDM props",
                        "HAL list", "/proc/version", "coherence invariants"):
            self.assertIn(surface, text)

    def test_serial_mismatch_fails(self):
        code, _ = run_audit(guest(serial="WRONGSERIAL1"))
        self.assertIn("ro.serialno is seed-derived", code)

    def test_binfmt_arm_entries_fail(self):
        code, _ = run_audit(guest(binfmt="arm64_exe arm64_dyn status register"))
        self.assertIn("binfmt_misc view free of ARM-translation entries", code)

    def test_mac_off_seed_fails(self):
        code, _ = run_audit(guest(mac="aa:bb:cc:dd:ee:ff"))
        self.assertIn("eth0 MAC is seed-derived", code)

    def test_advertising_id_off_seed_fails(self):
        bad = _good_report(seed_identity.serialno(SEED))
        bad["advertising_id"] = "00000000-0000-4000-8000-000000000000"
        code, _ = run_audit(guest(report=bad))
        self.assertIn("Advertising ID (GAID) is seed-derived", code)

    def test_widevine_id_off_seed_fails(self):
        bad = _good_report(seed_identity.serialno(SEED))
        bad["widevine"]["device_unique_id"] = "deadbeef" * 8
        code, _ = run_audit(guest(report=bad))
        self.assertIn("Widevine deviceUniqueId is seed-derived", code)

    def test_android_id_off_seed_fails(self):
        code, _ = run_audit(guest(aid="0000000000000000"))
        self.assertIn("ANDROID_ID is seed-derived", code)

    def test_translator_in_app_maps_fails(self):
        code, _ = run_audit(guest(maps=GOOD_MAPS + "7f10 r-xp /system/lib64/libndk_translation.so\n"))
        self.assertIn("translator/emulator tells", code)

    def test_emulator_token_in_props_fails(self):
        code, _ = run_audit(guest(props="ro.hardware=redroid\n"))
        self.assertIn("emulator tells", code)

    def test_emulator_token_in_hal_fails(self):
        code, _ = run_audit(guest(hal="android.hardware.goldfish@1.0::IFoo/default\n"))
        self.assertIn("HAL list free of emulator tells", code)

    def test_coherence_mismatch_fails(self):
        code, _ = run_audit(guest(), mismatches=["model expected 'Pixel 8 Pro', observed 'redroid'"])
        self.assertIn("coherence invariants hold", code)

    def test_missing_probe_report_fails(self):
        code, _ = run_audit(guest(report=False))
        self.assertIn("probe report captured", code)


if __name__ == "__main__":
    unittest.main()
