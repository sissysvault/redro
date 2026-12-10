import contextlib
import io
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import redroid_identity as redro
import runtime_profile

CATALOG = Path(redro.HERE, "mobile_fingerprints_a14.json")
PROFILE = "samsung_galaxy_s24_ultra"
ALL_LAYERS = ["--abi-decouple", "--uname-spoof", "--hal-rename", "--gl-spoof", "--sensors", "--health",
              "--gnss", "--nfc", "--vibrator", "--widevine", "--fingerprint", "--camera-spoof"]
PROPS = {"system/build.prop": "ro.build.version.sdk=34\nro.system.build.version.sdk=34\n",
         "vendor/build.prop": "ro.vendor.build.version.sdk=34\n"}
BASE_IMAGE = {"Id": "sha256:" + "ab" * 32,
              "Config": {"Labels": {redro.BASE_LABEL: "34", redro.DISPLAY_PREFIX_LABEL: "display",
                                    "io.redro.block-rootfs": "true"},
                         "Entrypoint": ["/init", "qemu=1", "androidboot.hardware=redroid"]}}


def base_file(_cid, path):
    if path in redro.ZYGOTE_RCS:
        return b"service zygote /system/bin/app_process64 -Xzygote /system/bin --zygote\n", 0o644
    if path == redro.PROPERTY_CONTEXTS:
        return b"ctl.start u:object_r:ctl_start_prop:s0\n", 0o644
    return b"\0", 0o644


class BaseImageTest(unittest.TestCase):
    """One image serves every profile only if the image holds no profile and launch applies it."""

    def setUp(self):
        for target, attribute, value in (
            (redro.memory_profile, "build_meminfo_helper", lambda output: Path(output).write_bytes(b"helper")),
            (redro, "health_service", lambda _cid: "vendor.health-default"),
            (redro, "dir_mode", lambda _cid, _path: 0o750),
            (redro, "path_exists", lambda _cid, _path: True),
            (redro, "cp_bytes", base_file),
            (redro, "patch_gl", lambda *_args: (1, 1, True)),
            (redro, "patch_disp_token", lambda _path: 1),
            (redro.block_rootfs, "build_pivot_helper", lambda: __file__),
            (redro.gles_profile, "patch_angle_identity", lambda data, *_args: data),
            (redro.uname_spoof, "patch_libc_bytes", lambda data: data),
            (redro.drm_profile, "patch_media_jni", lambda data: data),
        ):
            patcher = patch.object(target, attribute, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_base_holds_no_profile_and_every_framework_hook(self):
        staged = {}

        def docker(args, **_kwargs):
            if args[1] == "build":
                context = Path(args[-1])
                staged["dockerfile"] = (context / "Dockerfile").read_text().splitlines()
                staged["files"] = {str(path.relative_to(context)) for path in context.rglob("*") if path.is_file()}
            return subprocess.CompletedProcess(args, 0, "base-id", "")

        with (
            patch("sys.argv", ["redroid_identity.py", "base", "--tag", "redro-base:test"]),
            patch.object(redro, "extract", return_value=PROPS),
            patch.object(redro.abi_framework, "patch_framework_jar") as framework,
            patch.object(redro.subprocess, "run", side_effect=docker),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            redro.main()
        self.assertEqual(framework.call_args.kwargs, {
            "api": 34, "architecture": True, "display": True, "camera": True, "memory": True,
            "widevine": True, "system_server_root_group": True})
        self.assertIn(f'LABEL {redro.BASE_LABEL}="34"', staged["dockerfile"])
        # Anything specific to a device would be shared by every container of the image.
        self.assertFalse({path for path in staged["files"] if path.endswith("build.prop")})
        self.assertNotIn(runtime_profile.RC, staged["files"])
        self.assertNotIn("system/etc/archspoof/cpuinfo", staged["files"])
        # property_contexts must place the profile values where apps cannot read them.
        self.assertIn(redro.PROPERTY_CONTEXTS, staged["files"])

    def launch(self, extra=(), image=BASE_IMAGE, profile=PROFILE):
        calls = []

        def docker(args, **kwargs):
            calls.append((list(args), kwargs.get("input")))
            return subprocess.CompletedProcess(args, 0, "container-id", b"" if kwargs.get("input") else "")

        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        argv = ["redroid_identity.py", "run", profile, "--from", str(CATALOG), "--image", "redro-base:34",
                "--name", "phone-a", "--data", data.name, *ALL_LAYERS, *extra]
        with (
            patch("sys.argv", argv),
            patch.object(redro, "extract", return_value=PROPS),
            patch.object(redro.block_rootfs, "inspect_image", return_value=image),
            patch.object(redro.subprocess, "run", side_effect=docker),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            redro.main()
        return calls

    def test_run_writes_the_profile_before_the_container_first_starts(self):
        calls = self.launch()
        commands = [args[:2] for args, _ in calls]
        create = next(args for args, _ in calls if args[:2] == ["docker", "create"] and "--name" in args)
        self.assertLess(commands.index(["docker", "cp"]), commands.index(["docker", "start"]))
        # ro.boot.hardware is read-only: the board replaces the image's value, never follows it.
        self.assertIn("androidboot.hardware=e3q", create)
        self.assertNotIn("androidboot.hardware=redroid", create)
        overlay = next(data for args, data in calls if args[:2] == ["docker", "cp"])
        with tarfile.open(fileobj=io.BytesIO(overlay)) as tar:
            members = {member.name: member for member in tar.getmembers()}
            # Directory entries would change the modes of existing system directories.
            self.assertTrue(all(member.isfile() for member in members.values()))
            self.assertTrue(all(member.uid == member.gid == 0 for member in members.values()))
            self.assertEqual(members[runtime_profile.RC].mode & 0o777, 0o600)
            build_prop = tar.extractfile("system/build.prop").read().decode()
            rc = tar.extractfile(runtime_profile.RC).read().decode()
        self.assertIn("ro.build.fingerprint=samsung/e3qxxx/e3q:14/UP1A.231005.007/S928BXXS4AXL1:user/release-keys",
                      build_prop.splitlines())
        self.assertIn(f"setprop {runtime_profile.REFRESH_BITS} {runtime_profile.float_bits(120)}", rc)
        self.assertIn(f"setprop {runtime_profile.MEMORY_BYTES} {12288 * 1024 ** 2}", rc)
        # The framework is the base image's: one copy serves every profile.
        self.assertNotIn("system/framework/framework.jar", members)
        self.assertIn("vendor/lib64/hw/gralloc.e3q.so", members)
        self.assertIn("vendor/bin/hw/android.hardware.sensors-service.example", members)

    def test_every_catalog_profile_launches_from_the_one_base(self):
        import json
        names = [entry["name"] for entry in json.loads(CATALOG.read_text())]
        for index, name in enumerate(names):
            with self.subTest(profile=name):
                calls = self.launch(profile=str(index))
                overlay = next(data for args, data in calls if args[:2] == ["docker", "cp"])
                with tarfile.open(fileobj=io.BytesIO(overlay)) as tar:
                    rc = tar.extractfile(runtime_profile.RC).read().decode()
                    self.assertIn(runtime_profile.REFRESH_BITS, rc)
                    self.assertIn(runtime_profile.WIDEVINE_SALT, rc)
                    self.assertIn("system/etc/archspoof/cpuinfo", tar.getnames())

    def test_run_refuses_a_profile_of_another_sdk(self):
        image = {**BASE_IMAGE, "Config": {**BASE_IMAGE["Config"],
                                          "Labels": {**BASE_IMAGE["Config"]["Labels"], redro.BASE_LABEL: "33"}}}
        with self.assertRaisesRegex(SystemExit, "COHERENCE ABORT"):
            self.launch(image=image)

    def test_block_rootfs_writes_the_profile_into_the_containers_own_root(self):
        with patch.object(redro.block_rootfs, "prepare_container", return_value="rootfs-a") as prepare:
            calls = self.launch(["--block-rootfs"])
        name, overlay = prepare.call_args.args[1:3]
        self.assertEqual(name, "phone-a")
        with tarfile.open(fileobj=io.BytesIO(overlay)) as tar:
            self.assertIn("zz_redroid_blockroot.rc", " ".join(tar.getnames()))
        create = next(args for args, _ in calls if "--name" in args)
        self.assertIn("rootfs-a:/redroid-rootfs", create)
        self.assertNotIn(["docker", "cp"], [args[:2] for args, _ in calls])


if __name__ == "__main__":
    unittest.main()
