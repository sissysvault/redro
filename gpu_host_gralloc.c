/*
 * Gralloc front for host-GPU mode (gpu_host.py stages it as the board gralloc).
 *
 * redroid's gbm gralloc (staged next to this as gralloc.gbm.so) only knows a
 * handful of HAL formats: anything else gets gbm fourcc 0 and a zero bytes-per-
 * pixel, and the allocator dies dividing by it. Cameras need three of those
 * formats: YCbCr_420_888 (ImageReader YUV), BLOB (JPEG) and
 * IMPLEMENTATION_DEFINED. This module is a byte copy of the gbm module (its
 * functions keep their state inside the module struct they are handed, so the
 * copy is self-consistent) whose open() wraps the allocator's alloc() to map
 * those formats onto ones gbm handles, and to refuse the rest cleanly:
 *
 *   YCbCr_420_888           -> YV12 (gbm's lock_ycbcr serves YV12)
 *   BLOB  (w bytes x 1)     -> RGBA_8888 rows (one contiguous linear byte buffer)
 *   IMPLEMENTATION_DEFINED  -> YV12 for video encoders, RGBA_8888 otherwise
 *   other unmapped formats  -> -EINVAL (no allocator crash)
 */
typedef __UINT16_TYPE__ uint16_t;
typedef __UINT32_TYPE__ uint32_t;
typedef __UINT64_TYPE__ uint64_t;
typedef __SIZE_TYPE__ size_t;
#define offsetof(t, m) __builtin_offsetof(t, m)

#define EXPORT __attribute__((visibility("default")))

void *dlopen(const char *, int);
void *dlsym(void *, const char *);
void *memcpy(void *, const void *, size_t);

#ifdef __LP64__
#define GBM_PATH "/vendor/lib64/hw/gralloc.gbm.so"
#define MODULE_SIZE 392
typedef uint64_t reserved_t;
#else
#define GBM_PATH "/vendor/lib/hw/gralloc.gbm.so"
#define MODULE_SIZE 184
typedef uint32_t reserved_t;
#endif

struct hw_module_t;
struct hw_device_t;
struct hw_module_methods_t {
    int (*open)(const struct hw_module_t *, const char *, struct hw_device_t **);
};
struct hw_module_t {
    uint32_t tag;
    uint16_t module_api_version, hal_api_version;
    const char *id, *name, *author;
    struct hw_module_methods_t *methods;
    void *dso;
    reserved_t reserved[32 - 7];
};
struct hw_device_t {
    uint32_t tag, version;
    struct hw_module_t *module;
    reserved_t reserved[12];
    int (*close)(struct hw_device_t *);
};
typedef const void *buffer_handle_t;
struct alloc_device_t {
    struct hw_device_t common;
    int (*alloc)(struct alloc_device_t *, int w, int h, int format, int usage,
                 buffer_handle_t *handle, int *stride);
    /* free, dump, reserved: untouched */
};

_Static_assert(sizeof(struct hw_module_t) == (sizeof(void *) == 8 ? 248 : 128), "hw_module_t");
_Static_assert(offsetof(struct alloc_device_t, alloc) == (sizeof(void *) == 8 ? 120 : 64), "alloc");

enum {
    RGBA_8888 = 1, RGBX_8888 = 2, RGB_888 = 3, RGB_565 = 4, BGRA_8888 = 5,
    YCbCr_422_SP = 0x10, YCrCb_420_SP = 0x11, YCbCr_422_I = 0x14, RGBA_FP16 = 0x16,
    BLOB = 0x21, IMPL_DEFINED = 0x22, YCbCr_420_888 = 0x23, RGBA_1010102 = 0x2b,
    YV12 = 0x32315659,
};
#define USAGE_HW_VIDEO_ENCODER 0x00010000
#define EINVAL 22

EXPORT struct { struct hw_module_t common; unsigned char rest[MODULE_SIZE - sizeof(struct hw_module_t)]; }
    HMI __attribute__((aligned(16)));

static struct hw_module_methods_t methods;
static int (*real_open)(const struct hw_module_t *, const char *, struct hw_device_t **);
static int (*real_alloc)(struct alloc_device_t *, int, int, int, int, buffer_handle_t *, int *);

static int w_alloc(struct alloc_device_t *dev, int w, int h, int format, int usage,
                   buffer_handle_t *handle, int *stride) {
    switch (format) {
    case RGBA_8888: case RGBX_8888: case RGB_888: case RGB_565: case BGRA_8888:
    case YCbCr_422_SP: case YCrCb_420_SP: case YCbCr_422_I: case RGBA_FP16:
    case RGBA_1010102: case YV12:
        break;
    case YCbCr_420_888:
        format = YV12;
        break;
    case BLOB: {
        /* w bytes as a contiguous linear RGBA surface: rows of 16-pixel multiples
         * (pitch == width * 4 exactly), at most 4096 wide (Mesa's limit is 16384) */
        int px = (w + 3) / 4;
        if (px < 1) px = 1;
        if (px <= 4096) { w = (px + 15) & ~15; h = 1; }
        else { w = 4096; h = (px + 4095) / 4096; }
        format = RGBA_8888;
        usage |= 0x33;   /* CPU read/write often: keeps the bo linear */
        break;
    }
    case IMPL_DEFINED:
        format = (usage & USAGE_HW_VIDEO_ENCODER) ? YV12 : RGBA_8888;
        break;
    default:
        return -EINVAL;
    }
    return real_alloc(dev, w, h, format, usage, handle, stride);
}

static int w_open(const struct hw_module_t *module, const char *name, struct hw_device_t **dev) {
    int r = real_open(module, name, dev);
    /* "gpu0" is the allocator device; the framebuffer device is left alone */
    if (r == 0 && *dev && name[0] == 'g' && name[1] == 'p' && name[2] == 'u' && name[3] == '0') {
        struct alloc_device_t *a = (struct alloc_device_t *)*dev;
        if (a->alloc != w_alloc) {
            if (!real_alloc) real_alloc = a->alloc;
            a->alloc = w_alloc;
        }
    }
    return r;
}

__attribute__((constructor)) static void init(void) {
    void *h = dlopen(GBM_PATH, 2 /* RTLD_NOW */);
    const struct hw_module_t *gbm = h ? dlsym(h, "HMI") : 0;
    if (!gbm) return;   /* tag stays 0: hw_get_module rejects us instead of crashing */
    memcpy(&HMI, gbm, MODULE_SIZE);
    real_open = gbm->methods->open;
    methods.open = w_open;
    HMI.common.methods = &methods;
}
