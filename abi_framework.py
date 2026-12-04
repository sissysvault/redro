"""Per-application ABI view patch for Android's framework.jar.

The system_server keeps the base image's real ABI arrays. ActivityThread applies
the profile arrays only after an app process has forked from zygote, so mutating
Build's arrays cannot change PackageManager's install ABI.
"""
import os
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path


BUILD_FIELDS = (
    "CPU_ABI",
    "CPU_ABI2",
    "SUPPORTED_ABIS",
    "SUPPORTED_32_BIT_ABIS",
    "SUPPORTED_64_BIT_ABIS",
)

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

    const-string v0, "os.arch"
    const-string v1, "aarch64"
    invoke-static {v0, v1}, Ljava/lang/System;->setProperty(Ljava/lang/String;Ljava/lang/String;)Ljava/lang/String;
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
    return subprocess.run(args, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def patch_framework_jar(jar_path, api=33):
    """Patch framework.jar for per-app ABI fields and Java's os.arch property."""
    jar_path = os.path.abspath(jar_path)
    with tempfile.TemporaryDirectory(prefix="redro-abi-framework-") as temp:
        root = os.path.abspath(temp)
        with zipfile.ZipFile(jar_path, "r") as source:
            infos = source.infolist()
            entries = {info.filename: source.read(info.filename) for info in infos}
        required = ("classes.dex", "classes2.dex")
        missing = [entry for entry in required if entry not in entries]
        if missing:
            raise RuntimeError(f"framework.jar is missing dex entries: {missing}")

        patched = {}
        for dex_name, class_name, patcher in (
            ("classes2.dex", "android/os/Build.smali", _patch_build_smali),
            ("classes.dex", "android/app/ActivityThread.smali", _patch_activity_thread_smali),
        ):
            dex_path = os.path.join(root, dex_name)
            smali_dir = os.path.join(root, dex_name + ".smali")
            output_dex = os.path.join(root, dex_name + ".patched.dex")
            with open(dex_path, "wb") as out:
                out.write(entries[dex_name])
            _run(["baksmali", "disassemble", "-a", str(api), dex_path, "-o", smali_dir])
            class_path = os.path.join(smali_dir, class_name)
            if not os.path.isfile(class_path):
                raise RuntimeError(f"{class_name} was not found in {dex_name}")
            patcher(Path(class_path))
            result = _run(["smali", "assemble", "-a", str(api), "-o", output_dex, smali_dir])
            if not os.path.isfile(output_dex):
                detail = result.stderr[-1500:].strip()
                raise RuntimeError("smali did not create the assembled DEX" + (f":\n{detail}" if detail else ""))
            with open(output_dex, "rb") as out:
                patched[dex_name] = out.read()

        replacement = jar_path + ".patched"
        with zipfile.ZipFile(replacement, "w") as target:
            for info in infos:
                upper = info.filename.upper()
                if upper.startswith("META-INF/") and upper.endswith((".SF", ".RSA", ".DSA", ".EC")):
                    continue
                target.writestr(info, patched.get(info.filename, entries[info.filename]))
        os.replace(replacement, jar_path)
    return jar_path
