import argparse
from collections import Counter
import contextlib
import datetime
import io
import json
import re
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
import zipfile
from unittest.mock import patch

import redroid_identity as redro
import gles_profile
import drm_profile
from camera_profile import patch_camera_manager_smali
from display_profile import METHODS as DISPLAY_METHODS, patch_display_smali
from memory_profile import patch_memory_smali, ram_mib
import sensor_metadata
from arch_spoof import files as architecture_files, gen_cpuinfo, load_socs, soc_model_name
import health_profile
import runtime_profile


CATALOG = Path(redro.HERE, "mobile_fingerprints.json")


class ProfileCatalogTest(unittest.TestCase):
    def setUp(self):
        # Docker is mocked in build tests; stage a placeholder for the compiled helper.
        helper = patch.object(redro.memory_profile, "build_meminfo_helper",
                              side_effect=lambda output: Path(output).write_bytes(b"helper"))
        helper.start()
        self.addCleanup(helper.stop)
        touch = patch.object(redro.touch_profile, "build_helper",
                             side_effect=lambda output: Path(output).write_bytes(b"helper"))
        touch.start()
        self.addCleanup(touch.stop)
        for target, name, value in ((redro.gpu_host, "available", lambda: False),
                                    (redro.fp_profile, "build", lambda _directory: {}),
                                    (redro.fp_profile, "preload", lambda text: text),
                                    (redro.attest_cert, "available", lambda: True),
                                    (redro.attest_cert, "stage", lambda *_a, **_k: []),
                                    (redro.tts_profile, "fetch", lambda: b""),
                                    (redro.tts_profile, "files", lambda _apk: {})):
            fake = patch.object(target, name, side_effect=value)
            fake.start()
            self.addCleanup(fake.stop)
        health = patch.object(redro, "health_service", return_value="vendor.health-default")
        health.start()
        self.addCleanup(health.stop)
        xbin = patch.object(redro, "dir_mode", return_value=0o750)
        self.xbin_mode = xbin.start()
        self.addCleanup(xbin.stop)

    def test_android_11_framework_methods_retain_the_test_api_flag(self):
        methods = (
            (["getCameraIdList()[Ljava/lang/String;"], lambda path: patch_camera_manager_smali(path)),
            ([f"{name}(){result}" for name, result in DISPLAY_METHODS.items()],
             lambda path: patch_display_smali(path, api=30)),
            (["getMemoryInfo(Landroid/app/ActivityManager$MemoryInfo;)V"],
             lambda path: patch_memory_smali(path, api=30)),
        )
        with tempfile.TemporaryDirectory() as temp:
            method_file = Path(temp, "Class.smali")
            for signatures, patcher in methods:
                with self.subTest(signatures=signatures):
                    declarations = [f".method public whitelist test-api {name}" for name in signatures]
                    method_file.write_text("".join(f"{line}\n.end method\n" for line in declarations))
                    patcher(method_file)
                    patched = method_file.read_text().splitlines()
                    for declaration, signature in zip(declarations, signatures):
                        self.assertEqual(patched.count(declaration), 1)
                        self.assertIn(f".method private redroOriginal_{signature}", patched)

    def test_cpuinfo_matches_catalog_processor_counts(self):
        socs = load_socs(redro.SOCS)
        for profile in redro.load_pool(CATALOG):
            with self.subTest(profile=profile["id"]):
                fields = gen_cpuinfo(profile, socs).splitlines()
                processors = [int(line.split(":", 1)[1]) for line in fields
                              if line.startswith("processor\t")]
                self.assertEqual(processors, list(range(profile["cores"])))

    def test_cpuinfo_uses_known_chipset_part_numbers(self):
        socs = load_socs(redro.SOCS)
        for chipset, parts in {
            "Google Tensor G3": {"0xd4e": 1, "0xd4d": 4, "0xd46": 4},
            "Snapdragon 8 Gen 1": {"0xd48": 1, "0xd47": 3, "0xd46": 4},
            "Qualcomm Snapdragon 8+ Gen 1": {"0xd48": 1, "0xd47": 3, "0xd46": 4},
            " qualcomm Snapdragon 8 Gen 2 ": {"0xd4e": 1, "0xd4d": 2, "0xd47": 2, "0xd46": 3},
            "Samsung Exynos 2200": {"0xd48": 1, "0xd47": 3, "0xd46": 4},
            "Samsung Exynos 2400e": {"0xd82": 1, "0xd81": 5, "0xd80": 4},
            "MediaTek Helio G99": {"0xd0b": 2, "0xd05": 6},
            "MediaTek Helio G25": {"0xd03": 8},
            "Qualcomm Snapdragon 680": {"0xd09": 4, "0xd03": 4},
            "MediaTek Dimensity 8100-Ultra": {"0xd41": 4, "0xd05": 4},
            "Snapdragon 695 5G": {"0xd41": 2, "0xd05": 6},
            "MediaTek Dimensity 9300": {"0xd82": 4, "0xd81": 4},
        }.items():
            with self.subTest(chipset=chipset):
                fields = gen_cpuinfo({"chipset": chipset}, socs).splitlines()
                self.assertEqual(Counter(line.split(":", 1)[1].strip() for line in fields
                                         if line.startswith("CPU part\t")), parts)

    def test_catalog_chipsets_map_to_known_cores(self):
        # A realistic CPU report for the whole catalog: only Oryon-based parts, whose
        # cpuinfo part numbers are not published, may fall back to generic cores.
        socs = load_socs(redro.SOCS)
        known = {soc_model_name(name) for name in socs if name != "_default"}
        generic = sorted({p.get("chipset") for p in redro.load_pool(CATALOG)
                          if p.get("chipset") and soc_model_name(p["chipset"]) not in known})
        self.assertEqual(generic, ["Snapdragon 8 Elite"])

    def test_catalog_build_and_launch(self):
        profiles = redro.load_pool(CATALOG)
        source_profiles = json.loads(CATALOG.read_text())
        self.assertTrue(profiles)
        self.assertEqual(len({p["id"] for p in profiles}), len(profiles))
        for index, profile in enumerate(profiles):
            with self.subTest(profile=profile["id"]):
                sdk = profile["sdk"]
                build = ["redroid_identity.py", "build", str(index), "--from", str(CATALOG),
                         "--no-arch-spoof", "--camera-spoof", "--health", "--gl-spoof",
                         "--disp-rename"]
                if sdk == "32":
                    build += ["--base", "test/android:12l"]
                props = {"system/build.prop": f"ro.build.version.sdk={sdk}\nro.opengles.version=196609\n"}
                vendor_file = b"SwiftShader Device" + struct.pack("<III", 0x1AE0, 0xC0DE, 4)

                def docker_build(args, **_kwargs):
                    if args[1] == "build":
                        # The profile's values reach the framework through the hidden properties.
                        rc = Path(args[-1], runtime_profile.RC)
                        self.assertEqual(rc.stat().st_mode & 0o777, 0o600)
                        values = dict(line.split()[1:] for line in rc.read_text().splitlines()[1:])
                        rate = profile.get("refresh_hz") or redro.DEFAULT_REFRESH_HZ
                        self.assertEqual(values[runtime_profile.REFRESH_BITS], str(runtime_profile.float_bits(rate)))
                        self.assertEqual(values[runtime_profile.CAMERA_IDS],
                                         ",".join(profile.get("camera_ids") or ["0", "1"]))
                        self.assertEqual(values.get(runtime_profile.MEMORY_BYTES),
                                         None if ram_mib(profile) is None else str(ram_mib(profile) * 1024 ** 2))
                        contexts = Path(args[-1], redro.PROPERTY_CONTEXTS).read_text()
                        self.assertIn(f"{runtime_profile.PREFIX} {redro.SYSTEM_ONLY_CONTEXT}", contexts)
                        dockerfile = Path(args[-1], "Dockerfile").read_text().splitlines()
                        self.assertIn(f'LABEL {redro.DISPLAY_PREFIX_LABEL}="display"', dockerfile)
                        build_prop = Path(args[-1], "system/build.prop").read_text()
                        expected_fp = source_profiles[index]["build_fingerprint"].strip()
                        for key in ("ro.build.fingerprint", "ro.system.build.fingerprint",
                                    "ro.bootimage.build.fingerprint"):
                            self.assertIn(f"{key}={expected_fp}", build_prop.splitlines())
                        expected_version = profile.get("opengles_version")
                        if expected_version is None:
                            expected_version = 196609
                        self.assertIn(f"ro.opengles.version={expected_version}", build_prop.splitlines())
                    return subprocess.CompletedProcess(args, 0, "test-id", "")

                with (
                    patch("sys.argv", build),
                    patch.object(redro, "extract", return_value=props) as extract,
                    patch.object(redro, "cp_bytes", side_effect=lambda _cid, path: (
                        b"ctl.start u:object_r:ctl_start_prop:s0\n" if path == redro.PROPERTY_CONTEXTS
                        else vendor_file, 0o644)),
                    patch.object(redro.abi_framework, "patch_framework_jar") as framework,
                    patch.object(redro.subprocess, "run", side_effect=docker_build),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    redro.main()
                expected_image = ("test/android:12l" if sdk == "32" else
                                  f"redroid/redroid:{redro.REDROID_RELEASES[sdk]}-latest")
                extract.assert_called_once_with(expected_image)
                self.assertEqual(framework.call_args.kwargs, {
                    "api": int(sdk),
                    "architecture": False,
                    "display": True,
                    "camera": True,
                    "memory": ram_mib(profile) is not None,
                    "widevine": False,
                    "telephony": False,
                    "system_server_root_group": False,
                    "screenshots": True,
                })

                launch = ["redroid_identity.py", "run", str(index), "--from", str(CATALOG)]
                image = {"Config": {"Labels": {redro.DISPLAY_PREFIX_LABEL: "display"}}}
                with (
                    patch("sys.argv", launch),
                    patch.object(redro.os, "makedirs"),
                    patch.object(redro.block_rootfs, "inspect_image", return_value=image),
                    patch.object(redro.subprocess, "run",
                                 return_value=subprocess.CompletedProcess([], 0, "test-id", "")) as run,
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    redro.main()
                args = run.call_args.args[0]
                for field, default in (("width", 720), ("height", 1280), ("dpi", 320)):
                    self.assertIn(f"androidboot.display_{field}={profile.get(field) or default}", args)
                if profile.get("render_fps") is not None:
                    self.assertIn(f"androidboot.display_fps={profile['render_fps']}", args)

    def test_unlabeled_images_keep_legacy_display_arguments(self):
        for option, prefix in (([], "redroid"), (["--disp-rename"], "display")):
            with (
                self.subTest(option=option),
                patch("sys.argv", ["redroid_identity.py", "run", "pixel7_a13", *option]),
                patch.object(redro.os, "makedirs"),
                patch.object(redro.block_rootfs, "inspect_image",
                             return_value={"Config": {"Labels": None}}),
                patch.object(redro.subprocess, "run",
                             return_value=subprocess.CompletedProcess([], 0, "test-id", "")) as run,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                redro.main()
                self.assertIn(f"androidboot.{prefix}_fps=30", run.call_args.args[0])

    def test_catalog_supports_multiple_display_rates(self):
        profile = redro.load_pool(CATALOG)[0]
        profile.update(refresh_hz=90, supported_refresh_hz=[60, 90, 120], render_fps=15)
        redro.validate(profile)
        for invalid in ([60, 120], [90, 90], [90, True], [90, 241], []):
            with self.subTest(rates=invalid):
                with self.assertRaisesRegex(SystemExit, "profile supported_refresh_hz"):
                    redro.validate(dict(profile, supported_refresh_hz=invalid))

        source = {
            "name": profile["marketname"],
            "build_fingerprint": redro.fingerprint(profile),
            "refresh_hz": 90,
            "supported_refresh_hz": [60, 90, 120],
            "render_fps": 15,
        }
        imported = redro._from_mfp(source)
        for key in ("refresh_hz", "supported_refresh_hz", "render_fps"):
            self.assertEqual(imported[key], profile[key])

    def test_display_mode_patch_preserves_hdr_on_supported_sdks(self):
        original = "".join(f".method public {name}(){result}\n.end method\n"
                           for name, result in DISPLAY_METHODS.items())
        with tempfile.TemporaryDirectory() as temp:
            display = Path(temp, "Display.smali")
            for sdk in (27, 30, 32, 33, 34, 35):
                with self.subTest(sdk=sdk):
                    display.write_text(original)
                    patch_display_smali(display, api=sdk)
                    patched = display.read_text()
                    # The base mode's vsync is the render rate; reported modes use their own rate.
                    self.assertNotIn("->getVsyncRate()F", patched)
                    # The presentation deadline follows the reported rate, not the render rate.
                    self.assertIn("sget-wide v0, Landroid/os/Build;->redroDeadlineNs:J", patched)
                    self.assertEqual(runtime_profile.properties(refresh_hz=120)[runtime_profile.DEADLINE_NS],
                                     str(round(1e9 / 120) - 1_000_000))
                    if sdk >= 35:
                        self.assertIn("move v5, v4", patched)
                        self.assertIn("->isSynthetic()Z", patched)
                        self.assertIn("->getSupportedHdrTypes()[I", patched)
                        self.assertIn("-><init>(IIIFFZ[F[I)V", patched)
                    elif sdk >= 34:
                        self.assertIn("->getSupportedHdrTypes()[I", patched)
                        self.assertIn("-><init>(IIIF[F[I)V", patched)
                        self.assertNotIn("->getVsyncRate()F", patched)
                    else:
                        self.assertNotIn("->getSupportedHdrTypes()[I", patched)
                        self.assertIn("-><init>(IIIF)V", patched)

    def test_fractional_refresh_rates_keep_android_float_precision(self):
        profile = dict(redro.load_pool(CATALOG)[0], refresh_hz=59.94,
                       supported_refresh_hz=[59.94, 60], render_fps=15)
        redro.validate(profile)
        redro.validate(dict(profile, supported_refresh_hz=[59.9400001, 60]))
        with self.assertRaisesRegex(SystemExit, "distinct rates"):
            redro.validate(dict(profile, supported_refresh_hz=[59.94, 59.9400001]))
        with self.assertRaisesRegex(SystemExit, "must include the active"):
            redro.validate(dict(profile, supported_refresh_hz=[60, 90]))
        with self.assertRaisesRegex(SystemExit, "render_fps must be an integer"):
            redro.validate(dict(profile, render_fps=15.5))
        for invalid in (True, float("nan"), float("inf"), 0):
            with self.subTest(refresh_hz=invalid):
                with self.assertRaisesRegex(SystemExit, "refresh_hz must be a number"):
                    redro.validate(dict(profile, refresh_hz=invalid))

        original = "".join(f".method public {name}(){result}\n.end method\n"
                           for name, result in DISPLAY_METHODS.items())
        with tempfile.TemporaryDirectory() as temp:
            display = Path(temp, "Display.smali")
            display.write_text(original)
            patch_display_smali(display)
            patched = display.read_text()
        props = runtime_profile.properties(refresh_hz=59.94, supported_refresh_hz=[59.94, 60])
        self.assertEqual(props[runtime_profile.REFRESH_BITS], str(0x426fc28f))
        self.assertEqual(props[runtime_profile.REFRESH_RATES], f"{0x426fc28f},{0x42700000}")
        self.assertEqual(patched.count("->intBitsToFloat(I)F"), 3)

    def test_framework_tool_accepts_configured_executable_jar(self):
        with (
            patch.dict(redro.os.environ, {"REDRO_BAKSMALI_JAR": "/tmp/build tools/baksmali.jar"}),
            patch.object(redro.abi_framework.subprocess, "run") as run,
        ):
            redro.abi_framework._run(["baksmali", "list", "classes", "framework.dex"])
        run.assert_called_once_with(
            ["java", "-jar", "/tmp/build tools/baksmali.jar", "list", "classes", "framework.dex"],
            check=True, capture_output=True, text=True,
        )

    def test_framework_rebuild_preserves_dex_header_and_class_inventory(self):
        descriptor = "Landroid/hardware/camera2/CameraManager;"
        # A camera hook also adds the profile loader to Build and ZygoteInit.
        loader = {"Landroid/os/Build;": "android/os/Build.smali",
                  "Lcom/android/internal/os/ZygoteInit;": "com/android/internal/os/ZygoteInit.smali"}
        cases = (
            (30, b"039", 29, b"039", descriptor, None),
            (35, b"040", 34, b"040", descriptor, None),
            (30, b"039", 29, b"040", descriptor, "changed its DEX header"),
            (35, b"040", 34, b"040", "Lexample/MissingCameraManager;", "changed its classes"),
        )
        for sdk, version, writer, output_version, rebuilt, error in cases:
            original = b"dex\n" + version + b"\0fixture"
            output_dex = b"dex\n" + output_version + b"\0fixturepatched"

            def run(args):
                output = ""
                if args[:3] == ["baksmali", "list", "classes"]:
                    output = "\n".join([rebuilt if args[-1].endswith(".patched.dex") else descriptor, *loader])
                elif args[:2] == ["baksmali", "disassemble"]:
                    self.assertEqual(args[2:4], ["-a", str(sdk)])
                    for name in ("android/hardware/camera2/CameraManager.smali", *loader.values()):
                        target = Path(args[-1], name)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.touch()
                else:
                    self.assertEqual(args[:5], ["smali", "assemble", "-a", str(writer), "-o"])
                    Path(args[5]).write_bytes(output_dex)
                return subprocess.CompletedProcess(args, 0, output, "")

            with (
                self.subTest(sdk=sdk, output_version=output_version, rebuilt=rebuilt),
                tempfile.TemporaryDirectory() as directory,
                patch.object(redro.abi_framework, "_run", side_effect=run),
                patch.object(redro.abi_framework, "patch_camera_manager_smali"),
                patch.object(redro.abi_framework.runtime_profile, "patch_build_smali"),
                patch.object(redro.abi_framework.runtime_profile, "patch_zygote_init_smali"),
            ):
                jar = Path(directory, "framework.jar")
                with zipfile.ZipFile(jar, "w") as archive:
                    archive.writestr("classes.dex", original)
                if error is None:
                    redro.abi_framework.patch_framework_jar(jar, api=sdk, architecture=False,
                                                            camera=True)
                    expected = output_dex
                else:
                    with self.assertRaisesRegex(RuntimeError, error):
                        redro.abi_framework.patch_framework_jar(jar, api=sdk, architecture=False,
                                                                camera=True)
                    expected = original
                with zipfile.ZipFile(jar) as archive:
                    self.assertEqual(archive.read("classes.dex"), expected)
                    if error is None:
                        local_header = archive.getinfo("classes.dex").header_offset
                        name_size, extra_size = struct.unpack_from("<HH", jar.read_bytes(), local_header + 26)
                        self.assertEqual((local_header + 30 + name_size + extra_size) % 4, 0)

    def test_static_power_supply_uses_profile_capacity(self):
        profile = dict(redro.load_pool(CATALOG)[0], battery_mah=4_355)
        script, _ = architecture_files(profile, load_socs(redro.SOCS))["system/bin/archspoof.sh"]
        for setting in ("capacity 85", "charge_full 4355000", "charge_full_design 4355000",
                        "charge_counter 3701750"):
            self.assertIn(f'"{setting}"', script)
        self.assertIn("mount -o bind $BD /sys/class/power_supply", script)

    def test_battery_simulator_cycles_between_low_and_never_full(self):
        # Real phones drain, charge from a low level, and are unplugged before 100%.
        files = health_profile.simulator_files(dict(battery_mah=5_000, model="SM-S928B"), "vendor.health-default")
        script = files[health_profile.SIMULATOR_SCRIPT][0]
        self.assertIn("FULL=5000000", script)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # Stub toybox: mount/mkdir work locally; each sleep records the state, and
            # the run ends after 3000 simulated minutes.
            toybox = root / "toybox"
            toybox.write_text(f"""#!/bin/sh
case "$1" in
  mkdir) shift; mkdir "$@" ;;
  mount) exit 0 ;;
  sleep) echo "$(cat {root}/b/battery/capacity) $(cat {root}/b/battery/status) $(cat {root}/b/ac/online)" >> {root}/log
         [ $(wc -l < {root}/log) -ge 3000 ] && kill $PPID ;;
esac
""")
            toybox.chmod(0o755)
            env = {"PATH": f"{root}:/usr/bin:/bin", "REDRO_TOYBOX": str(toybox), "REDRO_BATTERY_DIR": str(root / "b")}
            subprocess.run(["bash", "-c", script, "redro-battery", "setup"], env=env, timeout=30, check=True)
            subprocess.run(["bash", "-c", script], env=env, timeout=120)
            states = [line.split() for line in (root / "log").read_text().splitlines()]
        levels = [int(level) for level, _, _ in states]
        # The health HAL reads these as the system user, not root.
        self.assertIn("umask 022", script)
        # BatteryMonitor ignores Device-scoped supplies (stylus batteries).
        self.assertNotIn("battery/scope", script)
        self.assertLessEqual(max(levels), 90)                 # unplugged at 80-90%, never full
        self.assertGreaterEqual(min(levels), 10)              # charging starts at 10-30%
        # Each record precedes that step's change, so a switch's level is in the next record.
        starts = [int(b[0]) for a, b in zip(states, states[1:]) if a[1] == "Discharging" and b[1] == "Charging"]
        stops = [int(b[0]) for a, b in zip(states, states[1:]) if a[1] == "Charging" and b[1] == "Discharging"]
        self.assertTrue(starts and stops)
        self.assertTrue(all(10 <= level <= 30 for level in starts), starts)
        self.assertTrue(all(80 <= level <= 90 for level in stops), stops)
        self.assertTrue(all(online == ("1" if status == "Charging" else "0") for _, status, online in states))
        # The base HAL scanned power_supply before the mount: init restarts it after the
        # setup has mounted the battery, then starts the level changes.
        rc = files[health_profile.SIMULATOR_RC][0]
        self.assertLess(rc.index("exec_start redro_battery_setup"), rc.index("restart vendor.health-default"))
        self.assertLess(rc.index("restart vendor.health-default"), rc.index("start redro_battery\n"))

    def test_health_flag_replaces_static_battery_with_simulator(self):
        profile = dict(redro.load_pool(CATALOG)[0], battery_mah=None)
        props = {"system/build.prop": f"ro.build.version.sdk={profile['sdk']}\n"}
        staged = {}

        def docker(command, **_kwargs):
            if command[1] == "build":
                context = Path(command[-1])
                staged["archspoof"] = (context / "system/bin/archspoof.sh").read_text()
                staged["simulator"] = (context / health_profile.SIMULATOR_SCRIPT).read_text()
                staged["binary"] = (context / "vendor/bin/hw/android.hardware.health-service.example").exists()
            return subprocess.CompletedProcess(command, 0, "test-id", "")

        with (
            patch("sys.argv", ["redroid_identity.py", "build", profile["id"], "--health"]),
            patch.object(redro, "load_pool", return_value=[profile]),
            patch.object(redro, "extract", return_value=props),
            patch.object(redro, "cp_bytes", return_value=(b"framework", 0o644)),
            patch.object(redro.abi_framework, "patch_framework_jar"),
            patch.object(redro.subprocess, "run", side_effect=docker),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            redro.main()
        self.assertNotIn("/sys/class/power_supply", staged["archspoof"])
        self.assertIn("FULL=4000000", staged["simulator"])
        self.assertFalse(staged["binary"])

    def test_battery_capacity_rejects_out_of_range_or_fractional_values(self):
        profile = redro.load_pool(CATALOG)[0]
        for invalid in (True, 0, 100, 5000.5, "5000", 100_000):
            with self.subTest(battery_mah=invalid):
                with self.assertRaisesRegex(SystemExit, "profile battery_mah"):
                    redro.validate(dict(profile, battery_mah=invalid))

    def test_gles_profile_restricts_binary_patch_to_known_builds(self):
        self.assertIsNone(gles_profile.patch_angle_identity(b"unknown ANGLE", "Mali-G710"))
        data = bytes(0x500000)
        with patch("gles_profile.hashlib.sha256") as sha256:
            sha256.return_value.hexdigest.return_value = gles_profile._X86_64
            patched = gles_profile.patch_angle_identity(data, "Adreno 750")
            self.assertEqual(len(patched), len(data))
            self.assertIn(b"Adreno 750\0Qualcomm\0", patched)
            self.assertIsNone(gles_profile.patch_angle_identity(data, "unsupported"))

    def test_profile_ram_prefers_explicit_mib_to_catalog_memory(self):
        source = {"name": "test", "device_memory": 8, "ram_mb": 12_288}
        self.assertEqual(ram_mib(redro._from_mfp(source)), 12_288)
        self.assertEqual(ram_mib(redro._from_mfp(dict(source, ram_mb=None))), 8_192)
        self.assertIsNone(ram_mib({"memory": "unknown"}))
        profile = redro.load_pool(CATALOG)[0]
        for invalid in (True, 255, 262_145, 8192.5):
            with self.subTest(ram_mb=invalid):
                with self.assertRaisesRegex(SystemExit, "profile ram_mb"):
                    redro.validate(dict(profile, ram_mb=invalid))

    def test_vulkan_split_properties_use_only_the_verified_fields(self):
        digest, (identity, device_type) = next(iter(redro.SWIFTSHADER_SPLIT_PROPERTIES.items()))
        original = bytearray(device_type + 4)
        old_ids = struct.pack("<II", 0x1AE0, 0xC0DE)
        original[:len(old_ids)] = old_ids
        original[identity:identity + 8] = old_ids
        struct.pack_into("<I", original, device_type, 4)
        profile = {"gpu_vendor_id": "0x13B5", "gpu_device_id": "0xA867"}
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(redro.hashlib, "sha256") as sha256,
        ):
            sha256.return_value.hexdigest.return_value = digest
            path = Path(directory, "vulkan.pastel.so")
            path.write_bytes(original)
            self.assertEqual(redro.patch_gl(path, "Mali-G710", profile)[1], 1)
            patched = path.read_bytes()
        self.assertEqual(patched[:len(old_ids)], old_ids)
        self.assertEqual(struct.unpack_from("<II", patched, identity), (0x13B5, 0xA867))
        self.assertEqual(struct.unpack_from("<I", patched, device_type), (1,))
        self.assertEqual(len(patched), len(original))

    def test_catalog_adreno_ids_and_explicit_overrides(self):
        profiles = {profile["id"]: profile for profile in redro.load_pool(CATALOG)}
        for key, device in {
            "poco_f6": 0x43030B00,
            "samsung_galaxy_s23_ultra": 0x43050A01,
            "samsung_galaxy_s24_ultra": 0x43051401,
            "oneplus_13": 0x44050001,
        }.items():
            profile = profiles[key]
            with self.subTest(profile=key):
                gpu = redro.gpu_name(profile)
                self.assertEqual(redro.gpu_vulkan_ids(profile, gpu), (0x5143, device))
                custom = dict(profile, gpu_device_id="0x1234")
                self.assertEqual(redro.gpu_vulkan_ids(custom, gpu), (0x5143, 0x1234))
        self.assertEqual(redro.gpu_name(profiles["nothing_phone_1"]), "Adreno 642L")
        self.assertEqual(redro.gpu_name({"webgl_renderer": "Mali-G715-Immortalis"}),
                         "Mali-G715-Immortalis")

    def test_sensor_characteristics_are_loaded_by_the_correct_constructor(self):
        asset = Path(redro.ASSETS_DIR, "sensors/android.hardware.sensors-service.example")
        original = asset.read_bytes()
        profile = {"sensor_metadata": {"light": {
            "max_range": 12345.5, "resolution": 0.25, "power_ma": 0.125,
            "min_delay_us": 0, "max_delay_us": 987654,
        }}}
        patched, _ = sensor_metadata.patch_sensor_metadata(original, profile)
        _, _, segments = sensor_metadata._program_headers(patched)
        symbols = sensor_metadata._embedded_symbols(original)
        for key in ("light", "proximity"):
            cls = sensor_metadata.SENSOR_SPECS[key][1]
            _, start, size = next(entry for entry in symbols if f"{cls}C2E" in entry[0])
            offset = sensor_metadata._va_to_offset(segments, start, size)

            def characteristics(data):
                match = sensor_metadata._CHARACTERISTIC_STORE.search(data, offset, offset + size)
                target = start + match.start() - offset + 7 + struct.unpack("<i", match[1])[0]
                data_offset = sensor_metadata._va_to_offset(segments, target, 16)
                return struct.unpack_from("<fffi", data, data_offset) + struct.unpack("<i", match[2])

            if key == "light":
                self.assertEqual(characteristics(patched), (12345.5, 0.25, 0.125, 0, 987654))
            else:
                self.assertEqual(characteristics(patched), characteristics(original))

    def test_sensor_characteristics_reject_conflicting_delays(self):
        hal = Path(redro.ASSETS_DIR, "sensors/android.hardware.sensors-service.example").read_bytes()
        profile = {"sensor_metadata": {"gyroscope": {"min_delay_us": 200, "max_delay_us": 100}}}
        with self.assertRaisesRegex(ValueError, "min_delay_us cannot exceed max_delay_us"):
            sensor_metadata.patch_sensor_metadata(hal, profile)

    def test_sensor_sample_supports_an_exact_zero_axis(self):
        self.assertEqual(sensor_metadata._emit_varying_float(0.0, 23, 8),
                         bytes.fromhex("c7 46 08 00 00 00 00"))

    def test_vibrator_flag_stages_service_and_registration(self):
        args = ["redroid_identity.py", "build", "pixel7_a13",
                "--no-arch-spoof", "--vibrator"]
        props = {"system/build.prop": "ro.build.version.sdk=33\n"}

        def run_docker(command, **_kwargs):
            if command[1] == "build":
                context = Path(command[-1])
                for source, (destination, mode) in redro.VIBRATOR_ASSETS.items():
                    staged = context / destination
                    self.assertEqual(staged.read_bytes(), Path(redro.ASSETS_DIR, source).read_bytes())
                    self.assertEqual(staged.stat().st_mode & 0o777, mode)
            return subprocess.CompletedProcess(command, 0, "test-id", "")

        with (
            patch("sys.argv", args),
            patch.object(redro, "extract", return_value=props),
            patch.object(redro, "cp_bytes", return_value=(b"framework", 0o644)),
            patch.object(redro.abi_framework, "patch_framework_jar"),
            patch.object(redro.subprocess, "run", side_effect=run_docker),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            redro.main()

    def test_android_11_patched_framework_skips_stale_boot_image_extension(self):
        # Android 11 zygote cannot find RuntimeInit when the system boot image
        # extension was compiled from the unpatched framework.jar. Later SDKs
        # validate the extension themselves and keep their precompiled image.
        for sdk, expected in (("30", True), ("33", False)):
            props = {"system/build.prop": f"ro.build.version.sdk={sdk}\n"}
            staged = {}

            def run_docker(command, **_kwargs):
                if command[1] == "build":
                    staged["prop"] = Path(command[-1], "system/build.prop").read_text()
                return subprocess.CompletedProcess(command, 0, "test-id", "")

            with (
                self.subTest(sdk=sdk),
                patch("sys.argv", ["redroid_identity.py", "build", "pixel7_a13",
                                   "--no-arch-spoof", "--camera-spoof", "--force"]),
                patch.object(redro, "extract", return_value=props),
                patch.object(redro, "cp_bytes", return_value=(b"framework", 0o644)),
                patch.object(redro.abi_framework, "patch_framework_jar"),
                patch.object(redro.subprocess, "run", side_effect=run_docker),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                redro.main()
                line = f"dalvik.vm.boot-image={redro.ANDROID_11_BOOT_IMAGE}"
                self.assertEqual(line in staged["prop"].splitlines(), expected)

    def test_su_directory_is_closed_to_apps_only_when_the_base_leaves_it_open(self):
        # Root checks stat /system/xbin/su. Android 11 Redroid leaves the directory
        # traversable (751), Android 13+ ships it as 750 root:shell.
        for mode, expected in ((0o751, True), (0o750, False)):
            self.xbin_mode.return_value = mode
            staged = {}

            def run_docker(command, **_kwargs):
                if command[1] == "build":
                    rc = Path(command[-1], redro.HIDE_ROOT_RC)
                    staged["rc"] = rc.read_text() if rc.exists() else None
                return subprocess.CompletedProcess(command, 0, "test-id", "")

            with (
                self.subTest(mode=oct(mode)),
                patch("sys.argv", ["redroid_identity.py", "build", "pixel7_a13", "--no-arch-spoof"]),
                patch.object(redro, "extract", return_value={"system/build.prop": "ro.build.version.sdk=33\n"}),
                patch.object(redro, "cp_bytes", return_value=(b"framework", 0o644)),
                patch.object(redro.abi_framework, "patch_framework_jar"),
                patch.object(redro.subprocess, "run", side_effect=run_docker),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                redro.main()
                if expected:
                    self.assertIn("chmod 0750 /system/xbin", staged["rc"])
                else:
                    self.assertIsNone(staged["rc"])

    def test_native_bridge_stays_enabled_while_its_properties_leave_the_app_view(self):
        # A real ARM phone reports ro.dalvik.vm.native.bridge=0 and has no ISA
        # translation properties. Zygote still needs the bridge library, and
        # system_server still needs the ISA map to install ARM apps.
        props = {
            "system/build.prop": "ro.build.version.sdk=34\nro.dalvik.vm.native.bridge=0\n",
            "vendor/build.prop": "ro.dalvik.vm.native.bridge=libnb.so\nro.dalvik.vm.isa.arm64=x86_64\n",
        }
        zygote = "service zygote /system/bin/app_process64 -Xzygote /system/bin --zygote\n"
        # A real AOSP base carries exact context entries for the x86/x86_64 dex2oat
        # ISA props; redro relabels them in place to the system-only area.
        plat_contexts = ("ro.dalvik. u:object_r:dalvik_prop:s0\n"
                         "dalvik.vm.isa.x86.variant u:object_r:dalvik_config_prop:s0 exact string\n"
                         "dalvik.vm.isa.x86.features u:object_r:dalvik_config_prop:s0 exact string\n"
                         "dalvik.vm.isa.x86_64.variant u:object_r:dalvik_config_prop:s0 exact string\n"
                         "dalvik.vm.isa.x86_64.features u:object_r:dalvik_config_prop:s0 exact string\n")
        files = {redro.ZYGOTE_RCS[2]: zygote, redro.PROPERTY_CONTEXTS: plat_contexts}
        for translator in (True, False):
            with self.subTest(translator=translator):
                self._check_native_bridge_build(props, files, translator)

    def _check_native_bridge_build(self, props, files, translator):
        staged = {}
        # libnb.so is a symlink on stock bases, so presence is checked without reading it.
        exists = patch.object(redro, "path_exists",
                              side_effect=lambda _cid, path: translator and path == "system/lib64/libnb.so")
        exists.start()
        self.addCleanup(exists.stop)

        def cp_bytes(_cid, path):
            if path in files:
                return files[path].encode(), 0o644
            return (b"framework", 0o644) if path.endswith(".jar") else (None, None)

        def run_docker(command, **_kwargs):
            if command[1] == "build":
                for path in ("system/build.prop", "vendor/build.prop", redro.ZYGOTE_RCS[2],
                             redro.PROPERTY_CONTEXTS, redro.SYSTEM_ONLY_RC):
                    staged_path = Path(command[-1], path)
                    staged[path] = staged_path.read_text() if staged_path.exists() else None
            return subprocess.CompletedProcess(command, 0, "test-id", "")

        with (
            patch("sys.argv", ["redroid_identity.py", "build", "pixel7_a13", "--no-arch-spoof", "--force"]),
            patch.object(redro, "extract", return_value=props),
            patch.object(redro, "cp_bytes", side_effect=cp_bytes),
            patch.object(redro.abi_framework, "patch_framework_jar") as framework,
            patch.object(redro.subprocess, "run", side_effect=run_docker),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            redro.main()
        for path in ("system/build.prop", "vendor/build.prop"):
            self.assertIn("ro.dalvik.vm.native.bridge=0", staged[path].splitlines())
        if translator:
            self.assertIn(" -Xzygote -XX:NativeBridge=libnb.so ", staged[redro.ZYGOTE_RCS[2]])
        else:
            # Stock Redroid 15 names libnb.so without shipping it: zygote loads nothing.
            self.assertIsNone(staged[redro.ZYGOTE_RCS[2]])
        for name in redro.SYSTEM_ONLY_PROPS:
            self.assertIn(f"{name} {redro.SYSTEM_ONLY_CONTEXT}", staged[redro.PROPERTY_CONTEXTS].splitlines())
        # The x86 ISA props' exact entries are relabelled in place (a prefix would lose
        # to them), so apps read them as unset while root (dex2oat) still can.
        context_lines = staged[redro.PROPERTY_CONTEXTS].splitlines()
        for isa in ("dalvik.vm.isa.x86.variant", "dalvik.vm.isa.x86.features",
                    "dalvik.vm.isa.x86_64.variant", "dalvik.vm.isa.x86_64.features"):
            self.assertIn(f"{isa} {redro.SYSTEM_ONLY_CONTEXT} exact string", context_lines)
        self.assertNotIn("dalvik.vm.isa.x86.variant u:object_r:dalvik_config_prop:s0",
                         staged[redro.PROPERTY_CONTEXTS])
        # Bionic maps a property area only when its owner and group are root.
        self.assertIn(f"chown root root /dev/__properties__/{redro.SYSTEM_ONLY_CONTEXT}", staged[redro.SYSTEM_ONLY_RC])
        self.assertIn(f"chmod 0440 /dev/__properties__/{redro.SYSTEM_ONLY_CONTEXT}", staged[redro.SYSTEM_ONLY_RC])
        self.assertTrue(framework.call_args.kwargs["system_server_root_group"])

    def test_system_server_joins_the_root_group_once(self):
        # system_server reads the root-only ISA properties while installing ARM apps.
        with tempfile.TemporaryDirectory() as directory:
            smali = Path(directory, "ZygoteInit.smali")
            smali.write_text('    const-string v9, "--setgroups=1001,1002,3003"\n')
            redro.abi_framework.patch_zygote_init_smali(smali)
            self.assertIn('"--setgroups=0,1001,1002,3003"', smali.read_text())
            with self.assertRaisesRegex(RuntimeError, "Expected one"):
                redro.abi_framework.patch_zygote_init_smali(smali)

    def test_build_user_host_and_display_follow_the_brands_stock_format(self):
        # Build.USER, Build.HOST and Build.DISPLAY are app-visible; Pixel-style values
        # on a Galaxy are an inconsistency. Hosts stay stable for one fingerprint.
        pool = redro.load_pool(CATALOG)
        samsung = next(p for p in pool if p["brand"].lower() == "samsung")
        keys = redro.identity_keys("system/build.prop", "system", samsung)
        self.assertEqual(keys["ro.build.user"], "dpi")
        self.assertEqual(keys["ro.build.display.id"], f"{samsung['build_id']}.{samsung['incremental']}")
        self.assertRegex(keys["ro.build.host"], r"^21DK[0-9A-F]{4}$")
        self.assertEqual(keys, redro.identity_keys("system/build.prop", "system", samsung))
        nothing = next(p for p in pool if p["brand"].lower() == "nothing")
        self.assertRegex(redro.brand_build_keys(nothing)["ro.build.host"], r"^NTSV-J8\d{4}MR$")
        # Nothing OS shows its version and the build's yymmdd-hhmm, which the incremental carries.
        display = redro.brand_build_keys(nothing)["ro.build.display.id"]
        self.assertEqual(display[-11:], f"{nothing['incremental'][:6]}-{nothing['incremental'][6:]}")
        self.assertRegex(display, r"^U2\.[56]-\d{6}-\d{4}$")
        tecno = next(p for p in pool if p["brand"].lower() == "tecno" and p["sdk"] == "34")
        self.assertRegex(redro.brand_build_keys(tecno)["ro.build.display.id"],
                         rf"^{re.escape(redro.fingerprint(tecno).split('/')[2].split(':')[0])}-H\d{{4}}[A-Z]{{3}}-U-OP-\d{{6}}V\d{{3}}$")
        infinix = next(p for p in pool if p["brand"].lower() == "infinix" and p["sdk"] == "33")
        self.assertRegex(redro.brand_build_keys(infinix)["ro.build.display.id"], r"^INFINIX-T-64-\d{6}V\d{3}$")
        # nubia builds come from ZTE's build farm; their stock user is "zte".
        nubia = next(p for p in pool if p["brand"].lower() == "nubia")
        self.assertEqual(redro.brand_build_keys(nubia)["ro.build.user"], "zte")
        # A brand without a stock sample keeps the AOSP defaults.
        unknown = dict(samsung, brand="ExampleBrand")
        keys = redro.identity_keys("system/build.prop", "system", unknown)
        self.assertEqual((keys["ro.build.user"], keys["ro.build.display.id"]),
                         ("android-build", unknown["build_id"]))

    def test_soc_properties_name_the_profile_chipset(self):
        # Build.SOC_MANUFACTURER / SOC_MODEL read "unknown" on stock Redroid; Android 12+
        # phones report their vendor code and part number.
        self.assertEqual(redro.soc_identity("MediaTek Dimensity 8100-Ultra")["model"], "MT6895")
        self.assertEqual(redro.soc_identity("Qualcomm Snapdragon 8 Gen 3")["platform"], "pineapple")
        self.assertIsNone(redro.soc_identity("Unknown Chip 1"))
        pool = redro.load_pool(CATALOG)
        s24 = next(dict(p, baseband="b") for p in pool if p["chipset"] == "Snapdragon 8 Gen 3" and p["sdk"] == "34")
        keys = redro.identity_keys("vendor/build.prop", "vendor", s24)
        self.assertEqual((keys["ro.soc.manufacturer"], keys["ro.soc.model"], keys["ro.board.platform"]),
                         ("QTI", "SM8650", "pineapple"))
        # ro.soc.* first appeared in Android 12; an Android 11 phone has only the platform.
        android11 = next(dict(p, baseband="b") for p in pool if p["sdk"] == "30")
        keys = redro.identity_keys("vendor/build.prop", "vendor", android11)
        self.assertNotIn("ro.soc.model", keys)
        self.assertIn("ro.board.platform", keys)

    def test_swiftshader_strings_move_to_a_new_readonly_segment(self):
        # Android 11's SwiftShader strings are shorter than names such as
        # "Imagination Technologies", so the patch maps a new read-only segment in
        # place of the PT_NOTE header, above every existing segment.
        phoff, phentsize = 64, 56
        elf = bytearray(0x3000)
        elf[:4] = b"\x7fELF"
        elf[4] = 2
        struct.pack_into("<Q", elf, 0x20, phoff)
        struct.pack_into("<HH", elf, 0x36, phentsize, 2)
        struct.pack_into("<IIQQQQQQ", elf, phoff, 1, 5, 0, 0, 0, 0x2000, 0x2800, 0x1000)
        struct.pack_into("<IIQQQQQQ", elf, phoff + phentsize, 4, 4, 0x200, 0x200, 0x200, 0x20, 0x20, 4)
        payload = b"Imagination Technologies\0PowerVR Rogue GE8320\0"
        patched, address = gles_profile._append_readonly_segment(bytes(elf), payload)
        kind, flags, offset, vaddr, _, filesz, memsz, align = struct.unpack_from("<IIQQQQQQ", patched, phoff + phentsize)
        self.assertEqual((kind, flags, filesz, memsz, align), (1, 4, len(payload), len(payload), 0x1000))
        self.assertEqual(vaddr, address)
        self.assertGreaterEqual(vaddr, 0x2800)
        self.assertEqual((offset % 0x1000, vaddr % 0x1000), (0, 0))
        self.assertEqual(bytes(patched[offset:offset + len(payload)]), payload)
        self.assertIsNone(gles_profile.patch_swiftshader_identity(bytes(elf), "PowerVR Rogue GE8320"))

    def test_gl_version_uses_the_driver_format_but_the_renderers_es_version(self):
        # "ANGLE" or "SwiftShader" in GL_VERSION is a tell, but engines parse the ES
        # number to pick features, so it must stay what the renderer implements.
        built = datetime.datetime(2024, 5, 1, tzinfo=datetime.timezone.utc)
        adreno = gles_profile.driver_version("Adreno (TM) 750", "3.1", 12345, built)
        self.assertRegex(adreno, r"^OpenGL ES 3\.1 V@0\d{3}\.\d+ \(GIT@[0-9a-f]{7}, Ic[0-9a-f]{10}, \d+\) \(Date:05/01/24\)$")
        self.assertRegex(gles_profile.driver_version("Mali-G57 MC2", "3.0", 7, built),
                         r"^OpenGL ES 3\.0 v1\.r\d+p[01]-01eac0\.[0-9a-f]{32}$")
        self.assertRegex(gles_profile.driver_version("PowerVR Rogue GE8320", "3.0", 7, built),
                         r"^OpenGL ES 3\.0 build 1\.1[345]@\d{7}$")
        self.assertIsNone(gles_profile.driver_version("Unknown GPU", "3.1", 7, built))

    def test_string_loads_become_equal_length_address_loads(self):
        # x86-64: mov rbx, [r14+0x3488] -> lea rbx, [rip+disp]; x86: mov esi, [edi+0x2350]
        # -> lea esi, [ebx+disp]. Equal lengths keep the following jump intact.
        code = bytearray(b"\x90" * 0x1000 + bytes.fromhex("498b9e88340000") + b"\xeb\x00")
        self.assertTrue(gles_profile._lea_for_load(code, 0x2000, 0x1000, None, 0x9000))
        self.assertEqual(bytes(code[0x1000:0x1003]), bytes.fromhex("488d1d"))
        self.assertEqual(struct.unpack_from("<i", code, 0x1003)[0], 0x9000 - 0x2007)
        self.assertEqual(code[0x1007], 0xEB)
        code = bytearray(b"\x90" * 0x1000 + bytes.fromhex("8bb750230000") + b"\xeb\x00")
        self.assertTrue(gles_profile._lea_for_load(code, 0x2000, 0x1000, 0x5000, 0x9000))
        self.assertEqual(bytes(code[0x1000:0x1002]), bytes.fromhex("8db3"))
        self.assertEqual(struct.unpack_from("<i", code, 0x1002)[0], 0x4000)
        self.assertFalse(gles_profile._lea_for_load(bytearray(b"\x90" * 0x1010), 0x1000, 0x1000, None, 0))

    def test_fingerprint_flag_declares_only_the_feature(self):
        # Apps check hasSystemFeature(FEATURE_FINGERPRINT); no biometric HAL is shipped.
        staged = {}

        def run_docker(command, **_kwargs):
            if command[1] == "build":
                xml = Path(command[-1], "vendor/etc/permissions/android.hardware.fingerprint.xml")
                staged["xml"] = xml.read_text() if xml.exists() else None
                staged["hal"] = list(Path(command[-1]).rglob("*biometrics*"))
            return subprocess.CompletedProcess(command, 0, "test-id", "")

        with (
            patch("sys.argv", ["redroid_identity.py", "build", "pixel7_a13", "--no-arch-spoof", "--fingerprint"]),
            patch.object(redro, "extract", return_value={"system/build.prop": "ro.build.version.sdk=33\n"}),
            patch.object(redro, "cp_bytes", return_value=(b"framework", 0o644)),
            patch.object(redro.abi_framework, "patch_framework_jar"),
            patch.object(redro.subprocess, "run", side_effect=run_docker),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            redro.main()
        self.assertIn('<feature name="android.hardware.fingerprint" />', staged["xml"])
        self.assertEqual(staged["hal"], [])

    def test_render_rate_never_reaches_display_apis(self):
        # Without refresh_hz the Display APIs would report the compositor's render rate,
        # which no phone has. Such profiles report 60 Hz and render at 30 FPS.
        profile = dict(redro.load_pool(CATALOG)[0])
        for key in ("refresh_hz", "supported_refresh_hz", "render_fps"):
            profile.pop(key, None)
        props = {"system/build.prop": f"ro.build.version.sdk={profile['sdk']}\n"}
        with (
            patch("sys.argv", ["redroid_identity.py", "build", profile["id"], "--no-arch-spoof"]),
            patch.object(redro, "load_pool", return_value=[profile]),
            patch.object(redro, "extract", return_value=props),
            patch.object(redro, "cp_bytes", return_value=(b"framework", 0o644)),
            patch.object(redro.abi_framework, "patch_framework_jar"),
            patch.object(redro.runtime_profile, "properties", wraps=runtime_profile.properties) as props,
            patch.object(redro.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "test-id", "")),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            redro.main()
        self.assertEqual(props.call_args.kwargs["refresh_hz"], redro.DEFAULT_REFRESH_HZ)
        with (
            patch("sys.argv", ["redroid_identity.py", "run", profile["id"], "--name", "fps-test"]),
            patch.object(redro, "load_pool", return_value=[profile]),
            patch.object(redro.block_rootfs, "inspect_image", return_value={"Config": {}}),
            patch.object(redro.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "test-id", "")) as run,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            redro.main()
        self.assertTrue(any(arg.endswith(f"_fps={redro.DEFAULT_RENDER_FPS}") for arg in run.call_args.args[0]))

    def test_vulkan_device_names_match_the_driver(self):
        # Vulkan deviceName differs from GL_RENDERER for some GPUs and can be longer
        # than SwiftShader's 18-byte literal, so it is loaded from an added segment.
        self.assertEqual(redro.vulkan_device_name({"webgl_renderer": "Immortalis-G720 MC12"}, "Immortalis-G720"),
                         "Mali-G720-Immortalis")
        self.assertEqual(redro.vulkan_device_name({"webgl_renderer": "Mali-G57 MC2"}, "Mali-G57"), "Mali-G57")
        self.assertEqual(redro.vulkan_device_name({"webgl_renderer": "Adreno (TM) 750"}, "Adreno 750"), "Adreno (TM) 750")
        self.assertEqual(redro.gpu_vulkan_ids({}, "PowerVR B-Series"), (0x1010, 0x35010101))
        self.assertIsNone(gles_profile.redirect_string(b"not an ELF file", b"SwiftShader Device", b"x"))

    def test_each_container_gets_its_own_stable_serial(self):
        # Device IDs derive from the serial (Widevine deviceUniqueId included), so
        # containers of one profile must not share it; a restart must keep it.
        profile = redro.load_pool(CATALOG)[0]
        first, second = redro.gen_serial(profile, "phone-a"), redro.gen_serial(profile, "phone-b")
        self.assertNotEqual(first, second)
        self.assertEqual(first, redro.gen_serial(profile, "phone-a"))
        self.assertNotIn("ro.serialno", redro.identity_keys("vendor/build.prop", "vendor", dict(profile, baseband="b")))

        def serial_for(name, profile):
            with (
                patch("sys.argv", ["redroid_identity.py", "run", profile["id"], "--name", name]),
                patch.object(redro, "load_pool", return_value=[dict(profile)]),
                patch.object(redro.block_rootfs, "inspect_image", return_value={"Config": {}}),
                patch.object(redro.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "id", "")) as run,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                redro.main()
            return next(arg for arg in run.call_args.args[0] if arg.startswith("androidboot.serialno="))

        self.assertNotEqual(serial_for("phone-a", profile), serial_for("phone-b", profile))
        explicit = dict(profile, serialno="R5CW1234567")
        self.assertEqual(serial_for("phone-a", explicit), "androidboot.serialno=R5CW1234567")

    def test_widevine_identity_patch_renames_natives_consistently(self):
        # libmedia_jni registers the property natives by name: the framework's renamed
        # natives must match the library's renamed registration strings exactly.
        jni = b"\0getPropertyByteArray\0getPropertyString\0setPropertyString\0"
        patched = drm_profile.patch_media_jni(jni)
        for old, new in drm_profile.NATIVE_RENAMES.items():
            self.assertEqual(len(old), len(new))
            self.assertIn(new.encode() + b"\0", patched)
            self.assertNotIn(old.encode() + b"\0", patched)
        self.assertIn(b"setPropertyString\0", patched)
        with self.assertRaisesRegex(RuntimeError, "Expected one"):
            drm_profile.patch_media_jni(patched)

    def test_profile_storage_is_used_unless_data_path_is_explicit(self):
        profile = dict(redro.load_pool(CATALOG)[0], storage_gb=128)
        args = ["redroid_identity.py", "run", profile["id"], "--name", "storage-test"]
        with (
            tempfile.TemporaryDirectory() as user_home,
            patch.object(redro, "load_pool", return_value=[profile]),
            patch.object(redro.os.path, "expanduser", side_effect=lambda path: path.replace("~", user_home, 1)),
            patch.object(redro.block_rootfs, "inspect_image", return_value={"Config": {}}),
            patch.object(redro.block_rootfs, "prepare_data", return_value="test-volume") as prepare,
            patch.object(redro.subprocess, "run",
                         return_value=subprocess.CompletedProcess([], 0, "test-id", "")) as run,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            with patch("sys.argv", args):
                redro.main()
            prepare.assert_called_once_with("storage-test", 128)
            self.assertIn("test-volume:/data", run.call_args.args[0])
            prepare.reset_mock()
            data_path = str(Path(user_home, "existing-data"))
            with patch("sys.argv", args + ["--data", data_path]):
                redro.main()
            prepare.assert_not_called()
            self.assertIn(f"{data_path}:/data", run.call_args.args[0])

            old_path = Path(user_home, "redroid-data", "storage-test")
            old_path.mkdir(parents=True)
            old_file = old_path / "existing.db"
            old_file.write_text("already present")
            with patch("sys.argv", args):
                with self.assertRaisesRegex(SystemExit, "Existing guest data"):
                    redro.main()
            prepare.assert_not_called()
            self.assertEqual(old_file.read_text(), "already present")

    def test_android_12l_requires_explicit_base(self):
        profile = next(p for p in redro.load_pool(CATALOG) if p["sdk"] == "32")
        args = argparse.Namespace(profile=profile["id"], base=None)
        vars(args)["from"] = CATALOG
        with patch.object(redro, "extract") as extract:
            with self.assertRaisesRegex(SystemExit, "Use --base with an SDK 32 image"):
                redro.cmd_build(args)
        extract.assert_not_called()


if __name__ == "__main__":
    unittest.main()
