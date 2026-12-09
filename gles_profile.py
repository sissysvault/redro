"""Report profile GLES identity on known redroid ANGLE and SwiftShader builds."""

import hashlib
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


class _AngleLayout(NamedTuple):
    init: int
    renderer_field: int
    vendor_case: int
    epilogue: Optional[int]
    vendor_load: bytes
    vendor_ebx: Optional[int] = None
    text_delta: int = 0x1000


_ANGLE_BUILDS = {
    _X86: _AngleLayout(0x4996C6, 0x2254, 0x4A252E, 0x4A25B5, b"\x8d\xb3", 0x75EA68),
    _X86_64: _AngleLayout(0x4F2502, 0x3498, 0x4F9A2E, 0x4F9ABD, b"\x48\x8d\x1d"),
    _X86_ANDROID_14: _AngleLayout(0x4A7E26, 0x2358, 0x4B1980, 0x4B1A09, b"\x8d\xb3", 0x796DC0),
    _X86_64_ANDROID_14: _AngleLayout(0x4ED0C0, 0x3628, 0x4F52AD, 0x4F5341, b"\x48\x8d\x05"),
    # The x86 jump table leaves the case address in EBX. The x86-64 case
    # has no stack prologue and returns directly after loading RAX.
    _X86_ANDROID_15: _AngleLayout(0x2EB920, 0x2A50, 0x2F7908, 0x2F797A, b"\x8d\x83", 0x2F7908),
    _X86_64_ANDROID_15: _AngleLayout(0x346940, 0x3C78, 0x351395, None, b"\x48\x8d\x05", text_delta=0),
}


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


def patch_swiftshader_identity(data, renderer, vendor=None):
    """Return patched legacy SwiftShader GLES, or None for an unrecognized build or GPU.

    The version strings lose their SwiftShader suffix but keep ES 3.0, which is what
    the renderer implements."""
    vendor = vendor or _gpu_vendor(renderer)
    if not renderer.isascii() or not renderer.isprintable() or not (vendor or "").isascii():
        return None
    layout = _SWIFTSHADER_BUILDS.get(hashlib.sha256(data).hexdigest())
    if vendor is None or layout is None:
        return None
    strings = [s.encode("ascii") + b"\0" for s in (vendor, renderer, "OpenGL ES 3.0", "OpenGL ES GLSL ES 3.00")]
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


def patch_angle_identity(data, renderer, vendor=None):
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
    return bytes(patched)
