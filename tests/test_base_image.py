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


TRANSLATOR = b"ELF...\x00libndk_translation.so\x00libndk_translation_proxy_\x00"  # soname + one prefix
BINFMT = b":arm64_exe:M::magic::/system/bin/ndk_translation_program_runner_binfmt_misc_arm64:P\n"


def base_file(_cid, path):
    if path in redro.ZYGOTE_RCS:
        return b"service zygote /system/bin/app_process64 -Xzygote /system/bin --zygote\n", 0o644
    if path == redro.PROPERTY_CONTEXTS:
        return (b"ctl.start u:object_r:ctl_start_prop:s0\n"
                b"dalvik.vm.isa.x86.variant u:object_r:dalvik_config_prop:s0 exact string\n"
                b"dalvik.vm.isa.x86.features u:object_r:dalvik_config_prop:s0 exact string\n"
                b"dalvik.vm.isa.x86_64.variant u:object_r:dalvik_config_prop:s0 exact string\n"
                b"dalvik.vm.isa.x86_64.features u:object_r:dalvik_config_prop:s0 exact string\n"), 0o644
    if path.endswith("/libndk_translation.so"):
        return TRANSLATOR, 0o644
    if "libndk_translation_proxy_" in path:
        return b"proxy-bytes", 0o644
    if path.endswith("ndk_translation_program_runner_binfmt_misc_arm64"):
        return b"runner-bytes", 0o755
    if path.startswith("system/etc/binfmt_misc/"):
        return BINFMT, 0o644
    if path in ("system/lib64/libhwui.so", "system/bin/surfaceflinger"):
        return b"\x7fELF\x00vTexCoord2\x00ARM\x00Qualcomm\x00Imagination Technologies\x00free\x00", 0o644
    return b"\0", 0o644


def base_list_dir(_cid, path):
    if path == "system/lib64":
        return [("libndk_translation.so", 0o644), ("libndk_translation_proxy_libc.so", 0o644)]
    if path == "system/lib":
        return []
    if path == "system/bin":
        return [("ndk_translation_program_runner_binfmt_misc_arm64", 0o755)]
    if path == "system/etc/binfmt_misc":
        return [("arm64_exe", 0o644)]
    return []


class BaseImageTest(unittest.TestCase):
    """One image serves every profile only if the image holds no profile and launch applies it."""

    def setUp(self):
        for target, attribute, value in (
            (redro.memory_profile, "build_meminfo_helper", lambda output: Path(output).write_bytes(b"helper")),
            (redro.touch_profile, "build_helper", lambda output: Path(output).write_bytes(b"helper")),
            # No host GPU, download or boot-image rebuild: these tests run against fake image files.
            (redro.gpu_host, "available", lambda: False),
            (redro.fp_profile, "build", lambda _directory: {}),
            (redro.fp_profile, "preload", lambda text: text),
            (redro.attest_cert, "available", lambda: True),
            (redro.attest_cert, "stage", lambda *_args, **_kwargs: []),
            (redro.tts_profile, "fetch", lambda: b""),
            (redro.tts_profile, "files", lambda _apk: {}),
            (redro.boot_speed, "optimize", lambda *_args, **_kwargs: None),
            (redro, "health_service", lambda _cid: "vendor.health-default"),
            (redro, "dir_mode", lambda _cid, _path: 0o750),
            (redro, "path_exists", lambda _cid, _path: True),
            (redro, "cp_bytes", base_file),
            (redro, "list_dir", base_list_dir),
            (redro, "patch_gl", lambda *_args: (1, 1, True)),
            (redro, "patch_disp_token", lambda _path: 1),
            (redro.block_rootfs, "build_pivot_helper", lambda: __file__),
            (redro.gles_profile, "patch_angle_identity", lambda data, *_args: data),
            (redro.uname_spoof, "patch_libc_bytes", lambda data, *_: data),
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
                staged["zygote"] = (context / redro.ZYGOTE_RCS[2]).read_text()
                staged["binfmt"] = (context / "system/etc/binfmt_misc/arm64_exe").read_text()
                staged["hwui"] = (context / "system/lib64/libhwui.so").read_bytes()
            return subprocess.CompletedProcess(args, 0, "base-id", "")

        with (
            patch("sys.argv", ["redroid_identity.py", "base", "--tag", "redro-base:test"]),
            patch.object(redro, "extract", return_value=PROPS),
            patch.object(redro.abi_framework, "patch_framework_jar") as framework,
            patch.object(redro.abi_framework, "patch_jar") as apex_patch,
            patch.object(redro.subprocess, "run", side_effect=docker),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            redro.main()
        self.assertEqual(framework.call_args.kwargs, {
            "api": 34, "architecture": True, "display": True, "camera": True, "memory": True,
            "widevine": True, "telephony": True, "system_server_root_group": True,
            "screenshots": True})
        # --connectivity patches the Wi-Fi and Connectivity APEX jars once, in the base.
        self.assertEqual(apex_patch.call_count, 2)
        self.assertIn(redro.network_profile.WIFI_JAR, staged["files"])
        self.assertIn(redro.network_profile.CONNECTIVITY_JAR, staged["files"])
        self.assertIn(f'LABEL {redro.BASE_LABEL}="34"', staged["dockerfile"])
        # Anything specific to a device would be shared by every container of the image.
        self.assertFalse({path for path in staged["files"] if path.endswith("build.prop")})
        self.assertNotIn(runtime_profile.RC, staged["files"])
        self.assertNotIn("system/etc/archspoof/cpuinfo", staged["files"])
        # property_contexts must place the profile values where apps cannot read them.
        self.assertIn(redro.PROPERTY_CONTEXTS, staged["files"])
        # The native-bridge translator must not name itself in an app's maps: a
        # neutral copy is staged and the zygote is pointed at it, and no staged
        # file path carries the translator string.
        self.assertIn("system/lib64/libarm_compat_core.so", staged["files"])
        self.assertIn("system/lib64/libarm_compat_core_proxy_libc.so", staged["files"])
        self.assertIn("system/bin/arm_compat_core_program_runner_binfmt_misc_arm64", staged["files"])
        self.assertFalse([f for f in staged["files"] if "ndk_translation" in f],
                         "no staged file may be named after the translator")
        self.assertIn("-XX:NativeBridge=libarm_compat_core.so", staged["zygote"])
        # Skia must not classify the spoofed GL vendor (any of the three that trigger
        # client-side buffers) as a real GPU driver.
        self.assertIn("system/lib64/libhwui.so", staged["files"])
        self.assertIn("system/bin/surfaceflinger", staged["files"])
        for v in (b"\x00ARM\x00", b"\x00Qualcomm\x00", b"\x00Imagination Technologies\x00"):
            self.assertNotIn(v, staged["hwui"])
        self.assertNotIn("ndk_translation", staged["binfmt"])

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
            names = tar.getnames()
            self.assertIn("system/etc/init/zz_fb_permissions.rc", names)
            rc = tar.extractfile("system/etc/init/zz_fb_permissions.rc").read().decode()
        # init publishes every service as init.svc.<name>, which apps can read via
        # getprop; neither that name nor the app-listable file name may say "redroid".
        self.assertNotIn("redroid", " ".join(names).replace("redroid-rootfs", ""))
        self.assertNotIn("redroid", rc)
        create = next(args for args, _ in calls if "--name" in args)
        self.assertIn("rootfs-a:/redroid-rootfs", create)
        self.assertNotIn(["docker", "cp"], [args[:2] for args, _ in calls])


class SystemPropertiesAbiPatchTest(unittest.TestCase):
    SMALI = (".class public Landroid/os/SystemProperties;\n"
             ".method public static whitelist get(Ljava/lang/String;)Ljava/lang/String;\n"
             "    .registers 2\n    .param p0, \"key\"    # Ljava/lang/String;\n"
             "    .annotation runtime Landroid/annotation/SystemApi;\n    .end annotation\n"
             "    invoke-static {p0}, Landroid/os/SystemProperties;->native_get(Ljava/lang/String;)Ljava/lang/String;\n"
             "    move-result-object v0\n    return-object v0\n.end method\n\n"
             ".method public static whitelist get(Ljava/lang/String;Ljava/lang/String;)Ljava/lang/String;\n"
             "    .registers 3\n    .param p0, \"key\"    # Ljava/lang/String;\n    .param p1, \"def\"    # Ljava/lang/String;\n"
             "    .annotation runtime Landroid/annotation/SystemApi;\n    .end annotation\n"
             "    invoke-static {p0, p1}, Landroid/os/SystemProperties;->native_get(Ljava/lang/String;Ljava/lang/String;)Ljava/lang/String;\n"
             "    move-result-object v0\n    return-object v0\n.end method\n")

    def test_abi_keys_are_answered_from_abispoof_for_app_uids(self):
        # The raw CPU props an anti-fraud SDK reads must tell the same arm64 story as
        # Build, routed through ro.abispoof.*; the plain reader stays as a fall-through.
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "SystemProperties.smali")
            path.write_text(self.SMALI)
            redro.abi_framework.patch_system_properties_smali(path)
            out = path.read_text()
        # app-UID gate, and each raw key mapped to its ro.abispoof.* source
        self.assertIn("Landroid/os/Process;->myUid()I", out)
        for key, spoof in redro.abi_framework._ABI_PROP_SPOOF:
            self.assertIn(f'const-string v1, "{key}"', out)
            self.assertIn(f'const-string v1, "{spoof}"', out)
        # both overloads keep their real native_get fall-through
        self.assertIn(":redro_g1_orig", out)
        self.assertIn(":redro_g2_orig", out)
        self.assertEqual(out.count(".method public static whitelist get("), 2)
        # ro.product.cpu.abi resolves to the 64-bit abi, not an x86 literal
        self.assertNotIn("x86", out)


class WindowSecurePatchTest(unittest.TestCase):
    SMALI = (".class public Landroid/view/Window;\n"
             ".method public whitelist setFlags(II)V\n"
             "    .registers 6\n    .param p1, \"flags\"    # I\n    .param p2, \"mask\"    # I\n"
             "    invoke-virtual {p0}, Landroid/view/Window;->getAttributes()Landroid/view/WindowManager$LayoutParams;\n"
             "    move-result-object v0\n    return-void\n.end method\n")

    def test_flag_secure_bit_is_stripped_in_setflags(self):
        # A real device honours FLAG_SECURE; stripping it lets automation screenshot
        # secure screens. The bit (0x2000) must be cleared from flags and forced into
        # the mask so the window can never end up secure.
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "Window.smali")
            path.write_text(self.SMALI)
            redro.abi_framework.patch_window_secure_smali(path)
            out = path.read_text()
        self.assertIn("const/16 v0, 0x2000", out)
        self.assertIn("and-int/2addr p1, v1", out)   # flags &= ~0x2000
        self.assertIn("or-int/2addr p2, v0", out)     # mask |= 0x2000
        # idempotent: re-applying does not double-inject
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "Window.smali")
            path.write_text(out)
            redro.abi_framework.patch_window_secure_smali(path)
            self.assertEqual(path.read_text(), out)


if __name__ == "__main__":
    unittest.main()
