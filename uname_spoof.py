"""App-scoped uname() patch for Android's x86/x86_64 bionic libc.

The injected libc trampoline calls the real uname syscall, then changes the
utsname.machine field (and, when given, release and version) for application
UIDs (>= 10000). Android services
keep the actual kernel architecture. The patched libc is bind-mounted over the
runtime APEX copy before zygote starts.
"""
import struct


PT_LOAD = 1
PT_NOTE = 4
PT_GNU_STACK = 0x6474E551
SHT_SYMTAB = 2
SHT_DYNSYM = 11
PAGE_SIZE = 0x1000
MACHINE = b"aarch64\0"


def _align(value, alignment):
    return (value + alignment - 1) & ~(alignment - 1)


def _parse_elf(data):
    if len(data) < 16 or data[:4] != b"\x7fELF" or data[5] != 1:
        raise ValueError("expected a little-endian ELF libc")
    elf_class = data[4]
    if elf_class == 2:
        eh = struct.Struct("<16sHHIQQQIHHHHHH")
        ph = struct.Struct("<IIQQQQQQ")
        sh = struct.Struct("<IIQQQQIIQQ")
        sym = struct.Struct("<IBBHQQ")
    elif elf_class == 1:
        eh = struct.Struct("<16sHHIIIIIHHHHHH")
        ph = struct.Struct("<IIIIIIII")
        sh = struct.Struct("<IIIIIIIIII")
        sym = struct.Struct("<IIIBBH")
    else:
        raise ValueError(f"unsupported ELF class: {elf_class}")

    header = eh.unpack_from(data)
    machine = header[2]
    if (elf_class, machine) not in ((2, 62), (1, 3), (2, 183)):
        raise ValueError(f"expected x86 or arm64 Android libc, got ELF class={elf_class}, machine={machine}")

    if elf_class == 2:
        phoff, shoff = header[5], header[6]
        phentsize, phnum, shentsize, shnum = header[9], header[10], header[11], header[12]
    else:
        phoff, shoff = header[5], header[6]
        phentsize, phnum, shentsize, shnum = header[9], header[10], header[11], header[12]
    if phentsize != ph.size or shentsize != sh.size:
        raise ValueError("unexpected ELF header table entry size")

    programs = []
    for i in range(phnum):
        off = phoff + i * phentsize
        programs.append((off, ph.unpack_from(data, off)))

    sections = []
    for i in range(shnum):
        off = shoff + i * shentsize
        sections.append(sh.unpack_from(data, off))

    symbols = {}
    for section in sections:
        section_type = section[1]
        if section_type not in (SHT_SYMTAB, SHT_DYNSYM):
            continue
        offset, size, link, entsize = section[4], section[5], section[6], section[9]
        if link >= len(sections) or entsize != sym.size:
            continue
        strings_section = sections[link]
        strings = data[strings_section[4]:strings_section[4] + strings_section[5]]
        for pos in range(offset, offset + size, entsize):
            row = sym.unpack_from(data, pos)
            if elf_class == 2:
                name_idx, _info, _other, _shndx, value, sym_size = row
            else:
                name_idx, value, sym_size, _info, _other, _shndx = row
            if not name_idx or name_idx >= len(strings):
                continue
            end = strings.find(b"\0", name_idx)
            if end < 0:
                continue
            name = strings[name_idx:end].decode("ascii", "ignore")
            if name in ("uname", "__set_errno_internal") and name not in symbols:
                symbols[name] = (value, sym_size)

    return elf_class, machine, eh, ph, phoff, phnum, programs, sections, symbols


def _rel32(code, instruction_start, displacement_offset, target):
    after = instruction_start + displacement_offset + 4
    delta = target - after
    if not -(1 << 31) <= delta < (1 << 31):
        raise ValueError("libc trampoline target is outside rel32 range")
    struct.pack_into("<i", code, instruction_start + displacement_offset, delta)


def _kernel_strings(release, version):
    """NUL-terminated release then version, each within a 65-byte utsname field."""
    fields = [value.encode("ascii") + b"\0" for value in (release, version)]
    if any(len(field) > 65 for field in fields):
        raise ValueError("kernel release/version is longer than a utsname field")
    return fields


EM_AARCH64 = 183

# Assembled AArch64 uname() reimplementation (see the .S in the commit message):
# save buf, raw uname(2), on -errno tail-call __set_errno_internal; else getuid(2),
# and for uid >= 10000 overwrite machine="aarch64" and copy the release/version
# strings (appended after the code) into the utsname fields. 132 bytes; three
# slots are fixed up below: the two movz w13,#len length loads (0x44, 0x5c) and the
# b to __set_errno_internal (0x7c). The adr to the strings is already self-relative.
_AARCH64_TEMPLATE = bytes.fromhex(
    "e90300aa081480d2010000d46003f8b7c81580d2010000d401e284d21f0001eb830200542a2c8cd2"
    "4a6eacf20acdc6f28a06e0f22f110491ea0100f94b0200102c0902910d0080526e1540388e150038"
    "ad050071a1ffff542c0d03910d0080526e1540388e150038ad050071a1ffff54000080d2c0035fd6"
    "e00300cb010000141f2003d5")
_A64_LEN_OFFSETS = (0x44, 0x5c)   # movz w13, #0  ->  movz w13, #len
_A64_ERRNO_BRANCH = 0x7c          # b Lset_errno  ->  b __set_errno_internal


def _aarch64_trampoline(address, errno_address, kernel):
    """AArch64 trampoline; kernel (release, version) is required for this arch."""
    if not kernel:
        raise ValueError("arm64 uname spoof needs the kernel release and version")
    release, version = kernel
    code = bytearray(_AARCH64_TEMPLATE)
    for offset, field in zip(_A64_LEN_OFFSETS, (release, version)):
        struct.pack_into("<I", code, offset, 0x5280000D | (len(field) << 5))
    delta = (errno_address - (address + _A64_ERRNO_BRANCH)) >> 2
    if not -(1 << 25) <= delta < (1 << 25):
        raise ValueError("arm64 __set_errno_internal is outside branch range")
    struct.pack_into("<I", code, _A64_ERRNO_BRANCH, 0x14000000 | (delta & 0x03FFFFFF))
    code.extend(release + version)   # at offset 132, where the self-relative adr points
    return code


def _x86_64_trampoline(address, errno_address, kernel=None):
    code = bytearray()
    labels = {}
    fixups = []

    def emit(value):
        code.extend(value)

    def branch(opcode, label):
        start = len(code)
        emit(opcode + b"\0\0\0\0")
        fixups.append((start, label))

    emit(b"\xb8\x3f\0\0\0\x0f\x05")                  # uname(2)
    emit(b"\x48\x3d\x01\xf0\xff\xff")                 # errno range check
    branch(b"\x0f\x83", "error")                          # jae error
    emit(b"\xb8\x66\0\0\0\x0f\x05")                  # getuid(2)
    emit(b"\x3d\x10\x27\0\0")                          # uid < 10000?
    branch(b"\x0f\x82", "return")                         # jb return
    emit(b"\x48\xbe" + struct.pack("<Q", int.from_bytes(MACHINE, "little")))
    emit(b"\x48\x89\xb7\x04\x01\0\0")                # [rdi + 260] = "aarch64\0"
    data_fixup = None
    if kernel:
        release, version = kernel
        emit(b"\x57")                                      # push rdi
        data_fixup = len(code)
        emit(b"\x48\x8d\x35\0\0\0\0")                  # lea rsi, [rip + strings]
        emit(b"\x48\x8d\xbf\x82\0\0\0")                # lea rdi, [rdi + 130] (release)
        emit(b"\xb9" + struct.pack("<I", len(release)) + b"\xf3\xa4")   # rep movsb
        emit(b"\x48\x8b\x3c\x24")                        # mov rdi, [rsp]
        emit(b"\x48\x8d\xbf\xc3\0\0\0")                # lea rdi, [rdi + 195] (version)
        emit(b"\xb9" + struct.pack("<I", len(version)) + b"\xf3\xa4")   # rsi already at version
        emit(b"\x5f")                                      # pop rdi
    labels["return"] = len(code)
    emit(b"\x31\xc0\xc3")                                # return 0
    labels["error"] = len(code)
    emit(b"\xf7\xd8\x89\xc7\xe8\0\0\0\0\xc3")       # errno helper
    _rel32(code, labels["error"] + 4, 1, errno_address - address)
    for start, label in fixups:
        _rel32(code, start, 2, labels[label])
    if kernel:
        _rel32(code, data_fixup, 3, len(code))
        code.extend(kernel[0] + kernel[1])
    return code


def _x86_trampoline(address, errno_address, kernel=None):
    code = bytearray()
    labels = {}
    fixups = []

    def emit(value):
        code.extend(value)

    def branch(opcode, label):
        start = len(code)
        emit(opcode + b"\0\0\0\0")
        fixups.append((start, label))

    emit(b"\x53\x8b\x5c\x24\x08")                      # save ebx; arg -> ebx
    emit(b"\xb8\x7a\0\0\0\xcd\x80")                  # uname(2)
    emit(b"\x3d\x01\xf0\xff\xff")                      # errno range check
    branch(b"\x0f\x83", "error")
    emit(b"\xb8\xc7\0\0\0\xcd\x80")                  # getuid32(2)
    emit(b"\x3d\x10\x27\0\0")                          # uid < 10000?
    branch(b"\x0f\x82", "return")
    emit(b"\xc7\x83\x04\x01\0\0\x61\x61\x72\x63") # [ebx+260] = "aarc"
    emit(b"\xc7\x83\x08\x01\0\0\x68\x36\x34\0")   # [ebx+264] = "h64\0"
    data_fixup = None
    if kernel:
        release, version = kernel
        emit(b"\x56\x57")                                  # push esi; push edi
        emit(b"\xe8\0\0\0\0")                            # call next (position-independent)
        data_fixup = len(code)
        emit(b"\x5e\x81\xc6\0\0\0\0")                  # pop esi; add esi, strings - here
        emit(b"\x8d\xbb\x82\0\0\0")                     # lea edi, [ebx + 130] (release)
        emit(b"\xb9" + struct.pack("<I", len(release)) + b"\xf3\xa4")   # rep movsb
        emit(b"\x8d\xbb\xc3\0\0\0")                     # lea edi, [ebx + 195] (version)
        emit(b"\xb9" + struct.pack("<I", len(version)) + b"\xf3\xa4")   # esi already at version
        emit(b"\x5f\x5e")                                  # pop edi; pop esi
    labels["return"] = len(code)
    emit(b"\x31\xc0\x5b\xc3")                           # return 0; restore ebx
    labels["error"] = len(code)
    emit(b"\xf7\xd8\x50\xe8\0\0\0\0\x83\xc4\x04\x5b\xc3")
    _rel32(code, labels["error"] + 3, 1, errno_address - address)
    for start, label in fixups:
        _rel32(code, start, 2, labels[label])
    if kernel:
        struct.pack_into("<i", code, data_fixup + 3, len(code) - data_fixup)
        code.extend(kernel[0] + kernel[1])
    return code


def patch_libc_bytes(data, release=None, version=None):
    """Return libc bytes whose uname() reports aarch64 only to app UIDs.

    With release and version, app UIDs also read those in place of the host
    kernel's (which names the host distribution and its x86_64 build)."""
    kernel = _kernel_strings(release, version) if release and version else None
    elf_class, machine, _eh, ph_struct, _phoff, _phnum, programs, _sections, symbols = _parse_elf(data)
    if "uname" not in symbols or "__set_errno_internal" not in symbols:
        raise ValueError("libc is missing uname or __set_errno_internal")
    uname_address, uname_size = symbols["uname"]
    errno_address, _ = symbols["__set_errno_internal"]
    stub_len = 4 if machine == EM_AARCH64 else 5
    if uname_size < stub_len:
        raise ValueError("libc uname symbol is too short for a trampoline")

    load_ends = []
    stack_header = None
    note_header = None
    for offset, program in programs:
        if elf_class == 2:
            p_type, _flags, _p_offset, p_vaddr, _paddr, _filesz, p_memsz, _align_value = program
        else:
            p_type, _p_offset, p_vaddr, _paddr, _filesz, p_memsz, _flags, _align_value = program
        if p_type == PT_LOAD:
            load_ends.append(p_vaddr + p_memsz)
        elif p_type == PT_GNU_STACK:
            stack_header = offset
        elif p_type == PT_NOTE:
            note_header = offset
    # Preserve the explicit non-executable-stack declaration. PT_NOTE remains
    # present in the section table; its program-header slot becomes our code load.
    segment_header = note_header if note_header is not None else stack_header
    if segment_header is None or not load_ends:
        raise ValueError("libc has no suitable program-header slot for the trampoline")

    file_offset = _align(len(data), PAGE_SIZE)
    code_address = _align(max(load_ends), PAGE_SIZE)
    if machine == EM_AARCH64:
        build = _aarch64_trampoline
    elif elf_class == 2:
        build = _x86_64_trampoline
    else:
        build = _x86_trampoline
    trampoline = build(code_address, errno_address, kernel)
    jump_limit = (1 << 27) if machine == EM_AARCH64 else (1 << 31)   # arm64 b: +-128 MiB
    if code_address <= uname_address or code_address - uname_address >= jump_limit:
        raise ValueError("libc trampoline is outside the uname jump range")

    patched = bytearray(data)
    patched.extend(b"\0" * (file_offset - len(patched)))
    patched.extend(trampoline)

    if machine == EM_AARCH64:
        # b code_address, then NOP-fill to the symbol's length (4-byte instructions).
        branch = 0x14000000 | (((code_address - uname_address) >> 2) & 0x03FFFFFF)
        stub = struct.pack("<I", branch) + b"\x1f\x20\x03\xd5" * ((uname_size - 4) // 4)
    else:
        rel = code_address - (uname_address + 5)
        stub = b"\xe9" + struct.pack("<i", rel) + b"\x90" * (uname_size - 5)
    if elf_class == 2:
        file_uname_offset = None
        for _off, program in programs:
            p_type, _flags, p_offset, p_vaddr, _paddr, p_filesz, _memsz, _align_value = program
            if p_type == PT_LOAD and p_vaddr <= uname_address < p_vaddr + p_filesz:
                file_uname_offset = p_offset + uname_address - p_vaddr
                break
        if file_uname_offset is None:
            raise ValueError("could not map uname symbol to libc file offset")
        patched[file_uname_offset:file_uname_offset + uname_size] = stub
        ph_values = (PT_LOAD, 5, file_offset, code_address, code_address, len(trampoline), len(trampoline), PAGE_SIZE)
    else:
        file_uname_offset = None
        for _off, program in programs:
            p_type, p_offset, p_vaddr, _paddr, p_filesz, _memsz, _flags, _align_value = program
            if p_type == PT_LOAD and p_vaddr <= uname_address < p_vaddr + p_filesz:
                file_uname_offset = p_offset + uname_address - p_vaddr
                break
        if file_uname_offset is None:
            raise ValueError("could not map uname symbol to libc file offset")
        patched[file_uname_offset:file_uname_offset + uname_size] = stub
        ph_values = (PT_LOAD, file_offset, code_address, code_address, len(trampoline), len(trampoline), 5, PAGE_SIZE)
    ph_struct.pack_into(patched, segment_header, *ph_values)
    return bytes(patched)


def patch_libc_file(path):
    with open(path, "rb") as source:
        patched = patch_libc_bytes(source.read())
    with open(path, "wb") as target:
        target.write(patched)
