"""audit: the boot-time regression gate.

WHY: items 1-2 only hold if an instance really shows the seed identity and no
container/emulator tell. This gate is what catches a regression; these tests pin
that it passes a clean guest and fails a dirty one (serial mismatch, a translator
string in app maps, or a residual emulator token).
"""
import contextlib
import io
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import redroid_identity as redro
import seed_identity

CATALOG = Path(redro.HERE, "mobile_fingerprints_a14.json")
PROFILE = "Google Pixel 8 Pro"
SEED = "demo-seed-42"
GOOD_MAPS = ("7f00-7f01 r-xp /system/lib64/libarm_compat_core.so\n"
             "7f02-7f03 r-xp /system/lib64/libarm_compat_core_proxy_libc.so\n"
             "7f04-7f05 r-xp /system/lib64/libc.so\n")


def guest(tokens_in_maps="", serial=None, arch="aarch64", props="ro.product.model=Pixel 8 Pro\n",
          cpuinfo="processor\t: 0\nCPU part\t: 0xd05\n", pid="2055"):
    serial = serial or seed_identity.serialno(SEED)
    maps = GOOD_MAPS + tokens_in_maps

    def run(cmd, **_kw):
        tail = " ".join(cmd[3:]) if cmd[:2] == ["docker", "exec"] else " ".join(cmd)
        out = ""
        if "sys.boot_completed" in tail: out = "1\n"
        elif "ro.serialno" in tail: out = serial + "\n"
        elif tail.startswith("pidof") or " pidof " in tail: out = (pid + "\n") if pid else "\n"
        elif "/proc/" in tail and "maps" in tail: out = maps
        elif "uname" in tail: out = arch + "\n"
        elif tail.endswith("getprop") or "getprop\n" in tail or cmd[-1] == "getprop": out = props
        elif "cpuinfo" in tail: out = cpuinfo
        return subprocess.CompletedProcess(cmd, 0, out, "")
    return run


def run_audit(run_fn, extra=()):
    argv = ["redroid_identity.py", "audit", PROFILE, "--from", str(CATALOG),
            "--name", "phone-a", "--seed", SEED, *extra]
    with (patch("sys.argv", argv),
          patch.object(redro.subprocess, "run", side_effect=run_fn),
          contextlib.redirect_stdout(io.StringIO()) as out):
        try:
            redro.main()
            code = 0
        except SystemExit as e:
            code = e.code
    return code, out.getvalue()


class AuditGate(unittest.TestCase):
    def test_clean_guest_passes(self):
        code, text = run_audit(guest())
        self.assertEqual(code, 0, text)
        self.assertIn("audit passed", text)

    def test_serial_mismatch_fails(self):
        code, text = run_audit(guest(serial="WRONGSERIAL1"))
        self.assertNotEqual(code, 0)
        self.assertIn("ro.serialno is seed-derived", code)

    def test_translator_in_app_maps_fails(self):
        dirty = "7f10-7f11 r-xp /system/lib64/libndk_translation.so\n"
        code, text = run_audit(guest(tokens_in_maps=dirty))
        self.assertNotEqual(code, 0)
        self.assertIn("translator/emulator tells", code)

    def test_emulator_token_in_props_fails(self):
        code, _ = run_audit(guest(props="ro.hardware=redroid\n"))
        self.assertNotEqual(code, 0)
        self.assertIn("emulator tells", code)

    def test_ro_redro_leak_fails(self):
        code, _ = run_audit(guest(props="ro.redro.memory.bytes=8000000000\n"))
        self.assertNotEqual(code, 0)
        self.assertIn("ro.redro", code)


if __name__ == "__main__":
    unittest.main()
