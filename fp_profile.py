"""ARM-style NaNs for app processes (see fp_nan.c)."""

import os
import re
import subprocess

import camera_host

SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fp_nan.c")
LIBRARY = "libfpstate.so"
PATHS = {"x86_64": f"system/lib64/{LIBRARY}", "i686": f"system/lib/{LIBRARY}"}
_SERVICE = re.compile(r"(?m)^(service zygote\w* .*\n)")


def build(directory):
    """Compile the library for both ABIs with the NDK; returns {staged path: file}."""
    compiler = camera_host.toolchain()["cc"][0]
    built = {}
    for arch, staged in PATHS.items():
        output = os.path.join(directory, f"{arch}-{LIBRARY}")
        result = subprocess.run(
            [compiler, f"--target={arch}-linux-android34", "-O2", "-Wall", "-shared", "-fPIC",
             "-fvisibility=hidden", "-Wl,-z,max-page-size=16384", "-Wl,-soname," + LIBRARY,
             SOURCE, "-o", output, "-ldl"], capture_output=True, text=True)
        if result.returncode:
            raise RuntimeError(f"{LIBRARY} ({arch}) did not build:\n{result.stderr.strip()[-1500:]}")
        built[staged] = output
    return built


def preload(zygote_rc):
    """The zygote init file with the library preloaded into each zygote service."""
    if "LD_PRELOAD" in zygote_rc:
        return zygote_rc
    patched, count = _SERVICE.subn(lambda m: m[1] + f"    setenv LD_PRELOAD {LIBRARY}\n", zygote_rc)
    if not count:
        raise RuntimeError("the zygote init file has no zygote service")
    return patched
