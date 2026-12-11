"""Per-application ABI view patch for Android's framework.jar.

The system_server keeps the base image's real ABI arrays. ActivityThread applies
the profile arrays only after an app process has forked from zygote, so mutating
Build's arrays cannot change PackageManager's install ABI.
"""
import os
import re
import struct
import subprocess
import tempfile
import zipfile
from copy import copy
from functools import partial
from pathlib import Path

from camera_profile import CAMERA_MANAGER, patch_camera_manager_smali
from drm_profile import MEDIA_DRM, patch_media_drm_smali
from display_profile import DISPLAY, patch_display_smali
from memory_profile import ACTIVITY_MANAGER, patch_memory_smali
import network_profile
import runtime_profile


BUILD_FIELDS = (
    "CPU_ABI",
    "CPU_ABI2",
    "SUPPORTED_ABIS",
    "SUPPORTED_32_BIT_ABIS",
    "SUPPORTED_64_BIT_ABIS",
)

# The highest smali assembly API that preserves each standalone DEX format.
_DEX_ASSEMBLY_API = {b"035": 23, b"037": 25, b"038": 27, b"039": 29, b"040": 34}

BUILD_HELPER = r'''
.method public static applyArchitectureProfileOverride()V
    .registers 4
    invoke-static {}, Landroid/os/Process;->myUid()I
    move-result v0
    const/16 v1, 0x2710
    if-lt v0, v1, :abi_profile_done

    const-string v0, "ro.abispoof.enabled"
    const/4 v1, 0x0
    invoke-static {v0, v1}, Landroid/os/SystemProperties;->getBoolean(Ljava/lang/String;Z)Z
    move-result v0
    if-eqz v0, :abi_profile_os_arch

    const-string v0, "ro.abispoof.abilist"
    const-string v1, ","
    invoke-static {v0, v1}, Landroid/os/Build;->getStringList(Ljava/lang/String;Ljava/lang/String;)[Ljava/lang/String;
    move-result-object v0
    array-length v1, v0
    if-lez v1, :abi_profile_os_arch
    sput-object v0, Landroid/os/Build;->SUPPORTED_ABIS:[Ljava/lang/String;

    const-string v0, "ro.abispoof.abilist32"
    const-string v1, ","
    invoke-static {v0, v1}, Landroid/os/Build;->getStringList(Ljava/lang/String;Ljava/lang/String;)[Ljava/lang/String;
    move-result-object v0
    array-length v1, v0
    if-lez v1, :abi_profile_abilist64
    sput-object v0, Landroid/os/Build;->SUPPORTED_32_BIT_ABIS:[Ljava/lang/String;

    :abi_profile_abilist64
    const-string v0, "ro.abispoof.abilist64"
    const-string v1, ","
    invoke-static {v0, v1}, Landroid/os/Build;->getStringList(Ljava/lang/String;Ljava/lang/String;)[Ljava/lang/String;
    move-result-object v0
    array-length v1, v0
    if-lez v1, :abi_profile_select
    sput-object v0, Landroid/os/Build;->SUPPORTED_64_BIT_ABIS:[Ljava/lang/String;

    :abi_profile_select
    invoke-static {}, Ldalvik/system/VMRuntime;->getRuntime()Ldalvik/system/VMRuntime;
    move-result-object v0
    invoke-virtual {v0}, Ldalvik/system/VMRuntime;->is64Bit()Z
    move-result v1
    if-eqz v1, :abi_profile_32
    sget-object v0, Landroid/os/Build;->SUPPORTED_64_BIT_ABIS:[Ljava/lang/String;
    goto :abi_profile_selected
    :abi_profile_32
    sget-object v0, Landroid/os/Build;->SUPPORTED_32_BIT_ABIS:[Ljava/lang/String;
    :abi_profile_selected
    const/4 v1, 0x0
    aget-object v2, v0, v1
    sput-object v2, Landroid/os/Build;->CPU_ABI:Ljava/lang/String;
    array-length v1, v0
    const/4 v3, 0x1
    if-le v1, v3, :abi_profile_no_abi2
    aget-object v2, v0, v3
    sput-object v2, Landroid/os/Build;->CPU_ABI2:Ljava/lang/String;
    goto :abi_profile_os_arch
    :abi_profile_no_abi2
    const-string v2, ""
    sput-object v2, Landroid/os/Build;->CPU_ABI2:Ljava/lang/String;

    :abi_profile_os_arch
    const-string v0, "ro.unamespoof.enabled"
    const/4 v1, 0x0
    invoke-static {v0, v1}, Landroid/os/SystemProperties;->getBoolean(Ljava/lang/String;Z)Z
    move-result v0
    if-eqz v0, :abi_profile_done

    # os.arch is backed by System.unchangeableProps, so System.setProperty is a
    # no-op (os.arch stays the real x86 ISA -- reCAPTCHA reads it). From this
    # platform hook, reflect that field (a plain Properties, no write guard) and
    # set aarch64 in this app process only. Wrapped so a reflection failure (field
    # renamed, hidden-API) can never crash an app -- it just leaves os.arch as-is.
    :abi_arch_try_start
    const-class v0, Ljava/lang/System;
    const-string v1, "unchangeableProps"
    invoke-virtual {v0, v1}, Ljava/lang/Class;->getDeclaredField(Ljava/lang/String;)Ljava/lang/reflect/Field;
    move-result-object v0
    const/4 v1, 0x1
    invoke-virtual {v0, v1}, Ljava/lang/reflect/Field;->setAccessible(Z)V
    const/4 v1, 0x0
    invoke-virtual {v0, v1}, Ljava/lang/reflect/Field;->get(Ljava/lang/Object;)Ljava/lang/Object;
    move-result-object v0
    check-cast v0, Ljava/util/Properties;
    const-string v1, "os.arch"
    const-string v2, "aarch64"
    invoke-virtual {v0, v1, v2}, Ljava/util/Properties;->setProperty(Ljava/lang/String;Ljava/lang/String;)Ljava/lang/Object;
    :abi_arch_try_end
    .catch Ljava/lang/Throwable; {:abi_arch_try_start .. :abi_arch_try_end} :abi_profile_done
    :abi_profile_done
    return-void
.end method
'''.strip()


def _patch_build_smali(path):
    text = path.read_text()
    lines = text.splitlines()
    found = set()
    for i, line in enumerate(lines):
        match = re.match(r"^\.field\s+(.+?)\s+([A-Za-z0-9_$]+):", line)
        if not match:
            continue
        modifiers, field = match.groups()
        if field not in BUILD_FIELDS:
            continue
        found.add(field)
        if "static" not in modifiers.split():
            raise RuntimeError(f"Build.{field} is not static in framework.jar")
        if "final" in modifiers.split():
            lines[i] = re.sub(r"(?<=\s)final(?=\s)", "", line, count=1)
    missing = set(BUILD_FIELDS) - found
    if missing:
        raise RuntimeError(f"Build ABI fields not found: {sorted(missing)}")
    text = "\n".join(lines) + "\n"
    if "applyArchitectureProfileOverride()V" not in text:
        text = text.rstrip() + "\n\n" + BUILD_HELPER + "\n"
    path.write_text(text)


def _patch_activity_thread_smali(path):
    text = path.read_text()
    if "Build;->applyArchitectureProfileOverride()V" in text:
        return
    match = re.search(r"(?m)^\.method[^\n]*\bmain\(\[Ljava/lang/String;\)V\s*$", text)
    if not match:
        raise RuntimeError("ActivityThread.main(String[]) was not found in framework.jar")
    lines = text[match.end():].splitlines(keepends=True)
    consumed = 0
    insert_at = None
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith((".", "#")):
            insert_at = match.end() + consumed
            break
        consumed += len(line)
    if insert_at is None:
        raise RuntimeError("ActivityThread.main(String[]) has no executable body")
    text = text[:insert_at] + "    invoke-static {}, Landroid/os/Build;->applyArchitectureProfileOverride()V\n\n" + text[insert_at:]
    path.write_text(text)


def _run(args):
    tool, action = args[:2]
    jar = os.environ.get(f"REDRO_{tool.upper()}_JAR")
    command = ["java", "-jar", jar, *args[1:]] if jar else args
    try:
        return subprocess.run(command, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or error.stdout or "").strip()
        if ("ArrayIndexOutOfBoundsException" in detail
                and "HiddenApiRestriction.getAllFlags" in detail):
            raise RuntimeError(
                f"{tool} could not read the Android framework's hidden API flags. "
                "Use a matching smali and baksmali release such as 3.0.9, "
                "or set REDRO_SMALI_JAR and REDRO_BAKSMALI_JAR to its executable JARs."
            ) from error
        message = f"{tool} {action} failed with status {error.returncode}"
        raise RuntimeError(f"{message}:\n{detail[-2000:]}" if detail else message) from error


ZYGOTE_INIT = "Lcom/android/internal/os/ZygoteInit;"
_SYSTEM_SERVER_GROUPS = re.compile(r'(const-string(?:/jumbo)? [vp]\d+, "--setgroups=)(1001,[\d,]+")')


def patch_zygote_init_smali(path):
    """Add the root group to system_server so it can read root-only property areas."""
    text = path.read_text()
    text, count = _SYSTEM_SERVER_GROUPS.subn(r"\g<1>0,\g<2>", text)
    if count != 1:
        raise RuntimeError("Expected one system_server --setgroups list in ZygoteInit")
    path.write_text(text)


SYSTEM_PROPERTIES = "Landroid/os/SystemProperties;"
# Anti-fraud SDKs (AppsFlyer) reflect-read the raw CPU props -- ro.product.cpu.abilist*
# and ro.product.cpu.abi -- which stay x86 under --abi-decouple so install/execution
# work. For app UIDs, answer those keys from the ro.abispoof.* values Build already
# reports, so SystemProperties.get tells the same arm64 story as Build. Everything
# else, every non-app process (system_server et al.), and builds without abispoof
# (ro.abispoof.* empty -> fall through) are untouched: a read-only app-view change,
# no effect on the real runtime.
_ABI_PROP_SPOOF = (
    ("ro.product.cpu.abilist",   "ro.abispoof.abilist"),
    ("ro.product.cpu.abilist64", "ro.abispoof.abilist64"),
    ("ro.product.cpu.abilist32", "ro.abispoof.abilist32"),
    ("ro.product.cpu.abi",       "ro.abispoof.abilist64"),
)


def _sysprop_spoof_block(tag):
    lines = ["    invoke-static {}, Landroid/os/Process;->myUid()I",
             "    move-result v0",
             "    const/16 v1, 0x2710",
             f"    if-lt v0, v1, :{tag}_orig"]
    for i, (key, spoof) in enumerate(_ABI_PROP_SPOOF):
        nxt = f":{tag}_k{i}"
        lines += [f'    const-string v1, "{key}"',
                  "    invoke-virtual {p0, v1}, Ljava/lang/String;->equals(Ljava/lang/Object;)Z",
                  "    move-result v1",
                  f"    if-eqz v1, {nxt}",
                  f'    const-string v1, "{spoof}"',
                  "    invoke-static {v1}, Landroid/os/SystemProperties;->native_get(Ljava/lang/String;)Ljava/lang/String;",
                  "    move-result-object v1",
                  "    invoke-virtual {v1}, Ljava/lang/String;->isEmpty()Z",
                  "    move-result v2",
                  f"    if-nez v2, {nxt}",
                  "    return-object v1",
                  f"    {nxt}"]
    lines.append(f"    :{tag}_orig")
    return "\n".join(lines)


def _sysprop_method(signature, tag, native_args, registers):
    param = ('    .param p0, "key"    # Ljava/lang/String;\n'
             + ('    .param p1, "def"    # Ljava/lang/String;\n' if "p1" in native_args else ""))
    return (f".method public static whitelist {signature}\n"
            f"    .registers {registers}\n{param}"
            "    .annotation runtime Landroid/annotation/SystemApi;\n    .end annotation\n"
            f"{_sysprop_spoof_block(tag)}\n"
            f"    invoke-static {{{native_args}}}, Landroid/os/SystemProperties;->native_get({'Ljava/lang/String;' * native_args.count('p')})Ljava/lang/String;\n"
            "    move-result-object v0\n    return-object v0\n.end method")


def patch_system_properties_smali(path):
    text = path.read_text()
    methods = (
        (r"get\(Ljava/lang/String;\)Ljava/lang/String;",
         _sysprop_method("get(Ljava/lang/String;)Ljava/lang/String;", "redro_g1", "p0", 4)),
        (r"get\(Ljava/lang/String;Ljava/lang/String;\)Ljava/lang/String;",
         _sysprop_method("get(Ljava/lang/String;Ljava/lang/String;)Ljava/lang/String;", "redro_g2", "p0, p1", 5)),
    )
    for sig, replacement in methods:
        pattern = re.compile(r"(?m)^\.method public static (?:whitelist )?" + sig + r"\n.*?^\.end method\n", re.S)
        if len(pattern.findall(text)) != 1:
            raise RuntimeError(f"Expected one SystemProperties.{sig} in framework.jar")
        text = pattern.sub(replacement.replace("\\", "\\\\") + "\n", text, count=1)
    if "redro_g1_orig" not in text or "redro_g2_orig" not in text:
        raise RuntimeError("SystemProperties ABI patch did not apply")
    path.write_text(text)


WINDOW = "Landroid/view/Window;"
# A real device honors FLAG_SECURE (0x2000); stripping it lets QA/automation
# screenshot and drive otherwise-secure screens (e.g. an app's login). It changes
# nothing an app sends -- FLAG_SECURE is a local display flag only -- so it is
# invisible to network / anti-fraud fingerprinting. Clear the bit in Window.setFlags
# (which addFlags/setFlags both route through) so no window can mark itself secure.
def patch_window_secure_smali(path):
    text = path.read_text()
    if "and-int/2addr p1, v1\n    or-int/2addr p2, v0" in text:
        return
    sig = re.search(r"(?m)^\.method public (?:[a-z-]+ )*setFlags\(II\)V$", text)
    if not sig:
        raise RuntimeError("Window.setFlags(II)V not found in framework.jar")
    marker = '\n    .param p2, "mask"    # I\n'
    ins = text.index(marker, sig.end()) + len(marker)
    inject = ("\n    const/16 v0, 0x2000\n    not-int v1, v0\n"
              "    and-int/2addr p1, v1\n    or-int/2addr p2, v0\n")
    path.write_text(text[:ins] + inject + text[ins:])


def _chain(*patchers):
    def apply(path):
        for patcher in patchers:
            patcher(path)
    return apply


def patch_framework_jar(jar_path, api=33, *, architecture=True, display=False, camera=False,
                        memory=False, widevine=False, telephony=False, system_server_root_group=False,
                        screenshots=False):
    """Apply the requested app-facing hooks in one framework rebuild.

    The display, camera, memory, Widevine and telephony hooks hold no profile values:
    zygote loads those at boot (runtime_profile), so one framework serves every profile."""
    pending = {}
    if screenshots:
        # Strip FLAG_SECURE from every window so QA/automation can screenshot and
        # drive secure screens; profile-independent, so one framework serves every profile.
        pending[WINDOW] = ("android/view/Window.smali", patch_window_secure_smali)
    loader = display or camera or memory or widevine or telephony
    build = [_patch_build_smali] if architecture else []
    zygote = [patch_zygote_init_smali] if system_server_root_group else []
    if loader:
        build.append(runtime_profile.patch_build_smali)
        zygote.append(runtime_profile.patch_zygote_init_smali)
    if architecture:
        pending["Landroid/app/ActivityThread;"] = (
            "android/app/ActivityThread.smali", _patch_activity_thread_smali)
        pending[SYSTEM_PROPERTIES] = (
            "android/os/SystemProperties.smali", patch_system_properties_smali)
    if build:
        pending["Landroid/os/Build;"] = ("android/os/Build.smali", _chain(*build))
    if zygote:
        pending[ZYGOTE_INIT] = ("com/android/internal/os/ZygoteInit.smali", _chain(*zygote))
    if display:
        pending[DISPLAY] = ("android/view/Display.smali", partial(patch_display_smali, api=api))
    if camera:
        pending[CAMERA_MANAGER] = ("android/hardware/camera2/CameraManager.smali",
                                   patch_camera_manager_smali)
    if widevine:
        pending[MEDIA_DRM] = ("android/media/MediaDrm.smali", partial(patch_media_drm_smali, api=api))
    if memory:
        pending[ACTIVITY_MANAGER] = ("android/app/ActivityManager.smali",
                                     partial(patch_memory_smali, api=api))
    if telephony:
        pending.update(network_profile.pending({network_profile.TELEPHONY_MANAGER:
                                                network_profile.patch_telephony_smali}))
    return patch_jar(jar_path, api, pending)


def patch_jar(jar_path, api, pending):
    """Rebuild the DEX files holding `pending` classes ({descriptor: (smali path, patcher)})."""
    jar_path = os.path.abspath(jar_path)
    pending = dict(pending)
    with tempfile.TemporaryDirectory(prefix="redro-abi-framework-") as temp:
        root = os.path.abspath(temp)
        with zipfile.ZipFile(jar_path, "r") as source:
            infos = source.infolist()
            entries = {info.filename: source.read(info.filename) for info in infos}
        patches = {}
        original_classes = {}
        if pending:
            for name, data in entries.items():
                if not re.fullmatch(r"classes\d*\.dex", name):
                    continue
                if data.startswith(b"dex\n") and data[4:7] >= b"041":
                    raise RuntimeError(f"{name} uses the DEX container format, which the "
                                       "framework patcher cannot safely rebuild")
                dex = Path(root, name)
                dex.write_bytes(data)
                classes = set(_run(["baksmali", "list", "classes", str(dex)]).stdout.splitlines())
                original_classes[name] = classes
                for descriptor in tuple(pending):
                    if descriptor in classes:
                        patches.setdefault(name, []).append(pending.pop(descriptor))
                if not pending:
                    break
            if pending:
                raise RuntimeError(f"Classes missing from {os.path.basename(jar_path)}: {', '.join(pending)}")

        patched = {}
        for dex_name, class_patches in patches.items():
            dex_path = os.path.join(root, dex_name)
            smali_dir = os.path.join(root, dex_name + ".smali")
            output_dex = os.path.join(root, dex_name + ".patched.dex")
            _run(["baksmali", "disassemble", "-a", str(api), dex_path, "-o", smali_dir])
            for class_name, patcher in class_patches:
                class_path = Path(smali_dir, class_name)
                if not class_path.is_file():
                    raise RuntimeError(f"{class_name} was not found in {dex_name}")
                patcher(class_path)
            original_magic = entries[dex_name][:8]
            assembly_api = _DEX_ASSEMBLY_API.get(original_magic[4:7])
            if assembly_api is None or not original_magic.startswith(b"dex\n"):
                raise RuntimeError(f"Unsupported DEX header in {dex_name}: {original_magic!r}")
            result = _run(["smali", "assemble", "-a", str(min(api, assembly_api)),
                           "-o", output_dex, smali_dir])
            if not os.path.isfile(output_dex):
                detail = result.stderr[-1500:].strip()
                raise RuntimeError("smali did not create the assembled DEX" + (f":\n{detail}" if detail else ""))
            rebuilt_dex = Path(output_dex).read_bytes()
            if rebuilt_dex[:8] != original_magic:
                raise RuntimeError(
                    f"Rebuilt {dex_name} changed its DEX header from {original_magic!r} "
                    f"to {rebuilt_dex[:8]!r}. Use a compatible smali release."
                )
            rebuilt_classes = set(_run(["baksmali", "list", "classes", output_dex]).stdout.splitlines())
            if rebuilt_classes != original_classes[dex_name]:
                missing = len(original_classes[dex_name] - rebuilt_classes)
                added = len(rebuilt_classes - original_classes[dex_name])
                raise RuntimeError(f"Rebuilt {dex_name} changed its classes ({missing} missing, {added} added)")
            patched[dex_name] = rebuilt_dex

        replacement = jar_path + ".patched"
        with open(replacement, "wb") as output, zipfile.ZipFile(output, "w") as target:
            for info in infos:
                upper = info.filename.upper()
                if upper.startswith("META-INF/") and upper.endswith((".SF", ".RSA", ".DSA", ".EC")):
                    continue
                if info.compress_type == zipfile.ZIP_STORED and re.fullmatch(r"classes\d*\.dex", info.filename):
                    # ART can map stored DEX files directly when their local ZIP
                    # payload offsets retain the four-byte alignment of the base.
                    offset = output.tell() + 30 + len(info.filename) + len(info.extra)
                    if offset % 4:
                        info = copy(info)
                        padding = -(offset + 6) % 4
                        info.extra += struct.pack("<HHH", 0xD935, 2 + padding, 4) + bytes(padding)
                target.writestr(info, patched.get(info.filename, entries[info.filename]))
        os.replace(replacement, jar_path)
    return jar_path
