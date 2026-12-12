"""Per-instance identifiers derived deterministically from a single --seed.

Every identifier is an HKDF-SHA256 expansion of the seed under a distinct info
label, so:
  * one seed always reproduces the identical set (stable across an instance's
    reboots and across rebuilds), and
  * two different seeds share no identifier (each label's output is a full-width
    hash of the seed, and the space is far larger than the field).

The seed is the only input. Nothing here reads the profile or the host, so the
same seed yields the same identity on any machine.

Enforcement status (what actually reaches an app):
  * serialno       -> androidboot.serialno in cmd_run; also feeds the patched
                      MediaDrm deviceUniqueId = SHA-256(salt + ":" + serial),
                      so the Widevine device id is seed-stable through it.
  * ssaid_userkey  -> SettingsProvider's per-user SSAID key; when seeded before
                      first boot, every app's Settings.Secure.ANDROID_ID becomes
                      a deterministic function of (seed, package, signature).
  * mac_address    -> used only when a network profile assigns interfaces.
  * advertising_id / app_set_id / firebase_installation_id are owned by GMS or
    the app at runtime; the seed value is the one to program once such a profile
    exists. They are derived here so the single-seed contract already covers them.
"""

import hashlib
import hmac

_HASH = hashlib.sha256
_HLEN = _HASH().digest_size

# Distinct info labels: changing one never shifts another's output.
LABELS = (
    "serialno",
    "android_id",
    "ssaid_userkey",
    "advertising_id",
    "app_set_id",
    "firebase_installation_id",
    "mac_address",
)

_SERIAL_ALPHABET = "0123456789ACDEFGHJKLMNPRTUVWXY"   # matches gen_serial's set


def _hkdf(seed, info, length):
    """RFC 5869 HKDF-SHA256 with an all-zero salt; returns `length` bytes."""
    if not isinstance(seed, (bytes, bytearray)):
        seed = str(seed).encode()
    prk = hmac.new(b"\x00" * _HLEN, seed, _HASH).digest()
    okm, block, counter = b"", b"", 1
    info = info.encode() if isinstance(info, str) else info
    while len(okm) < length:
        block = hmac.new(prk, block + info + bytes([counter]), _HASH).digest()
        okm += block
        counter += 1
    return okm[:length]


def derive(seed, label, length):
    """`length` bytes for a caller-named label (labels must not repeat LABELS)."""
    return _hkdf(seed, label, length)


def _base36ish(data, alphabet, length):
    n = int.from_bytes(data, "big")
    out = ""
    for _ in range(length):
        out += alphabet[n % len(alphabet)]
        n //= len(alphabet)
    return out


def _uuid4(data):
    """Format 16 derived bytes as a version-4 UUID string (variant bits set)."""
    b = bytearray(_hkdf(data, "uuid", 16))
    b[6] = (b[6] & 0x0F) | 0x40
    b[8] = (b[8] & 0x3F) | 0x80
    h = b.hex()
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def serialno(seed):
    """12-char phone-style serial (same alphabet and length as gen_serial)."""
    return _base36ish(_hkdf(seed, "serialno", 16), _SERIAL_ALPHABET, 12)


def android_id(seed):
    """Legacy 64-bit Settings.Secure.ANDROID_ID as 16 lowercase hex digits."""
    return _hkdf(seed, "android_id", 8).hex()


def ssaid_userkey(seed):
    """32-byte per-user SSAID key (hex) that seeds every app's ANDROID_ID."""
    return _hkdf(seed, "ssaid_userkey", 32).hex()


def gaid_from_serial(serial):
    """Advertising ID as a function of the serial, so the on-device GMS-contract
    stub (which can read only ro.serialno, not the seed) computes the same UUID.
    Mirror this byte-for-byte in RedroAdIdService.java."""
    b = bytearray(hashlib.sha256(("advertising_id:" + serial).encode()).digest()[:16])
    b[6] = (b[6] & 0x0F) | 0x40
    b[8] = (b[8] & 0x3F) | 0x80
    h = b.hex()
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def advertising_id(seed):
    """Default Google Advertising ID (GAID): a UUID, routed through the serial so
    the guest (serial-only) and this (seed) agree. serial = serialno(seed)."""
    return gaid_from_serial(serialno(seed))


def app_set_id(seed):
    """App Set ID (scope=app) default, a UUID."""
    return _uuid4(_hkdf(seed, "app_set_id", 16))


def firebase_installation_id(seed):
    """Firebase installation ID (FID): 22 url-safe base64 chars, 'c'-'f' lead."""
    raw = bytearray(_hkdf(seed, "firebase_installation_id", 17))
    # A FID is 17 bytes; the top nibble of byte 0 is forced to 0b0111 so the
    # base64url text always begins with one of c, d, e, f, as Firebase emits.
    raw[0] = 0x70 | (raw[0] & 0x0F)
    import base64
    return base64.urlsafe_b64encode(bytes(raw)).decode().rstrip("=")[:22]


def mac_address(seed, iface="wlan0"):
    """Locally-administered unicast MAC for a named interface."""
    b = bytearray(_hkdf(seed, f"mac_address:{iface}", 6))
    b[0] = (b[0] & 0xFE) | 0x02         # unicast, locally administered
    return ":".join(f"{x:02x}" for x in b)


SSAID_PATH = "system/users/0/settings_ssaid.xml"   # under the guest's /data


def ssaid_xml(userkey):
    """A settings_ssaid.xml seeded with only the per-user key (hex string).

    SettingsProvider reads this 'userkey' before generating any package's SSAID
    and appends the package rows itself on first access, so seeding the key is
    enough to make every Settings.Secure.ANDROID_ID a function of (key, package,
    signature). Pass Identity.ssaid_userkey() (a pinned override or the seed value).
    """
    return (
        "<?xml version='1.0' encoding='utf-8' standalone='yes' ?>\n"
        "<settings version=\"1\">\n"
        f"  <setting id=\"1\" name=\"userkey\" value=\"{userkey}\" "
        "package=\"android\" defaultValue=\"\" defaultSysSet=\"false\" />\n"
        "</settings>\n"
    )


import re as _re

# --identity fields and how each is validated. Any omitted field falls back to
# the seed derivation, so an identity file may pin only the values that matter.
_IDENTITY_VALIDATORS = {
    "serialno": (r"[0-9A-Za-z]{1,32}", "1-32 alphanumeric chars"),
    "android_id": (r"[0-9a-fA-F]{16}", "16 hex digits"),
    "ssaid_userkey": (r"([0-9a-fA-F]{2})+", "an even number of hex digits"),
    "gaid": (r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", "a UUID"),
    "mac_wlan0": (r"[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}", "aa:bb:cc:dd:ee:ff"),
    "mac_eth0": (r"[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}", "aa:bb:cc:dd:ee:ff"),
    "widevine_device_id": (r"[0-9a-fA-F]{64}", "32 bytes (64 hex digits)"),
}


def load_identity(path):
    """Parse an --identity JSON file into a validated {field: value} override map.

    Unknown keys and badly-formatted values are rejected; omitted fields are left
    out so the caller falls back to seed derivation for them."""
    import json
    with open(path) as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("--identity file must be a JSON object")
    out = {}
    for key, value in data.items():
        if key not in _IDENTITY_VALIDATORS:
            raise ValueError(f"--identity: unknown field {key!r} "
                             f"(allowed: {', '.join(sorted(_IDENTITY_VALIDATORS))})")
        if value in (None, ""):
            continue
        pattern, shape = _IDENTITY_VALIDATORS[key]
        if not isinstance(value, str) or not _re.fullmatch(pattern, value):
            raise ValueError(f"--identity: {key} must be {shape}, got {value!r}")
        out[key] = value.lower() if key != "serialno" else value
    return out


class Identity:
    """Resolves each per-instance identifier: an --identity override when present,
    otherwise the deterministic --seed derivation. One object serves a whole run."""

    def __init__(self, seed, overrides=None):
        self.seed = seed
        self._o = overrides or {}

    def active(self):
        """True when any identifier is pinned here (a seed or any override)."""
        return bool(self.seed or self._o)

    def pinned(self, field):
        """The exact override for `field` if the identity file set it, else None."""
        return self._o.get(field)

    # Each getter returns the pinned override, else the seed derivation, else None
    # (no seed and no override -> leave the profile/device default in place).
    def serialno(self):
        return self._o.get("serialno") or (serialno(self.seed) if self.seed else None)

    def android_id(self):
        return self._o.get("android_id") or (android_id(self.seed) if self.seed else None)

    def ssaid_userkey(self):
        return self._o.get("ssaid_userkey") or (ssaid_userkey(self.seed) if self.seed else None)

    def mac_address(self, iface):
        return self._o.get(f"mac_{iface}") or (mac_address(self.seed, iface) if self.seed else None)

    def gaid(self):
        # Decoupled from the serial when pinned; else the serial-derived default
        # the on-device stub reproduces. None only when neither is available.
        if self._o.get("gaid"):
            return self._o["gaid"]
        serial = self.serialno()
        return gaid_from_serial(serial) if serial else None

    def widevine_device_id(self):
        # Only a pinned value; otherwise None => the device computes
        # SHA-256(salt + ":" + serial) from the (possibly overridden) serial itself.
        return self._o.get("widevine_device_id")


def identifiers(seed, *, interfaces=()):
    """The whole seed-derived identity as a flat dict (for the audit gate)."""
    ids = {
        "serialno": serialno(seed),
        "android_id": android_id(seed),
        "ssaid_userkey": ssaid_userkey(seed),
        "advertising_id": advertising_id(seed),
        "app_set_id": app_set_id(seed),
        "firebase_installation_id": firebase_installation_id(seed),
    }
    for iface in interfaces:
        ids[f"mac_address:{iface}"] = mac_address(seed, iface)
    return ids
