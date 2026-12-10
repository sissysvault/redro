"""native_bridge: rename the translator out of app-visible /proc/self/maps.

WHY: the arm64-on-x86 translator is the loudest remaining tell -- its file path
is mapped into every app process. These tests pin that the rename touches only
library *file-name* strings (never an exported symbol, which would break the ELF
hash tables) and stays byte-length-preserving so ELF offsets do not move.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import native_bridge as nb


class NativeBridgeRename(unittest.TestCase):
    def test_prefix_replacement_is_length_preserving(self):
        self.assertEqual(len(nb.PROXY_PREFIX_OLD), len(nb.PROXY_PREFIX_NEW))

    def test_patch_rewrites_only_the_proxy_prefix_not_the_soname(self):
        # Keeping DT_SONAME lets proxies/runner resolve the translator by soname;
        # only the proxy-open prefix must change, and the byte length must hold.
        data = b"....libndk_translation.so\x00xx libndk_translation_proxy_ yy"
        out = nb.patch_translator(data)
        self.assertEqual(len(out), len(data))
        self.assertIn(b"libndk_translation.so", out)             # soname untouched
        self.assertIn(b"libarm_compat_core_proxy_", out)         # prefix rewritten
        self.assertNotIn(b"libndk_translation_proxy_", out)

    def test_patch_requires_exactly_one_prefix(self):
        with self.assertRaises(RuntimeError):
            nb.patch_translator(b"no prefix here")

    def test_patch_leaves_exported_symbol_names_alone(self):
        # ndk_translation_* / ndk_translation:: have no "lib" prefix, so the
        # library-name rename never disturbs them (hash tables stay valid).
        data = b"libndk_translation_proxy_\x00ndk_translation::Foo\x00ndk_translation_Init"
        out = nb.patch_translator(data)
        self.assertIn(b"ndk_translation::Foo", out)
        self.assertIn(b"ndk_translation_Init", out)

    def test_file_renames(self):
        self.assertEqual(nb.rename_proxy("libndk_translation_proxy_libc.so"),
                         "libarm_compat_core_proxy_libc.so")
        self.assertEqual(nb.rename_runner("ndk_translation_program_runner_binfmt_misc_arm64"),
                         "arm_compat_core_program_runner_binfmt_misc_arm64")

    def test_binfmt_points_at_renamed_runner(self):
        line = ":arm64_exe:M::m::/system/bin/ndk_translation_program_runner_binfmt_misc_arm64:P"
        out = nb.rewrite_binfmt(line)
        self.assertNotIn("ndk_translation", out)
        self.assertIn("arm_compat_core_program_runner_binfmt_misc_arm64", out)

    def test_no_translator_token_in_new_names(self):
        for name in (nb.NEW_TRANSLATOR, nb.PROXY_PREFIX_NEW.decode(), nb.RUNNER_NEW):
            self.assertNotIn("ndk_translation", name)
            self.assertNotIn("houdini", name)


if __name__ == "__main__":
    unittest.main()
