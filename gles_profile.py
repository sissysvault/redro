"""Report profile GLES identity on known redroid ANGLE and SwiftShader builds."""

import hashlib
import re
import struct
from typing import NamedTuple, Optional


_X86 = "5d810b98b21db4fcd30b9a12016dd37d10c65f754cfd463776f5144a384d8a19"
_X86_64 = "9b818f3c23bfb575e807ddd2139dfbfbcf0616ae5586db70f39c535f2cca131d"
_X86_ANDROID_14 = "ca1ef7760035e2590c3ed0d50e399bf7291b626594e591f1e18a0692ed95006d"
_X86_64_ANDROID_14 = "20d59d506243b7f99c3b94acc08b70ef7bccb7d76f768b8a2459e8cc3e1344be"
_X86_ANDROID_15 = "e11cff918d661901b3c653d88702b37625f64e9ec4fcafbb0ab1f4d6b9ac5a66"
_X86_64_ANDROID_15 = "6450a7f7da9c91c1986bc4f82b719202bf3386f483a36e136e91a49c9b3f17ea"
_STRING_OFFSET = 24
_INIT_PATCH_SIZE = 88

# Skia (statically linked into libhwui and SurfaceFlinger's RenderEngine) classifies
# the GL driver from GL_VENDOR with an exact strcmp. For vendor "ARM", "Qualcomm" or
# "Imagination Technologies" it sets GrGLCaps::fPreferClientSideDynamicBuffers (guarded
# by angleBackend()==kUnknown, which our spoofed GL_RENDERER forces since it drops the
# "ANGLE (" prefix). ANGLE-on-SwiftShader mishandles client-side dynamic vertex/index
# arrays, so a spoofed Mali / Adreno / PowerVR vendor corrupts every HWUI frame
# (streaks, wedges, missing toolbars/search bar/clock). Samsung, Google, etc. fall to
# GrGLVendor::kOther and are fine. We keep the real GL_VENDOR for apps and only make
# Skia's own comparison literals unmatchable, so Skia stays on its generic path.
SKIA_FILES = ["system/lib64/libhwui.so", "system/lib/libhwui.so", "system/bin/surfaceflinger"]
# vendor literal -> neutralized (same length; last letter's case flipped so strcmp fails).
_SKIA_VENDORS = {b"ARM": b"ARm",                                   # not "gl_LastFragColorARM"
                 b"Qualcomm": b"QualcomM",
                 b"Imagination Technologies": b"Imagination TechnologieS"}


def neutralize_skia_vendors(data):
    """Make Skia's GL_VENDOR literals that trigger client-side buffers unmatchable.

    Returns (patched_bytes, [vendors_patched]). A vendor whose literal is absent is
    skipped; an ambiguous (multiple standalone) literal raises."""
    patched = bytearray(data)
    done = []
    for vendor, neutral in _SKIA_VENDORS.items():
        assert len(vendor) == len(neutral)
        pattern = re.compile(rb"(?<=\x00)" + re.escape(vendor) + rb"\x00")
        hits = [m.start() for m in pattern.finditer(bytes(patched))]
        if not hits:
            continue
        if len(hits) > 1:
            raise RuntimeError(f"expected one standalone {vendor!r} literal, found {len(hits)}")
        patched[hits[0]:hits[0] + len(vendor)] = neutral
        done.append(vendor.decode())
    return bytes(patched), done


class _AngleLayout(NamedTuple):
    init: int
    renderer_field: int
    vendor_case: int
    epilogue: Optional[int]
    vendor_load: bytes
    vendor_ebx: Optional[int] = None
    text_delta: int = 0x1000
    # getString's GL_VERSION and GL_SHADING_LANGUAGE_VERSION loads: (address, base)
    # where base is None for x86-64 RIP-relative addressing, else the EBX value there.
    version_load: Optional[tuple] = None
    glsl_load: Optional[tuple] = None


_ANGLE_BUILDS = {
    _X86: _AngleLayout(0x4996C6, 0x2254, 0x4A252E, 0x4A25B5, b"\x8d\xb3", 0x75EA68,
                       version_load=(0x4A2594, 0x75EA68), glsl_load=(0x4A25A4, 0x75EA68)),
    _X86_64: _AngleLayout(0x4F2502, 0x3498, 0x4F9A2E, 0x4F9ABD, b"\x48\x8d\x1d",
                          version_load=(0x4F9A83, None), glsl_load=(0x4F9A95, None)),
    _X86_ANDROID_14: _AngleLayout(0x4A7E26, 0x2358, 0x4B1980, 0x4B1A09, b"\x8d\xb3", 0x796DC0,
                                  version_load=(0x4B19DE, 0x796DC0), glsl_load=(0x4B19EE, 0x796DC0)),
    _X86_64_ANDROID_14: _AngleLayout(0x4ED0C0, 0x3628, 0x4F52AD, 0x4F5341, b"\x48\x8d\x05",
                                     version_load=(0x4F52FC, None), glsl_load=(0x4F530E, None)),
    # The x86 jump table leaves the case address in EBX; the GLSL compare branch
    # keeps the GOT there. The x86-64 case has no stack prologue and returns
    # directly after loading RAX.
    _X86_ANDROID_15: _AngleLayout(0x2EB920, 0x2A50, 0x2F7908, 0x2F797A, b"\x8d\x83", 0x2F7908,
                                  version_load=(0x2F795C, 0x2F795C), glsl_load=(0x2F7954, 0x5FEBB8)),
    _X86_64_ANDROID_15: _AngleLayout(0x346940, 0x3C78, 0x351395, None, b"\x48\x8d\x05", text_delta=0,
                                     version_load=(0x3513F7, None), glsl_load=(0x3513EF, None)),
}


def driver_version(renderer, es_version, seed, date):
    """A GL_VERSION in the format of the GPU family's stock driver, or None.

    es_version stays the version the renderer implements, so engines that parse
    it do not enable unsupported features. date is a datetime of the build."""
    name = renderer.lower()
    h = seed
    def hexs(n, shift):
        return f"{(h >> shift) % (16 ** n):0{n}x}"
    if name.startswith("adreno"):
        series = int(re.search(r"(\d)\d\d", renderer)[1]) if re.search(r"\d\d\d", renderer) else 7
        driver = {6: 615, 7: 744, 8: 819}.get(series, 744) + h % 40
        built = date.strftime("%m/%d/%y")
        return (f"OpenGL ES {es_version} V@0{driver}.{h % 90 + 1} (GIT@{hexs(7, 8)}, "
                f"Ic{hexs(10, 40)}, {int(date.timestamp()) - h % 4000000}) (Date:{built})")
    if name.startswith(("mali", "immortalis")):
        newer = re.search(r"G(7\d\d|6[1-9]\d)", renderer) is not None
        release = (44 if newer else 32) + h % 6
        return f"OpenGL ES {es_version} v1.r{release}p{h % 2}-01eac0.{hexs(32, 4)}"
    if name.startswith("powervr"):
        return f"OpenGL ES {es_version} build 1.{13 + h % 3}@{5000000 + h % 1000000}"
    if "xclipse" in name:
        return f"OpenGL ES {es_version} (ANGLE 2.1.{h % 900 + 100} git hash: {hexs(12, 16)})"
    return None


def _lea_for_load(data, address, text_delta, base, target):
    """Replace a 'mov reg, [base + disp32]' load with 'lea reg, <target>' of equal length."""
    offset = address - text_delta
    if base is None:   # x86-64: REX.W 8B /r disp32 -> REX.W 8D /r [rip + disp32]
        rex, opcode, modrm = data[offset:offset + 3]
        if opcode != 0x8B or rex & 0xF8 != 0x48 or modrm >> 6 != 2:
            return False
        register = ((rex >> 2) & 1) << 3 | (modrm >> 3) & 7
        code = bytes((0x48 | (register >> 3) << 2, 0x8D, 0x05 | (register & 7) << 3))
        data[offset:offset + 7] = code + struct.pack("<i", target - (address + 7))
    else:              # x86: 8B /r disp32 -> 8D /r [ebx + disp32]
        opcode, modrm = data[offset:offset + 2]
        if opcode != 0x8B or modrm >> 6 != 2:
            return False
        data[offset:offset + 6] = bytes((0x8D, 0x83 | (modrm & 0x38))) + struct.pack("<i", target - base)
    return True


def _gpu_vendor(renderer):
    if not renderer.isascii() or not renderer.isprintable():
        return None
    return next((name for prefix, name in (
        ("mali-", "ARM"), ("immortalis-", "ARM"), ("adreno ", "Qualcomm"),
        ("xclipse ", "Samsung"), ("powervr ", "Imagination Technologies"),
    ) if renderer.lower().startswith(prefix)), None)


class _SwiftShaderLayout(NamedTuple):
    # Displacement field offset and the address it is relative to, for the
    # vendor, renderer, version and shading-language version strings.
    sites: tuple
    # (file offset, size) of the four original strings; .rodata offsets equal addresses.
    regions: tuple


# Android 11 Redroid's legacy SwiftShader GLES. glGetString loads each string with
# one RIP-relative (x86-64) or GOT-relative (x86) lea; nothing else references them.
_SWIFTSHADER_BUILDS = {
    "85601cb74a3e59f265558a87daeaef6c0faded5f559e56d287c673e6a58e4a89": _SwiftShaderLayout(
        ((0x4c1f21, 0x4c2f25), (0x4c1f38, 0x4c2f3c), (0x4c1f5e, 0x4c2f62), (0x4c1f49, 0x4c2f4d)),
        ((0x2d4e4, 12), (0x4be4b, 19), (0x73ccc, 34), (0x61539, 43))),
    "1946ae245fbee6493f8e961fb5438dd2859cc7ddcd23c0bcc570212802a30e05": _SwiftShaderLayout(
        ((0x4717c9, 0x14e5878), (0x4717d3, 0x14e5878), (0x4717f8, 0x14e5878), (0x4717e2, 0x14e5878)),
        ((0x2e7d5, 12), (0x4d207, 19), (0x75139, 34), (0x6295d, 43))),
}
_PT_LOAD, _PT_NOTE, _PF_R, _PAGE = 1, 4, 4, 0x1000


def _append_readonly_segment(data, payload):
    """Map payload with a new read-only PT_LOAD that replaces the PT_NOTE header.

    The note is not used to load the library, and the original strings are too
    short for longer GPU names. Returns (patched bytes, payload address)."""
    is64 = data[4] == 2
    phoff, phentsize, phnum = ((struct.unpack_from("<Q", data, 0x20)[0], *struct.unpack_from("<HH", data, 0x36))
                               if is64 else (struct.unpack_from("<I", data, 0x1C)[0], *struct.unpack_from("<HH", data, 0x2A)))
    fmt = "<IIQQQQQQ" if is64 else "<IIIIIIII"
    headers = [list(struct.unpack_from(fmt, data, phoff + i * phentsize)) for i in range(phnum)]
    note = next((i for i, h in enumerate(headers) if h[0] == _PT_NOTE), None)
    if note is None:
        return None, None
    loads = [h for h in headers if h[0] == _PT_LOAD]
    end = max((h[3] + h[6]) if is64 else (h[2] + h[5]) for h in loads)
    vaddr = (end + _PAGE - 1) & ~(_PAGE - 1)
    offset = (len(data) + _PAGE - 1) & ~(_PAGE - 1)
    patched = bytearray(data) + bytes(offset - len(data)) + payload
    if is64:   # type, flags, offset, vaddr, paddr, filesz, memsz, align
        header = (_PT_LOAD, _PF_R, offset, vaddr, vaddr, len(payload), len(payload), _PAGE)
    else:      # type, offset, vaddr, paddr, filesz, memsz, flags, align
        header = (_PT_LOAD, offset, vaddr, vaddr, len(payload), len(payload), _PF_R, _PAGE)
    struct.pack_into(fmt, patched, phoff + note * phentsize, *header)
    return patched, vaddr


def patch_swiftshader_identity(data, renderer, vendor=None, version=None):
    """Return patched legacy SwiftShader GLES, or None for an unrecognized build or GPU.

    The version strings lose their SwiftShader suffix but keep ES 3.0, which is what
    the renderer implements."""
    vendor = vendor or _gpu_vendor(renderer)
    if not renderer.isascii() or not renderer.isprintable() or not (vendor or "").isascii():
        return None
    layout = _SWIFTSHADER_BUILDS.get(hashlib.sha256(data).hexdigest())
    if vendor is None or layout is None:
        return None
    version = version or "OpenGL ES 3.0"
    strings = [s.encode("ascii") + b"\0" for s in (vendor, renderer, version, "OpenGL ES GLSL ES 3.00")]
    patched, base_address = _append_readonly_segment(data, b"".join(strings))
    if patched is None:
        return None
    for offset, size in layout.regions:
        patched[offset:offset + size] = bytes(size)
    address = base_address
    for string, (field, base) in zip(strings, layout.sites):
        struct.pack_into("<i", patched, field, address - base)
        address += len(string)
    return bytes(patched)


def patch_angle_identity(data, renderer, vendor=None, version=None):
    """Return a patched ANGLE binary, or None for an unrecognized build or GPU."""
    vendor = vendor or _gpu_vendor(renderer)
    if vendor is None or not vendor.isascii() or not renderer.isascii() or not renderer.isprintable():
        return None
    renderer_bytes = renderer.encode("ascii") + b"\0"
    strings = renderer_bytes + vendor.encode("ascii") + b"\0"
    if len(strings) > _INIT_PATCH_SIZE - _STRING_OFFSET:
        return None

    layout = _ANGLE_BUILDS.get(hashlib.sha256(data).hexdigest())
    if layout is None:
        return None
    # Replace Context::initRendererString with a pointer store and use its old
    # prologue to hold both strings after the early return.
    if layout.vendor_ebx is None:
        renderer_code = b"\x48\x8d\x05" + struct.pack("<i", _STRING_OFFSET - 7)
        renderer_code += b"\x48\x89\x87"
        vendor_base = layout.vendor_case + len(layout.vendor_load) + 4
    else:
        renderer_code = bytes.fromhex("e8 00 00 00 00 58 05") + struct.pack("<i", _STRING_OFFSET - 5)
        renderer_code += bytes.fromhex("8b 54 24 04 89 82")
        vendor_base = layout.vendor_ebx
    renderer_code += struct.pack("<I", layout.renderer_field) + b"\xc3"

    # Preserve the getString switch and epilogue. Replace only the vendor case.
    vendor_address = layout.init + _STRING_OFFSET + len(renderer_bytes)
    vendor_code = layout.vendor_load + struct.pack("<i", vendor_address - vendor_base)
    if layout.epilogue is None:
        vendor_code += b"\xc3"
    else:
        jump = layout.epilogue - layout.vendor_case - len(vendor_code)
        if -128 <= jump - 2 <= 127:
            vendor_code += b"\xeb" + struct.pack("<b", jump - 2)
        else:
            vendor_code += b"\xe9" + struct.pack("<i", jump - 5)
    init = layout.init - layout.text_delta
    vendor_case = layout.vendor_case - layout.text_delta
    init_patch = renderer_code.ljust(_STRING_OFFSET, b"\x90") + strings
    patched = bytearray(data)
    patched[init:init + len(init_patch)] = init_patch
    patched[vendor_case:vendor_case + len(vendor_code)] = vendor_code
    if version and layout.version_load and layout.glsl_load:
        glsl = re.sub(r"^OpenGL ES (\d)\.(\d).*", r"OpenGL ES GLSL ES \1.\g<2>0", version)
        payload = version.encode("ascii") + b"\0" + glsl.encode("ascii") + b"\0"
        patched, address = _append_readonly_segment(bytes(patched), payload)
        if patched is None:
            return None
        targets = (address, address + len(version) + 1)
        for (load, base), target in zip((layout.version_load, layout.glsl_load), targets):
            if not _lea_for_load(patched, load, layout.text_delta, base, target):
                return None
    return bytes(patched)


def _sections(data):
    """{name: (address, offset, size)} from the ELF section headers."""
    is64 = data[4] == 2
    if is64:
        shoff = struct.unpack_from("<Q", data, 0x28)[0]
        shentsize, shnum, shstrndx = struct.unpack_from("<HHH", data, 0x3A)
        fmt, fields = "<IIQQQQ", (0, 3, 4, 5)
    else:
        shoff = struct.unpack_from("<I", data, 0x20)[0]
        shentsize, shnum, shstrndx = struct.unpack_from("<HHH", data, 0x2E)
        fmt, fields = "<IIIIII", (0, 3, 4, 5)
    headers = [struct.unpack_from(fmt, data, shoff + i * shentsize) for i in range(shnum)]
    names = headers[shstrndx]
    result = {}
    for h in headers:
        start = names[4] + h[fields[0]]
        result[data[start:data.index(b"\0", start)].decode()] = (h[fields[1]], h[fields[2]], h[fields[3]])
    return result


def _string_loads_uncached(data, literal):
    """(file offset of literal, [(displacement offset, base address)]) for instructions that
    load its address: x86-64 RIP-relative lea, or x86 lea reg, [ebx + disp] with EBX = GOT."""
    if not data.startswith(b"\x7fELF") or len(data) < 0x40:
        return None, []
    sections = _sections(data)
    offset = data.find(literal + b"\0")
    if offset < 0 or data.find(literal + b"\0", offset + 1) >= 0 or ".text" not in sections:
        return None, []
    address = next((va + offset - off for va, off, size in sections.values() if off <= offset < off + size and va), None)
    if address is None:
        return None, []
    text_va, text_off, text_size = sections[".text"]
    sites = []
    if data[4] == 2:
        for i in range(text_off, text_off + text_size - 7):
            if (data[i] & 0xFB) == 0x48 and data[i + 1] == 0x8D and (data[i + 2] & 0xC7) == 0x05:
                if text_va + (i - text_off) + 7 + struct.unpack_from("<i", data, i + 3)[0] == address:
                    sites.append((i + 3, text_va + (i - text_off) + 7))
    else:
        got = sections.get(".got.plt", (None,))[0]
        if got is None:
            return None, []
        for i in range(text_off, text_off + text_size - 6):
            if data[i] == 0x8D and (data[i + 1] & 0xC7) == 0x83:
                if (got + struct.unpack_from("<i", data, i + 2)[0]) & 0xFFFFFFFF == address:
                    sites.append((i + 2, got))
    return offset, sites


def redirect_string(data, old, new):
    """Point the single instruction that loads the literal old at a new string.

    The new string lives in an added read-only segment, so it may be longer than old.
    Returns None unless exactly one such load exists."""
    offset, sites = _string_loads(data, old)
    if len(sites) != 1:
        return None
    patched, target = _append_readonly_segment(data, new + b"\0")
    if patched is None:
        return None
    field, base = sites[0]
    struct.pack_into("<i", patched, field, target - base)
    patched[offset:offset + len(old)] = bytes(len(old))
    return bytes(patched)


def _string_loads(data, needle):
    """_string_loads_uncached, remembered on disk by content: it scans the whole
    library (~1 s for SwiftShader) and `run` asks the same question at every launch."""
    import hashlib, json, os
    key = hashlib.sha256(bytes(data) + b"\0" + needle).hexdigest()
    path = os.path.expanduser(f"~/.cache/redroid/string_loads/{key[:2]}/{key}.json")
    try:
        with open(path) as f:
            offset, sites = json.load(f)
        return offset, [tuple(x) if isinstance(x, list) else x for x in sites]
    except (OSError, ValueError):
        pass
    offset, sites = _string_loads_uncached(data, needle)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w") as f:
            json.dump([offset, sites], f)
        os.replace(path + ".tmp", path)
    except (OSError, TypeError):
        pass
    return offset, sites


def drop_backend_suffix(data):
    """SwiftShader formats deviceName as "%s (%s)", appending its compiler backend
    ("(LLVM 10.0.0)"). With a single use of that format, print the name alone."""
    offset, sites = _string_loads(data, b"%s (%s)")
    if len(sites) != 1:
        return None
    patched = bytearray(data)
    patched[offset:offset + 7] = b"%s" + bytes(5)
    return bytes(patched)
