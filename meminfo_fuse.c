/*
 * Serve the profile's memory capacity through /proc/meminfo.
 *
 * A FUSE file is bind-mounted over /proc/meminfo. Each open records the
 * caller's UID: app and shell UIDs read the real kernel values scaled to the
 * profile's MemTotal, while system UIDs (lmkd, system_server) read the real
 * file so low-memory handling keeps its true accounting.
 *
 * Freestanding x86-64: raw syscalls only, so the build needs no static libc.
 * Usage: redro-meminfo <profile-total-kib> <mount-dir> [arm64]
 */
#include <linux/fuse.h>

#define O_RDONLY 0
#define O_RDWR 2
#define O_WRONLY 1
#define O_ACCMODE 3
#define O_CLOEXEC 02000000
#define MS_NOSUID 2
#define MS_NODEV 4
#define MS_NOEXEC 8
#define MS_BIND 4096
#define MS_REC 16384
#define MS_SHARED (1 << 20)
#define S_IFDIR 0040000
#define S_IFREG 0100000
#define EINTR 4
#define ENOENT 2
#define EAGAIN 11
#define EACCES 13
#define ENODEV 19
#define EMFILE 24
#define ENOSYS 38
#define SIGCHLD 17
#define WNOHANG 1
#define MNT_DETACH 2

typedef unsigned long size_t;
typedef unsigned long long u64;

static long sys(long n, long a, long b, long c, long d, long e) {
    long ret;
    register long r10 __asm__("r10") = d;
    register long r8 __asm__("r8") = e;
    __asm__ volatile("syscall" : "=a"(ret) : "a"(n), "D"(a), "S"(b), "d"(c), "r"(r10), "r"(r8)
                     : "rcx", "r11", "memory");
    return ret;
}
#define SYS_read 0
#define SYS_write 1
#define SYS_open 2
#define SYS_pread64 17
#define SYS_clone 56
#define SYS_exit 60
#define SYS_wait4 61
#define SYS_mkdir 83
#define SYS_mount 165
#define SYS_umount2 166
#define SYS_rmdir 84
#define SYS_clock_gettime 228

void *memcpy(void *d, const void *s, size_t n) {
    char *o = d; const char *i = s;
    while (n--) *o++ = *i++;
    return d;
}
void *memset(void *d, int c, size_t n) {
    char *o = d;
    while (n--) *o++ = (char)c;
    return d;
}
static size_t slen(const char *s) { size_t n = 0; while (s[n]) n++; return n; }
static int prefix(const char *s, const char *p) {
    while (*p) if (*s++ != *p++) return 0;
    return 1;
}
static int same(const char *a, size_t n, const char *b) { return slen(b) == n && prefix(a, b); }
static char *put_u64(char *o, u64 v) {
    char t[24]; int n = 0;
    do { t[n++] = (char)('0' + v % 10); v /= 10; } while (v);
    while (n) *o++ = t[--n];
    return o;
}
static u64 parse_u64(const char *s) { u64 v = 0; while (*s >= '0' && *s <= '9') v = v * 10 + (u64)(*s++ - '0'); return v; }

static void klog(const char *msg) {
    long fd = sys(SYS_open, (long)"/dev/kmsg", O_WRONLY | O_CLOEXEC, 0, 0, 0);
    if (fd < 0) return;
    char line[160]; char *o = line;
    const char *tag = "redro-meminfo: ";
    while (*tag) *o++ = *tag++;
    while (*msg && o < line + sizeof line - 1) *o++ = *msg++;
    *o++ = '\n';
    sys(SYS_write, fd, (long)line, o - line, 0, 0);
}

static u64 profile_kib;
static int arm64;
static long real_fd;

/* The ARM64 GKI kernel's 39-bit virtual address space. */
#define ARM64_VMALLOC_TOTAL_KIB 263061440ULL

static int scaled_uid(unsigned uid) {
    unsigned app = uid % 100000;
    return app >= 10000 || app == 2000;
}

/* Rewrite each kB field in proportion to MemTotal, keeping procfs column alignment. */
static size_t render(char *out, size_t cap, int scale) {
    static char in[8192];
    long n = sys(SYS_pread64, real_fd, (long)in, sizeof in - 1, 0, 0);
    if (n <= 0) return 0;
    in[n] = 0;
    if (!scale) { memcpy(out, in, (size_t)n); return (size_t)n; }
    u64 real_total = 0;
    if (prefix(in, "MemTotal:")) {
        const char *t = in + 9;
        while (*t == ' ') t++;
        real_total = parse_u64(t);
    }
    if (!real_total) { memcpy(out, in, (size_t)n); return (size_t)n; }
    char *o = out; const char *p = in;
    while (*p && o < out + cap - 64) {
        const char *eol = p; while (*eol && *eol != '\n') eol++;
        const char *colon = p; while (colon < eol && *colon != ':') colon++;
        size_t label = (size_t)(colon - p);
        const char *num = colon + 1; while (num < eol && *num == ' ') num++;
        const char *end = num; while (end < eol && *end >= '0' && *end <= '9') end++;
        int kb = prefix(end, " kB");
        if (arm64 && prefix(p, "DirectMap")) { p = *eol ? eol + 1 : eol; continue; }
        if (colon == eol || end == num) {
            memcpy(o, p, (size_t)(eol - p)); o += eol - p;
        } else {
            u64 v = parse_u64(num);
            if (same(p, label, "MemTotal")) v = profile_kib;
            else if (arm64 && same(p, label, "VmallocTotal")) v = ARM64_VMALLOC_TOTAL_KIB;
            else if (kb && !same(p, label, "Hugepagesize") && !prefix(p, "Vmalloc"))
                v = v * profile_kib / real_total;  /* < 2^64 for up to 256 GiB profiles */
            char digits[24]; char *d = put_u64(digits, v);
            /* procfs prints a 16-column label and an 8-column value; longer
               labels such as HardwareCorrupted keep their own spacing. */
            size_t dl = (size_t)(d - digits);
            memcpy(o, p, label + 1); o += label + 1;
            if (label + 1 < 16) {
                for (size_t pad = label + 1; pad < 16; pad++) *o++ = ' ';
                for (size_t pad = dl; pad < 8; pad++) *o++ = ' ';
            } else {
                size_t field = (size_t)(end - colon - 1);
                for (size_t pad = field > dl ? field - dl : 1; pad; pad--) *o++ = ' ';
            }
            memcpy(o, digits, dl); o += dl;
            memcpy(o, end, (size_t)(eol - end)); o += eol - end;
        }
        if (*eol) *o++ = '\n';
        p = *eol ? eol + 1 : eol;
    }
    return (size_t)(o - out);
}

#define SLOTS 64
static struct { int used, scale; size_t len; char data[8192]; } slot[SLOTS];
static char req[FUSE_MIN_READ_BUFFER + 65536];
static char rep[sizeof(struct fuse_out_header) + 8192];
static long fuse_fd;
static unsigned minor;

static void reply(u64 unique, int error, const void *body, size_t len) {
    struct fuse_out_header *h = (void *)rep;
    h->len = (unsigned)(sizeof *h + len);
    h->error = error;
    h->unique = unique;
    if (len) memcpy(rep + sizeof *h, body, len);
    sys(SYS_write, fuse_fd, (long)rep, h->len, 0, 0);
}

static void fill_attr(struct fuse_attr *a, u64 ino) {
    struct { long s, ns; } now = {0, 0};
    sys(SYS_clock_gettime, 0, (long)&now, 0, 0, 0);
    memset(a, 0, sizeof *a);
    a->ino = ino;
    a->mode = ino == FUSE_ROOT_ID ? S_IFDIR | 0555 : S_IFREG | 0444;
    a->nlink = ino == FUSE_ROOT_ID ? 2 : 1;
    a->blksize = 1024;
    a->atime = a->mtime = a->ctime = (u64)now.s;
    a->atimensec = a->mtimensec = a->ctimensec = (unsigned)now.ns;
}

static void serve(void) {
    for (;;) {
        sys(SYS_wait4, -1, 0, WNOHANG, 0, 0);
        long n = sys(SYS_read, fuse_fd, (long)req, sizeof req, 0, 0);
        if (n == -EINTR || n == -ENOENT || n == -EAGAIN) continue;
        if (n < (long)sizeof(struct fuse_in_header)) { klog("FUSE device closed"); return; }
        struct fuse_in_header *in = (void *)req;
        void *arg = req + sizeof *in;
        switch (in->opcode) {
        case FUSE_INIT: {
            struct fuse_init_in *i = arg;
            struct fuse_init_out o;
            memset(&o, 0, sizeof o);
            minor = i->minor < FUSE_KERNEL_MINOR_VERSION ? i->minor : FUSE_KERNEL_MINOR_VERSION;
            o.major = FUSE_KERNEL_VERSION;
            o.minor = minor;
            o.max_readahead = i->max_readahead;
            o.max_write = 4096;
            reply(in->unique, 0, &o, minor < 23 ? FUSE_COMPAT_22_INIT_OUT_SIZE : sizeof o);
            break;
        }
        case FUSE_LOOKUP: {
            struct fuse_entry_out e;
            if (in->nodeid != FUSE_ROOT_ID || !same(arg, slen(arg), "meminfo")) { reply(in->unique, -ENOENT, 0, 0); break; }
            memset(&e, 0, sizeof e);
            e.nodeid = 2;
            fill_attr(&e.attr, 2);
            reply(in->unique, 0, &e, minor < 9 ? FUSE_COMPAT_ENTRY_OUT_SIZE : sizeof e);
            break;
        }
        case FUSE_GETATTR: {
            struct fuse_attr_out a;
            memset(&a, 0, sizeof a);
            fill_attr(&a.attr, in->nodeid);
            reply(in->unique, 0, &a, minor < 9 ? FUSE_COMPAT_ATTR_OUT_SIZE : sizeof a);
            break;
        }
        case FUSE_OPEN: {
            struct fuse_open_in *i = arg;
            struct fuse_open_out o;
            int s = 0;
            if (in->nodeid != 2 || (i->flags & O_ACCMODE) != O_RDONLY) { reply(in->unique, -EACCES, 0, 0); break; }
            while (s < SLOTS && slot[s].used) s++;
            if (s == SLOTS) { reply(in->unique, -EMFILE, 0, 0); break; }
            slot[s].used = 1;
            slot[s].scale = scaled_uid(in->uid);
            slot[s].len = render(slot[s].data, sizeof slot[s].data, slot[s].scale);
            memset(&o, 0, sizeof o);
            o.fh = (u64)s;
            o.open_flags = FOPEN_DIRECT_IO;
            reply(in->unique, 0, &o, sizeof o);
            break;
        }
        case FUSE_READ: {
            struct fuse_read_in *i = arg;
            if (i->fh >= SLOTS || !slot[i->fh].used) { reply(in->unique, -EACCES, 0, 0); break; }
            if (i->offset == 0)  /* procfs regenerates on each read from the start */
                slot[i->fh].len = render(slot[i->fh].data, sizeof slot[i->fh].data, slot[i->fh].scale);
            size_t len = slot[i->fh].len, off = i->offset < len ? (size_t)i->offset : len;
            size_t count = len - off < i->size ? len - off : i->size;
            reply(in->unique, 0, slot[i->fh].data + off, count);
            break;
        }
        case FUSE_RELEASE: {
            struct fuse_release_in *i = arg;
            if (i->fh < SLOTS) slot[i->fh].used = 0;
            reply(in->unique, 0, 0, 0);
            break;
        }
        case FUSE_OPENDIR: {
            struct fuse_open_out o;
            memset(&o, 0, sizeof o);
            reply(in->unique, 0, &o, sizeof o);
            break;
        }
        case FUSE_FLUSH: case FUSE_RELEASEDIR: case FUSE_READDIR:
            reply(in->unique, 0, 0, 0);
            break;
        case FUSE_FORGET: case FUSE_BATCH_FORGET: case FUSE_INTERRUPT:
            break;
        case FUSE_DESTROY:
            return;
        default:
            reply(in->unique, -ENOSYS, 0, 0);
        }
    }
}

static int run(int argc, char **argv) {
    if (argc < 3) { klog("usage: redro-meminfo <profile-total-kib> <mount-dir> [arm64]"); return 2; }
    profile_kib = parse_u64(argv[1]);
    arm64 = argc > 3 && same(argv[3], slen(argv[3]), "arm64");
    const char *dir = argv[2];
    real_fd = sys(SYS_open, (long)"/proc/meminfo", O_RDONLY | O_CLOEXEC, 0, 0, 0);
    if (real_fd < 0 || !profile_kib) { klog("cannot read /proc/meminfo"); return 1; }
    sys(SYS_mount, (long)"none", (long)"/", 0, MS_REC | MS_SHARED, 0);
    sys(SYS_mkdir, (long)dir, 0755, 0, 0, 0);
    fuse_fd = sys(SYS_open, (long)"/dev/fuse", O_RDWR | O_CLOEXEC, 0, 0, 0);
    if (fuse_fd < 0) { klog("cannot open /dev/fuse"); return 1; }
    char opts[96]; char *o = opts;
    const char *a = "fd=";
    while (*a) *o++ = *a++;
    o = put_u64(o, (u64)fuse_fd);
    a = ",rootmode=40000,user_id=0,group_id=0,allow_other";
    while (*a) *o++ = *a++;
    *o = 0;
    if (sys(SYS_mount, (long)"/dev/fuse", (long)dir, (long)"fuse",
            MS_NOSUID | MS_NODEV | MS_NOEXEC, (long)opts) < 0) { klog("FUSE mount failed"); return 1; }
    char file[256]; size_t dl = slen(dir);
    if (dl > sizeof file - 16) return 1;
    memcpy(file, dir, dl); memcpy(file + dl, "/meminfo", 9);
    /* The bind blocks until this process answers LOOKUP, so a child performs it. */
    long pid = sys(SYS_clone, SIGCHLD, 0, 0, 0, 0);
    if (pid == 0) {
        long r = sys(SYS_mount, (long)file, (long)"/proc/meminfo", 0, MS_BIND, 0);
        if (r < 0) klog("bind over /proc/meminfo failed");
        /* Keep only the /proc/meminfo entry in the mount table. */
        sys(SYS_umount2, (long)dir, MNT_DETACH, 0, 0, 0);
        sys(SYS_rmdir, (long)dir, 0, 0, 0, 0);
        sys(SYS_exit, r < 0, 0, 0, 0, 0);
    }
    serve();
    return 0;
}

__attribute__((used)) static void start_c(long *sp) {
    int argc = (int)sp[0];
    sys(SYS_exit, run(argc, (char **)(sp + 1)), 0, 0, 0, 0);
}

__asm__(".globl _start\n_start:\n  mov %rsp, %rdi\n  and $-16, %rsp\n  call start_c\n  hlt\n");
