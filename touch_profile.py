"""A touchscreen input device for the phone (see touch_device.c)."""

import os
import shutil
import subprocess


SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "touch_device.c")
BINARY = "system/bin/redro-touch"
RC = "system/etc/init/zz_redro_touch.rc"


def build_helper(output):
    """Compile the freestanding x86-64 uinput helper; no static libc needed."""
    compiler = shutil.which("gcc") or shutil.which("cc")
    if not compiler:
        raise RuntimeError("The touch panel device requires gcc or cc to build redro-touch")
    result = subprocess.run([compiler, "-static", "-nostdlib", "-ffreestanding", "-fno-stack-protector",
                             "-fno-pie", "-no-pie", "-O2", "-s", SOURCE, "-o", output],
                            capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"redro-touch did not build:\n{result.stderr.strip()[-1500:]}")
    os.chmod(output, 0o755)


def device_name(profile):
    """The same panel name the phone's /proc/bus/input/devices lists."""
    return f"{profile.get('board') or profile.get('device') or 'panther'}_touch"


def rc(profile):
    name = device_name(profile).replace(" ", "_")
    return f"""# Register the phone's touch panel so InputManager lists a touchscreen.
service redro_touch /system/bin/redro-touch {name} {int(profile['width'])} {int(profile['height'])}
    user root
    group root input
    oneshot
    seclabel u:r:init:s0

on post-fs-data
    start redro_touch
"""
