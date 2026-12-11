"""Profile values that the patched framework reads at boot instead of baked constants.

One framework.jar then serves every profile. The values are system properties in
the root-only property area (see SYSTEM_ONLY_CONTEXT in redroid_identity.py), set
by an init file only root can read. Zygote runs as root: it loads them into hidden
static fields on android.os.Build before preloading, and every app process
inherits those fields when it forks. Apps can neither list the properties nor see
the fields, which carry the hidden-API blacklist flag.
"""

import hashlib
import re
import struct

BUILD = "Landroid/os/Build;"
ZYGOTE_INIT = "Lcom/android/internal/os/ZygoteInit;"
PREFIX = "ro.redro."
RC = "system/etc/init/zz_redro_profile.rc"
RC_MODE = 0o600

REFRESH_BITS = PREFIX + "display.refresh_bits"     # float bits of the active rate; 0 = real display
REFRESH_RATES = PREFIX + "display.rates"           # comma-separated float bits
DEADLINE_NS = PREFIX + "display.deadline_ns"
CAMERA_IDS = PREFIX + "camera.ids"
MEMORY_BYTES = PREFIX + "memory.bytes"
WIDEVINE_SALT = PREFIX + "widevine.salt"            # empty = Widevine identity off
WIDEVINE_DEVICE_ID = PREFIX + "widevine.deviceid"   # empty = derive from salt+serial
GAID = PREFIX + "gaid"                              # pinned advertising id (--identity)
WIDEVINE_SYSTEM_ID = PREFIX + "widevine.system_id"

# name -> (smali type, property, loader kind)
FIELDS = {
    "redroRefreshBits": ("I", REFRESH_BITS, "int"),
    "redroRefreshRates": ("[F", REFRESH_RATES, "float_bits_list"),
    "redroDeadlineNs": ("J", DEADLINE_NS, "long"),
    "redroCameraIds": ("[Ljava/lang/String;", CAMERA_IDS, "list"),
    "redroMemBytes": ("J", MEMORY_BYTES, "long"),
    "redroWidevineSalt": ("Ljava/lang/String;", WIDEVINE_SALT, "string"),
    "redroWidevineSystemId": ("Ljava/lang/String;", WIDEVINE_SYSTEM_ID, "string"),
    # --identity override: a pinned Widevine deviceUniqueId (hex); empty = compute
    # SHA-256(salt + ":" + serial) from the (possibly overridden) serial instead.
    "redroWidevineDeviceId": ("Ljava/lang/String;", WIDEVINE_DEVICE_ID, "string"),
    # network_profile: empty tel.numeric / wifi.ssid = that layer off
    "redroTelNumeric": ("Ljava/lang/String;", PREFIX + "tel.numeric", "string"),
    "redroTelName": ("Ljava/lang/String;", PREFIX + "tel.name", "string"),
    "redroTelCountry": ("Ljava/lang/String;", PREFIX + "tel.country", "string"),
    "redroTelNetType": ("I", PREFIX + "tel.net_type", "int"),
    "redroWifiSsid": ("Ljava/lang/String;", PREFIX + "wifi.ssid", "string"),
    "redroWifiBssid": ("Ljava/lang/String;", PREFIX + "wifi.bssid", "string"),
    "redroWifiMac": ("Ljava/lang/String;", PREFIX + "wifi.mac", "string"),
    "redroWifiRssi": ("I", PREFIX + "wifi.rssi", "int"),
    "redroWifiFreq": ("I", PREFIX + "wifi.freq", "int"),
    "redroWifiSpeed": ("I", PREFIX + "wifi.speed", "int"),
    "redroWifiStd": ("I", PREFIX + "wifi.std", "int"),
}


def field(name):
    return f"{BUILD}->{name}:{FIELDS[name][0]}"


def float_bits(rate):
    return int.from_bytes(struct.pack(">f", rate), "big")


def widevine_salt(profile):
    return hashlib.sha256(
        f"widevine-device:{profile.get('model', '')}:{profile.get('product', '')}".encode()
    ).hexdigest()[:16]


def widevine_system_id(profile):
    seed = int(hashlib.sha256(f"widevine-system-id:{profile.get('model', '')}".encode()).hexdigest(), 16)
    return str(4000 + seed % 16000)


def properties(*, refresh_hz=None, supported_refresh_hz=None, camera_ids=None,
               ram_mib=None, widevine_profile=None, network=None):
    """The hidden properties for one profile; omitted layers keep the real values."""
    props = {}
    if refresh_hz is not None:
        rates = supported_refresh_hz if supported_refresh_hz is not None else [refresh_hz]
        props[REFRESH_BITS] = str(float_bits(refresh_hz))
        props[REFRESH_RATES] = ",".join(str(float_bits(rate)) for rate in rates)
        # One frame, less SurfaceFlinger's usual 1 ms.
        props[DEADLINE_NS] = str(round(1e9 / refresh_hz) - 1_000_000)
    if camera_ids:
        props[CAMERA_IDS] = ",".join(camera_ids)
    if ram_mib is not None:
        props[MEMORY_BYTES] = str(ram_mib * 1024 ** 2)
    if widevine_profile is not None:
        props[WIDEVINE_SALT] = widevine_salt(widevine_profile)
        props[WIDEVINE_SYSTEM_ID] = widevine_system_id(widevine_profile)
    if network:
        props.update(network)    # network_profile.properties(); names may hold spaces
    for name, value in props.items():
        if not value or value != value.strip() or any(c in value for c in "\t\n\\\"'#$"):
            raise ValueError(f"{name} has an unsafe value: {value!r}")
    return props


def _quote(value):
    return f'"{value}"' if " " in value else value


def rc(props):
    """Init sets the properties itself; the file is readable by root only."""
    lines = "".join(f"    setprop {name} {_quote(value)}\n" for name, value in sorted(props.items()))
    return f"on early-init\n{lines}" if lines else ""


def _load(name):
    kind, prop = FIELDS[name][2], FIELDS[name][1]
    sp = "Landroid/os/SystemProperties;"
    if kind == "int":
        return f"""    const-string v0, "{prop}"
    const/4 v1, 0x0
    invoke-static {{v0, v1}}, {sp}->getInt(Ljava/lang/String;I)I
    move-result v0
    sput v0, {field(name)}
"""
    if kind == "long":
        return f"""    const-string v0, "{prop}"
    const-wide/16 v1, 0x0
    invoke-static {{v0, v1, v2}}, {sp}->getLong(Ljava/lang/String;J)J
    move-result-wide v0
    sput-wide v0, {field(name)}
"""
    if kind == "string":
        return f"""    const-string v0, "{prop}"
    invoke-static {{v0}}, {sp}->get(Ljava/lang/String;)Ljava/lang/String;
    move-result-object v0
    sput-object v0, {field(name)}
"""
    if kind == "list":
        return f"""    const-string v0, "{prop}"
    const-string v1, ","
    invoke-static {{v0, v1}}, {BUILD}->getStringList(Ljava/lang/String;Ljava/lang/String;)[Ljava/lang/String;
    move-result-object v0
    sput-object v0, {field(name)}
"""
    # Float bits keep the host's exact float32 values.
    return f"""    const-string v0, "{prop}"
    const-string v1, ","
    invoke-static {{v0, v1}}, {BUILD}->getStringList(Ljava/lang/String;Ljava/lang/String;)[Ljava/lang/String;
    move-result-object v0
    array-length v1, v0
    new-array v2, v1, [F
    const/4 v3, 0x0
    :{name}_next
    if-ge v3, v1, :{name}_done
    aget-object v4, v0, v3
    invoke-static {{v4}}, Ljava/lang/Integer;->parseInt(Ljava/lang/String;)I
    move-result v4
    invoke-static {{v4}}, Ljava/lang/Float;->intBitsToFloat(I)F
    move-result v4
    aput v4, v2, v3
    add-int/lit8 v3, v3, 0x1
    goto :{name}_next
    :{name}_done
    sput-object v2, {field(name)}
"""


def patch_build_smali(path):
    """Add the hidden profile fields and their loader to android.os.Build."""
    text = path.read_text()
    if "redroLoadProfile()V" in text:
        raise RuntimeError("Build already has the profile loader. Use an unpatched base image.")
    fields = "".join(f".field public static blacklist {name}:{kind}\n" for name, (kind, _, _) in FIELDS.items())
    loads = "\n".join(_load(name) for name in FIELDS)
    loader = f"""
.method public static blacklist redroLoadProfile()V
    .registers 5
{loads}
    return-void
.end method
"""
    path.write_text(text.rstrip() + "\n\n" + fields + loader)


def patch_zygote_init_smali(path):
    """Load the profile in zygote, before it preloads classes and forks."""
    text = path.read_text()
    if f"{BUILD}->redroLoadProfile()V" in text:
        raise RuntimeError("ZygoteInit already loads the profile. Use an unpatched base image.")
    match = re.search(r"(?m)^\.method[^\n]*\bmain\(\[Ljava/lang/String;\)V\s*$", text)
    if not match:
        raise RuntimeError("ZygoteInit.main(String[]) was not found in framework.jar")
    offset, annotation = match.end() + 1, False
    for line in text[offset:].splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith(".annotation"):
            annotation = True
        elif stripped == ".end annotation":
            annotation = False
        elif stripped and not annotation and not stripped.startswith((".", "#")):
            break
        offset += len(line)
    else:
        raise RuntimeError("ZygoteInit.main(String[]) has no executable body")
    path.write_text(text[:offset] + f"    invoke-static {{}}, {BUILD}->redroLoadProfile()V\n\n" + text[offset:])
