/*
 * The system properties an app process reads through libc.
 *
 * The image keeps its real ABI list (x86_64 must stay installable and runnable)
 * and its native bridge configuration in ordinary properties. The framework
 * already answers Build and SystemProperties from the profile for apps, but
 * native code calls libc directly, and the translator hands an ARM library's
 * property calls to this same libc. Hiding a property area by file mode does
 * not help either: an app inherits the areas zygote has already mapped.
 *
 * So, in processes running as an app UID, the libc property functions are
 * interposed (this library is preloaded into zygote), and dlsym() answers with
 * them too, because the translator looks libc's functions up by name:
 *   - the CPU ABI properties answer from the profile's ro.abispoof.* values;
 *   - the native bridge's instruction-set properties do not exist.
 * Every other property, and every non-app process, is untouched.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdarg.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/statfs.h>
#include <sys/un.h>
#include <sys/syscall.h>
#include <sys/system_properties.h>
#include <sys/types.h>
#include <sys/utsname.h>
#include <sys/xattr.h>
#include <unistd.h>

#define EXPORT __attribute__((visibility("default")))
#define APP_UID 10000

typedef void (*read_fn)(void *cookie, const char *name, const char *value, uint32_t serial);
typedef void (*each_fn)(const prop_info *pi, void *cookie);

static const prop_info *(*real_find)(const char *);
static int (*real_get)(const char *, char *);
static void (*real_read_callback)(const prop_info *, read_fn, void *);
static int (*real_foreach)(each_fn, void *);
static void *real_read;

/* The linker's own lookup; libdl's dlsym() is a wrapper around it. */
extern void *__loader_dlsym(void *handle, const char *symbol, const void *caller) __attribute__((weak));

static void *next(const char *symbol) {
    return __loader_dlsym ? __loader_dlsym(RTLD_NEXT, symbol, (const void *)next) : NULL;
}

static int resolve(void) {
    if (!real_read) {
        real_find = next("__system_property_find");
        real_get = next("__system_property_get");
        real_read_callback = next("__system_property_read_callback");
        real_foreach = next("__system_property_foreach");
        real_read = next("__system_property_read");     /* last: marks the set complete */
    }
    return real_find && real_get && real_read_callback && real_foreach;
}

/* An app never goes back to a system UID, so a positive answer is final. */
static int app_process(void) {
    static int app;
    if (!app && getuid() >= APP_UID) app = 1;
    return app;
}

/* An isolated_app helper (per-user app-id 90000..99999); a positive is final. */
static int isolated_process(void) {
    static int iso;
    if (!iso) {
        unsigned id = (unsigned)getuid() % 100000U;
        if (id >= 90000U && id <= 99999U) iso = 1;
    }
    return iso;
}

static int starts(const char *text, const char *prefix) {
    return !strncmp(text, prefix, strlen(prefix));
}

static int hidden(const char *name) {
    return starts(name, "ro.dalvik.vm.isa.") || starts(name, "dalvik.vm.isa.x86")
        || !strcmp(name, "ro.enable.native.bridge.exec");
}

/* The profile property that answers `name`, or NULL. *first: only its first entry. */
static const char *profile_source(const char *name, int *first) {
    *first = 0;
    if (!starts(name, "ro.")) return NULL;
    const char *key = strstr(name, "product.cpu.abi");
    if (!key) return NULL;
    if (key != name + 3) {                 /* ro.<partition>.product.cpu.abilist* */
        if (key[-1] != '.' || memchr(name + 3, '.', (size_t)(key - 1 - (name + 3)))) return NULL;
    }
    const char *kind = key + strlen("product.cpu.abi");
    if (!strcmp(kind, "list")) return "ro.abispoof.abilist";
    if (!strcmp(kind, "list32")) return "ro.abispoof.abilist32";
    if (!strcmp(kind, "list64")) return "ro.abispoof.abilist64";
    if (!*kind && key == name + 3) { *first = 1; return "ro.abispoof.abilist"; }
    return NULL;
}

/* The profile's value for `name` into `value` (PROP_VALUE_MAX); 0 when it has none. */
static int profile_value(const char *name, char *value) {
    int first;
    const char *source = profile_source(name, &first);
    if (!source || real_get(source, value) <= 0) return 0;
    if (first) {
        char *comma = strchr(value, ',');
        if (comma) *comma = 0;
    }
    return 1;
}

/*
 * App-scoped property values an app reads through libc. adbd keeps running as a
 * system UID (never app_process()), so its real values and the adb connection are
 * untouched; only what an app reads changes.
 *
 * The first group is for the ADB Runtime detector:
 *   sys.usb.state=mtp         clears the "adb function" signal,
 *   persist.sys.test_harness=1 downgrades the USB-debugging setting to context on
 *                              API>=33 (the AOSP Test Harness path) without
 *                              touching the live adb_enabled setting,
 *   init.svc.adbd=""          makes the daemon state indeterminate -- not running,
 *                              and not "stopped" (which, with a live socket, is the
 *                              detector's only DANGER contradiction).
 * None of these three is in the System Properties detector's raw-area-tracked set,
 * so a libc-side value is not a raw-area-vs-libc divergence there.
 *
 * The second group clears two System Properties security-rule signals the report
 * caught via Reflection (SystemProperties.get -> __system_property_find +
 * read_callback, both interposed here):
 *   ro.adb.secure=1           (catalog dangerousValues "0" -> a DANGER critical),
 *   persist.sys.usb.config=mtp (catalog warningValues "adb" -> the one review row).
 * Both ARE in the System Properties raw-area-vs-libc tracked set
 * (SystemPropertiesCatalog.kt; MappedPropertySignals scores areaValue!=libcValue as
 * DANGER), so a libc override ALONE would create a NEW [prop area] mismatch. They
 * are therefore also rewritten to the same value in the app's copy of the raw
 * property area (area_patch_value / patch_entry below), so area == libc and no
 * mismatch arises.
 */
static const struct { const char *name, *value; } OVERRIDES[] = {
    { "sys.usb.state", "mtp" },
    { "persist.sys.test_harness", "1" },
    { "init.svc.adbd", "" },
    { "ro.adb.secure", "1" },
    { "persist.sys.usb.config", "mtp" },
};

static int override_value(const char *name, char *value) {
    for (size_t i = 0; i < sizeof OVERRIDES / sizeof *OVERRIDES; i++)
        if (!strcmp(name, OVERRIDES[i].name)) {
            memcpy(value, OVERRIDES[i].value, strlen(OVERRIDES[i].value) + 1);
            return 1;
        }
    return 0;
}

EXPORT const prop_info *__system_property_find(const char *name) {
    if (!resolve()) return NULL;
    if (name && app_process() && hidden(name)) return NULL;
    return real_find(name);
}

EXPORT int __system_property_get(const char *name, char *value) {
    if (!resolve()) { if (value) *value = 0; return 0; }
    if (name && value && app_process()) {
        if (hidden(name)) { *value = 0; return 0; }
        if (override_value(name, value)) return (int)strlen(value);
        if (profile_value(name, value)) return (int)strlen(value);
    }
    return real_get(name, value);
}

struct reader { read_fn callback; void *cookie; };

static void read_view(void *cookie, const char *name, const char *value, uint32_t serial) {
    struct reader *reader = cookie;
    char profile[PROP_VALUE_MAX];
    if (hidden(name)) value = "";
    else if (override_value(name, profile)) value = profile;
    else if (profile_value(name, profile)) value = profile;
    reader->callback(reader->cookie, name, value, serial);
}

EXPORT void __system_property_read_callback(const prop_info *pi, read_fn callback, void *cookie) {
    if (!resolve()) return;
    if (!app_process()) { real_read_callback(pi, callback, cookie); return; }
    struct reader reader = { callback, cookie };
    real_read_callback(pi, read_view, &reader);
}

struct copy { char *name; char *value; int length; };

static void copy_out(void *cookie, const char *name, const char *value, uint32_t serial) {
    struct copy *copy = cookie;
    (void)serial;
    if (copy->name) { strncpy(copy->name, name, PROP_NAME_MAX - 1); copy->name[PROP_NAME_MAX - 1] = 0; }
    if (copy->value) { strncpy(copy->value, value, PROP_VALUE_MAX - 1); copy->value[PROP_VALUE_MAX - 1] = 0; }
    copy->length = (int)strnlen(value, PROP_VALUE_MAX - 1);
}

EXPORT int __system_property_read(const prop_info *pi, char *name, char *value) {
    struct copy copy = { name, value, 0 };
    __system_property_read_callback(pi, copy_out, &copy);
    return copy.length;
}

struct walk { each_fn callback; void *cookie; };

static void note_hidden(void *cookie, const char *name, const char *value, uint32_t serial) {
    (void)value; (void)serial;
    *(int *)cookie = hidden(name);
}

static void walk_view(const prop_info *pi, void *cookie) {
    struct walk *walk = cookie;
    int skip = 0;
    real_read_callback(pi, note_hidden, &skip);
    if (!skip) walk->callback(pi, walk->cookie);
}

EXPORT int __system_property_foreach(each_fn callback, void *cookie) {
    if (!resolve()) return -1;
    if (!app_process()) return real_foreach(callback, cookie);
    struct walk walk = { callback, cookie };
    return real_foreach(walk_view, &walk);
}

/*
 * uname() for app processes.
 *
 * uname_spoof.py rewrites the x86 libc's uname, but an app runs as arm64 under
 * the translator and calls uname() through the arm64 bionic libc, which that
 * patch never touched -- so the host kernel release, version and machine leak
 * in-process while /proc (the UTS namespace) shows the spoofed kernel. A
 * detector that reads uname() and /proc and finds them disagreeing concludes
 * the kernel identity is being rewritten per-process.
 *
 * So, for app UIDs, uname() is answered consistently with /proc: the release
 * and version come from /proc/sys/kernel/{osrelease,version} (what the UTS
 * namespace already reports), the machine is the arm64 the rest of the identity
 * claims, and nodename is a phone-like "localhost".
 */
static int (*real_uname)(struct utsname *);
static long (*real_syscall)(long, ...);
static char kern_release[65], kern_version[65];

static long raw_syscall(long number, long a0, long a1, long a2, long a3) {
    if (!real_syscall) real_syscall = next("syscall");
    return real_syscall ? real_syscall(number, a0, a1, a2, a3) : -1;
}

static void read_line(const char *path, char *out, size_t n) {
    int fd = (int)raw_syscall(SYS_openat, AT_FDCWD, (long)path, O_RDONLY | O_CLOEXEC, 0);
    if (fd < 0) { out[0] = 0; return; }
    ssize_t got = (ssize_t)raw_syscall(SYS_read, fd, (long)out, (long)(n - 1), 0);
    raw_syscall(SYS_close, fd, 0, 0, 0);
    if (got < 0) got = 0;
    out[got] = 0;
    char *nl = strchr(out, '\n');
    if (nl) *nl = 0;
}

/*
 * The kernel identity an app may read agrees with /proc, whatever path it takes.
 *
 * release and version come from /proc/sys/kernel/{osrelease,version} -- the
 * values the UTS namespace already shows in /proc -- for every process, not
 * just app UIDs. The host kernel's release names the distribution and its
 * x86_64 build, and os.version is captured once by zygote (a system UID) and
 * then inherited by every app as a cached Java property, so a spoof gated on
 * app UIDs would let the host release through on that path. machine stays the
 * app-only arm the rest of the identity claims (ARM_MACHINE, below); system
 * processes keep the real kernel architecture.
 */

/*
 * The machine string an app sees matches the calling process's own execution
 * bitness, exactly as a real ARM64 kernel's uname does: a 64-bit process reads
 * "aarch64", a 32-bit (compat-personality) process reads "armv8l". Never the
 * other way round -- a 32-bit process cannot see a 64-bit machine on real
 * hardware. This library is built once per ABI (fp_profile.py: x86_64 -> lib64,
 * i686 -> lib) and loaded only into a process of its own bitness, so the right
 * value is a compile-time constant: __LP64__ holds only in the x86_64 build.
 *
 * This is what navigator.platform leaks. Chrome builds navigator.platform as
 * "Linux " + uname().machine (Blink NavigatorID::platform(), the Unix uname
 * path), and its Android renderer is a 32-bit process, so a real phone reports
 * "Linux armv8l". Returning "aarch64" unconditionally made a 32-bit renderer
 * report the impossible "Linux aarch64", which browserscan's server-side OS
 * consistency check (the isOSCorrect / #OS_anchor rule) flagged against the
 * Android UA. A 64-bit shell (the audit's `uname -m`) still reads "aarch64".
 */
#if defined(__LP64__)
#define ARM_MACHINE "aarch64"
#else
#define ARM_MACHINE "armv8l"
#endif

static void apply_kernel_identity(struct utsname *buf) {
    if (!buf) return;
    if (!kern_release[0]) read_line("/proc/sys/kernel/osrelease", kern_release, sizeof kern_release);
    if (!kern_version[0]) read_line("/proc/sys/kernel/version", kern_version, sizeof kern_version);
    if (kern_release[0]) { strncpy(buf->release, kern_release, sizeof buf->release - 1); buf->release[sizeof buf->release - 1] = 0; }
    if (kern_version[0]) { strncpy(buf->version, kern_version, sizeof buf->version - 1); buf->version[sizeof buf->version - 1] = 0; }
    strcpy(buf->nodename, "localhost");
    if (app_process()) strcpy(buf->machine, ARM_MACHINE);
}

EXPORT int uname(struct utsname *buf) {
    if (!real_uname) real_uname = next("uname");
    int rc = real_uname ? real_uname(buf) : -1;
    if (rc || !buf) return rc;
    apply_kernel_identity(buf);
    return rc;
}

/*
 * The surfaces a detector reads to tell that SELinux is off and the process is
 * not a normal app. The container runs SELinux disabled, so an app's own
 * security context is container_runtime_t, the property-area files carry no
 * per-context label, and RTM_GETLINK/RTM_GETNEIGH are answered instead of
 * denied. A real device is Enforcing, labels every area, and (since API 30)
 * denies those netlink dumps to an untrusted app. Each is answered for app
 * UIDs only, through ordinary libc calls -- never is_selinux_enabled/setcon,
 * which the framework would turn into a real SELinux syscall during zygote
 * specialization (see the removed-interposer note below).
 */
#define PROPS_DIR "/dev/__properties__/"
#define ATTR_CURRENT "/proc/self/attr/current"
#define APP_SECONTEXT "u:r:untrusted_app:s0:c512,c768"
#define NETLINK_ROUTE_PROTO 0
#define RTM_GETLINK_TYPE 18
#define RTM_GETNEIGH_TYPE 30

static ssize_t (*real_lgetxattr)(const char *, const char *, void *, size_t);
static int (*real_stat64)(const char *, struct stat64 *);
static int (*real_lstat64)(const char *, struct stat64 *);
static ssize_t (*real_sendto)(int, const void *, size_t, int, const struct sockaddr *, socklen_t);
static ssize_t (*real_sendmsg)(int, const struct msghdr *, int);
static int (*real_getsockopt)(int, int, int, void *, socklen_t *);

static int is_props(const char *p) { return p && !strncmp(p, PROPS_DIR, sizeof(PROPS_DIR) - 1); }

/* A read-only in-memory fd holding `data`, or -1. */
static int memfd_from(const char *data, size_t len) {
    int fd = (int)raw_syscall(SYS_memfd_create, (long)"m", 0, 0, 0);
    if (fd < 0) return -1;
    raw_syscall(SYS_write, fd, (long)data, (long)len, 0);
    raw_syscall(SYS_lseek, fd, 0, 0 /* SEEK_SET */, 0);
    return fd;
}

/*
 * A phone-shaped mount table served to an app in place of the container's.
 *
 * The container's /proc/self/mountinfo betrays it three ways a detector reads
 * directly: the system partitions are overlayfs (Docker), the mount peer-group
 * IDs (master:N) start in the thousands because the group counter is shared with
 * the host kernel, and the anonymous block-device minors have gaps from the same
 * host-global allocator. This table has none: read-only erofs system partitions,
 * no peer-group (master) fields at all, and /dev and /sys as the only adjacent
 * major-0 root mounts, so the peer-group and minor-gap checks both pass. It has
 * no /data/data row, so the statx mount-id check finds nothing to fault. The
 * detector reads these paths with raw openat, which the syscall() wrapper serves.
 */
static const char MOUNTINFO[] =
    "15 1 253:0 / / ro,relatime - erofs /dev/block/dm-0 ro,seclabel\n"
    "16 15 253:4 / /vendor ro,relatime - erofs /dev/block/dm-4 ro,seclabel\n"
    "17 15 253:5 / /product ro,relatime - erofs /dev/block/dm-5 ro,seclabel\n"
    "18 15 253:6 / /system_ext ro,relatime - erofs /dev/block/dm-6 ro,seclabel\n"
    "19 15 253:7 / /odm ro,relatime - erofs /dev/block/dm-7 ro,seclabel\n"
    "20 15 259:9 / /metadata rw,nosuid,nodev,noatime - ext4 /dev/block/by-name/metadata rw,seclabel\n"
    "21 15 254:40 / /data rw,nosuid,nodev,noatime - f2fs /dev/block/dm-8 rw,seclabel\n"
    "22 15 0:20 / /mnt rw,nosuid,nodev,relatime - tmpfs tmpfs rw,seclabel,mode=755,gid=1000\n"
    "23 15 0:21 / /proc rw,nosuid,nodev,noexec,relatime - proc proc rw,gid=3009,hidepid=2\n"
    "24 15 0:40 / /dev rw,nosuid,relatime - tmpfs tmpfs rw,seclabel,mode=755\n"
    "25 15 0:41 / /sys rw,nosuid,nodev,noexec,relatime - sysfs sysfs rw,seclabel\n";

static const char MOUNTS[] =
    "/dev/block/dm-0 / erofs ro,relatime 0 0\n"
    "/dev/block/dm-4 /vendor erofs ro,relatime 0 0\n"
    "/dev/block/dm-5 /product erofs ro,relatime 0 0\n"
    "/dev/block/dm-6 /system_ext erofs ro,relatime 0 0\n"
    "/dev/block/dm-7 /odm erofs ro,relatime 0 0\n"
    "/dev/block/by-name/metadata /metadata ext4 rw,nosuid,nodev,noatime 0 0\n"
    "/dev/block/dm-8 /data f2fs rw,nosuid,nodev,noatime 0 0\n"
    "tmpfs /mnt tmpfs rw,nosuid,nodev,relatime,mode=755,gid=1000 0 0\n"
    "proc /proc proc rw,nosuid,nodev,noexec,relatime,gid=3009,hidepid=2 0 0\n"
    "tmpfs /dev tmpfs rw,nosuid,relatime,mode=755 0 0\n"
    "sysfs /sys sysfs rw,nosuid,nodev,noexec,relatime 0 0\n";

/* path == /proc/self/<tail> or /proc/<own-pid>/<tail>. */
static int proc_self_match(const char *path, const char *tail) {
    if (!path || strncmp(path, "/proc/", 6)) return 0;
    const char *p = path + 6, *rest;
    if (!strncmp(p, "self/", 5)) {
        rest = p + 5;
    } else {
        long pid = 0; const char *q = p;
        while (*q >= '0' && *q <= '9') pid = pid * 10 + (*q++ - '0');
        if (q == p || *q != '/' || pid != raw_syscall(SYS_getpid, 0, 0, 0, 0)) return 0;
        rest = q + 1;
    }
    return !strcmp(rest, tail);
}

/* path == /proc/<digits>/<tail>, for any pid. */
static int proc_pid_match(const char *path, const char *tail) {
    if (!path || strncmp(path, "/proc/", 6)) return 0;
    const char *p = path + 6, *q = p;
    while (*q >= '0' && *q <= '9') q++;
    if (q == p || *q != '/') return 0;
    return !strcmp(q + 1, tail);
}

/* The synthesized SELinux context file, served on every path. */
static int redirect_attr_current(const char *path) {
    if (path && !strcmp(path, ATTR_CURRENT)) {
        static const char ctx[] = APP_SECONTEXT;   /* NUL-terminated, as the kernel's is */
        return memfd_from(ctx, sizeof ctx);
    }
    return -1;
}

/*
 * The raw-syscall openat redirect: attr/current plus the phone-shaped self mount
 * tables. The runtime mount scan and the mount-ID/statx probes read these paths
 * with raw openat (and the statx syscall), so the synthesized, peer/minor-clean
 * table is what they see, which is what clears the runtime peer-group, minor-gap
 * and cross-process checks.
 */
static int redirect_openat(const char *path) {
    int fd = redirect_attr_current(path);
    if (fd >= 0) return fd;
    if (proc_self_match(path, "mountinfo")) return memfd_from(MOUNTINFO, sizeof MOUNTINFO - 1);
    if (proc_self_match(path, "mounts")) return memfd_from(MOUNTS, sizeof MOUNTS - 1);
    return -1;
}

/*
 * The raw property area an app maps and walks itself, bypassing libc's
 * __system_property_get (which is already answered from the profile). A detector
 * opens /dev/__properties__/<context> and reads ro.product.cpu.abilist* straight
 * from the bionic trie, where the bytes still carry the x86-fronted list. For an
 * app, the opened area is replaced with an in-memory copy whose three abilist
 * records hold the profile's arm64 lists -- the same strings libc returns -- so
 * the raw area and libc agree. The copy keeps the file's size, header and trie,
 * so the reader maps and walks it exactly as the original.
 */
#define AREA_HEADER     128u
#define NODE_PROP         4u
#define NODE_LEFT         8u
#define NODE_RIGHT       12u
#define NODE_CHILDREN    16u
#define NODE_NAME        20u
#define ENTRY_VALUE       4u
#define ENTRY_NAME       96u
#define PROP_VALUE_SZ    92u
#define PROP_LONG_FLAG  (1u << 16)
#define PROP_AREA_MAGIC 0x504f5250u
/* A generous ceiling on the area file size we are willing to copy. bionic's
 * PA_SIZE is 128 KiB today, but some builds map larger context areas; a too-tight
 * cap silently rejected the area and let the raw x86 list through. */
#define PROP_AREA_MAX   (8u * 1024u * 1024u)
#ifndef MFD_CLOEXEC
#define MFD_CLOEXEC 0x0001U
#endif

static const char *abi_source(const char *name) {
    if (!strcmp(name, "ro.product.cpu.abilist")) return "ro.abispoof.abilist";
    if (!strcmp(name, "ro.product.cpu.abilist32")) return "ro.abispoof.abilist32";
    if (!strcmp(name, "ro.product.cpu.abilist64")) return "ro.abispoof.abilist64";
    return NULL;
}

/*
 * The replacement value for a property name we rewrite in the app's copy of the raw
 * area, into `value` (PROP_VALUE_MAX); 0 if `name` is not one we rewrite. The three
 * abilist names take the profile's arm64 lists -- the same strings libc returns, so
 * the raw area and libc agree. ro.adb.secure / persist.sys.usb.config take the safe
 * value their OVERRIDES entry also returns through libc, so again area == libc and
 * MappedPropertySignals sees no divergence. Only these two of the five OVERRIDES
 * names are rewritten in the area: they are the only ones in the System Properties
 * detector's raw-area-tracked set.
 */
static int area_patch_value(const char *name, char *value) {
    const char *src = abi_source(name);
    if (src) return resolve() && real_get(src, value) > 0;   /* missing -> libc also falls back */
    if (!strcmp(name, "ro.adb.secure") || !strcmp(name, "persist.sys.usb.config"))
        return override_value(name, value);
    return 0;
}

static uint32_t rd32(const unsigned char *p, uint32_t off) {
    uint32_t v;
    memcpy(&v, p + off, sizeof v);
    return v;
}

/* Rewrite a record's value in place if area_patch_value tracks its name (the abilist
 * records, plus ro.adb.secure / persist.sys.usb.config). Record size, name, offsets and
 * the trie are untouched -- only the short value and its serial length byte change, so
 * the area stays hole-clean for the layout scan. */
static void patch_entry(unsigned char *data, uint32_t used, uint32_t entry, int *patched) {
    if (entry + ENTRY_NAME >= used) return;
    const char *name = (const char *)(data + entry + ENTRY_NAME);
    size_t max = used - (entry + ENTRY_NAME);
    if (strnlen(name, max) >= max) return;             /* name must be NUL-terminated in the area */
    char value[PROP_VALUE_MAX];
    if (!area_patch_value(name, value)) return;
    size_t len = strnlen(value, PROP_VALUE_MAX - 1);
    if (len >= PROP_VALUE_SZ) return;
    unsigned char *info = data + entry;
    uint32_t serial = rd32(data, entry);
    serial &= ~PROP_LONG_FLAG;                             /* force the short-value read path */
    serial = (serial & 0x00FFFFFFu) | ((uint32_t)len << 24);
    memcpy(info, &serial, sizeof serial);
    memset(info + ENTRY_VALUE, 0, PROP_VALUE_SZ);          /* clear old value; NUL-pads */
    memcpy(info + ENTRY_VALUE, value, len);
    ++*patched;
}

/* Walk the bionic trie (AOSP prop_area order), patching every tracked record. */
static void patch_node(unsigned char *data, uint32_t used, uint32_t node, int depth, int *patched) {
    if (depth > 64 || node + NODE_NAME > used) return;
    uint32_t namelen = rd32(data, node);
    if (namelen > 255 || (size_t)node + NODE_NAME + namelen >= used) return;
    uint32_t left = rd32(data, node + NODE_LEFT);
    uint32_t right = rd32(data, node + NODE_RIGHT);
    uint32_t children = rd32(data, node + NODE_CHILDREN);
    uint32_t entry = rd32(data, node + NODE_PROP);
    if (left) patch_node(data, used, left, depth + 1, patched);
    if (entry) patch_entry(data, used, entry, patched);
    if (children) patch_node(data, used, children, depth + 1, patched);
    if (right) patch_node(data, used, right, depth + 1, patched);
}

/*
 * Reentrancy guard. patch_entry() calls real_get() for ro.abispoof.*, and libc's
 * __system_property_get() may itself open the context area that serves those keys.
 * That open lands back here. A per-thread flag lets the nested call pass through
 * (return -1), so libc maps the real context and reads the real ro.abispoof value;
 * the outer call then rewrites the abilist records with it. Without this, a context
 * that is both the one being patched and the one serving ro.abispoof could recurse,
 * and a nested copy/patch could leave the outer walk reading a half-built value.
 */
static __thread int in_prop_patch;

/*
 * A memfd copy of the real area with the abilist records rewritten, or -1 to pass
 * through. The real area is read by mmap(), never read(): a bionic property-area
 * file is built to be mapped (that is how the detector reads it) and need not serve
 * a sequential read(), so the old read() loop could copy nothing and silently fall
 * back to the raw x86 file. fstat() gives the size (lseek(SEEK_END) is avoided).
 */
static int patched_prop_area_fd(const char *path) {
    if (in_prop_patch) return -1;                          /* nested real_get open: pass through */
    int rfd = (int)raw_syscall(SYS_openat, AT_FDCWD, (long)path, O_RDONLY | O_CLOEXEC, 0);
    if (rfd < 0) return -1;
    struct stat64 st;
    if (raw_syscall(SYS_fstat, rfd, (long)&st, 0, 0) != 0) { raw_syscall(SYS_close, rfd, 0, 0, 0); return -1; }
    long size = (long)st.st_size;
    if (size < (long)AREA_HEADER || size > (long)PROP_AREA_MAX) { raw_syscall(SYS_close, rfd, 0, 0, 0); return -1; }
    /* Read the real area exactly as the detector does: mmap it, MAP_SHARED PROT_READ. */
    unsigned char *src = mmap(NULL, (size_t)size, PROT_READ, MAP_SHARED, rfd, 0);
    raw_syscall(SYS_close, rfd, 0, 0, 0);
    if (src == MAP_FAILED) return -1;
    int mfd = (int)raw_syscall(SYS_memfd_create, (long)"p", MFD_CLOEXEC, 0, 0);
    if (mfd < 0) { munmap(src, (size_t)size); return -1; }
    long off = 0;
    while (off < size) {
        long w = raw_syscall(SYS_write, mfd, (long)(src + off), size - off, 0);
        if (w <= 0) break;
        off += w;
    }
    munmap(src, (size_t)size);
    if (off != size) { raw_syscall(SYS_close, mfd, 0, 0, 0); return -1; }
    unsigned char *map = mmap(NULL, (size_t)size, PROT_READ | PROT_WRITE, MAP_SHARED, mfd, 0);
    if (map == MAP_FAILED) { raw_syscall(SYS_close, mfd, 0, 0, 0); return -1; }
    int patched = 0;
    uint32_t used = rd32(map, 0);                          /* header bytes_used */
    if (rd32(map, 8) == PROP_AREA_MAGIC && used >= NODE_NAME && (long)used <= size - (long)AREA_HEADER) {
        in_prop_patch = 1;                                 /* guard the real_get calls below */
        patch_node(map + AREA_HEADER, used, 0, 0, &patched);
        in_prop_patch = 0;
    }
    munmap(map, (size_t)size);
    if (patched == 0) { raw_syscall(SYS_close, mfd, 0, 0, 0); return -1; }
    raw_syscall(SYS_lseek, mfd, 0, 0 /* SEEK_SET */, 0);
    return mfd;
}

/* For an app's libc open of a path we answer ourselves, a read-only fd, else -1. */
static int redirect_open_libc(const char *path) {
    if (is_props(path)) {
        int fd = patched_prop_area_fd(path);              /* raw-area ABI, matches libc */
        if (fd >= 0) return fd;
    }
    int fd = redirect_attr_current(path);                 /* attr/current via libc too */
    if (fd >= 0) return fd;
    /*
     * /proc/self/mountinfo is deliberately NOT answered on the libc path. The
     * startup-preload "historical mntent" probe reads it through fopen() and looks
     * for the real sensitive-partition mount it sampled from the parent's getmntent
     * TLS residue; a synthesized minimal table makes that real partition look absent
     * and raises the Mount DANGER. Passing it through to the real table makes the
     * historical mount present again (an informational observation, not a danger).
     * The runtime scan still reads it through the raw openat syscall above, so it
     * keeps the synthesized peer/minor-clean table, and cross-process views below
     * stay collapsed. /proc/self/mounts stays synthesized: its only libc reader is
     * the getmntent address probe, which needs a parseable first row, not the real
     * one.
     */
    if (proc_self_match(path, "mounts")) return memfd_from(MOUNTS, sizeof MOUNTS - 1);
    if (isolated_process()) {                             /* collapse cross-process mount views to one */
        if (proc_pid_match(path, "mountinfo")) return memfd_from(MOUNTINFO, sizeof MOUNTINFO - 1);
        if (proc_pid_match(path, "mounts")) return memfd_from(MOUNTS, sizeof MOUNTS - 1);
    }
    return -1;
}

/*
 * The property-area files (/dev/__properties__/<context>) a detector stats and
 * reads the SELinux label of. A real device labels each file with its own name
 * (the context) and owns it root:root mode 0444; with SELinux off the label is
 * absent. The label is synthesized from the file name, and the mode/owner are
 * normalized, for app UIDs. The real inode, device and timestamps are kept, so
 * a stable-identity check across two stats still holds.
 */
EXPORT ssize_t lgetxattr(const char *path, const char *name, void *value, size_t size) {
    if (app_process() && is_props(path) && name && !strcmp(name, "security.selinux")) {
        const char *slash = strrchr(path, '/');
        const char *label = slash ? slash + 1 : path;
        size_t need = strlen(label) + 1;           /* include the NUL, as getxattr does */
        if (size == 0) return (ssize_t)need;
        if (need > size) { errno = ERANGE; return -1; }
        memcpy(value, label, need);
        return (ssize_t)need;
    }
    if (!real_lgetxattr) real_lgetxattr = next("lgetxattr");
    return real_lgetxattr ? real_lgetxattr(path, name, value, size) : -1;
}

static void normalize_props_stat(const char *path, struct stat64 *buf) {
    if (!buf || !app_process() || !is_props(path)) return;
    buf->st_mode = (buf->st_mode & ~07777U) | 0444;
    buf->st_uid = 0;
    buf->st_gid = 0;
}

/*
 * /dev/socket/adbd is the init control socket the ADB Runtime detector stats to
 * tell adb is live. For an app it is reported absent (ENOENT), so the detector
 * reads no init socket; the real socket and the running adbd are untouched.
 */
#define ADBD_SOCKET "/dev/socket/adbd"

EXPORT int stat64(const char *path, struct stat64 *buf) {
    if (app_process() && path && !strcmp(path, ADBD_SOCKET)) { errno = ENOENT; return -1; }
    if (!real_stat64) real_stat64 = next("stat64");
    int rc = real_stat64 ? real_stat64(path, buf) : -1;
    if (!rc) normalize_props_stat(path, buf);
    return rc;
}

EXPORT int lstat64(const char *path, struct stat64 *buf) {
    if (app_process() && path && !strcmp(path, ADBD_SOCKET)) { errno = ENOENT; return -1; }
    if (!real_lstat64) real_lstat64 = next("lstat64");
    int rc = real_lstat64 ? real_lstat64(path, buf) : -1;
    if (!rc) normalize_props_stat(path, buf);
    return rc;
}

/*
 * The read-only partitions an app statfs()es. In the container they are overlayfs
 * (a Docker tell); a real phone's are erofs. The filesystem type an app sees for
 * /system and its siblings is reported as erofs. Only these mount points, only
 * for app UIDs, and only when the real type is overlayfs; everything else passes.
 */
#define OVERLAYFS_MAGIC 0x794c7630
#define EROFS_MAGIC 0xE0F5E1E2

static int is_ro_partition(const char *p) {
    static const char *const parts[] = {"/system", "/system_root", "/vendor",
                                        "/product", "/system_ext", "/odm"};
    if (!p) return 0;
    for (size_t i = 0; i < sizeof parts / sizeof *parts; i++)
        if (!strcmp(p, parts[i])) return 1;
    return 0;
}

static int (*real_statfs)(const char *, struct statfs *);
static int (*real_statfs64)(const char *, struct statfs64 *);

EXPORT int statfs(const char *path, struct statfs *buf) {
    if (!real_statfs) real_statfs = next("statfs");
    int rc = real_statfs ? real_statfs(path, buf) : -1;
    if (!rc && buf && app_process() && is_ro_partition(path) &&
        (unsigned long)buf->f_type == OVERLAYFS_MAGIC)
        buf->f_type = (typeof(buf->f_type))EROFS_MAGIC;
    return rc;
}

EXPORT int statfs64(const char *path, struct statfs64 *buf) {
    if (!real_statfs64) real_statfs64 = next("statfs64");
    int rc = real_statfs64 ? real_statfs64(path, buf) : -1;
    if (!rc && buf && app_process() && is_ro_partition(path) &&
        (unsigned long)buf->f_type == OVERLAYFS_MAGIC)
        buf->f_type = (typeof(buf->f_type))EROFS_MAGIC;
    return rc;
}

/* An RTM_GETLINK/RTM_GETNEIGH dump message (type at offset 4 of nlmsghdr). */
static int is_denied_netlink(const void *buf, size_t len) {
    if (!buf || len < 16) return 0;
    unsigned short type;
    memcpy(&type, (const char *)buf + 4, sizeof type);
    return type == RTM_GETLINK_TYPE || type == RTM_GETNEIGH_TYPE;
}

/* True only for an AF_NETLINK/NETLINK_ROUTE socket; stateless, no fd tracking. */
static int is_netlink_route(int fd) {
    if (!real_getsockopt) real_getsockopt = next("getsockopt");
    if (!real_getsockopt) return 0;
    int value;
    socklen_t len = sizeof value;
    if (real_getsockopt(fd, SOL_SOCKET, SO_DOMAIN, &value, &len) || value != AF_NETLINK) return 0;
    len = sizeof value;
    if (real_getsockopt(fd, SOL_SOCKET, SO_PROTOCOL, &value, &len) || value != NETLINK_ROUTE_PROTO) return 0;
    return 1;
}

EXPORT ssize_t sendto(int fd, const void *buf, size_t len, int flags,
                      const struct sockaddr *dest, socklen_t addrlen) {
    if (app_process() && is_denied_netlink(buf, len) && is_netlink_route(fd)) {
        errno = EACCES;
        return -1;
    }
    if (!real_sendto) real_sendto = next("sendto");
    return real_sendto ? real_sendto(fd, buf, len, flags, dest, addrlen) : -1;
}

EXPORT ssize_t sendmsg(int fd, const struct msghdr *msg, int flags) {
    if (app_process() && msg && msg->msg_iovlen > 0 &&
        is_denied_netlink(msg->msg_iov[0].iov_base, msg->msg_iov[0].iov_len) && is_netlink_route(fd)) {
        errno = EACCES;
        return -1;
    }
    if (!real_sendmsg) real_sendmsg = next("sendmsg");
    return real_sendmsg ? real_sendmsg(fd, msg, flags) : -1;
}

/*
 * libc open()/openat() for app processes: a few paths are answered from an
 * in-memory copy (the rewritten property area, the phone-shaped mount tables),
 * every other path passes straight through. A detector reads those paths with
 * libc open, not the raw syscall wrapper, so they are caught here. The dlsym
 * hook answers a lookup of "open"/"openat" with libc's own (not this library's),
 * so a hook detector that resolves the symbol and inspects the owning image sees
 * libc, while the app's real calls still bind here through the preload.
 */
static int (*real_open)(const char *, int, ...);
static int (*real_openat)(int, const char *, int, ...);
static int (*real_open64)(const char *, int, ...);
static int (*real_openat64)(int, const char *, int, ...);

EXPORT int open(const char *path, int flags, ...) {
    mode_t mode = 0;
    if (flags & (O_CREAT | O_TMPFILE)) { va_list ap; va_start(ap, flags); mode = (mode_t)va_arg(ap, int); va_end(ap); }
    if (path && path[0] == '/' && app_process()) { int fd = redirect_open_libc(path); if (fd >= 0) return fd; }
    if (!real_open) real_open = next("open");
    return real_open ? real_open(path, flags, mode) : -1;
}

EXPORT int openat(int dirfd, const char *path, int flags, ...) {
    mode_t mode = 0;
    if (flags & (O_CREAT | O_TMPFILE)) { va_list ap; va_start(ap, flags); mode = (mode_t)va_arg(ap, int); va_end(ap); }
    if (path && path[0] == '/' && app_process()) { int fd = redirect_open_libc(path); if (fd >= 0) return fd; }
    if (!real_openat) real_openat = next("openat");
    return real_openat ? real_openat(dirfd, path, flags, mode) : -1;
}

EXPORT int open64(const char *path, int flags, ...) {
    mode_t mode = 0;
    if (flags & (O_CREAT | O_TMPFILE)) { va_list ap; va_start(ap, flags); mode = (mode_t)va_arg(ap, int); va_end(ap); }
    if (path && path[0] == '/' && app_process()) { int fd = redirect_open_libc(path); if (fd >= 0) return fd; }
    if (!real_open64) real_open64 = next("open64");
    return real_open64 ? real_open64(path, flags, mode) : -1;
}

EXPORT int openat64(int dirfd, const char *path, int flags, ...) {
    mode_t mode = 0;
    if (flags & (O_CREAT | O_TMPFILE)) { va_list ap; va_start(ap, flags); mode = (mode_t)va_arg(ap, int); va_end(ap); }
    if (path && path[0] == '/' && app_process()) { int fd = redirect_open_libc(path); if (fd >= 0) return fd; }
    if (!real_openat64) real_openat64 = next("openat64");
    return real_openat64 ? real_openat64(dirfd, path, flags, mode) : -1;
}

/*
 * The FORTIFY entry points for open()/openat(). Under _FORTIFY_SOURCE, bionic
 * rewrites a 2-argument open() (and 3-argument openat()) whose flags are a
 * compile-time constant without O_CREAT/O_TMPFILE into __open_2()/__openat_2(),
 * which take no mode and never reach open()/openat(). Duck's native property-area
 * reader opens every context file exactly this way -- all with constant flags:
 *   open(path, O_RDONLY|O_CLOEXEC|O_NOFOLLOW)              prop_area_reader.cpp map_area
 *   open(path, O_RDONLY|O_CLOEXEC|O_NONBLOCK|O_NOFOLLOW)   prop_area_file.cpp catalog/scan
 * so it binds __open_2, not open, and libduckdetector.so imports __open_2@LIBC.
 * Because this library only interposed open/openat/open64/openat64, those reads hit
 * the REAL x86 property area and saw the x86-fronted abilist -- the raw-area-vs-libc
 * (and Build-vs-mapped) mismatch that kept System Properties in DANGER and that two
 * earlier builds failed to clear, since patched_prop_area_fd was never reached on
 * this path. Route __open_2/__openat_2 through the same redirect_open_libc so the
 * reader maps the rewritten in-memory copy instead (property_info and other paths
 * fall through unchanged). These are NOT in Duck's Memory hook-probe symbol set
 * {open,openat,read,write,stat,access,readlink,mmap,mprotect,dlopen,dlsym,dlclose},
 * so -- unlike open/openat -- they need no dlsym mask to keep that card clean.
 */
static int (*real__open_2)(const char *, int);
static int (*real__openat_2)(int, const char *, int);

EXPORT int __open_2(const char *path, int flags) {
    if (path && path[0] == '/' && app_process()) { int fd = redirect_open_libc(path); if (fd >= 0) return fd; }
    if (!real__open_2) real__open_2 = next("__open_2");
    return real__open_2 ? real__open_2(path, flags) : -1;
}

EXPORT int __openat_2(int dirfd, const char *path, int flags) {
    if (path && path[0] == '/' && app_process()) { int fd = redirect_open_libc(path); if (fd >= 0) return fd; }
    if (!real__openat_2) real__openat_2 = next("__openat_2");
    return real__openat_2 ? real__openat_2(dirfd, path, flags) : -1;
}

/*
 * The adbd JDWP control channel the ADB Runtime detector probes with one
 * connect() to the abstract AF_UNIX name "\0jdwp-control"; a refusal reads as
 * "listener absent". For an app that one connect is answered with ECONNREFUSED.
 * adbd keeps its real listener and app debugging is otherwise unaffected; every
 * other connect passes through.
 */
static int (*real_connect)(int, const struct sockaddr *, socklen_t);
#define JDWP_CONTROL "jdwp-control"

EXPORT int connect(int fd, const struct sockaddr *addr, socklen_t len) {
    if (app_process() && addr && addr->sa_family == AF_UNIX &&
        len > (socklen_t)(offsetof(struct sockaddr_un, sun_path) + 1)) {
        const struct sockaddr_un *un = (const struct sockaddr_un *)addr;
        size_t namelen = (size_t)len - offsetof(struct sockaddr_un, sun_path) - 1;
        if (un->sun_path[0] == '\0' && namelen == strlen(JDWP_CONTROL) &&
            !memcmp(un->sun_path + 1, JDWP_CONTROL, namelen)) {
            errno = ECONNREFUSED;
            return -1;
        }
    }
    if (!real_connect) real_connect = next("connect");
    return real_connect ? real_connect(fd, addr, len) : -1;
}

/*
 * The raw uname(2). A detector reads the kernel identity through
 * syscall(__NR_uname, &buf) precisely to step around a libc uname() hook, so
 * the syscall wrapper is answered too. Every other syscall number forwards
 * untouched. Internal callers here use raw_syscall(), which goes straight to
 * the real wrapper and never reaches this interposer's uname branch.
 */
EXPORT long syscall(long number, ...) {
    va_list ap;
    va_start(ap, number);
    long a0 = va_arg(ap, long), a1 = va_arg(ap, long), a2 = va_arg(ap, long);
    long a3 = va_arg(ap, long), a4 = va_arg(ap, long), a5 = va_arg(ap, long);
    va_end(ap);
    if (number == SYS_openat && app_process()) {
        int fd = redirect_openat((const char *)(uintptr_t)a1);
        if (fd >= 0) return fd;
    }
    if (!real_syscall) real_syscall = next("syscall");
    if (!real_syscall) return -1;
    long rc = real_syscall(number, a0, a1, a2, a3, a4, a5);
    if (number == SYS_uname && rc == 0)
        apply_kernel_identity((struct utsname *)(uintptr_t)a0);
    return rc;
}

/*
 * NOTE: a SELinux interposer (faking getenforce/is_selinux_enabled/getcon and
 * the /sys/fs/selinux/enforce + /proc/self/attr/current files) was removed. It
 * broke every app launch: faking is_selinux_enabled()=1 made the framework's
 * selinux_android_setcontext() attempt a real context write during zygote
 * specialization, which fails because SELinux is genuinely disabled in the
 * container, so zygote aborted the app (JNI FatalError, signal 6). Any SELinux
 * spoof here must not make the framework attempt real SELinux syscalls. See
 * [[redro-no-hotpatch-live-libc]] and the Duck Detector notes.
 */

/*
 * The translator binds an ARM library's libc calls with dlsym() on libc itself,
 * which skips interposed symbols. Answer those lookups with the functions above.
 * The linker's own entry point keeps the caller's address, so RTLD_NEXT and
 * RTLD_DEFAULT lookups behave exactly as before.
 */
EXPORT void *dlsym(void *handle, const char *symbol) {
    if (!__loader_dlsym) return NULL;
    void *found = __loader_dlsym(handle, symbol, __builtin_return_address(0));
    if (!found || !symbol) return found;
    /*
     * A lookup of "dlsym" itself must resolve into libdl, not here. Because this
     * library is preloaded, __loader_dlsym would otherwise return this very
     * function, and a detector that resolves dlsym and checks the owning image
     * reads it as a linker hook landing outside libdl/linker. Answer with the
     * next loaded dlsym (libdl's); real resolution is unaffected, since that
     * dlsym still finds this library's exports first under RTLD_DEFAULT. The
     * translator only ever asks for uname and the property symbols, never dlsym.
     */
    if (!strcmp(symbol, "dlsym")) { void *real = next("dlsym"); return real ? real : found; }
    if (!strcmp(symbol, "uname")) return (void *)uname;
    if (!strcmp(symbol, "syscall")) return (void *)syscall;
    /*
     * open/openat are exported (to serve the property area and mount tables), but
     * a hook detector resolves them and checks the owning image. Answer with the
     * real libc ones; the app's real calls still bind to this library's exports
     * through the preload, so only the detector's symbol check is satisfied.
     */
    if (!strcmp(symbol, "open") || !strcmp(symbol, "openat") ||
        !strcmp(symbol, "open64") || !strcmp(symbol, "openat64")) {
        void *real = next(symbol);
        return real ? real : found;
    }
    if (strncmp(symbol, "__system_property_", 18) || !resolve()) return found;
    if (found == (void *)real_get) return (void *)__system_property_get;
    if (found == (void *)real_find) return (void *)__system_property_find;
    if (found == (void *)real_read_callback) return (void *)__system_property_read_callback;
    if (found == (void *)real_foreach) return (void *)__system_property_foreach;
    if (found == real_read) return (void *)__system_property_read;
    return found;
}

/*
 * Programs an app starts (a shell, getprop) must see the same properties. The
 * library drops LD_PRELOAD from the environment so apps cannot see it, so it is
 * put back for the new program only, which drops it again when it starts.
 * Nothing here allocates: an app may call these between fork and exec.
 */
#include <sys/syscall.h>

extern char **environ;
static const char PRELOAD[] = "LD_PRELOAD=libfpstate.so";
static int (*real_execvpe)(const char *, char *const[], char *const[]);

__attribute__((constructor)) static void start_view(void) {
    resolve();
    real_uname = next("uname");
    real_syscall = next("syscall");
    real_execvpe = next("execvpe");
}

static size_t count(char *const envp[]) {
    size_t n = 0;
    if (envp) while (envp[n]) n++;
    return n;
}

/* `envp` copied into `out` (count + 2 slots) with the preload entry added. */
static char **with_preload(char *const envp[], char **out) {
    size_t n = 0;
    if (envp)
        for (; envp[n]; n++) {
            if (!strncmp(envp[n], "LD_PRELOAD=", 11)) return (char **)envp;
            out[n] = envp[n];
        }
    out[n] = (char *)PRELOAD;
    out[n + 1] = NULL;
    return out;
}

/*
 * getenforce, for an app, is answered with no output instead of "Disabled".
 *
 * The container runs with SELinux genuinely disabled, so getenforce prints
 * "Disabled", which a detector reads as the strongest possible signal. A real
 * phone is Enforcing. Rather than fake the enforcing state (which would make the
 * framework attempt a real SELinux syscall -- see the note above), the program
 * is replaced with one that prints nothing and exits 0: the mode then reads as
 * indeterminate, not disabled. Scoped to app UIDs and to this one program name.
 */
static char *const GETENFORCE_ARGV[] = {(char *)"true", NULL};

static int is_getenforce(const char *p) {
    if (!p) return 0;
    const char *base = strrchr(p, '/');
    return !strcmp(base ? base + 1 : p, "getenforce");
}

EXPORT int execve(const char *path, char *const argv[], char *const envp[]) {
    if (app_process() && is_getenforce(path)) { path = "/system/bin/true"; argv = GETENFORCE_ARGV; }
    if (!app_process()) return (int)raw_syscall(SYS_execve, (long)path, (long)argv, (long)envp, 0);
    char *env[count(envp) + 2];
    return (int)raw_syscall(SYS_execve, (long)path, (long)argv, (long)with_preload(envp, env), 0);
}

EXPORT int execv(const char *path, char *const argv[]) {
    return execve(path, argv, environ);
}

EXPORT int execvpe(const char *file, char *const argv[], char *const envp[]) {
    if (app_process() && is_getenforce(file)) return execve("/system/bin/true", GETENFORCE_ARGV, envp);
    if (!real_execvpe) return execve(file, argv, envp);
    if (!app_process()) return real_execvpe(file, argv, envp);
    char *env[count(envp) + 2];
    return real_execvpe(file, argv, with_preload(envp, env));
}

EXPORT int execvp(const char *file, char *const argv[]) {
    return execvpe(file, argv, environ);
}
