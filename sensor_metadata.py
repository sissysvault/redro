"""Profile-aware metadata and sample patching for the AOSP example sensors HAL."""

import lzma
import math
import struct


SENSOR_SPECS = {
    "accelerometer": ("Accel Sensor", "AccelSensor", "vec3", (0.02, -0.01, 9.8)),
    "pressure": ("Pressure Sensor", "PressureSensor", "scalar", (1013.25,)),
    "magnetometer": ("Magnetic Field Sensor", "MagnetometerSensor", "vec3", (21.0, 4.0, 40.0)),
    "light": ("Light Sensor", "LightSensor", "scalar", (80.0,)),
    "proximity": ("Proximity Sensor", "ProximitySensor", "scalar", (2.5,)),
    "gyroscope": ("Gyro Sensor", "GyroSensor", "vec3", (0.001, -0.001, 0.0005)),
    "ambient_temperature": ("Ambient Temp Sensor", "AmbientTempSensor", "scalar", (25.0,)),
    "relative_humidity": ("Relative Humidity Sensor", "RelativeHumiditySensor", "scalar", (45.0,)),
    "hinge_angle": ("Hinge Angle Sensor", "HingeAngleSensor", "scalar", (180.0,)),
}
VENDOR_STRING = b"Vendor String"
PT_LOAD = 1
PT_NOTE = 4
PF_R_X = 5
ELF64_PHDR = struct.Struct("<IIQQQQQQ")
ELF64_SHDR = struct.Struct("<IIQQQQIIQQ")
ELF64_SYM = struct.Struct("<IBBHQQ")


def _align(value, alignment):
    return (value + alignment - 1) & ~(alignment - 1)


def _check_elf64_x86(data):
    if len(data) < 64 or data[:4] != b"\x7fELF":
        raise ValueError("sensor HAL is not an ELF binary")
    if data[4:6] != b"\x02\x01":
        raise ValueError("sensor HAL must be little-endian ELF64")
    if struct.unpack_from("<H", data, 18)[0] != 62:
        raise ValueError("sensor HAL must target x86_64")


def _program_headers(data):
    phoff = struct.unpack_from("<Q", data, 32)[0]
    phentsize, phnum = struct.unpack_from("<HH", data, 54)
    if phentsize != ELF64_PHDR.size or phoff + phentsize * phnum > len(data):
        raise ValueError("unexpected sensor HAL program-header table")
    headers = []
    for index in range(phnum):
        values = ELF64_PHDR.unpack_from(data, phoff + index * phentsize)
        headers.append({
            "index": index,
            "type": values[0],
            "flags": values[1],
            "offset": values[2],
            "vaddr": values[3],
            "paddr": values[4],
            "filesz": values[5],
            "memsz": values[6],
            "align": values[7],
        })
    return phoff, phentsize, headers


def _va_to_offset(segments, address, size=1):
    for segment in segments:
        if segment["type"] != PT_LOAD:
            continue
        start = segment["vaddr"]
        end = start + segment["filesz"]
        if start <= address and address + size <= end:
            return segment["offset"] + address - start
    raise ValueError(f"sensor HAL address 0x{address:x} is not file-backed")


def _offset_to_va(segments, offset):
    for segment in segments:
        if segment["type"] != PT_LOAD:
            continue
        start = segment["offset"]
        end = start + segment["filesz"]
        if start <= offset < end:
            return segment["vaddr"] + offset - start
    raise ValueError(f"sensor HAL file offset 0x{offset:x} is not loadable")


def _section_headers(data):
    shoff = struct.unpack_from("<Q", data, 40)[0]
    shentsize, shnum, shstrndx = struct.unpack_from("<HHH", data, 58)
    if shentsize != ELF64_SHDR.size or not shnum or shoff + shentsize * shnum > len(data):
        raise ValueError("unexpected sensor HAL section-header table")
    sections = [ELF64_SHDR.unpack_from(data, shoff + i * shentsize) for i in range(shnum)]
    if shstrndx >= len(sections):
        raise ValueError("invalid sensor HAL section-name table")
    name_header = sections[shstrndx]
    names = data[name_header[4]:name_header[4] + name_header[5]]
    return sections, names


def _cstring(table, offset):
    if offset >= len(table):
        return ""
    end = table.find(b"\0", offset)
    if end < 0:
        return ""
    return table[offset:end].decode("ascii", "replace")


def _embedded_symbols(data):
    """Read function symbols from the stripped ELF's compressed .gnu_debugdata."""
    sections, section_names = _section_headers(data)
    debug_header = None
    for section in sections:
        if _cstring(section_names, section[0]) == ".gnu_debugdata":
            debug_header = section
            break
    if debug_header is None:
        raise ValueError("sensor HAL has no .gnu_debugdata symbol map")
    mini = lzma.decompress(data[debug_header[4]:debug_header[4] + debug_header[5]])
    _check_elf64_x86(mini)
    mini_sections, mini_names = _section_headers(mini)
    symbols = []
    for section in mini_sections:
        if section[1] != 2:  # SHT_SYMTAB
            continue
        if section[6] >= len(mini_sections):
            raise ValueError("invalid embedded symbol string table")
        strings_header = mini_sections[section[6]]
        strings = mini[strings_header[4]:strings_header[4] + strings_header[5]]
        entry_size = section[9] or ELF64_SYM.size
        if entry_size != ELF64_SYM.size or section[4] + section[5] > len(mini):
            raise ValueError("unexpected embedded symbol-table layout")
        for offset in range(section[4], section[4] + section[5], entry_size):
            name_index, info, _, _, value, size = ELF64_SYM.unpack_from(mini, offset)
            name = _cstring(strings, name_index)
            if name and (info & 0x0F) == 2:  # STT_FUNC
                symbols.append((name, value, size))
    if not symbols:
        raise ValueError("sensor HAL embedded symbol table is empty")
    return symbols


def _one_symbol(symbols, predicate, description):
    matches = [item for item in symbols if predicate(item[0])]
    unique = {(item[1], item[2]): item for item in matches}
    if len(unique) != 1:
        raise ValueError(f"expected one embedded {description} symbol, found {len(unique)}")
    return next(iter(unique.values()))


def _find_rip_lea_sites(data, segments, target_address):
    sites = []
    for segment in segments:
        if segment["type"] != PT_LOAD or not (segment["flags"] & 1):
            continue
        first = segment["offset"]
        last = first + segment["filesz"] - 7
        for offset in range(first, last + 1):
            if data[offset:offset + 3] != b"\x48\x8d\x35":
                continue
            instruction_va = _offset_to_va(segments, offset)
            displacement = struct.unpack_from("<i", data, offset + 3)[0]
            if instruction_va + 7 + displacement == target_address:
                sites.append((instruction_va, offset))
    return sorted(sites)


def _profile_metadata(profile, key):
    entries = profile.get("sensor_metadata") or {}
    if not isinstance(entries, dict):
        raise ValueError("sensor_metadata must be an object")
    unknown = set(entries) - set(SENSOR_SPECS)
    if unknown:
        raise ValueError(f"unknown sensor_metadata keys: {sorted(unknown)}")
    entry = entries.get(key) or {}
    if not isinstance(entry, dict):
        raise ValueError(f"sensor_metadata.{key} must be an object")
    default_name, _, _, default_values = SENSOR_SPECS[key]
    name = entry.get("name", default_name)
    vendor = entry.get("vendor", "Vendor String")
    values = entry.get("values", default_values)
    if not isinstance(name, str) or not isinstance(vendor, str):
        raise ValueError(f"sensor_metadata.{key} name/vendor must be strings")
    if not name or not vendor or "\0" in name or "\0" in vendor:
        raise ValueError(f"sensor_metadata.{key} name/vendor must be nonempty and contain no NUL")
    for label, value in (("name", name), ("vendor", vendor)):
        try:
            value.encode("ascii")
        except UnicodeEncodeError as error:
            raise ValueError(f"sensor_metadata.{key}.{label} must be ASCII") from error
    if not isinstance(values, (tuple, list)):
        raise ValueError(f"sensor_metadata.{key}.values must be an array")
    _, _, kind, _ = SENSOR_SPECS[key]
    expected = 3 if kind == "vec3" else 1
    if len(values) != expected:
        raise ValueError(f"sensor_metadata.{key}.values must contain {expected} value(s)")
    parsed_values = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"sensor_metadata.{key}.values must be finite numbers")
        parsed_values.append(float(value))

    variation = entry.get("variation_bits")
    if variation is None:
        variation = [23, 23, 16] if kind == "vec3" else (23 if key in {"light", "proximity"} else 16)
    if isinstance(variation, int):
        variations = [variation] * expected
    elif isinstance(variation, list) and len(variation) == expected:
        variations = variation
    else:
        raise ValueError(f"sensor_metadata.{key}.variation_bits must be an integer or {expected}-item array")
    if any(isinstance(bits, bool) or not isinstance(bits, int) or bits < 8 or bits > 23 for bits in variations):
        raise ValueError(f"sensor_metadata.{key}.variation_bits must be between 8 and 23")
    return name, vendor, parsed_values, variations


def _emit_varying_float(value, variation_bits, payload_offset):
    raw = struct.unpack("<I", struct.pack("<f", value))[0]
    exponent = raw & 0x7F800000
    if exponent in (0, 0x7F800000):
        raise ValueError("sensor sample values must be finite, normalized float32 values")
    variation_mask = (1 << variation_bits) - 1
    stable_bits = raw & ~variation_mask
    return (
        b"\x0f\x31"  # rdtsc: use a changing hardware clock value as sample noise
        + b"\x25" + struct.pack("<I", variation_mask)  # and eax, variation_mask
        + b"\x0d" + struct.pack("<I", stable_bits)  # or eax, stable float bits
        + b"\x89\x46" + bytes((payload_offset,))  # mov [rsi+offset], eax
    )


def _emit_sample_stub(key, values, variations):
    _, _, kind, _ = SENSOR_SPECS[key]
    if kind == "vec3":
        code = bytearray(b"\xc6\x06\x00")  # EventPayload tag: vec3
        for index, (value, bits) in enumerate(zip(values, variations)):
            code.extend(_emit_varying_float(value, bits, 8 + index * 4))
        code.extend(b"\xc6\x46\x14\x03")  # SensorStatus::ACCURACY_HIGH
    else:
        code = bytearray(b"\xc6\x06\x04")  # EventPayload tag: scalar
        code.extend(_emit_varying_float(values[0], variations[0], 8))
    code.append(0xC3)  # ret
    return bytes(code)


def _patch_disabled_sensors(data, segments, symbols, disabled):
    if not isinstance(disabled, list):
        raise ValueError("sensors_disabled must be an array")
    unknown = set(disabled) - set(SENSOR_SPECS)
    if unknown:
        raise ValueError(f"unknown sensors_disabled entries: {sorted(unknown)}")
    if not disabled:
        return []
    ctor = _one_symbol(symbols, lambda name: "7SensorsC2Ev" in name, "Sensors constructor")
    changed = []
    for key in disabled:
        _, class_name, _, _ = SENSOR_SPECS[key]
        add_sensor = _one_symbol(
            symbols,
            lambda name: "Sensors9AddSensor" in name and class_name in name,
            f"AddSensor<{class_name}>",
        )
        start, size = ctor[1], ctor[2]
        offset = _va_to_offset(segments, start, size)
        body = data[offset:offset + size]
        calls = []
        for index in range(max(0, size - 4)):
            opcode = body[index]
            if opcode not in (0xE8, 0xE9):
                continue
            target = start + index + 5 + struct.unpack_from("<i", body, index + 1)[0]
            if target == add_sensor[1]:
                if opcode == 0xE9 and index + 5 != size:
                    raise ValueError(f"unexpected nonterminal sensor registration jump for {key}")
                calls.append((offset + index, opcode))
        if len(calls) != 1:
            raise ValueError(f"could not uniquely locate {key} sensor registration")
        call_offset, opcode = calls[0]
        if opcode == 0xE9:
            # The last constructor registration is a tail jump; its prologue
            # has already restored callee-saved registers, so return instead.
            data[call_offset:call_offset + 5] = b"\xc3\x90\x90\x90\x90"
        else:
            data[call_offset:call_offset + 5] = b"\x90" * 5
        changed.append(f"disabled {key}")
    return changed


def patch_sensor_metadata(data, profile):
    """Patch per-sensor strings, remove absent sensors, and vary live samples.

    The target is the stripped x86_64 AOSP example sensors AIDL HAL shipped in
    ``assets/sensors``. Its .gnu_debugdata symbols and known ELF layout are used
    to fail closed if an incompatible HAL is supplied.
    """
    data = bytearray(data)
    _check_elf64_x86(data)
    phoff, phentsize, segments = _program_headers(data)
    symbols = _embedded_symbols(data)
    disabled_changes = _patch_disabled_sensors(
        data, segments, symbols, profile.get("sensors_disabled", []))

    old_addresses = {}
    for key, (old_name, _, _, _) in SENSOR_SPECS.items():
        encoded = old_name.encode("ascii")
        if data.count(encoded) != 1:
            raise ValueError(f"unexpected sensor HAL string layout for {key}")
        old_addresses[key] = _offset_to_va(segments, data.find(encoded))
    if data.count(VENDOR_STRING) != 1:
        raise ValueError("unexpected sensor HAL vendor string layout")
    vendor_address = _offset_to_va(segments, data.find(VENDOR_STRING))

    name_sites = {}
    for key, address in old_addresses.items():
        sites = _find_rip_lea_sites(data, segments, address)
        if len(sites) != 1:
            raise ValueError(f"unexpected sensor HAL reference count for {key}: {len(sites)}")
        name_sites[key] = sites[0]
    vendor_sites = _find_rip_lea_sites(data, segments, vendor_address)
    if len(vendor_sites) != len(SENSOR_SPECS):
        raise ValueError(f"unexpected shared sensor vendor reference count: {len(vendor_sites)}")
    # In this AOSP build each constructor initializes its name then vendor.
    ordered_names = sorted(name_sites.items(), key=lambda item: item[1][0])
    if len(ordered_names) != len(vendor_sites):
        raise ValueError("sensor HAL name/vendor constructor counts differ")
    paired_vendor_sites = dict((key, site) for (key, _), site in zip(ordered_names, vendor_sites))

    payload = bytearray()
    string_addresses = {}

    def add_string(value):
        encoded = value.encode("ascii") + b"\0"
        if encoded not in string_addresses:
            string_addresses[encoded] = len(payload)
            payload.extend(encoded)
        return string_addresses[encoded]

    metadata = {}
    for key in SENSOR_SPECS:
        metadata[key] = _profile_metadata(profile, key)
        name, vendor, _, _ = metadata[key]
        add_string(name)
        add_string(vendor)
    code_offset = _align(len(payload), 16)
    payload.extend(b"\0" * (code_offset - len(payload)))
    stub_offsets = {}
    for key in SENSOR_SPECS:
        _, _, values, variations = metadata[key]
        stub_offsets[key] = len(payload)
        payload.extend(_emit_sample_stub(key, values, variations))
        payload.extend(b"\0" * (_align(len(payload), 16) - len(payload)))

    load_segments = [segment for segment in segments if segment["type"] == PT_LOAD]
    load_va = _align(max(segment["vaddr"] + segment["memsz"] for segment in load_segments), 0x1000)
    load_offset = _align(len(data), 0x1000)
    if load_offset & 0xFFF != load_va & 0xFFF:
        raise ValueError("new sensor HAL segment alignment mismatch")

    for key, entry in metadata.items():
        name, vendor, _, _ = entry
        name_offset = string_addresses[name.encode("ascii") + b"\0"]
        vendor_offset = string_addresses[vendor.encode("ascii") + b"\0"]
        for site, target_offset in ((name_sites[key], name_offset), (paired_vendor_sites[key], vendor_offset)):
            instruction_va, instruction_offset = site
            displacement = load_va + target_offset - (instruction_va + 7)
            if not -(1 << 31) <= displacement < (1 << 31):
                raise ValueError("sensor metadata is outside RIP-relative range")
            struct.pack_into("<i", data, instruction_offset + 3, displacement)

    for key, (_, _, _, _) in SENSOR_SPECS.items():
        method = _one_symbol(
            symbols,
            lambda name, cls=SENSOR_SPECS[key][1]: cls in name and "16readEventPayload" in name,
            f"{key} readEventPayload",
        )
        if method[2] < 5:
            raise ValueError(f"{key} sample callback is too short to redirect")
        method_offset = _va_to_offset(segments, method[1], method[2])
        stub_va = load_va + stub_offsets[key]
        displacement = stub_va - (method[1] + 5)
        if not -(1 << 31) <= displacement < (1 << 31):
            raise ValueError(f"{key} sample callback is outside branch range")
        data[method_offset] = 0xE9
        struct.pack_into("<i", data, method_offset + 1, displacement)
        data[method_offset + 5:method_offset + method[2]] = b"\x90" * (method[2] - 5)

    note = next((segment for segment in segments if segment["type"] == PT_NOTE), None)
    if note is None:
        raise ValueError("sensor HAL has no spare PT_NOTE header for the metadata segment")
    data.extend(b"\0" * (load_offset - len(data)))
    data.extend(payload)
    new_phdr = ELF64_PHDR.pack(
        PT_LOAD, PF_R_X, load_offset, load_va, load_va, len(payload), len(payload), 0x1000)
    phdr_offset = phoff + note["index"] * phentsize
    data[phdr_offset:phdr_offset + phentsize] = new_phdr

    changes = [f"{key}={entry[0]} / {entry[1]}" for key, entry in metadata.items()]
    changes.extend(disabled_changes)
    changes.append("time-varying samples enabled for 9 callbacks")
    return bytes(data), changes
