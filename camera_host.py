"""Host webcam as the profile's cameras (camera_hal/webcam_provider.cpp).

A small AIDL camera provider HAL (android.hardware.camera.provider@2,
instance internal/0) is built with the Android NDK and staged into the
container with --camera-spoof. While the host's V4L2 webcam is present
it reports the profile's camera IDs as phone cameras (back/front, phone
sensor orientation) and streams the webcam into them; without a webcam
it reports nothing and redro's CameraManager fallback keeps answering
with the profile's IDs, as before.

Build inputs are fetched once into ~/.cache/redroid and the binary is
cached by source hash:
  - Android NDK r27c and build-tools 34 (the Android 14 aidl compiler),
    from Google's repository;
  - the frozen Android 14 camera AIDL interfaces, camera_metadata headers
    and libjpeg-turbo headers, from AOSP (android14-release).
The device libraries it uses (libbinder_ndk, libnativewindow, libcamera_metadata,
libyuv, libjpeg) are linked through generated stubs; the image provides them.
"""
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.join(HERE, "camera_hal")
ROOT = os.path.expanduser("~/.cache/redroid")
TOOLCHAIN = os.path.join(ROOT, "toolchain")
AOSP = os.path.join(ROOT, "aosp")
CACHE = os.path.join(ROOT, "camera_hal")

NDK_URL = "https://dl.google.com/android/repository/android-ndk-r27c-linux.zip"
NDK_DIR = "android-ndk-r27c"
BT_URL = "https://dl.google.com/android/repository/build-tools_r34-linux.zip"
AOSP_TAG = "android14-release"
AOSP_REPOS = {
    "interfaces": ("platform/hardware/interfaces",
                   ["camera/provider/aidl", "camera/device/aidl", "camera/common/aidl",
                    "camera/metadata/aidl", "graphics/common/aidl", "common/aidl", "common/fmq/aidl"]),
    "media": ("platform/system/media", ["camera/include"]),
    "libjpeg-turbo": ("platform/external/libjpeg-turbo", None),
}
# frozen interface versions the Android 14 framework speaks
AIDL = {
    "camera/provider/aidl/aidl_api/android.hardware.camera.provider": 2,
    "camera/device/aidl/aidl_api/android.hardware.camera.device": 2,
    "camera/common/aidl/aidl_api/android.hardware.camera.common": 1,
    "camera/metadata/aidl/aidl_api/android.hardware.camera.metadata": 2,
    "graphics/common/aidl/aidl_api/android.hardware.graphics.common": 4,
    "common/aidl/aidl_api/android.hardware.common": 2,
    "common/fmq/aidl/aidl_api/android.hardware.common.fmq": 1,
}
STUB_LIBS = {   # device library -> how to recognise its symbols
    "libbinder_ndk.so": lambda s: s.startswith(("AIBinder", "AParcel", "AStatus", "ABinder", "AServiceManager")),
    "libnativewindow.so": lambda s: s.startswith(("AHardwareBuffer", "ANativeWindow")),
    "libcamera_metadata.so": lambda s: "camera_metadata" in s,
    "libyuv.so": lambda s: s in ("MJPGToI420", "YUY2ToI420", "I420Scale", "I420Rotate", "I420ToABGR"),
    "libjpeg.so": lambda s: s.startswith("jpeg_"),
}

SERVICE = "android.hardware.camera.provider-service_64"
INSTANCE = "internal/0"


def _fetch_zip(url, dest_dir, marker):
    if os.path.exists(os.path.join(dest_dir, marker)):
        return
    os.makedirs(dest_dir, exist_ok=True)
    print(f"    . fetching {url.rsplit('/', 1)[1]} (once)")
    with tempfile.NamedTemporaryFile(suffix=".zip", dir=dest_dir, delete=False) as tmp:
        with urllib.request.urlopen(url) as r:
            shutil.copyfileobj(r, tmp)
    try:
        with zipfile.ZipFile(tmp.name) as z:
            for info in z.infolist():
                out = z.extract(info, dest_dir)
                mode = info.external_attr >> 16
                if mode:
                    os.chmod(out, mode & 0o777)
    finally:
        os.unlink(tmp.name)


def _clone(name):
    repo, paths = AOSP_REPOS[name]
    dest = os.path.join(AOSP, name)
    if os.path.isdir(os.path.join(dest, ".git")):
        return dest
    os.makedirs(AOSP, exist_ok=True)
    print(f"    . fetching AOSP {repo} ({AOSP_TAG}, once)")
    url = f"https://android.googlesource.com/{repo}"
    if paths:
        subprocess.run(["git", "clone", "-q", "--depth", "1", "--filter=blob:none", "--sparse", "-b", AOSP_TAG,
                        url, dest], check=True)
        subprocess.run(["git", "-C", dest, "sparse-checkout", "set"] + paths, check=True)
    else:
        subprocess.run(["git", "clone", "-q", "--depth", "1", "--filter=blob:none", "--no-checkout", "-b",
                        AOSP_TAG, url, dest], check=True)
        subprocess.run(["git", "-C", dest, "checkout", "-q", AOSP_TAG, "--", "jpeglib.h", "jmorecfg.h",
                        "jconfig.h", "jerror.h"], check=True)
    return dest


def toolchain():
    _fetch_zip(NDK_URL, TOOLCHAIN, NDK_DIR)
    _fetch_zip(BT_URL, os.path.join(TOOLCHAIN, "bt34"), "android-14/aidl")
    for name in AOSP_REPOS:
        _clone(name)
    ndk = os.path.join(TOOLCHAIN, NDK_DIR, "toolchains/llvm/prebuilt/linux-x86_64/bin")
    return {
        "cxx": [os.path.join(ndk, "clang++"), "--target=x86_64-linux-android34"],
        "cc": [os.path.join(ndk, "clang"), "--target=x86_64-linux-android34"],
        "nm": os.path.join(ndk, "llvm-nm"),
        "strip": os.path.join(ndk, "llvm-strip"),
        "aidl": os.path.join(TOOLCHAIN, "bt34/android-14/aidl"),
    }


def _generate(tc):
    key = hashlib.sha256(repr(sorted(AIDL.items())).encode()).hexdigest()[:12]
    gen = os.path.join(CACHE, f"gen-{key}")
    if os.path.isdir(os.path.join(gen, "src")):
        return gen
    base = os.path.join(AOSP, "interfaces")
    inc = []
    for d, v in AIDL.items():
        inc += ["-I", os.path.join(base, d, str(v))]
    tmp = gen + ".tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    for d, v in AIDL.items():
        root = os.path.join(base, d, str(v))
        h = open(os.path.join(root, ".hash")).read().split()[-1]
        for dirpath, _, files in os.walk(root):
            for f in files:
                if f.endswith(".aidl"):
                    subprocess.run([tc["aidl"], "--lang=ndk", "--structured", "--stability=vintf",
                                    f"--version={v}", f"--hash={h}"] + inc +
                                   ["-o", os.path.join(tmp, "src"), "-h", os.path.join(tmp, "include"),
                                    os.path.join(dirpath, f)], check=True, capture_output=True)
    os.replace(tmp, gen)
    return gen


def build():
    """Build the provider binary (cached); returns its path."""
    srcs = [os.path.join(SRC_DIR, "webcam_provider.cpp")]
    for dirpath, _, files in os.walk(os.path.join(SRC_DIR, "include")):
        srcs += [os.path.join(dirpath, f) for f in sorted(files)]
    h = hashlib.sha256()
    for s in srcs:
        h.update(open(s, "rb").read())
    out = os.path.join(CACHE, f"{SERVICE}.{h.hexdigest()[:16]}")
    if os.path.exists(out):
        return out
    tc = toolchain()
    gen = _generate(tc)
    inc = ["-I", os.path.join(SRC_DIR, "include"), "-I", os.path.join(gen, "include"),
           "-I", os.path.join(AOSP, "media/camera/include"), "-I", os.path.join(AOSP, "libjpeg-turbo")]
    flags = ["-std=c++17", "-O2", "-fPIC", "-DBINDER_STABILITY_SUPPORT", "-D__ANDROID_VENDOR__",
             "-Wno-unused-parameter"]
    objdir = os.path.join(gen, "obj")
    os.makedirs(objdir, exist_ok=True)
    objs = []
    for dirpath, _, files in os.walk(os.path.join(gen, "src")):
        for f in sorted(files):
            if not f.endswith(".cpp"):
                continue
            src = os.path.join(dirpath, f)
            obj = os.path.join(objdir, os.path.relpath(src, gen).replace("/", "_") + ".o")
            if not os.path.exists(obj):
                subprocess.run(tc["cxx"] + flags + inc + ["-c", src, "-o", obj], check=True)
            objs.append(obj)
    with tempfile.TemporaryDirectory() as tmp:
        main = os.path.join(tmp, "main.o")
        r = subprocess.run(tc["cxx"] + flags + inc + ["-Wall", "-c", srcs[0], "-o", main],
                           capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError("webcam_provider.cpp did not build:\n" + r.stderr[-3000:])
        objs.append(main)
        _stubs(tc, objs, tmp)
        libs = [f"-l{n[3:-3]}" for n in STUB_LIBS] + ["-llog"]
        r = subprocess.run(tc["cxx"] + ["-o", out + ".tmp"] + objs + [f"-L{tmp}"] + libs +
                           ["-static-libstdc++", "-Wl,--no-undefined", "-Wl,-z,max-page-size=16384"],
                           capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError("camera provider did not link:\n" + r.stderr[-3000:])
    subprocess.run([tc["strip"], "--strip-unneeded", out + ".tmp"], check=True)
    os.replace(out + ".tmp", out)
    return out


def _stubs(tc, objs, tmp):
    """Write link stubs for the device libraries from the objects' undefined symbols."""
    undefined, defined = set(), set()
    for o in objs:
        for line in subprocess.run([tc["nm"], o], capture_output=True, text=True).stdout.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == "U":
                undefined.add(parts[1])
            elif len(parts) == 3 and parts[1] in "TtDdBbRrVvWw":
                defined.add(parts[2])
    need = {lib: sorted(s for s in undefined - defined if match(s)) for lib, match in STUB_LIBS.items()}
    for lib, syms in need.items():
        src = os.path.join(tmp, lib + ".c")
        with open(src, "w") as f:
            f.write("".join(f"void {s}(void) {{}}\n" for s in syms))
        subprocess.run(tc["cc"] + ["-shared", "-nostdlib", "-fPIC", f"-Wl,-soname,{lib}", "-o",
                                   os.path.join(tmp, lib), src], check=True)


def config(profile, camera_ids):
    """camera_info.cfg: first ID the main back camera, second the front one, the rest back.
    A profile may override per-ID values with "camera_specs": {id: {key: value}}."""
    specs = (profile or {}).get("camera_specs") or {}
    lines = []
    for i, cid in enumerate(camera_ids):
        front = i == 1
        d = {"facing": "front" if front else "back",
             "orientation": 270 if front else 90,
             "pixel_array": "3648x2736" if front else ("4000x3000" if i == 0 else "4000x3000"),
             "focal_length": 3.0 if front else (6.3 if i == 0 else 2.2),
             "aperture": 2.2 if front else (1.7 if i == 0 else 2.2),
             "physical_size": "5.8x4.3" if front else ("9.8x7.4" if i == 0 else "5.6x4.2"),
             "flash": 0 if front else 1}
        d.update(specs.get(cid, {}))
        lines += [f"camera.{cid}.{k}={v}" for k, v in d.items()]
    return "\n".join(lines) + "\n"


RC = f"""service vendor.camera-provider /vendor/bin/hw/{SERVICE}
    interface aidl android.hardware.camera.provider.ICameraProvider/{INSTANCE}
    class hal
    user root
    group audio camera input drmrpc system
    ioprio rt 4
    task_profiles CameraServiceCapacity MaxPerformance
"""
MANIFEST = f"""<manifest version="1.0" type="device">
    <hal format="aidl">
        <name>android.hardware.camera.provider</name>
        <version>2</version>
        <fqname>ICameraProvider/{INSTANCE}</fqname>
    </hal>
</manifest>
"""


def stage(ctx_stage, profile, camera_ids):
    """Stage the provider; returns log lines."""
    binary = build()
    ctx_stage(f"vendor/bin/hw/{SERVICE}", open(binary, "rb").read(), 0o755)
    ctx_stage(f"vendor/etc/init/{SERVICE}.rc", RC.encode(), 0o644)
    ctx_stage(f"vendor/etc/vintf/manifest/{SERVICE}.xml", MANIFEST.encode(), 0o644)
    ctx_stage("vendor/etc/camera/camera_info.cfg", config(profile, camera_ids).encode(), 0o644)
    return [f"+ vendor/bin/hw/{SERVICE} (webcam -> cameras {', '.join(camera_ids)} while a webcam is present)"]


def host_webcams():
    """Capture-capable V4L2 nodes on the host (informational)."""
    out = []
    for n in sorted(os.listdir("/dev")):
        if re.fullmatch(r"video\d+", n):
            try:
                cap = open(f"/sys/class/video4linux/{n}/device/../product").read().strip()
            except OSError:
                cap = ""
            out.append((f"/dev/{n}", cap))
    return out
