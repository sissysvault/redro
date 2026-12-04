"""Profile-aware metadata patching for the AOSP example Sensors AIDL HAL."""


SENSOR_NAMES = {
    "accelerometer": b"Accel Sensor",
    "pressure": b"Pressure Sensor",
    "magnetometer": b"Magnetic Field Sensor",
    "light": b"Light Sensor",
    "proximity": b"Proximity Sensor",
    "gyroscope": b"Gyro Sensor",
    "ambient_temperature": b"Ambient Temp Sensor",
}
VENDOR_STRING = b"Vendor String"


def patch_sensor_metadata(data, profile):
    """Patch optional profile names/vendor in-place without changing ELF layout.

    The AOSP example HAL pools a single vendor string, so sensor_vendor applies
    to every sensor. Each entry in sensor_names can add a model name to that
    sensor's existing label, subject to the original string's byte capacity.
    """
    changes = []
    vendor = profile.get("sensor_vendor")
    if vendor:
        encoded = vendor.encode("ascii")
        if len(encoded) > len(VENDOR_STRING) or b"\0" in encoded:
            raise ValueError(f"sensor_vendor must be ASCII and at most {len(VENDOR_STRING)} bytes")
        if data.count(VENDOR_STRING) != 1:
            raise ValueError("unexpected sensor HAL vendor string layout")
        data = data.replace(VENDOR_STRING, encoded.ljust(len(VENDOR_STRING), b"\0"), 1)
        changes.append("vendor")

    names = profile.get("sensor_names") or {}
    unknown = set(names) - set(SENSOR_NAMES)
    if unknown:
        raise ValueError(f"unknown sensor_names keys: {sorted(unknown)}")
    for key, old in SENSOR_NAMES.items():
        name = names.get(key)
        if not name:
            continue
        encoded = name.encode("ascii")
        if len(encoded) > len(old) or b"\0" in encoded:
            raise ValueError(f"sensor_names.{key} must be ASCII and at most {len(old)} bytes")
        if data.count(old) != 1:
            raise ValueError(f"unexpected sensor HAL string layout for {key}")
        data = data.replace(old, encoded.ljust(len(old), b"\0"), 1)
        changes.append(key)
    return data, changes
