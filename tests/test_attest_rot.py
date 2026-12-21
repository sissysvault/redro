"""attest_rot: the keymaster RootOfTrust content patch.

WHY: the software keymaster hardcodes the attestation leaf's RootOfTrust as
unlocked/unverified/zero. These tests pin that the patch finds both
GetVerifiedBootParams sites, flips state/lock/fill length-preservingly, and that
the cmdline vbmeta digest matches the byte the key/hash are filled with.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import attest_rot


def _lib():
    # mov dword [rip+d],2 ; mov byte [rip+d],0 ; ... ; xor edx,edx  (two sites)
    site = (b"\xc7\x05\x10\x20\x30\x40\x02\x00\x00\x00"
            b"\xc6\x05\x14\x20\x30\x40\x00"
            + b"\x90" * 0x40 + b"\x31\xd2" + b"\x90" * 0x20)
    return b"\x7fELF" + b"\x00" * 0x40 + site + b"\xee" * 0x100 + site + b"\xee" * 0x40


class AttestRot(unittest.TestCase):
    def test_finds_two_sites(self):
        self.assertEqual(len(attest_rot._find_matches(_lib())), 2)

    def test_patch_is_length_preserving_and_flips_fields(self):
        data = _lib()
        out = attest_rot.patch(data, seed="demo")
        self.assertEqual(len(out), len(data))
        nn = attest_rot.fill_byte("demo")
        self.assertTrue(nn != 0)
        for h in attest_rot._find_matches(data):
            self.assertEqual(out[h + 6], 0x00)        # verified_boot_state -> Verified
            self.assertEqual(out[h + 16], 0x01)       # device_locked -> true
        self.assertIn(bytes((0xB2, nn)), out)          # xor edx,edx -> mov $NN,%dl
        self.assertNotIn(b"\x31\xd2", out)             # both fills rewritten

    def test_digest_matches_fill_byte(self):
        self.assertEqual(attest_rot.vbmeta_digest("demo"),
                         f"{attest_rot.fill_byte('demo'):02x}" * 32)
        self.assertEqual(len(attest_rot.vbmeta_digest("demo")), 64)

    def test_wrong_site_count_raises(self):
        with self.assertRaises(RuntimeError):
            attest_rot.patch(b"no sites here", seed="x")


if __name__ == "__main__":
    unittest.main()
