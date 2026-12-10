"""Skia's GL vendor check must not see the spoofed GPU vendor.

WHY: for GL_VENDOR "ARM", "Qualcomm" or "Imagination Technologies", Skia (libhwui,
SurfaceFlinger) enables fPreferClientSideDynamicBuffers on unrecognized Vulkan-backed
ANGLE, which ANGLE-on-SwiftShader mishandles: HWUI frames get streaks, wedges, missing
toolbars/search bar/clock. Apps must still read the real vendor, so only Skia's own
comparison literals are changed. Samsung/Google already fall to kOther and are fine.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import gles_profile


class SkiaVendorLiterals(unittest.TestCase):
    def test_all_three_trigger_vendors_are_neutralized(self):
        data = (b"..\x00vTexCoord2\x00ARM\x00x\x00Qualcomm\x00y"
                b"\x00Imagination Technologies\x00z\x00")
        out, done = gles_profile.neutralize_skia_vendors(data)
        self.assertEqual(len(out), len(data))                      # no ELF offsets move
        self.assertEqual(sorted(done), ["ARM", "Imagination Technologies", "Qualcomm"])
        for v in (b"\x00ARM\x00", b"\x00Qualcomm\x00", b"\x00Imagination Technologies\x00"):
            self.assertNotIn(v, out)
        # the neutralized forms are same-length and recognizable
        self.assertIn(b"\x00ARm\x00", out)
        self.assertIn(b"\x00QualcomM\x00", out)
        self.assertIn(b"\x00Imagination TechnologieS\x00", out)

    def test_glsl_builtin_suffix_is_left_alone(self):
        # "gl_LastFragColorARM" ends in ARM\0 but is a shader builtin, not the vendor.
        data = b"\x00gl_LastFragColorARM\x00x\x00ARM\x00"
        out, done = gles_profile.neutralize_skia_vendors(data)
        self.assertIn(b"gl_LastFragColorARM\x00", out)
        self.assertEqual(done, ["ARM"])

    def test_absent_vendors_are_skipped(self):
        out, done = gles_profile.neutralize_skia_vendors(b"\x00Samsung\x00nothing here\x00")
        self.assertEqual(done, [])
        self.assertEqual(out, b"\x00Samsung\x00nothing here\x00")

    def test_ambiguous_literal_fails_loud(self):
        with self.assertRaises(RuntimeError):
            gles_profile.neutralize_skia_vendors(b"\x00Qualcomm\x00x\x00Qualcomm\x00")


if __name__ == "__main__":
    unittest.main()
