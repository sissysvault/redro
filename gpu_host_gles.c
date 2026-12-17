/*
 * libGLESv2_<egl>.so / libGLESv1_CM_<egl>.so for host-GPU (Mesa) mode.
 *
 * Android's EGL loader resolves every gl* entry point with dlsym() on this
 * library and falls back to the vendor EGL's eglGetProcAddress() for anything
 * missing. So this library exports only the identity queries; every other GL
 * call goes straight to Mesa (the host GPU) with no wrapper in the path.
 *
 *   GL_VENDOR / GL_RENDERER  -> the profile's strings
 *   GL_VERSION               -> keeps Mesa's real "OpenGL ES[-CM] x.y" (what the
 *                               GPU implements) and replaces " Mesa …" with the
 *                               profile driver's suffix
 *   GL_EXTENSIONS, glGetStringi, GL_NUM_EXTENSIONS
 *                            -> drop host-only extensions (GL_MESA_*, GL_INTEL_*…);
 *                               with a profile list, only the profile GPU's
 *                               extensions that Mesa also implements, in the
 *                               profile's order (desktop formats such as S3TC go)
 *   glGetIntegerv / glGetInteger64v / glGetFloatv
 *                            -> the profile GPU's implementation limits
 *                               (GL_MAX_*); Mesa still enforces its own
 *
 * The strings live in `redro_gles_cfg`, patched into the binary by gpu_host.py.
 * Freestanding: links only bionic's libc/libdl (stub DT_NEEDED at build time).
 */
typedef unsigned int GLenum;
typedef unsigned int GLuint;
typedef int GLint;
typedef unsigned char GLubyte;
typedef float GLfloat;
typedef long long GLint64;

#define GL_VENDOR 0x1F00
#define GL_RENDERER 0x1F01
#define GL_VERSION 0x1F02
#define GL_EXTENSIONS 0x1F03
#define GL_NUM_EXTENSIONS 0x821D
#define GL_MAX_VIEWPORT_DIMS 0x0D3A
#define GL_ALIASED_POINT_SIZE_RANGE 0x846D
#define GL_ALIASED_LINE_WIDTH_RANGE 0x846E

#define RTLD_NOW 2
#define RTLD_NOLOAD 4

#ifdef __LP64__
#define EGL_LIB_DIR "/vendor/lib64/egl/"
#else
#define EGL_LIB_DIR "/vendor/lib/egl/"
#endif

extern void *dlopen(const char *, int);
extern void *dlsym(void *, const char *);
typedef unsigned long size_t;
extern size_t strlen(const char *);
extern char *strstr(const char *, const char *);
extern int strncmp(const char *, const char *, size_t);
extern void *memcpy(void *, const void *, size_t);

#define EXPORT __attribute__((visibility("default")))

struct cfg {
    char magic[16];          /* opaque marker located by gpu_host.py */
    char egl_lib[48];        /* e.g. "libEGL_adreno.so" */
    char vendor[64];
    char renderer[96];
    char version_suffix[192];/* replaces " Mesa …" after "OpenGL ES x.y" */
    char hide[128];          /* space-separated extension prefixes to hide */
    unsigned limit_count;    /* the profile GPU's limits, sorted by pname */
    struct { GLenum pname; GLint value; } limits[192];
    GLfloat ranges[4];       /* aliased line width min,max then point size min,max; 0,0 = keep Mesa's */
    char extensions[8192];   /* the profile GPU's extensions, space-separated; "" = keep Mesa's */
};
__attribute__((used)) static struct cfg redro_gles_cfg = {"\x8f\x1c\x5a\xe3\x27\x90\x4b\xd6\x61\x0e\xb2\x73\xc8\x15\x9d\x44", "", "", "", "", "GL_MESA_ GL_INTEL_", 0, {{0, 0}}, {0, 0, 0, 0}, ""};

/* ---- tiny spinlock (no pthread: its ABI differs between bionic and musl) ---- */
static int lock_word;
static void lock(void) { while (__atomic_exchange_n(&lock_word, 1, __ATOMIC_ACQUIRE)) {} }
static void unlock(void) { __atomic_store_n(&lock_word, 0, __ATOMIC_RELEASE); }

/* ---- real Mesa entry points via the vendor EGL's eglGetProcAddress ---- */
typedef void *(*gpa_fn)(const char *);
static void *real(const char *name) {
    static gpa_fn gpa;
    if (!gpa) {
        char path[128];
        size_t n = sizeof(EGL_LIB_DIR) - 1, m = strlen(redro_gles_cfg.egl_lib);
        if (!m || n + m >= sizeof path) return 0;
        memcpy(path, EGL_LIB_DIR, n);
        memcpy(path + n, redro_gles_cfg.egl_lib, m + 1);
        void *h = dlopen(path, RTLD_NOW | RTLD_NOLOAD);
        if (!h) h = dlopen(path, RTLD_NOW);
        if (h) gpa = (gpa_fn)dlsym(h, "eglGetProcAddress");
        if (!gpa) return 0;
    }
    return gpa(name);
}

typedef const GLubyte *(*getstring_fn)(GLenum);
typedef const GLubyte *(*getstringi_fn)(GLenum, GLuint);
typedef void (*getintegerv_fn)(GLenum, GLint *);
typedef void (*getinteger64v_fn)(GLenum, GLint64 *);
typedef void (*getfloatv_fn)(GLenum, GLfloat *);
static getstring_fn r_getstring;
static getstringi_fn r_getstringi;
static getintegerv_fn r_getintegerv;

static int hidden(const char *ext, size_t len) {
    const char *p = redro_gles_cfg.hide;
    while (*p) {
        while (*p == ' ') p++;
        const char *q = p;
        while (*q && *q != ' ') q++;
        size_t pl = (size_t)(q - p);
        if (pl && pl <= len && !strncmp(ext, p, pl)) return 1;
        p = q;
    }
    return 0;
}

/* ---- GL_VERSION: up to 2 distinct real strings (ES and ES-CM contexts) ---- */
static char ver_buf[2][320];
static const char *ver_src[2];
static size_t ver_srclen[2];

static const char *rewrite_version(const char *s) {
    if (!s || !redro_gles_cfg.version_suffix[0]) return s;
    const char *mesa = strstr(s, " Mesa ");
    if (!mesa) return s;
    size_t keep = (size_t)(mesa - s);
    lock();
    for (int i = 0; i < 2; i++)
        if (ver_src[i] && ver_srclen[i] == keep && !strncmp(ver_src[i], s, keep)) {
            unlock();
            return ver_buf[i];
        }
    int slot = ver_src[0] ? 1 : 0;
    size_t sl = strlen(redro_gles_cfg.version_suffix);
    if (keep + 1 + sl + 1 > sizeof ver_buf[slot]) { unlock(); return s; }
    memcpy(ver_buf[slot], s, keep);
    ver_buf[slot][keep] = ' ';
    memcpy(ver_buf[slot] + keep + 1, redro_gles_cfg.version_suffix, sl + 1);
    /* remember the prefix (kept in our buffer, so it outlives the context) */
    ver_src[slot] = ver_buf[slot];
    ver_srclen[slot] = keep;
    unlock();
    return ver_buf[slot];
}

/* ---- GL_EXTENSIONS string: cache up to 4 filtered variants by content hash ---- */
#define EXT_SLOTS 4
#define EXT_MAX 24576
static char ext_buf[EXT_SLOTS][EXT_MAX];
static unsigned long ext_hash[EXT_SLOTS];
static int ext_next;

/* next space-separated token of *p; returns its length (0 at the end) */
static size_t token(const char **p, const char **start) {
    while (**p == ' ') (*p)++;
    *start = *p;
    while (**p && **p != ' ') (*p)++;
    return (size_t)(*p - *start);
}

static int has_token(const char *list, const char *ext, size_t len) {
    const char *t;
    size_t n;
    while ((n = token(&list, &t)))
        if (n == len && !strncmp(t, ext, len)) return 1;
    return 0;
}

static const char *filter_extensions(const char *s) {
    if (!s) return s;
    unsigned long h = 1469598103934665603UL;
    for (const char *p = s; *p; p++) h = (h ^ (unsigned char)*p) * 1099511628211UL;
    lock();
    for (int i = 0; i < EXT_SLOTS; i++)
        if (ext_hash[i] == h) { unlock(); return ext_buf[i]; }
    int slot = ext_next;
    ext_next = (ext_next + 1) % EXT_SLOTS;
    char *o = ext_buf[slot];
    size_t used = 0, len;
    int profile = redro_gles_cfg.extensions[0] != 0;
    /* walk the profile's list (its order) keeping what Mesa has, or Mesa's own list */
    const char *p = profile ? redro_gles_cfg.extensions : s, *t;
    while ((len = token(&p, &t))) {
        if (hidden(t, len) || (profile && !has_token(s, t, len))) continue;
        if (used + len + 2 > EXT_MAX) { unlock(); return s; }
        memcpy(o + used, t, len);
        used += len;
        o[used++] = ' ';
    }
    o[used] = 0;
    ext_hash[slot] = h;
    unlock();
    return o;
}

/* ---- indexed extensions (ES 3.x): map visible index -> real index ---- */
#define IDX_MAX 1024
static GLuint idx_map[IDX_MAX];
static GLint idx_count = -1, idx_real_total = -1;

static void build_index(void) {
    GLint total = 0;
    if (!r_getintegerv) r_getintegerv = (getintegerv_fn)real("glGetIntegerv");
    if (!r_getstringi) r_getstringi = (getstringi_fn)real("glGetStringi");
    if (!r_getintegerv || !r_getstringi) return;
    r_getintegerv(GL_NUM_EXTENSIONS, &total);
    if (total == idx_real_total && idx_count >= 0) return;
    GLint n = 0;
    if (redro_gles_cfg.extensions[0]) {
        const char *p = redro_gles_cfg.extensions, *t;
        size_t len;
        while ((len = token(&p, &t)) && n < IDX_MAX) {
            if (hidden(t, len)) continue;
            for (GLint i = 0; i < total; i++) {
                const char *e = (const char *)r_getstringi(GL_EXTENSIONS, (GLuint)i);
                if (e && strlen(e) == len && !strncmp(e, t, len)) { idx_map[n++] = (GLuint)i; break; }
            }
        }
    } else {
        for (GLint i = 0; i < total && n < IDX_MAX; i++) {
            const char *e = (const char *)r_getstringi(GL_EXTENSIONS, (GLuint)i);
            if (e && !hidden(e, strlen(e))) idx_map[n++] = (GLuint)i;
        }
    }
    idx_count = n;
    idx_real_total = total;
}

/* ---- implementation limits ---- */
static int limit(GLenum pname, GLint *value) {
    unsigned lo = 0, hi = redro_gles_cfg.limit_count;
    while (lo < hi) {
        unsigned mid = (lo + hi) / 2;
        if (redro_gles_cfg.limits[mid].pname < pname) lo = mid + 1; else hi = mid;
    }
    if (lo >= redro_gles_cfg.limit_count || redro_gles_cfg.limits[lo].pname != pname) return 0;
    *value = redro_gles_cfg.limits[lo].value;
    return 1;
}
/* A query the context rejects (an ES 3 limit on an ES 2 context) leaves the caller's
   memory alone; a marker tells that apart from an answered one. */
#define UNANSWERED 0x5ead7e57

static const GLfloat *range(GLenum pname) {
    const GLfloat *r = pname == GL_ALIASED_LINE_WIDTH_RANGE ? redro_gles_cfg.ranges
                     : pname == GL_ALIASED_POINT_SIZE_RANGE ? redro_gles_cfg.ranges + 2 : 0;
    return r && r[1] > 0 ? r : 0;
}

EXPORT const GLubyte *glGetString(GLenum name) {
    if (!r_getstring) r_getstring = (getstring_fn)real("glGetString");
    const char *s = r_getstring ? (const char *)r_getstring(name) : 0;
    switch (name) {
    case GL_VENDOR:
        return (const GLubyte *)(redro_gles_cfg.vendor[0] && s ? redro_gles_cfg.vendor : s);
    case GL_RENDERER:
        return (const GLubyte *)(redro_gles_cfg.renderer[0] && s ? redro_gles_cfg.renderer : s);
    case GL_VERSION:
        return (const GLubyte *)rewrite_version(s);
    case GL_EXTENSIONS:
        return (const GLubyte *)filter_extensions(s);
    }
    return (const GLubyte *)s;
}

EXPORT const GLubyte *glGetStringi(GLenum name, GLuint index) {
    if (!r_getstringi) r_getstringi = (getstringi_fn)real("glGetStringi");
    if (!r_getstringi) return 0;
    if (name != GL_EXTENSIONS) return r_getstringi(name, index);
    lock();
    build_index();
    GLint n = idx_count;
    GLuint real_index = (n >= 0 && (GLint)index < n) ? idx_map[index] : 0xFFFFFFFFu;
    unlock();
    if (n < 0) return r_getstringi(name, index);
    return r_getstringi(name, real_index); /* out of range -> GL_INVALID_VALUE, NULL */
}

EXPORT void glGetIntegerv(GLenum pname, GLint *data) {
    if (!r_getintegerv) r_getintegerv = (getintegerv_fn)real("glGetIntegerv");
    if (!r_getintegerv) return;
    GLint value;
    if (data && limit(pname, &value)) {
        GLint before = data[0];
        data[0] = UNANSWERED;
        r_getintegerv(pname, data);
        if (data[0] == UNANSWERED) { data[0] = before; return; }
        data[0] = value;
        if (pname == GL_MAX_VIEWPORT_DIMS) data[1] = value;
        return;
    }
    r_getintegerv(pname, data);
    const GLfloat *span = data ? range(pname) : 0;
    if (span) { data[0] = (GLint)span[0]; data[1] = (GLint)span[1]; }
    if (pname == GL_NUM_EXTENSIONS && data) {
        lock();
        build_index();
        if (idx_count >= 0) *data = idx_count;
        unlock();
    }
}

EXPORT void glGetInteger64v(GLenum pname, GLint64 *data) {
    static getinteger64v_fn r;
    if (!r) r = (getinteger64v_fn)real("glGetInteger64v");
    if (!r) return;
    GLint value;
    if (data && limit(pname, &value)) {
        GLint64 before = data[0];
        data[0] = UNANSWERED;
        r(pname, data);
        if (data[0] == UNANSWERED) { data[0] = before; return; }
        data[0] = value;
        if (pname == GL_MAX_VIEWPORT_DIMS) data[1] = value;
        return;
    }
    r(pname, data);
    if (pname == GL_NUM_EXTENSIONS && data) {
        lock();
        build_index();
        if (idx_count >= 0) *data = idx_count;
        unlock();
    }
}

EXPORT void glGetFloatv(GLenum pname, GLfloat *data) {
    static getfloatv_fn r;
    if (!r) r = (getfloatv_fn)real("glGetFloatv");
    if (!r) return;
    GLint value;
    if (data && limit(pname, &value)) {
        union { GLfloat f; unsigned u; } before, probe;
        before.f = data[0];
        probe.u = 0x7fc5ead7;     /* a NaN payload no driver returns */
        data[0] = probe.f;
        r(pname, data);
        probe.f = data[0];
        if (probe.u == 0x7fc5ead7) { data[0] = before.f; return; }
        data[0] = (GLfloat)value;
        if (pname == GL_MAX_VIEWPORT_DIMS) data[1] = (GLfloat)value;
        return;
    }
    r(pname, data);
    const GLfloat *span = data ? range(pname) : 0;
    if (span) { data[0] = span[0]; data[1] = span[1]; }
}
