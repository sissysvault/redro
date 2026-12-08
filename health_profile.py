"""Apply profile capacity to the bundled Cuttlefish health HAL and sysfs."""

import struct


# HealthImpl reports a fixed 85% in both HealthInfo and getCapacity().
BATTERY_LEVEL = 85
DEFAULT_BATTERY_CAPACITY_MAH = 4_000
_FULL_CHARGE_UPDATE = bytes.fromhex("48 b8 20 00 00 00 00 09 3d 00 66 c7 06 01 01")
_CHARGE_COUNTER_UPDATE = bytes.fromhex("48 89 46 28 c7 46 30 e0 fd 1c 00 48 8d 35")
_CHARGE_COUNTER_PROPERTY = bytes.fromhex("53 48 89 fb c7 02 e0 fd 1c 00 e8")
_UPDATE_TAIL = bytes.fromhex("e9 98 c0 00 00 cc cc cc cc cc cc cc cc 53 48 89 fb")


def battery_capacity_mah(profile):
    capacity = profile.get("battery_mah")
    return DEFAULT_BATTERY_CAPACITY_MAH if capacity is None else capacity


def charge_values(capacity_mah):
    full_uah = capacity_mah * 1000
    remaining_uah = full_uah * BATTERY_LEVEL // 100
    return full_uah, remaining_uah


def patch_health_capacity(data, capacity_mah):
    """Update the charge fields while preserving the shipped ELF layout."""
    full_uah, remaining_uah = charge_values(capacity_mah)
    # The first store packs both the cycle count (32) and full charge. The
    # counter is stored separately in the update and property getter.
    full = struct.pack("<I", full_uah)
    counter = struct.pack("<I", remaining_uah)
    # At the tail jump, rdi points at the technology string (HealthInfo + 0x38).
    # Store design capacity at +0x98 before the jump, using the alignment padding
    # and adjusting the relative target to keep string assignment intact.
    design_store = bytes.fromhex("c7 47 60") + full
    tail_delta = struct.unpack_from("<i", _UPDATE_TAIL, 1)[0] - len(design_store)
    update_tail = design_store + b"\xe9" + struct.pack("<i", tail_delta) + _UPDATE_TAIL[12:]
    for name, signature, replacement in (
        ("HealthInfo full charge", _FULL_CHARGE_UPDATE, _FULL_CHARGE_UPDATE[:6] + full + _FULL_CHARGE_UPDATE[10:]),
        ("HealthInfo charge counter", _CHARGE_COUNTER_UPDATE,
         _CHARGE_COUNTER_UPDATE[:7] + counter + _CHARGE_COUNTER_UPDATE[11:]),
        ("BatteryManager charge counter", _CHARGE_COUNTER_PROPERTY,
         _CHARGE_COUNTER_PROPERTY[:6] + counter + _CHARGE_COUNTER_PROPERTY[10:]),
        ("HealthInfo design capacity", _UPDATE_TAIL, update_tail),
    ):
        if data.count(signature) != 1:
            raise ValueError(f"expected one {name} instruction in the bundled health HAL")
        data = data.replace(signature, replacement, 1)
    return data
