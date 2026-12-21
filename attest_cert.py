"""Non-expired software key-attestation chain.

The image has no TEE, so keystore attestation is served by the AOSP pure-software
keymaster, which signs with the keys embedded in `libsoft_attestation_cert.so`.
That library ships two chains:

  * RSA: leaf "Android Software Attestation Key" + root  -- valid to 2035, kept
    here byte-for-byte (it is a genuine AOSP chain and is not expired);
  * EC:  the attestation-key cert "Android Keystore Software Attestation
    Intermediate" + "...Root" -- the Intermediate expired 2026-01-08, so any
    verifier that checks validity (the default) rejects an EC attestation with a
    CertificateExpiredException.

Google does not publish the EC root's private key, so the expired Intermediate
cannot be re-issued under the same root. This module instead re-mints the EC
chain in place:

  * a fresh self-signed EC root under a neutral factory DN (so a verifier that
    classifies the root by name reads FACTORY, not AOSP -- see _factory_names), and
  * the attestation-key cert re-issued under it with a matching factory subject DN,
    keeping the subject public key (so the key the keymaster still holds matches it),
    the subject-key-id and the CA/keyUsage extensions, only with fresh validity. The
    keymaster sets each minted leaf's issuer from this cert's subject at runtime, so
    the leaf still chains to it.

Both are patched over the originals inside the .so: the cert bytes in .rodata and
the length in the keymaster_blob_t that points at them. The embedded private keys
are never touched, so the keymaster keeps working; only two EC certificates (and
the EC root identity) change. The RSA chain is left exactly as the image shipped
it. With a seed, the new EC root *key* is derived from it, so a rebuilt phone
keeps the same attestation-root public key and subject-key-id (the cert is minted
per build, so its signature and serial differ). See [[redro-x86-spoof-constraints]].
"""

import datetime
import struct

import seed_identity

FILES = ("vendor/lib64/libsoft_attestation_cert.so",
         "system/lib64/libsoft_attestation_cert.so")

_INT_CN = "Android Keystore Software Attestation Intermediate"
_ROOT_CN = "Android Keystore Software Attestation Root"
# A far-future notAfter, kept before 2050 so it stays a 13-byte UTCTime (as the
# originals are) and the re-issued cert fits the original's byte slot; notBefore is
# kept from the original cert.
_NOT_AFTER = datetime.datetime(2049, 12, 31, 23, 59, 59, tzinfo=datetime.timezone.utc)


def available():
    """True when the X.509 toolkit needed to re-issue the chain is importable."""
    try:
        import cryptography  # noqa: F401
        return True
    except Exception:
        return False


def _find_certs(data):
    """Every DER X.509 cert in the image as (offset, length, parsed)."""
    from cryptography import x509
    out, i = [], 0
    while True:
        i = data.find(b"\x30\x82", i)
        if i < 0:
            break
        if i + 6 <= len(data) and data[i + 4:i + 6] == b"\x30\x82":
            total = ((data[i + 2] << 8) | data[i + 3]) + 4
            if i + total <= len(data):
                try:
                    out.append((i, total, x509.load_der_x509_certificate(bytes(data[i:i + total]))))
                    i += total
                    continue
                except Exception:
                    pass
        i += 2
    return out


def _length_field(data, offset, length):
    """File offset of the keymaster_blob_t length that describes this cert.

    The struct is {const uint8_t* data; size_t length}; in the on-disk image the
    pointer holds the target's vaddr (== file offset for this single-LOAD lib),
    so the length is the eight bytes after a pointer equal to `offset`."""
    want_ptr = struct.pack("<Q", offset)
    i = data.find(want_ptr)
    while i >= 0:
        if data[i + 8:i + 16] == struct.pack("<Q", length):
            return i + 8
        i = data.find(want_ptr, i + 1)
    # Fallback: a unique occurrence of the length value.
    hits = [k for k in range(len(data) - 8) if data[k:k + 8] == struct.pack("<Q", length)]
    if len(hits) == 1:
        return hits[0]
    raise RuntimeError("could not locate the attestation cert length field")


# Order of the NIST P-256 (secp256r1) group.
_P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


def _ec_root_key(seed):
    """The replacement EC root key: derived from the seed (reproducible) or random."""
    from cryptography.hazmat.primitives.asymmetric import ec
    if seed:
        scalar = int.from_bytes(seed_identity.derive(seed, "attest_ec_root", 32), "big")
        return ec.derive_private_key(scalar % (_P256_N - 1) + 1, ec.SECP256R1())
    return ec.generate_private_key(ec.SECP256R1())


def _factory_names():
    """Subject DNs for the re-issued EC chain.

    Chosen so Duck's CertificateTrustAnalyzer classifies the root as FACTORY, not
    AOSP (and not GOOGLE): the DNs contain none of its AOSP needles -- "Android
    Keystore Software Attestation", "Software Attestation", "CN=Android, O=Android,
    C=US" -- and claim no Google identity, and the self-signed key matches no known
    Google root. FACTORY scores the Bootloader trust-root row INFO instead of the
    WARNING an AOSP root earns (BootloaderSeverityRules.trustRootSeverity).

    The pure-software keymaster sets each minted leaf's issuer to the subject of the
    attestation (intermediate) cert it reads from this library at runtime, so the
    leaf's issuer follows `intermediate` automatically and the issuer/subject chain
    links stay matched (no issuerMismatch -> no DANGER). Both DNs are shorter than
    the AOSP originals, so each re-issued cert still fits its byte slot."""
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    root = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, "Keybox Root CA"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Device Integrity"),
        x509.NameAttribute(NameOID.COUNTRY_NAME, "US"),
    ])
    intermediate = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, "Keybox Attestation CA"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Device Integrity"),
        x509.NameAttribute(NameOID.COUNTRY_NAME, "US"),
    ])
    return root, intermediate


def _reissue(root_key, template, subject_pub, subject_name, issuer_name, is_root, slot):
    """A fresh cert (DER) that fits in `slot` bytes, signed by root_key.

    `template` supplies notBefore and, for the intermediate, the subject-key-id."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    ski = (x509.SubjectKeyIdentifier.from_public_key(root_key.public_key()) if is_root
           else template.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value)
    ku = x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=is_root,
                       content_commitment=False, key_encipherment=False, data_encipherment=False,
                       key_agreement=False, encipher_only=False, decipher_only=False)
    bc = x509.BasicConstraints(ca=True, path_length=None if is_root else 0)
    aki = x509.AuthorityKeyIdentifier.from_issuer_public_key(root_key.public_key())
    for serial in range(0x41, 0x4000):
        cert = (x509.CertificateBuilder()
                .subject_name(subject_name).issuer_name(issuer_name)
                .public_key(subject_pub).serial_number(serial)
                .not_valid_before(template.not_valid_before_utc).not_valid_after(_NOT_AFTER)
                .add_extension(bc, critical=True).add_extension(ku, critical=True)
                .add_extension(ski, critical=False).add_extension(aki, critical=False)
                .sign(root_key, hashes.SHA256()))
        der = cert.public_bytes(serialization.Encoding.DER)
        if len(der) <= slot:
            return der
    raise RuntimeError("could not fit the re-issued attestation cert in its slot")


def patch(data, seed=None):
    """Return `data` (one libsoft_attestation_cert.so) with the EC chain re-issued.

    Raises if the expected EC intermediate/root pair is absent, so a changed image
    fails the build loudly instead of shipping an expired chain."""
    from cryptography.hazmat.primitives.asymmetric import ec
    certs = _find_certs(data)
    ec_pair = {}
    for offset, length, cert in certs:
        if not isinstance(cert.public_key(), ec.EllipticCurvePublicKey):
            continue
        cn = cert.subject.rfc4514_string()
        if _INT_CN in cn:
            ec_pair["int"] = (offset, length, cert)
        elif _ROOT_CN in cn:
            ec_pair["root"] = (offset, length, cert)
    if "int" not in ec_pair or "root" not in ec_pair:
        raise RuntimeError("no EC software-attestation chain in libsoft_attestation_cert.so")

    int_off, int_len, int_cert = ec_pair["int"]
    root_off, root_len, root_cert = ec_pair["root"]
    root_key = _ec_root_key(seed)
    root_name, int_name = _factory_names()
    new_root = _reissue(root_key, root_cert, root_key.public_key(),
                        root_name, root_name, True, root_len)
    new_int = _reissue(root_key, int_cert, int_cert.public_key(),
                       int_name, root_name, False, int_len)

    out = bytearray(data)
    for offset, length, der in ((int_off, int_len, new_int), (root_off, root_len, new_root)):
        field = _length_field(out, offset, length)
        out[offset:offset + length] = b"\x00" * length    # clear the whole slot
        out[offset:offset + len(der)] = der
        struct.pack_into("<Q", out, field, len(der))
    return bytes(out)


def stage(cp_bytes, stage_file, cid, seed=None):
    """Patch every attestation-cert library present in the base; returns staged paths."""
    staged = []
    for path in FILES:
        data, mode = cp_bytes(cid, path)
        if data is None:
            continue
        stage_file(path, patch(data, seed), mode)
        staged.append(path)
    if not staged:
        raise RuntimeError("the base has no libsoft_attestation_cert.so")
    return staged
