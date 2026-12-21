"""Root-of-trust content for the software key-attestation leaf.

The image has no TEE, so the AOSP pure-software keymaster
(`libpuresoftkeymasterdevice.so`) mints every key-attestation leaf, and it
hardcodes the RootOfTrust it writes into the attestation extension:
`verified_boot_state = Unverified`, `device_locked = false`, and an all-zero
32-byte `verified_boot_key` and `verified_boot_hash`. A detector that reads the
signed RootOfTrust (it takes priority over the software-readable boot
properties) therefore reports the bootloader as unlocked and unverified, no
matter what `androidboot.*` says.

`SoftAttestationContext::GetVerifiedBootParams` and
`PureSoftKeymasterContext::GetVerifiedBootParams` set those fields with the same
byte pattern. Each is patched in place, length-preservingly:

  * the `verified_boot_state` immediate (2 -> 0, Verified),
  * the `device_locked` immediate (0 -> 1, true),
  * the `xor %edx,%edx` that zero-fills the 32-byte key/hash std::string
    (`31 d2` -> `b2 NN`, a `mov $NN,%dl`) so both are filled with a non-zero,
    seed-derived byte.

The matching `androidboot.vbmeta.digest` (NN repeated, 64 hex) is added to the
cmdline by the run command, so the attested hash equals the runtime vbmeta
digest -- a consistent Verified/locked root of trust. The embedded keys are not
touched, so the keymaster keeps signing. Only the RootOfTrust content changes;
the chain stays the synthetic self-signed AOSP-named one attest_cert re-issues,
so the trust root still reads AOSP and the security level still reads SOFTWARE
(both structural, unchanged). This clears the unlocked/unverified DANGER signals
of the bootloader card without touching the TEE card, which stays BROKEN purely
because the security level is software. See [[redro-duck-parity]].
"""

import hashlib

FILES = ("vendor/lib64/libpuresoftkeymasterdevice.so",
         "system/lib64/libpuresoftkeymasterdevice.so")

# mov dword [rip+d32], 2 ; mov byte [rip+d32], 0  -- the state and lock stores.
#   C7 05 <d32> 02 00 00 00   C6 05 <d32> 00
_PREFIX = b"\xc7\x05"
_STATE_IMM = b"\x02\x00\x00\x00"
_LOCK_STORE = b"\xc6\x05"
# How far past the match to look for the `xor %edx,%edx` that fills the buffer.
_XOR_WINDOW = (0x20, 0x80)
_XOR = b"\x31\xd2"


def fill_byte(seed):
    """The non-zero byte the key and hash are filled with (seed-derived)."""
    if not seed:
        return 0x7C
    return hashlib.sha256(("rot:" + str(seed)).encode()).digest()[0] | 1


def vbmeta_digest(seed):
    """The 64-hex androidboot.vbmeta.digest matching the filled hash."""
    return f"{fill_byte(seed):02x}" * 32


def _find_matches(data):
    """File offsets of each GetVerifiedBootParams RootOfTrust store pattern."""
    hits = []
    start = 0
    while True:
        i = data.find(_PREFIX, start)
        if i < 0:
            break
        start = i + 2
        # C7 05 <4 disp> 02 00 00 00  C6 05 <4 disp> 00
        if data[i + 6:i + 10] != _STATE_IMM:
            continue
        if data[i + 10:i + 12] != _LOCK_STORE:
            continue
        if data[i + 16] != 0x00:
            continue
        hits.append(i)
    return hits


def patch(data, seed=None):
    """Return library bytes whose minted RootOfTrust is Verified, locked and
    non-zero. Raises if the two expected sites are not found exactly."""
    hits = _find_matches(data)
    if len(hits) != 2:
        raise RuntimeError(f"expected 2 GetVerifiedBootParams sites, found {len(hits)}")
    out = bytearray(data)
    nn = fill_byte(seed)
    for h in hits:
        out[h + 6] = 0x00                      # verified_boot_state -> Verified
        out[h + 16] = 0x01                     # device_locked -> true
        xor = out.find(_XOR, h + _XOR_WINDOW[0], h + _XOR_WINDOW[1])
        if xor < 0:
            raise RuntimeError("key/hash zero-fill (xor %edx,%edx) not found near a site")
        out[xor:xor + 2] = bytes((0xB2, nn))   # mov $NN,%dl  (fill byte -> NN)
    return bytes(out)


def stage(cp_bytes, stage_file, cid, seed=None):
    """Patch each pure-software keymaster library whose RootOfTrust stores match.

    A library present but not matching the expected two GetVerifiedBootParams
    sites is skipped (not staged) rather than aborting the build: the patch is an
    enhancement, and a base without the exact layout simply keeps its original
    (unlocked) RootOfTrust. Returns the list of staged (patched) paths."""
    staged = []
    for path in FILES:
        data, mode = cp_bytes(cid, path)
        if data is None:
            continue
        try:
            patched = patch(data, seed)
        except RuntimeError:
            continue
        stage_file(path, patched, mode)
        staged.append(path)
    return staged
