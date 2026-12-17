"""Host-GPU mode: render on the host's GPU (Mesa) while reporting the profile's GPU.

One base image serves every profile: the base already ships Mesa (EGL/GLES, the
DRI drivers and the Vulkan drivers). `run --gpu host` writes, per container:

  vendor/lib{,64}/egl/libEGL_<egl>.so        Mesa's EGL, under the profile's name
  vendor/lib{,64}/egl/libGLES*_<egl>.so      gpu_host_gles.c: GL identity wrapper
  vendor/lib{,64}/hw/vulkan.<vk>.so          gpu_host_vk.c: Vulkan identity wrapper
                                             around the host's Mesa Vulkan driver
  vendor/lib{,64}/hw/gralloc.<hw>.so         minigbm (needed by Mesa), if hal-rename
  ro.hardware.egl / ro.hardware.vulkan       the profile GPU family's names

The wrappers are generic binaries; only their config block is patched per launch.
"""
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
GLES_SOURCE = os.path.join(HERE, "gpu_host_gles.c")
VK_SOURCE = os.path.join(HERE, "gpu_host_vk.c")
LOGSINK_SOURCE = os.path.join(HERE, "gpu_host_logsink.c")
GRALLOC_SOURCE = os.path.join(HERE, "gpu_host_gralloc.c")
LOGSINK_NAME = "libgsl.so"   # same length as "liblog.so"; Adreno phones ship a libgsl.so
CACHE = os.path.join(os.path.expanduser("~"), ".cache", "redroid", "gpu_host")

GLES_MAGIC = bytes.fromhex("8f1c5ae327904bd6610eb273c8159d44")
VK_MAGIC = bytes.fromhex("3ea702d96c51f4881be0952a7dc346b1")

# Mesa Vulkan driver per host kernel DRM driver (matches redroid's gpu_config.sh).
HOST_VK_HAL = {"i915": "intel", "xe": "intel", "amdgpu": "radeon", "radeon": "radeon",
               "nouveau": "nouveau", "virtio_gpu": "virtio", "msm_drm": "freedreno",
               "v3d": "broadcom", "vc4": "broadcom", "panfrost": "panfrost"}

# ro.hardware.egl / ro.hardware.vulkan as each GPU family's phones report them,
# and the Vulkan driver identity (VkDriverId, driverName).
FAMILIES = {
    "adreno": dict(egl="adreno", vk="adreno", driver_id=8,
                   driver_name="Qualcomm Technologies Inc. Adreno Vulkan Driver"),
    "mali": dict(egl="mali", vk="mali", driver_id=9, driver_name="ARM proprietary driver"),
    "powervr": dict(egl="powervr", vk="powervr", driver_id=7,
                    driver_name="PowerVR B-Series Vulkan Driver"),
    # Xclipse phones run GLES through ANGLE on Samsung's (AMD RDNA-based) Vulkan driver.
    "xclipse": dict(egl="samsung", vk="samsung", driver_id=21, driver_name="Samsung Xclipse Driver"),
}


def family(renderer):
    r = renderer.lower()
    if "adreno" in r: return "adreno"
    if "mali" in r or "immortalis" in r: return "mali"
    if "powervr" in r: return "powervr"
    if "xclipse" in r: return "xclipse"
    return None


# ---------------------------------------------------------------- build

def _stub(cc, arch_flag, out_dir, soname, symbols):
    src = os.path.join(out_dir, soname + ".c")
    with open(src, "w") as f:
        f.write("".join(f"void {s}(void){{}}\n" for s in symbols))
    out = os.path.join(out_dir, soname)
    subprocess.run([cc, arch_flag, "-shared", "-nostdlib", "-fPIC", f"-Wl,-soname,{soname}",
                    "-o", out, src], check=True, capture_output=True, text=True)


def build(source, name):
    """Compile a wrapper for x86_64 and x86 (cached by source); returns {64: path, 32: path}."""
    cc = shutil.which("gcc") or shutil.which("cc")
    if not cc:
        raise RuntimeError("--gpu host needs gcc or cc to build the GPU identity wrappers")
    key = hashlib.sha256(open(source, "rb").read()).hexdigest()[:16]
    os.makedirs(CACHE, exist_ok=True)
    outs = {}
    for bits, flag in ((64, "-m64"), (32, "-m32")):
        out = os.path.join(CACHE, f"{name}.{bits}.{key}.so")
        if not os.path.exists(out):
            with tempfile.TemporaryDirectory() as tmp:
                _stub(cc, flag, tmp, "libc.so", ["strlen", "strstr", "strcmp", "strncmp", "memcpy", "memset"])
                _stub(cc, flag, tmp, "libdl.so", ["dlopen", "dlsym"])
                r = subprocess.run([cc, flag, "-O2", "-Wall", "-shared", "-fPIC", "-nostdlib",
                                    "-fno-builtin", "-fno-stack-protector", "-fvisibility=hidden",
                                    "-Wl,--hash-style=both", "-Wl,-z,max-page-size=16384",
                                    "-Wl,-z,noexecstack", "-Wl,--no-undefined-version",
                                    "-o", out + ".tmp", source,
                                    f"-L{tmp}", "-lc", "-ldl"],
                                   capture_output=True, text=True)
                if r.returncode:
                    raise RuntimeError(f"{os.path.basename(source)} ({bits}-bit) did not build:\n"
                                       + r.stderr.strip()[-2000:])
                subprocess.run(["strip", "--strip-unneeded", out + ".tmp"], capture_output=True)
                os.replace(out + ".tmp", out)
        outs[bits] = out
    return outs


# ---------------------------------------------------------------- config patching

def _put(buf, off, size, value):
    raw = value.encode() if isinstance(value, str) else value
    if len(raw) >= size:
        raise ValueError(f"value too long ({len(raw)} >= {size}): {value!r}")
    buf[off:off + size] = raw + b"\x00" * (size - len(raw))


GLES_REFERENCE = os.path.join(HERE, "gles_reference.json")
# GL_ALIASED_LINE_WIDTH_RANGE then GL_ALIASED_POINT_SIZE_RANGE per driver family. The
# device reports do not record these; the values are the ones these drivers are known
# to report and are not taken from a report. Other families keep Mesa's.
LINE_POINT_RANGES = {"adreno": (1.0, 8.0, 1.0, 1023.0), "mali": (1.0, 1.0, 1.0, 1024.0)}
_LIMIT_SLOTS = 192
_EXTENSION_BYTES = 8192
# Counts whose lists the caller then reads (a mismatch overruns its buffer), 64-bit
# values, and sample-shading state that the reports file under limits.
_NOT_LIMITS = ("GL_NUM_", "GL_MAX_SERVER_WAIT_TIMEOUT", "GL_MAX_ELEMENT_INDEX", "GL_MIN_SAMPLE_SHADING_VALUE")


def gles_reference(renderer, path=GLES_REFERENCE):
    """The real GPU's limits and extension list: ({pname: value}, [extension]) or ({}, []).

    From opengles.gpuinfo.org device reports. A core-count variant without its own
    report ("Mali-G610 MC3") uses the base GPU's."""
    try:
        with open(path) as source:
            table = json.load(source)
    except OSError:
        return {}, []
    gpus = table["gpus"]
    entry = gpus.get(renderer) or gpus.get(re.sub(r"\s+MC\d+$", "", renderer))
    if not entry:
        return {}, []
    limits = {table["enums"][name]: value for name, value in entry["limits"].items()
              if not name.startswith(_NOT_LIMITS) and -2**31 <= value < 2**31}
    return limits, entry["extensions"]


def patch_gles(data, egl_lib, vendor, renderer, version_suffix, limits=None, extensions=None, ranges=None):
    b = bytearray(data)
    o = b.find(GLES_MAGIC)
    if o < 0 or b.find(GLES_MAGIC, o + 1) >= 0:
        raise RuntimeError("GLES wrapper config block not found exactly once")
    o += 16
    for size, value in ((48, egl_lib), (64, vendor), (96, renderer), (192, version_suffix)):
        _put(b, o, size, value)
        o += size
    o += 128                                  # the built-in list of host-only prefixes
    rows = sorted((limits or {}).items())[:_LIMIT_SLOTS]
    struct.pack_into("<I", b, o, len(rows))
    for index, (pname, value) in enumerate(rows):
        struct.pack_into("<Ii", b, o + 4 + 8 * index, pname, value)
    o += 4 + 8 * _LIMIT_SLOTS
    struct.pack_into("<4f", b, o, *(ranges or (0, 0, 0, 0)))
    o += 16
    _put(b, o, _EXTENSION_BYTES, " ".join(extensions or []))
    return bytes(b)


def patch_vk(data, real_hal, vendor_id, device_id, device_type, driver_version, driver_id,
             device_name, driver_name, driver_info):
    b = bytearray(data)
    o = b.find(VK_MAGIC)
    if o < 0 or b.find(VK_MAGIC, o + 1) >= 0:
        raise RuntimeError("Vulkan wrapper config block not found exactly once")
    o += 16
    _put(b, o, 48, real_hal); o += 48
    b[o:o + 20] = struct.pack("<5I", vendor_id, device_id, device_type, driver_version, driver_id); o += 20
    for value in (device_name, driver_name, driver_info):
        _put(b, o, 256, value)
        o += 256
    return bytes(b)


def repoint_needed(data, old, new):
    """Rename one DT_NEEDED entry in place (equal-length names only)."""
    if len(old) != len(new):
        raise ValueError("DT_NEEDED names must be the same length")
    b = bytearray(data)
    if b[:4] != b"\x7fELF":
        raise ValueError("not an ELF file")
    is64 = b[4] == 2
    if is64:
        shoff, = struct.unpack_from("<Q", b, 0x28); shentsize, shnum = struct.unpack_from("<HH", b, 0x3A)
    else:
        shoff, = struct.unpack_from("<I", b, 0x20); shentsize, shnum = struct.unpack_from("<HH", b, 0x2E)
    secs = []
    for i in range(shnum):
        o = shoff + i * shentsize
        if is64:
            _, typ, _, _, off, size, link, _, _, entsize = struct.unpack_from("<IIQQQQIIQQ", b, o)
        else:
            _, typ, _, _, off, size, link, _, _, entsize = struct.unpack_from("<IIIIIIIIII", b, o)
        secs.append((typ, off, size, link, entsize))
    hits = 0
    for typ, off, size, link, entsize in secs:
        if typ != 6:   # SHT_DYNAMIC
            continue
        strtab = secs[link][1]
        fmt, step = ("<qQ", 16) if is64 else ("<iI", 8)
        for o in range(off, off + size, step):
            tag, val = struct.unpack_from(fmt, b, o)
            if tag == 0: break
            if tag == 1:   # DT_NEEDED
                start = strtab + val
                if b[start:start + len(old) + 1] == old + b"\x00":
                    b[start:start + len(old)] = new
                    hits += 1
    if hits != 1:
        raise RuntimeError(f"expected one DT_NEEDED {old!r}, found {hits}")
    return bytes(b)


# redroid's gbm gralloc maps HAL formats above 0x2a (except YV12) to gbm fourcc 0 and
# has no bytes-per-pixel for them, so gralloc_gbm_bo_create ends in `stride / 0`.
# SurfaceFlinger probes YCBCR_P010 (0x36) at boot, so the allocator dies with SIGFPE
# once per boot (and the host's crash reporter shows it). Send that one branch to the
# function's own return-NULL stub: the allocation fails cleanly (NO_RESOURCES, the
# same answer the restarted allocator gives) and every format that works today is
# untouched. Formats <= 0x2a keep their table path, including fourcc-0 NV21 etc.
_YV12_CMP = re.compile(
    rb"(?:\x81\xfd|\x81\x7c\x24[\x00-\x7f])\x59\x56\x31\x32"  # cmp $YV12,%ebp | cmpl $YV12,d8(%esp)
    rb"\x75\x07"                                              # jne <fourcc = 0>
    rb"[\xb9\xbf]GR88")                                       # mov $GR88,%ecx|%edi
_RET_NULL = (b"\x45\x31\xff\xe9", b"\x31\xf6\xe9")            # xor %r15d,%r15d | xor %esi,%esi ; jmp


def patch_gralloc(data):
    """Return redroid's gralloc.gbm.so with unknown >0x2a formats failing instead of SIGFPE.
    Returns the input unchanged if it is not the expected binary (or already patched)."""
    m = list(_YV12_CMP.finditer(data))
    if len(m) != 1:
        return data
    jne = m[0].start() + len(m[0].group()) - 7          # offset of the 75 07
    nxt = jne + 2
    lo = max(0, nxt - 128)
    for stub in _RET_NULL:
        at = data.find(stub, lo, jne)
        while at != -1:
            # it must be where `test %eax,%eax ; je` sends a failed native_handle_create
            je = [t.start() for t in re.finditer(rb"\x85\xc0\x74", data[lo - 64:at])]
            if any(lo - 64 + j + 4 + data[lo - 64 + j + 3] == at for j in je):
                b = bytearray(data)
                b[jne + 1] = (at - nxt) & 0xff
                return bytes(b)
            at = data.find(stub, at + 1, jne)
    return data


# ---------------------------------------------------------------- host + profile

def host_drm_driver():
    """Kernel driver of the host's first render node (e.g. i915, amdgpu), or None."""
    base = "/sys/class/drm"
    try:
        nodes = sorted(n for n in os.listdir(base) if re.fullmatch(r"renderD\d+", n))
    except OSError:
        return None
    for n in nodes:
        link = os.path.join(base, n, "device", "driver")
        if os.path.islink(link):
            return os.path.basename(os.readlink(link))
    return None


def vk_version_from_gl(fam, gl_version):
    """VkPhysicalDeviceProperties.driverVersion consistent with the GL_VERSION string."""
    def mk(a, b, c): return (a << 22) | (b << 12) | c
    if fam == "adreno":
        m = re.search(r"V@0?(\d+)\.(\d+)", gl_version or "")
        if m: return mk(512, int(m[1]), int(m[2]))
    if fam == "mali":
        m = re.search(r"r(\d+)p(\d+)", gl_version or "")
        if m: return mk(int(m[1]), int(m[2]), 0)
    if fam == "powervr":
        m = re.search(r"build 1\.(\d+)@(\d+)", gl_version or "")
        if m: return mk(1, int(m[1]), int(m[2]) % 4096)
    if fam == "xclipse":
        m = re.search(r"ANGLE 2\.1\.(\d+)", gl_version or "")
        if m: return mk(2, 1, int(m[1]))
    return 0


def vk_driver_info(fam, gl_version, seed):
    """driverInfo in the family's format, derived from the same driver build as GL_VERSION."""
    v = gl_version or ""
    if fam == "adreno":
        m = re.search(r"V@(\S+) \(GIT@([0-9a-f]+), (\S+), (\d+)\) \(Date:([\d/]+)\)", v)
        if m:
            comp = f"E031.{40 + seed % 8}.{seed % 4:02d}.{(seed >> 4) % 30:02d}"
            return (f"Driver Build: {m[2]}, {m[3]}, {m[4]}\nDate: {m[5]}\n"
                    f"Compiler Version: {comp}\nDriver Branch: \n")
    if fam == "mali":
        m = re.search(r"(v1\.r\d+p\d+-\S+)", v)
        if m: return m[1]
    if fam == "powervr":
        m = re.search(r"build (\S+)", v)
        if m: return m[1]
    return ""


# ---------------------------------------------------------------- staging

def stage(ctx_stage, cp_bytes, hw, hal_rename, ident, seed):
    """Write the host-GPU files for one container.

    ctx_stage(path, data, mode) stages a file into the profile overlay;
    cp_bytes(path) -> (data, mode) reads one from the base image.
    ident: renderer, vendor, gl_version (full "OpenGL ES 3.2 …"), vk_ids (vendor, device)
    and vk_name. Returns (vendor props, log lines)."""
    fam = family(ident["renderer"])
    if fam is None:
        raise RuntimeError(f"--gpu host: no GPU family known for renderer {ident['renderer']!r}")
    f = FAMILIES[fam]
    drm = host_drm_driver()
    real_vk = HOST_VK_HAL.get(drm or "")
    if real_vk is None:
        raise RuntimeError(f"--gpu host: no Mesa Vulkan driver for host DRM driver {drm!r}")
    log = [f"host GPU driver {drm} -> Mesa vulkan.{real_vk}.so, reported as {ident['renderer']}"]

    gl_version = ident.get("gl_version") or ""
    m = re.match(r"OpenGL ES [\d.]+ (.+)", gl_version)
    suffix = m[1] if m else ""
    if not suffix:
        log.append(f"! no {fam} GL_VERSION format; GL_VERSION keeps Mesa's suffix")
    limits, extensions = gles_reference(ident["renderer"])
    if limits:
        log.append(f"GL limits ({len(limits)}) and extension list ({len(extensions)}) of a real {ident['renderer']}")
    else:
        log.append(f"! no reference report for {ident['renderer']}; GL limits and extensions stay the host GPU's")
    gles = build(GLES_SOURCE, "gpu_host_gles")
    vk = build(VK_SOURCE, "gpu_host_vk")
    sink = build(LOGSINK_SOURCE, "gpu_host_logsink")
    vendor_id, device_id = ident.get("vk_ids") or (0, 0)
    vk_version = vk_version_from_gl(fam, gl_version)
    info = vk_driver_info(fam, gl_version, seed)

    for bits, lib in ((64, "lib64"), (32, "lib")):
        egl, _ = cp_bytes(f"vendor/{lib}/egl/libEGL_mesa.so")
        if egl is None:
            if bits == 64:
                raise RuntimeError("--gpu host: the base image has no Mesa EGL (vendor/lib64/egl/libEGL_mesa.so)")
            continue
        ctx_stage(f"vendor/{lib}/egl/libEGL_{f['egl']}.so",
                  repoint_needed(egl, b"liblog.so", LOGSINK_NAME.encode()), 0o644)
        ctx_stage(f"vendor/{lib}/{LOGSINK_NAME}", open(sink[bits], "rb").read(), 0o644)
        wrapper = patch_gles(open(gles[bits], "rb").read(), f"libEGL_{f['egl']}.so",
                             ident.get("vendor") or "", ident["renderer"], suffix, limits, extensions,
                             LINE_POINT_RANGES.get(fam) if limits else None)
        for api in ("GLESv2", "GLESv1_CM"):
            ctx_stage(f"vendor/{lib}/egl/lib{api}_{f['egl']}.so", wrapper, 0o644)
        if cp_bytes(f"vendor/{lib}/hw/vulkan.{real_vk}.so")[0] is not None:
            vkw = patch_vk(open(vk[bits], "rb").read(), f"vulkan.{real_vk}.so", vendor_id, device_id,
                           1, vk_version, f["driver_id"], ident.get("vk_name") or ident["renderer"],
                           f["driver_name"], info)
            ctx_stage(f"vendor/{lib}/hw/vulkan.{f['vk']}.so", vkw, 0o644)
    stage_gralloc(ctx_stage, cp_bytes, hw if hal_rename else GRALLOC_NAME)
    log.append(f"+ vendor/lib{{,64}}/egl/lib{{EGL,GLESv2,GLESv1_CM}}_{f['egl']}.so (Mesa + GL identity)")
    log.append(f"+ vendor/lib{{,64}}/{LOGSINK_NAME} (keeps Mesa's EGL log lines out of app logcat)")
    log.append(f"+ vendor/lib{{,64}}/hw/vulkan.{f['vk']}.so (Mesa {real_vk} + Vulkan identity "
               f"{vendor_id:#x}:{device_id:#x})")
    log.append(f"+ vendor/lib{{,64}}/hw/gralloc.{hw if hal_rename else GRALLOC_NAME}.so "
               f"(gbm gralloc front: camera/YUV/BLOB formats, no allocator crash)")
    props = {"ro.hardware.egl": f["egl"], "ro.hardware.vulkan": f["vk"]}
    if not hal_rename:
        props["ro.hardware.gralloc"] = GRALLOC_NAME
    return props, log


GRALLOC_NAME = "minigbm"   # board gralloc name when --hal-rename is off


def stage_gralloc(ctx_stage, cp_bytes, name):
    """Stage gralloc.<name>.so (the format-mapping front, gpu_host_gralloc.c) over the
    base's gbm gralloc, which stays at gralloc.gbm.so (with patch_gralloc applied)."""
    front = build(GRALLOC_SOURCE, "gpu_host_gralloc")
    for bits, lib in ((64, "lib64"), (32, "lib")):
        gbm, _ = cp_bytes(f"vendor/{lib}/hw/gralloc.gbm.so")
        if gbm is None:
            continue
        ctx_stage(f"vendor/{lib}/hw/gralloc.gbm.so", patch_gralloc(gbm), 0o644)
        ctx_stage(f"vendor/{lib}/hw/gralloc.{name}.so", open(front[bits], "rb").read(), 0o644)


def available():
    """True if the host has a render node with a known Mesa driver."""
    return HOST_VK_HAL.get(host_drm_driver() or "") is not None
