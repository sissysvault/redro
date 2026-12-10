import json
import unittest
from pathlib import Path

import android14_catalog as a14
import redroid_identity as redro

CATALOG = Path(redro.HERE, "mobile_fingerprints.json")


class Android14CatalogTest(unittest.TestCase):
    """One Android 14 base serves every profile only if each profile claims Android 14."""

    @classmethod
    def setUpClass(cls):
        cls.source = json.loads(CATALOG.read_text())
        cls.converted = a14.convert(cls.source)

    def test_every_profile_passes_the_android14_base_coherence_check(self):
        # cmd_build rejects a profile whose SDK differs from the base's.
        for entry in self.converted:
            p = redro._from_mfp(entry)
            redro.validate(p)
            self.assertEqual(p["sdk"], "34", entry["name"])
            self.assertEqual(p["release"], "14", entry["name"])
            fields = redro._parse_fp(entry["build_fingerprint"])
            self.assertEqual(fields["release"], "14", entry["name"])
            self.assertEqual(fields["build_id"], entry["build_id"], entry["name"])

    def test_aosp_build_ids_name_an_android14_release(self):
        # A TP1A (Android 13) or AP3A (Android 15) ID next to release 14 is incoherent.
        for entry in self.converted:
            if a14.AOSP_BUILD_ID.fullmatch(entry["build_id"]):
                self.assertRegex(entry["build_id"], r"^(U|AP[12]A)", entry["name"])

    def test_patch_level_is_not_older_than_android14(self):
        for entry in self.converted:
            self.assertGreaterEqual(entry["security_patch"], a14.MIN_PATCH, entry["name"])

    def test_android14_profiles_are_unchanged(self):
        for before, after in zip(self.source, self.converted):
            if a14.is_android14(before):
                self.assertEqual(before, after)
        self.assertGreaterEqual(sum(map(a14.is_android14, self.source)), 90)

    def test_only_version_fields_change(self):
        # Display, GPU, sensors and battery describe the device, not its Android release.
        version = {"build_fingerprint", "android_version", "sdk_version", "build_id", "security_patch"}
        for before, after in zip(self.source, self.converted):
            for key in set(before) | set(after):
                if key not in version:
                    self.assertEqual(before.get(key), after.get(key), f"{before['name']}: {key}")

    def test_profile_ids_survive_so_existing_commands_keep_working(self):
        ids = lambda entries: [redro._from_mfp(e)["id"] for e in entries]
        self.assertEqual(ids(self.source), ids(self.converted))

    def test_xiaomi_incremental_carries_the_android14_letter(self):
        # HyperOS/MIUI incrementals end in <release letter><device code>.
        self.assertEqual(a14.android14_incremental("xiaomi", "V14.0.7.0.TLBMIXM", None),
                         "V816.0.7.0.ULBMIXM")

    def test_motorola_build_id_carries_android14_release_and_api(self):
        self.assertEqual(a14.android14_build_id("motorola", "T1SJ33.117-30-3", None),
                         "U1SJ34.117-30-3")


if __name__ == "__main__":
    unittest.main()
