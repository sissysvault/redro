/*
 * Give Android a touchscreen input device.
 *
 * A container has no input hardware: scrcpy injects touches straight into the
 * input dispatcher, so InputManager lists only its virtual keyboard. Apps that
 * enumerate InputDevice see a phone without a touch panel, and Chromium reports
 * `pointer: none` to pages instead of a phone's `pointer: coarse`.
 *
 * This registers an idle multi-touch panel through uinput and creates its node
 * in /dev/input (the container's /dev is not devtmpfs). It never sends events.
 * uinput is not namespaced, so the host also lists the device while this runs.
 *
 * Freestanding x86-64: raw syscalls only, so the build needs no static libc.
 * Usage: redro-touch <name> <width> <height>
 */
#include <linux/uinput.h>

#define O_RDONLY 0
#define O_WRONLY 1
#define O_NONBLOCK 04000
#define O_DIRECTORY 0200000
#define O_CLOEXEC 02000000
#define S_IFCHR 0020000
#define AID_INPUT 1004

static long sys(long n, long a, long b, long c) {
    long ret;
    __asm__ volatile("syscall" : "=a"(ret) : "a"(n), "D"(a), "S"(b), "d"(c) : "rcx", "r11", "memory");
    return ret;
}
#define SYS_read 0
#define SYS_write 1
#define SYS_open 2
#define SYS_close 3
#define SYS_ioctl 16
#define SYS_pause 34
#define SYS_exit 60
#define SYS_rename 82
#define SYS_mkdir 83
#define SYS_unlink 87
#define SYS_chmod 90
#define SYS_chown 92
#define SYS_mknod 133
#define SYS_getdents64 217

void *memset(void *d, int c, unsigned long n) {
    char *o = d;
    while (n--) *o++ = (char)c;
    return d;
}
static char *put(char *o, const char *s) { while (*s) *o++ = *s++; *o = 0; return o; }
static unsigned parse(const char **s) {
    unsigned v = 0;
    while (**s >= '0' && **s <= '9') v = v * 10 + (unsigned)(*(*s)++ - '0');
    return v;
}

static void klog(const char *msg) {
    long fd = sys(SYS_open, (long)"/dev/kmsg", O_WRONLY | O_CLOEXEC, 0);
    if (fd < 0) return;
    char line[160];
    char *o = put(line, "redro-touch: ");
    while (*msg && o < line + sizeof line - 2) *o++ = *msg++;
    *o++ = '\n';
    sys(SYS_write, fd, (long)line, o - line);
    sys(SYS_close, fd, 0, 0);
}

static int axis(long fd, int code, int max) {
    struct uinput_abs_setup setup;
    memset(&setup, 0, sizeof setup);
    setup.code = (unsigned short)code;
    setup.absinfo.maximum = max;
    return sys(SYS_ioctl, fd, UI_SET_ABSBIT, code) < 0 || sys(SYS_ioctl, fd, UI_ABS_SETUP, (long)&setup) < 0;
}

struct dirent64 { unsigned long long ino; long long off; unsigned short reclen; unsigned char type; char name[]; };

/* Create /dev/input/eventN for the kernel's /sys/devices/virtual/input/<sysname>/eventN. */
static int make_node(const char *sysname) {
    char dir[128], path[192], buf[1024];
    put(put(dir, "/sys/devices/virtual/input/"), sysname);
    long fd = sys(SYS_open, (long)dir, O_RDONLY | O_DIRECTORY | O_CLOEXEC, 0);
    if (fd < 0) return -1;
    long n = sys(SYS_getdents64, fd, (long)buf, sizeof buf);
    sys(SYS_close, fd, 0, 0);
    for (long at = 0; at < n;) {
        struct dirent64 *entry = (struct dirent64 *)(buf + at);
        at += entry->reclen;
        const char *name = entry->name;
        if (name[0] != 'e' || name[1] != 'v' || name[2] != 'e' || name[3] != 'n' || name[4] != 't') continue;
        put(put(put(put(path, dir), "/"), name), "/dev");
        fd = sys(SYS_open, (long)path, O_RDONLY | O_CLOEXEC, 0);
        if (fd < 0) return -1;
        char number[32];
        long got = sys(SYS_read, fd, (long)number, sizeof number - 1);
        sys(SYS_close, fd, 0, 0);
        if (got <= 0) return -1;
        number[got] = 0;
        const char *cursor = number;
        unsigned major = parse(&cursor);
        if (*cursor++ != ':') return -1;
        unsigned minor = parse(&cursor);
        unsigned long dev = (minor & 0xff) | ((unsigned long)major << 8) | ((unsigned long)(minor & ~0xffu) << 12);
        sys(SYS_mkdir, (long)"/dev/input", 0755, 0);
        put(put(path, "/dev/input/"), name);
        sys(SYS_unlink, (long)path, 0, 0);
        /* InputReader runs in system_server (group input); it only opens the node on creation,
           so the node appears under a private name and is renamed once its access is set. */
        char staged[192];
        put(put(staged, "/dev/.redro-touch-"), name);
        sys(SYS_unlink, (long)staged, 0, 0);
        if (sys(SYS_mknod, (long)staged, S_IFCHR | 0600, (long)dev) < 0) return -1;
        if (sys(SYS_chown, (long)staged, 0, AID_INPUT) < 0 || sys(SYS_chmod, (long)staged, 0660, 0) < 0) return -1;
        return sys(SYS_rename, (long)staged, (long)path, 0) < 0 ? -1 : 0;
    }
    return -1;
}

static int run(int argc, char **argv) {
    if (argc < 4) { klog("usage: redro-touch <name> <width> <height>"); return 2; }
    const char *cursor = argv[2];
    int width = (int)parse(&cursor);
    cursor = argv[3];
    int height = (int)parse(&cursor);
    if (width < 2 || height < 2) { klog("bad panel size"); return 2; }

    long fd = sys(SYS_open, (long)"/dev/uinput", O_WRONLY | O_NONBLOCK | O_CLOEXEC, 0);
    if (fd < 0) { klog("cannot open /dev/uinput; apps will see no touch panel"); return 1; }
    int failed = sys(SYS_ioctl, fd, UI_SET_EVBIT, EV_SYN) < 0
              || sys(SYS_ioctl, fd, UI_SET_EVBIT, EV_KEY) < 0
              || sys(SYS_ioctl, fd, UI_SET_EVBIT, EV_ABS) < 0
              || sys(SYS_ioctl, fd, UI_SET_KEYBIT, BTN_TOUCH) < 0
              || sys(SYS_ioctl, fd, UI_SET_PROPBIT, INPUT_PROP_DIRECT) < 0
              || axis(fd, ABS_MT_SLOT, 9)
              || axis(fd, ABS_MT_TOUCH_MAJOR, 255)
              || axis(fd, ABS_MT_POSITION_X, width - 1)
              || axis(fd, ABS_MT_POSITION_Y, height - 1)
              || axis(fd, ABS_MT_TRACKING_ID, 65535)
              || axis(fd, ABS_MT_PRESSURE, 255);
    struct uinput_setup setup;
    memset(&setup, 0, sizeof setup);
    setup.id.bustype = BUS_I2C;
    for (unsigned i = 0; argv[1][i] && i < sizeof setup.name - 1; i++) setup.name[i] = argv[1][i];
    failed = failed || sys(SYS_ioctl, fd, UI_DEV_SETUP, (long)&setup) < 0
                    || sys(SYS_ioctl, fd, UI_DEV_CREATE, 0) < 0;
    if (failed) { klog("uinput refused the touch panel"); return 1; }

    char sysname[64];
    memset(sysname, 0, sizeof sysname);
    if (sys(SYS_ioctl, fd, UI_GET_SYSNAME(sizeof sysname - 1), (long)sysname) < 0 || make_node(sysname) < 0) {
        klog("touch panel created without a /dev/input node");
        return 1;
    }
    for (;;) sys(SYS_pause, 0, 0, 0);    /* the device lives as long as this descriptor */
}

__attribute__((used)) static void start_c(long *sp) {
    sys(SYS_exit, run((int)sp[0], (char **)(sp + 1)), 0, 0);
    for (;;) {}
}

__asm__(".global _start\n_start:\n  xor %ebp, %ebp\n  mov %rsp, %rdi\n  and $-16, %rsp\n  call start_c\n");
