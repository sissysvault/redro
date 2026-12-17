/*
 * Silent log sink for host-GPU mode. The per-container copy of Mesa's EGL has
 * its DT_NEEDED "liblog.so" repointed here (gpu_host.py), so Mesa's own
 * "MESA"/"EGL-MAIN" lines never reach an app's logcat; everything else in the
 * process keeps the real liblog.
 */
#define EXPORT __attribute__((visibility("default")))
EXPORT int __android_log_print(int prio, const char *tag, const char *fmt, ...) {
    (void)prio; (void)tag; (void)fmt;
    return 1;
}
EXPORT int __android_log_write(int prio, const char *tag, const char *text) {
    (void)prio; (void)tag; (void)text;
    return 1;
}
