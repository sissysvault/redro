"""Hide the native-bridge translator from an app's /proc/self/maps.

Redroid runs arm64 app code on x86 through libndk_translation, loaded as the
native bridge (libnb.so, a symlink to it). /proc/self/maps reports the backing
*file path*, so the symlink resolves to libndk_translation.so and the translator
is named in plain sight; its proxy libraries carry the same string.

The base image is assembled COPY-only (these Android rootfs images can't exec a
shell during `docker build`, so there is no RUN to delete or symlink files). We
therefore add neutrally-named copies and point the loader at them, leaving the
originals unopened on disk:

  * a copy of the translator is staged as libarm_compat_core.so and the zygote's
    -XX:NativeBridge flag is aimed at it, so every app maps the neutral path;
  * each proxy is staged under libarm_compat_core_proxy_*, and the translator's
    one proxy-path prefix string is rewritten in place (equal length) so it opens
    the neutral copies.

The translator's DT_SONAME (libndk_translation.so) is deliberately left intact:
it is a .dynstr string, never shown in maps, and the proxies/runner resolve the
translator by that soname (not by file name), so keeping it preserves linkage.
Only the proxy-prefix .rodata string is touched -- never an exported symbol name
(those are "ndk_translation_" / "ndk_translation::" with no "lib"), so the symbol
hash tables stay valid. os.arch / uname still report aarch64.
"""

OLD_TRANSLATOR = "libndk_translation.so"
NEW_TRANSLATOR = "libarm_compat_core.so"        # the file the bridge now loads
PROXY_PREFIX_OLD = b"libndk_translation_proxy_"  # 25 bytes
PROXY_PREFIX_NEW = b"libarm_compat_core_proxy_"  # 25 bytes -- same length

RUNNER_OLD = "ndk_translation_program_runner_binfmt_misc"
RUNNER_NEW = "arm_compat_core_program_runner_binfmt_misc"

# A real ARM device has no ARM-translation binfmt_misc entries. We mask them with
# an empty tmpfs in the container's own mount namespace, so the app-visible view
# of /proc/sys/fs/binfmt_misc is empty regardless of what the host registered
# kernel-globally (the /proc entries are world-readable, so arm64_exe naming the
# translator is an app tell). Container-local and non-destructive: the in-kernel
# binfmt registry is untouched, so arm64 app code still executes through it.
BINFMT_MASK_RC = "system/etc/init/zz_redro_binfmt_mask.rc"
BINFMT_MASK = ("# Hide ARM-translation binfmt_misc entries (a real ARM device has none);\n"
               "# container-local tmpfs mask, host-independent, execution untouched.\n"
               "on property:sys.boot_completed=1\n"
               "    mount tmpfs tmpfs /proc/sys/fs/binfmt_misc\n")

assert len(PROXY_PREFIX_OLD) == len(PROXY_PREFIX_NEW)


def patch_translator(data):
    """Rewrite only the proxy-path prefix so the translator opens neutral copies.

    The DT_SONAME string is left alone (proxies NEEDED it by soname), so exactly
    one occurrence -- the prefix -- must change."""
    count = data.count(PROXY_PREFIX_OLD)
    if count != 1:
        raise RuntimeError(f"expected one proxy prefix in translator, found {count}")
    return data.replace(PROXY_PREFIX_OLD, PROXY_PREFIX_NEW)


def rename_proxy(name):
    """Neutral file name for a proxy library (bytes are copied unchanged)."""
    return name.replace("libndk_translation_proxy_", "libarm_compat_core_proxy_")


def rename_runner(name):
    return name.replace("ndk_translation_program_runner", "arm_compat_core_program_runner")


def rewrite_binfmt(text):
    """Point a binfmt_misc registration at the renamed program runner."""
    return text.replace(RUNNER_OLD, RUNNER_NEW)
