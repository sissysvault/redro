"""Seed-derived identifiers: the single-seed determinism contract.

WHY: an instance's identity must be reproducible from one seed (so a rebuild or
reboot keeps the same device) yet disjoint between seeds (so two instances never
look like the same phone). These tests pin both halves of that contract and the
formats apps parse.
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import seed_identity


class SeedDeterminism(unittest.TestCase):
    def test_same_seed_is_byte_identical(self):
        # Reboot/rebuild reproducibility: identical seed -> identical identity.
        a = seed_identity.identifiers("seed-alpha", interfaces=("wlan0", "eth0"))
        b = seed_identity.identifiers("seed-alpha", interfaces=("wlan0", "eth0"))
        self.assertEqual(a, b)

    def test_different_seeds_share_no_identifier(self):
        # Two instances must not collide on ANY field, or they look like one phone.
        seeds = [f"seed-{i}" for i in range(50)]
        per_field = {}
        for s in seeds:
            for name, value in seed_identity.identifiers(s, interfaces=("wlan0",)).items():
                per_field.setdefault(name, []).append(value)
        for name, values in per_field.items():
            self.assertEqual(len(set(values)), len(values),
                             f"{name} collided across distinct seeds")

    def test_no_cross_field_reuse_within_one_seed(self):
        # Distinct info labels must not alias, or one leak exposes several ids.
        ids = seed_identity.identifiers("seed-x", interfaces=("wlan0", "eth0"))
        self.assertEqual(len(set(ids.values())), len(ids))

    def test_seed_accepts_bytes_and_str_equivalently(self):
        self.assertEqual(seed_identity.serialno("abc"),
                         seed_identity.serialno(b"abc"))


class SeedFormats(unittest.TestCase):
    def test_serial_matches_gen_serial_shape(self):
        s = seed_identity.serialno("seed-1")
        self.assertEqual(len(s), 12)
        self.assertTrue(set(s) <= set(seed_identity._SERIAL_ALPHABET))

    def test_android_id_is_16_hex(self):
        self.assertRegex(seed_identity.android_id("seed-1"), r"^[0-9a-f]{16}$")

    def test_ssaid_userkey_is_64_hex(self):
        self.assertRegex(seed_identity.ssaid_userkey("seed-1"), r"^[0-9a-f]{64}$")

    def test_advertising_and_app_set_ids_are_uuids(self):
        uuid = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
        self.assertRegex(seed_identity.advertising_id("seed-1"), uuid)
        self.assertRegex(seed_identity.app_set_id("seed-1"), uuid)
        self.assertNotEqual(seed_identity.advertising_id("seed-1"),
                            seed_identity.app_set_id("seed-1"))

    def test_firebase_id_shape(self):
        fid = seed_identity.firebase_installation_id("seed-1")
        self.assertEqual(len(fid), 22)
        self.assertIn(fid[0], "cdef")

    def test_mac_is_locally_administered_unicast(self):
        mac = seed_identity.mac_address("seed-1", "wlan0")
        self.assertRegex(mac, r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")
        first = int(mac.split(":")[0], 16)
        self.assertEqual(first & 0x01, 0, "must be unicast")
        self.assertEqual(first & 0x02, 0x02, "must be locally administered")
        self.assertNotEqual(seed_identity.mac_address("seed-1", "wlan0"),
                            seed_identity.mac_address("seed-1", "eth0"))

    def test_gaid_from_serial_fixed_vector(self):
        # Pins the exact algorithm RedroAdIdService.java must reproduce byte-for-byte.
        # If this changes, the Java stub and the Python expected value diverge.
        self.assertEqual(seed_identity.gaid_from_serial("ABCDEF012345"),
                         "ae24eac6-6b67-46f2-bff7-0dba2b63c71b")

    def test_advertising_id_routes_through_serial(self):
        self.assertEqual(seed_identity.advertising_id("seed-1"),
                         seed_identity.gaid_from_serial(seed_identity.serialno("seed-1")))

    def test_ssaid_xml_carries_the_seeded_key(self):
        xml = seed_identity.ssaid_xml(seed_identity.ssaid_userkey("seed-1"))
        self.assertIn(seed_identity.ssaid_userkey("seed-1"), xml)
        self.assertIn('name="userkey"', xml)
        self.assertIn('package="android"', xml)


class IdentityOverrideTest(unittest.TestCase):
    def _write(self, data):
        import json, tempfile, os
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        self.addCleanup(os.remove, path)
        return path

    def test_overrides_pin_exact_values_and_omitted_fall_back_to_seed(self):
        path = self._write({"serialno": "PINNED1234AB", "android_id": "0123456789ABCDEF",
                            "mac_wlan0": "02:AA:BB:CC:DD:EE"})
        ident = seed_identity.Identity("seed-1", seed_identity.load_identity(path))
        self.assertEqual(ident.serialno(), "PINNED1234AB")           # pinned (case kept)
        self.assertEqual(ident.android_id(), "0123456789abcdef")     # pinned (lowercased)
        self.assertEqual(ident.mac_address("wlan0"), "02:aa:bb:cc:dd:ee")
        # omitted fields derive from the seed, unchanged
        self.assertEqual(ident.mac_address("eth0"), seed_identity.mac_address("seed-1", "eth0"))
        self.assertEqual(ident.gaid(), seed_identity.gaid_from_serial("PINNED1234AB"))  # follows pinned serial

    def test_pinned_gaid_decouples_from_serial(self):
        g = "dd7340dd-dd77-418a-9b2b-4043a1b24912"
        ident = seed_identity.Identity("seed-1", {"gaid": g})
        self.assertEqual(ident.gaid(), g)
        self.assertNotEqual(ident.gaid(), seed_identity.advertising_id("seed-1"))

    def test_identity_without_seed_pins_only_given_fields(self):
        ident = seed_identity.Identity(None, {"serialno": "ONLYSERIAL01"})
        self.assertTrue(ident.active())
        self.assertEqual(ident.serialno(), "ONLYSERIAL01")
        self.assertIsNone(ident.android_id())          # not pinned, no seed -> no value
        self.assertIsNone(ident.widevine_device_id())

    def test_empty_identity_is_inactive(self):
        self.assertFalse(seed_identity.Identity(None, {}).active())

    def test_bad_fields_rejected(self):
        for bad in ({"android_id": "xyz"}, {"gaid": "not-a-uuid"}, {"mac_eth0": "zz:zz"},
                    {"unknown_field": "x"}, {"widevine_device_id": "abc"}):
            with self.assertRaises(ValueError):
                seed_identity.load_identity(self._write(bad))


if __name__ == "__main__":
    unittest.main()
