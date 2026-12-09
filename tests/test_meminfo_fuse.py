import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import memory_profile

PROFILE_KIB = 8 * 1024 * 1024
APP_UID = 10123
SYSTEM_UID = 1000


def fields(text):
    values = {}
    for line in text.splitlines():
        label, _, rest = line.partition(":")
        values[label] = int(rest.split()[0])
    return values


class MeminfoFuseTest(unittest.TestCase):
    """Run the compiled server over /proc/meminfo inside a private user and mount namespace."""

    def test_apps_see_profile_ram_while_system_uids_keep_real_accounting(self):
        if not shutil.which("unshare") or not shutil.which("setpriv") or not os.path.exists("/dev/fuse"):
            self.fail("This test needs unshare, setpriv and /dev/fuse")
        with tempfile.TemporaryDirectory() as directory:
            helper = Path(directory, "redro-meminfo")
            memory_profile.build_meminfo_helper(str(helper))
            script = f"""
                {helper} {PROFILE_KIB} {directory}/mnt arm64 </dev/null >/dev/null 2>&1 &
                server=$!
                for _ in $(seq 50); do grep -q fuse /proc/self/mounts && break; sleep 0.1; done
                setpriv --reuid={APP_UID} --regid={APP_UID} --clear-groups cat /proc/meminfo > {directory}/app
                setpriv --reuid={SYSTEM_UID} --regid={SYSTEM_UID} --clear-groups cat /proc/meminfo > {directory}/system
                grep -c ' /proc/meminfo fuse ' /proc/self/mounts > {directory}/mounts
                grep -c 'meminfo' /proc/self/mounts >> {directory}/mounts
                kill $server
            """
            result = subprocess.run(
                ["unshare", "--map-auto", "--map-root-user", "--mount", "--propagation", "private",
                 "sh", "-c", script],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            app_text = Path(directory, "app").read_text()
            app, system = fields(app_text), fields(Path(directory, "system").read_text())
            real = fields(Path("/proc/meminfo").read_text())
            mounts = Path(directory, "mounts").read_text().split()

        # Apps compare MemTotal with ActivityManager's totalMem, which reports the profile.
        self.assertEqual(app["MemTotal"], PROFILE_KIB)
        # Free and available memory keep the real proportions, so usage still looks live.
        ratio = PROFILE_KIB / system["MemTotal"]
        for name in ("MemAvailable", "Cached", "SwapTotal"):
            self.assertAlmostEqual(app[name], system[name] * ratio, delta=system[name] * ratio * 0.2 + 64)
        self.assertLessEqual(app["MemAvailable"], app["MemTotal"])
        # lmkd and system_server must keep the kernel's real accounting.
        self.assertEqual(system["MemTotal"], real["MemTotal"])
        # An ARM64 profile has no x86 direct-map lines and the GKI vmalloc space.
        self.assertFalse(any(name.startswith("DirectMap") for name in app))
        self.assertEqual(app["VmallocTotal"], 263061440)
        self.assertIn("MemTotal:        8388608 kB\n", app_text)
        # Only the /proc/meminfo bind remains in the mount table; the staging mount is detached.
        self.assertEqual(mounts, ["1", "1"])


if __name__ == "__main__":
    unittest.main()
