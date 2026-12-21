"""attest_cert: the software key-attestation EC chain is re-issued, not expired."""
import datetime
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import attest_cert

try:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    HAVE_CRYPTO = True
except Exception:
    HAVE_CRYPTO = False


def _name(cn):
    return x509.Name([
        x509.NameAttribute(x509.NameOID.COUNTRY_NAME, "US"),
        x509.NameAttribute(x509.NameOID.ORGANIZATION_NAME, "Google, Inc."),
        x509.NameAttribute(x509.NameOID.ORGANIZATIONAL_UNIT_NAME, "Android"),
        x509.NameAttribute(x509.NameOID.COMMON_NAME, cn),
    ])


def _expired_chain():
    """An EC root + attestation-key cert whose intermediate has already expired."""
    root_key = ec.generate_private_key(ec.SECP256R1())
    attest_key = ec.generate_private_key(ec.SECP256R1())
    root_name = _name(attest_cert._ROOT_CN)
    int_name = _name(attest_cert._INT_CN)
    nb = datetime.datetime(2016, 1, 11, tzinfo=datetime.timezone.utc)
    expired = datetime.datetime(2026, 1, 8, tzinfo=datetime.timezone.utc)

    def issue(subject, pub, serial, na, ca_root):
        ku = x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=ca_root,
                           content_commitment=False, key_encipherment=False, data_encipherment=False,
                           key_agreement=False, encipher_only=False, decipher_only=False)
        b = (x509.CertificateBuilder().subject_name(subject)
             .issuer_name(root_name).public_key(pub).serial_number(serial)
             .not_valid_before(nb).not_valid_after(na)
             .add_extension(x509.BasicConstraints(ca=True, path_length=None if ca_root else 0), critical=True)
             .add_extension(ku, critical=True)
             .add_extension(x509.SubjectKeyIdentifier.from_public_key(pub), critical=False)
             .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(root_key.public_key()), critical=False))
        return b.sign(root_key, hashes.SHA256()).public_bytes(serialization.Encoding.DER)

    root = issue(root_name, root_key.public_key(), 0x10, datetime.datetime(2036, 1, 6, tzinfo=datetime.timezone.utc), True)
    inter = issue(int_name, attest_key.public_key(), 0x1001, expired, False)
    return inter, root, attest_key.public_key()


def _fake_lib(inter, root):
    """A minimal buffer: the two DER certs, then two {ptr,len} keymaster_blob_t."""
    head = b"\x7fELF" + b"\x00" * 60               # bytes certs must not be found before
    off_int = len(head)
    off_root = off_int + len(inter)
    body = head + inter + root
    body += b"\x00" * ((8 - len(body) % 8) % 8)
    tbl_int = len(body)
    body += struct.pack("<QQ", off_int, len(inter))
    body += struct.pack("<QQ", off_root, len(root))
    return bytearray(body), off_int, off_root


@unittest.skipUnless(HAVE_CRYPTO, "cryptography not installed")
class AttestCert(unittest.TestCase):
    def test_reissues_expired_ec_chain(self):
        inter, root, attest_pub = _expired_chain()
        lib, off_int, off_root = _fake_lib(inter, root)
        # sanity: the input really is expired
        self.assertLess(x509.load_der_x509_certificate(bytes(inter)).not_valid_after_utc.year, 2027)

        out = attest_cert.patch(bytes(lib), seed="unit-seed")
        self.assertEqual(len(out), len(lib), "patch must not change the library size")

        certs = {c.subject.rfc4514_string(): (o, c)
                 for o, _l, c in attest_cert._find_certs(out)}
        # patch() re-issues the chain under the neutral FACTORY subject DNs (so Duck
        # classifies the root FACTORY, not AOSP), not the AOSP input names.
        exp_root_name, exp_int_name = attest_cert._factory_names()
        new_int = next(c for cn, (o, c) in certs.items() if c.subject == exp_int_name)
        new_root = next(c for cn, (o, c) in certs.items() if c.subject == exp_root_name)

        # no longer expired
        self.assertGreater(new_int.not_valid_after_utc.year, 2045)
        self.assertGreater(new_root.not_valid_after_utc.year, 2045)
        # the attestation key (what the keymaster still holds) is preserved
        self.assertEqual(new_int.public_key().public_numbers(), attest_pub.public_numbers())
        # the chain verifies: intermediate signed by the new root, root self-signed
        new_root.public_key().verify(new_int.signature, new_int.tbs_certificate_bytes,
                                     ec.ECDSA(hashes.SHA256()))
        new_root.public_key().verify(new_root.signature, new_root.tbs_certificate_bytes,
                                     ec.ECDSA(hashes.SHA256()))
        self.assertEqual(new_int.issuer, new_root.subject)
        # length fields were updated to the re-issued sizes
        self.assertEqual(struct.unpack_from("<Q", out, out.index(struct.pack("<Q", off_int)) + 8)[0],
                         len(new_int.public_bytes(serialization.Encoding.DER)))

    def test_seed_fixes_root_key(self):
        inter, root, _ = _expired_chain()
        lib, _i, _r = _fake_lib(inter, root)

        exp_root_name, _ = attest_cert._factory_names()

        def root_pub(seed):
            out = attest_cert.patch(bytes(lib), seed=seed)
            for _o, _l, c in attest_cert._find_certs(out):
                if c.subject == exp_root_name:
                    return c.public_key().public_numbers()

        self.assertEqual(root_pub("same"), root_pub("same"))
        self.assertNotEqual(root_pub("same"), root_pub("different"))

    def test_missing_chain_raises(self):
        with self.assertRaises(RuntimeError):
            attest_cert.patch(b"\x00" * 256)


if __name__ == "__main__":
    unittest.main()
