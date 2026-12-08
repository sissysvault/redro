"""Report profile GLES identity on known redroid ANGLE builds."""

import hashlib
import struct
from typing import NamedTuple, Optional


_X86 = "5d810b98b21db4fcd30b9a12016dd37d10c65f754cfd463776f5144a384d8a19"
_X86_64 = "9b818f3c23bfb575e807ddd2139dfbfbcf0616ae5586db70f39c535f2cca131d"
_X86_ANDROID_14 = "ca1ef7760035e2590c3ed0d50e399bf7291b626594e591f1e18a0692ed95006d"
_X86_64_ANDROID_14 = "20d59d506243b7f99c3b94acc08b70ef7bccb7d76f768b8a2459e8cc3e1344be"
_STRING_OFFSET = 24
_INIT_PATCH_SIZE = 88


class _AngleLayout(NamedTuple):
    init: int
    renderer_field: int
    vendor_case: int
    epilogue: int
    vendor_load: bytes
    got_base: Optional[int] = None


_ANGLE_BUILDS = {
    _X86: _AngleLayout(0x4996C6, 0x2254, 0x4A252E, 0x4A25B5, b"\x8d\xb3", 0x75EA68),
    _X86_64: _AngleLayout(0x4F2502, 0x3498, 0x4F9A2E, 0x4F9ABD, b"\x48\x8d\x1d"),
    _X86_ANDROID_14: _AngleLayout(0x4A7E26, 0x2358, 0x4B1980, 0x4B1A09, b"\x8d\xb3", 0x796DC0),
    _X86_64_ANDROID_14: _AngleLayout(0x4ED0C0, 0x3628, 0x4F52AD, 0x4F5341, b"\x48\x8d\x05"),
}


def patch_angle_identity(data, renderer):
    """Return a patched ANGLE binary, or None for an unrecognized build or GPU."""
    if not renderer.isascii() or not renderer.isprintable():
        return None
    vendor = next((name for prefix, name in (
        ("mali-", "ARM"), ("immortalis-", "ARM"), ("adreno ", "Qualcomm"),
        ("xclipse ", "Samsung"), ("powervr ", "Imagination Technologies"),
    ) if renderer.lower().startswith(prefix)), None)
    if vendor is None:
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
    if layout.got_base is None:
        renderer_code = b"\x48\x8d\x05" + struct.pack("<i", _STRING_OFFSET - 7)
        renderer_code += b"\x48\x89\x87"
        vendor_base = layout.vendor_case + len(layout.vendor_load) + 4
    else:
        renderer_code = bytes.fromhex("e8 00 00 00 00 58 05") + struct.pack("<i", _STRING_OFFSET - 5)
        renderer_code += bytes.fromhex("8b 54 24 04 89 82")
        vendor_base = layout.got_base
    renderer_code += struct.pack("<I", layout.renderer_field) + b"\xc3"

    # Preserve the getString switch and epilogue. Replace only the vendor case.
    vendor_address = layout.init + _STRING_OFFSET + len(renderer_bytes)
    vendor_code = layout.vendor_load + struct.pack("<i", vendor_address - vendor_base)
    vendor_code += b"\xe9" + struct.pack("<i", layout.epilogue - layout.vendor_case - len(vendor_code) - 5)
    # These ELF text segments have a virtual address 0x1000 above their file offset.
    init = layout.init - 0x1000
    vendor_case = layout.vendor_case - 0x1000
    init_patch = renderer_code.ljust(_STRING_OFFSET, b"\x90") + strings
    patched = bytearray(data)
    patched[init:init + len(init_patch)] = init_patch
    patched[vendor_case:vendor_case + len(vendor_code)] = vendor_code
    return bytes(patched)
