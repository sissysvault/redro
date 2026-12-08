import unittest

from benchmarks.profile_probe.verify import check_report


class ProfileProbeTest(unittest.TestCase):
    def test_memory_report_checks_app_capacity_on_legacy_and_modern_sdks(self):
        profile = {"model": "Example", "ram_mb": 12288, "memory": 8}
        expected_bytes = 12288 * 1024 ** 2
        report = {
            "model": "Example", "uid": 10001,
            "camera_permission": False, "camera_any": True, "camera_back": True,
            "camera_front": True, "camera_ids": ["0", "1"],
            "display_present": True, "display_id": 0, "density_dpi": 320,
            "mode_width": 720, "mode_height": 1280,
            "memory": {"total_bytes": expected_bytes, "proc_memtotal_kib": 4000000},
        }
        self.assertEqual(check_report(dict(profile, sdk="30"), dict(report, sdk=30)), [])
        self.assertEqual(check_report(dict(profile, sdk="35"), dict(report, sdk=35)),
                         [f"memory.advertised_bytes expected {expected_bytes}, observed None"])
        report["memory"]["advertised_bytes"] = expected_bytes
        self.assertEqual(check_report(dict(profile, sdk="35"), dict(report, sdk=35)), [])
