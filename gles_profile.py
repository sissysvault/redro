"""Report profile GLES identity on known redroid ANGLE builds."""

import hashlib
import struct


_X86 = "5d810b98b21db4fcd30b9a12016dd37d10c65f754cfd463776f5144a384d8a19"
_X86_64 = "9b818f3c23bfb575e807ddd2139dfbfbcf0616ae5586db70f39c535f2cca131d"
_STRING_OFFSET = 24
_INIT_PATCH_SIZE = 88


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

    # These two builds use the same layout strategy. Replace
    # Context::initRendererString with a store of an immutable string.
    # Its old prologue holds both strings, after the new early return.
    # Within Context::getString, only the GL_VENDOR case changes.
    # It now loads the new vendor pointer before taking the original epilogue.
    digest = hashlib.sha256(data).hexdigest()
    if digest == _X86_64:
        init, vendor_case, epilogue = 0x4F2502, 0x4F9A2E, 0x4F9ABD
        renderer_code = b"\x48\x8d\x05" + struct.pack("<i", _STRING_OFFSET - 7)
        renderer_code += bytes.fromhex("48 89 87 98 34 00 00 c3")
        vendor_address = init + _STRING_OFFSET + len(renderer_bytes)
        vendor_code = b"\x48\x8d\x1d" + struct.pack("<i", vendor_address - (vendor_case + 7))
    elif digest == _X86:
        init, vendor_case, epilogue = 0x4996C6, 0x4A252E, 0x4A25B5
        renderer_code = b"\xe8\x00\x00\x00\x00\x58\x05" + struct.pack("<i", _STRING_OFFSET - 5)
        renderer_code += bytes.fromhex("8b 54 24 04 89 82 54 22 00 00 c3")
        got_base = 0x75EA68
        vendor_address = init + _STRING_OFFSET + len(renderer_bytes)
        vendor_code = b"\x8d\xb3" + struct.pack("<i", vendor_address - got_base)
    else:
        return None

    vendor_code += b"\xe9" + struct.pack("<i", epilogue - vendor_case - len(vendor_code) - 5)
    # Both ELF text segments have a virtual address 0x1000 above their file offset.
    init -= 0x1000
    vendor_case -= 0x1000
    init_patch = renderer_code.ljust(_STRING_OFFSET, b"\x90") + strings
    patched = bytearray(data)
    patched[init:init + len(init_patch)] = init_patch
    patched[vendor_case:vendor_case + len(vendor_code)] = vendor_code
    return bytes(patched)
