"""libfpstate.so: the native interposers preloaded into app processes.

WHY: apps read the kernel identity three ways -- libc uname(), the raw
syscall(__NR_uname) (used precisely to dodge a uname() hook), and os.version
(captured once by zygote and cached as a Java property). All three must agree
with /proc, or a detector that cross-checks them concludes the kernel is being
rewritten per-process. These tests pin that the preload library keeps exporting
uname AND syscall (so the raw path stays covered) for both app ABIs.
"""
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import camera_host
import fp_profile


def _dynamic_symbols(lib):
    nm = os.path.join(os.path.dirname(camera_host.toolchain()["cc"][0]), "llvm-nm")
    out = subprocess.run([nm, "-D", lib], capture_output=True, text=True, check=True).stdout
    return {line.split()[-1] for line in out.splitlines() if " T " in line}


class FpstateInterposers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="fpstate-test-")
        cls.built = fp_profile.build(cls.dir)

    def test_builds_both_app_abis(self):
        self.assertEqual(set(self.built), set(fp_profile.PATHS.values()))

    def test_each_abi_exports_uname_and_raw_syscall(self):
        # Dropping either export reopens the Kernel Check divergence: uname() is
        # the libc path, syscall is the raw __NR_uname path a detector uses to
        # step around a uname() hook.
        for staged, path in self.built.items():
            with self.subTest(staged=staged):
                exported = _dynamic_symbols(path)
                self.assertIn("uname", exported)
                self.assertIn("syscall", exported)
                self.assertIn("__system_property_get", exported)


if __name__ == "__main__":
    unittest.main()
