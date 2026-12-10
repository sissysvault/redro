"""Skia's GL vendor check must not see the spoofed "ARM" vendor.

WHY: with GL_VENDOR "ARM", Skia (libhwui, SurfaceFlinger) picks GrGLVendor::kARM
and, on unrecognized Vulkan-backed ANGLE, switches to client-side dynamic buffers
and primitive restart, which ANGLE-on-SwiftShader mishandles: every HWUI frame
gets streaks, black wedges and missing toolbars. Apps must still read "ARM", so
only Skia's own comparison literal is changed.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import gles_profile


class SkiaVendorLiteral(unittest.TestCase):
    def test_standalone_literal_is_made_unmatchable(self):
        data = b"...\x00vTexCoord2\x00ARM\x00free\x00"
        out = gles_profile.neutralize_skia_arm_vendor(data)
        self.assertEqual(len(out), len(data))              # no ELF offsets move
        self.assertNotIn(b"\x00ARM\x00", out)
        self.assertIn(b"\x00ARm\x00", out)

    def test_glsl_builtin_suffix_is_left_alone(self):
        # "gl_LastFragColorARM" ends in ARM\0 but is a shader builtin, not the vendor.
        data = b"\x00gl_LastFragColorARM\x00x\x00ARM\x00"
        out = gles_profile.neutralize_skia_arm_vendor(data)
        self.assertIn(b"gl_LastFragColorARM\x00", out)

    def test_absent_literal_returns_none(self):
        self.assertIsNone(gles_profile.neutralize_skia_arm_vendor(b"\x00gl_LastFragColorARM\x00"))

    def test_ambiguous_literal_fails_loud(self):
        with self.assertRaises(RuntimeError):
            gles_profile.neutralize_skia_arm_vendor(b"\x00ARM\x00x\x00ARM\x00")


if __name__ == "__main__":
    unittest.main()
