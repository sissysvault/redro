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
#include <fcntl.h>
#include <stdint.h>
#include <string.h>
#include <sys/syscall.h>
#include <sys/system_properties.h>
#include <sys/utsname.h>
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

EXPORT const prop_info *__system_property_find(const char *name) {
    if (!resolve()) return NULL;
    if (name && app_process() && hidden(name)) return NULL;
    return real_find(name);
}

EXPORT int __system_property_get(const char *name, char *value) {
    if (!resolve()) { if (value) *value = 0; return 0; }
    if (name && value && app_process()) {
        if (hidden(name)) { *value = 0; return 0; }
        if (profile_value(name, value)) return (int)strlen(value);
    }
    return real_get(name, value);
}

struct reader { read_fn callback; void *cookie; };

static void read_view(void *cookie, const char *name, const char *value, uint32_t serial) {
    struct reader *reader = cookie;
    char profile[PROP_VALUE_MAX];
    if (hidden(name)) value = "";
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
static char kern_release[65], kern_version[65];

static void read_line(const char *path, char *out, size_t n) {
    int fd = (int)syscall(SYS_openat, AT_FDCWD, path, O_RDONLY | O_CLOEXEC, 0);
    if (fd < 0) { out[0] = 0; return; }
    ssize_t got = read(fd, out, n - 1);
    syscall(SYS_close, fd);
    if (got < 0) got = 0;
    out[got] = 0;
    char *nl = strchr(out, '\n');
    if (nl) *nl = 0;
}

EXPORT int uname(struct utsname *buf) {
    if (!real_uname) real_uname = next("uname");
    int rc = real_uname ? real_uname(buf) : -1;
    if (rc || !buf || !app_process()) return rc;
    if (!kern_release[0]) read_line("/proc/sys/kernel/osrelease", kern_release, sizeof kern_release);
    if (!kern_version[0]) read_line("/proc/sys/kernel/version", kern_version, sizeof kern_version);
    if (kern_release[0]) { strncpy(buf->release, kern_release, sizeof buf->release - 1); buf->release[sizeof buf->release - 1] = 0; }
    if (kern_version[0]) { strncpy(buf->version, kern_version, sizeof buf->version - 1); buf->version[sizeof buf->version - 1] = 0; }
    strcpy(buf->machine, "aarch64");
    strcpy(buf->nodename, "localhost");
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
#include <stdarg.h>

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
    if (!strcmp(symbol, "uname")) return (void *)uname;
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

EXPORT int execve(const char *path, char *const argv[], char *const envp[]) {
    if (!app_process()) return (int)syscall(SYS_execve, path, argv, envp);
    char *env[count(envp) + 2];
    return (int)syscall(SYS_execve, path, argv, with_preload(envp, env));
}

EXPORT int execv(const char *path, char *const argv[]) {
    return execve(path, argv, environ);
}

EXPORT int execvpe(const char *file, char *const argv[], char *const envp[]) {
    if (!real_execvpe) return execve(file, argv, envp);
    if (!app_process()) return real_execvpe(file, argv, envp);
    char *env[count(envp) + 2];
    return real_execvpe(file, argv, with_preload(envp, env));
}

EXPORT int execvp(const char *file, char *const argv[]) {
    return execvpe(file, argv, environ);
}
