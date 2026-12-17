/*
 * vulkan.<name>.so for host-GPU (Mesa) mode: a Vulkan HAL module that loads the
 * real Mesa driver (vulkan.intel.so, vulkan.radeon.so, …) and passes every call
 * through, except the physical-device identity, which it rewrites to the
 * profile's GPU:
 *
 *   VkPhysicalDeviceProperties: vendorID, deviceID, deviceType, deviceName,
 *                               driverVersion
 *   VkPhysicalDeviceDriverProperties / VkPhysicalDeviceVulkan12Properties:
 *                               driverID, driverName, driverInfo
 *   vkEnumerateDeviceExtensionProperties: drops host-only extensions
 *                               (VK_INTEL_*, VK_MESA_*)
 *   vkEnumeratePhysicalDevices / ...Groups, in Chromium GPU processes only
 *   ("<pkg>:privileged_process<N>"): leaves out a device without
 *   VK_ANDROID_external_memory_android_hardware_buffer. Chrome requires that
 *   extension on Android but checks for it only after it has committed to
 *   Vulkan, so its device creation fails, it never falls back, and every page
 *   is black. With no usable device, its Vulkan init fails up front and it
 *   runs on GLES, as it does on real Mali phones whose Vulkan init fails.
 *   A driver that has the extension is never hidden.
 *
 * All values live in `redro_vk_cfg`, patched into the binary by gpu_host.py.
 * Freestanding: links only bionic's libc/libdl (stub DT_NEEDED at build time).
 */
typedef unsigned char u8;
typedef unsigned short u16;
typedef unsigned int u32;
typedef unsigned long long u64;
typedef unsigned long size_t;

extern void *dlopen(const char *, int);
extern void *dlsym(void *, const char *);
extern size_t strlen(const char *);
extern int strcmp(const char *, const char *);
extern int strncmp(const char *, const char *, size_t);
extern void *memcpy(void *, const void *, size_t);
extern void *memset(void *, int, size_t);
extern int open(const char *, int, ...);
extern long read(int, void *, size_t);
extern int close(int);

#define RTLD_NOW 2
#define EXPORT __attribute__((visibility("default")))

#ifdef __LP64__
#define HW_DIR "/vendor/lib64/hw/"
typedef u64 hw_reserved_t;
#else
#define HW_DIR "/vendor/lib/hw/"
typedef u32 hw_reserved_t;
#endif

/* ---- libhardware ABI (hardware/libhardware/include/hardware/hardware.h) ---- */
struct hw_module_t;
struct hw_device_t;
struct hw_module_methods_t {
    int (*open)(const struct hw_module_t *, const char *, struct hw_device_t **);
};
struct hw_module_t {
    u32 tag;
    u16 module_api_version;
    u16 hal_api_version;
    const char *id;
    const char *name;
    const char *author;
    struct hw_module_methods_t *methods;
    void *dso;
    hw_reserved_t reserved[32 - 7];
};
struct hw_device_t {
    u32 tag;
    u32 version;
    struct hw_module_t *module;
    hw_reserved_t reserved[12];
    int (*close)(struct hw_device_t *);
};

/* ---- hwvulkan.h ---- */
typedef void (*PFN_vkVoidFunction)(void);
typedef PFN_vkVoidFunction (*PFN_gipa)(void *instance, const char *name);
typedef struct {
    struct hw_device_t common;
    void *EnumerateInstanceExtensionProperties;
    void *CreateInstance;
    PFN_gipa GetInstanceProcAddr;
} hwvulkan_device_t;

/* ---- vulkan_core.h subset ---- */
#define VK_INCOMPLETE 5
#define VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_2_PROPERTIES 52
#define VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_DRIVER_PROPERTIES 1000196000
typedef struct {
    u32 apiVersion, driverVersion, vendorID, deviceID, deviceType;
    char deviceName[256];
    u8 pipelineCacheUUID[16];
    /* limits and sparseProperties follow; untouched */
} VkPhysicalDevicePropertiesHead;
typedef struct VkBaseOutStructure {
    u32 sType;
    struct VkBaseOutStructure *pNext;
} VkBaseOutStructure;
typedef struct {
    u32 sType;
    void *pNext;
    u64 properties_align_anchor; /* VkPhysicalDeviceProperties starts here */
} VkPhysicalDeviceProperties2Head;
typedef struct {
    u32 sType;
    void *pNext;
    u32 driverID;
    char driverName[256];
    char driverInfo[256];
} VkDriverPropsHead; /* same prefix in VkPhysicalDeviceVulkan12Properties */
typedef struct {
    char extensionName[256];
    u32 specVersion;
} VkExtensionProperties;

struct cfg {
    char magic[16];        /* opaque marker located by gpu_host.py */
    char real_hal[48];     /* e.g. "vulkan.intel.so" */
    u32 vendor_id, device_id, device_type, driver_version, driver_id;
    char device_name[256];
    char driver_name[256];
    char driver_info[256];
    char hide[128];        /* space-separated extension prefixes to hide */
};
__attribute__((used)) static struct cfg redro_vk_cfg = {"\x3e\xa7\x02\xd9\x6c\x51\xf4\x88\x1b\xe0\x95\x2a\x7d\xc3\x46\xb1", "", 0, 0, 0, 0, 0, "", "", "",
                                  "VK_INTEL_ VK_MESA_"};

static int lock_word;
static void lock(void) { while (__atomic_exchange_n(&lock_word, 1, __ATOMIC_ACQUIRE)) {} }
static void unlock(void) { __atomic_store_n(&lock_word, 0, __ATOMIC_RELEASE); }

static void set_str(char *dst, const char *src, size_t cap) {
    size_t n = strlen(src);
    if (n >= cap) n = cap - 1;
    memset(dst, 0, cap);
    memcpy(dst, src, n);
}

static void patch_props(VkPhysicalDevicePropertiesHead *p) {
    if (!p) return;
    if (redro_vk_cfg.vendor_id) p->vendorID = redro_vk_cfg.vendor_id;
    if (redro_vk_cfg.device_id) p->deviceID = redro_vk_cfg.device_id;
    if (redro_vk_cfg.device_type) p->deviceType = redro_vk_cfg.device_type;
    if (redro_vk_cfg.driver_version) p->driverVersion = redro_vk_cfg.driver_version;
    if (redro_vk_cfg.device_name[0]) set_str(p->deviceName, redro_vk_cfg.device_name, 256);
}

static void patch_chain(VkBaseOutStructure *s) {
    for (; s; s = s->pNext) {
        if (s->sType == VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_DRIVER_PROPERTIES ||
            s->sType == VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_2_PROPERTIES) {
            VkDriverPropsHead *d = (VkDriverPropsHead *)s;
            if (redro_vk_cfg.driver_id) d->driverID = redro_vk_cfg.driver_id;
            if (redro_vk_cfg.driver_name[0]) set_str(d->driverName, redro_vk_cfg.driver_name, 256);
            if (redro_vk_cfg.driver_info[0]) set_str(d->driverInfo, redro_vk_cfg.driver_info, 256);
        }
    }
}

typedef void (*props_fn)(void *, void *);
typedef int (*enum_fn)(void *, const char *, u32 *, VkExtensionProperties *);
static props_fn r_props, r_props2, r_props2khr;
static enum_fn r_enum;

static void w_props(void *pd, void *p) {
    r_props(pd, p);
    patch_props((VkPhysicalDevicePropertiesHead *)p);
}
static void w_props2_common(props_fn f, void *pd, void *p2) {
    f(pd, p2);
    if (!p2) return;
    VkPhysicalDeviceProperties2Head *h = (VkPhysicalDeviceProperties2Head *)p2;
    patch_props((VkPhysicalDevicePropertiesHead *)&h->properties_align_anchor);
    patch_chain((VkBaseOutStructure *)h->pNext);
}
static void w_props2(void *pd, void *p2) { w_props2_common(r_props2, pd, p2); }
static void w_props2khr(void *pd, void *p2) { w_props2_common(r_props2khr, pd, p2); }

static int hidden(const char *name) {
    const char *p = redro_vk_cfg.hide;
    while (*p) {
        while (*p == ' ') p++;
        const char *q = p;
        while (*q && *q != ' ') q++;
        size_t n = (size_t)(q - p);
        if (n && !strncmp(name, p, n)) return 1;
        p = q;
    }
    return 0;
}

#define EXT_MAX 512
static VkExtensionProperties ext_all[EXT_MAX];

static int w_enum(void *pd, const char *layer, u32 *count, VkExtensionProperties *out) {
    if (layer || !count) return r_enum(pd, layer, count, out);
    lock();
    u32 n = EXT_MAX;
    int rc = r_enum(pd, 0, &n, ext_all);
    if (rc < 0) { unlock(); return rc; }
    u32 kept = 0;
    for (u32 i = 0; i < n; i++)
        if (!hidden(ext_all[i].extensionName)) ext_all[kept++] = ext_all[i];
    if (!out) {
        *count = kept;
        unlock();
        return 0;
    }
    u32 w = *count < kept ? *count : kept;
    memcpy(out, ext_all, w * sizeof *out);
    *count = w;
    unlock();
    return w < kept ? VK_INCOMPLETE : 0;
}

static PFN_gipa r_gipa;

/* ---- Chromium GPU processes: hide devices Chrome cannot use (see header) ---- */
static int chromium_gpu = -1;
static int is_chromium_gpu(void) {
    if (chromium_gpu >= 0) return chromium_gpu;
    char buf[256];
    long n = 0;
    int fd = open("/proc/self/cmdline", 0);
    if (fd >= 0) {
        n = read(fd, buf, sizeof buf - 1);
        close(fd);
    }
    if (n < 0) n = 0;
    buf[n] = 0;                       /* argv[0] = the process name */
    static const char tag[] = ":privileged_process";
    int hit = 0;
    for (long i = 0; buf[i] && !hit; i++)
        if (!strncmp(buf + i, tag, sizeof tag - 1)) hit = 1;
    chromium_gpu = hit;
    return hit;
}

static int has_ahb(void *instance, void *pd) {
    enum_fn e = (enum_fn)r_gipa(instance, "vkEnumerateDeviceExtensionProperties");
    if (!e) return 1;
    lock();
    u32 n = EXT_MAX;
    int found = 0;
    if (e(pd, 0, &n, ext_all) >= 0)
        for (u32 i = 0; i < n && !found; i++)
            if (!strcmp(ext_all[i].extensionName, "VK_ANDROID_external_memory_android_hardware_buffer"))
                found = 1;
    unlock();
    return found;
}

#define PD_MAX 16
typedef int (*enum_pd_fn)(void *, u32 *, void **);
static enum_pd_fn r_enum_pd;

static int w_enum_pd(void *instance, u32 *count, void **out) {
    if (!is_chromium_gpu() || !count) return r_enum_pd(instance, count, out);
    void *all[PD_MAX], *keep[PD_MAX];
    u32 n = PD_MAX, k = 0;
    int rc = r_enum_pd(instance, &n, all);
    if (rc < 0) return rc;
    for (u32 i = 0; i < n; i++)
        if (has_ahb(instance, all[i])) keep[k++] = all[i];
    if (!out) {
        *count = k;
        return 0;
    }
    u32 w = *count < k ? *count : k;
    memcpy(out, keep, w * sizeof *out);
    *count = w;
    return w < k ? VK_INCOMPLETE : 0;
}

typedef struct {
    u32 sType;
    void *pNext;
    u32 physicalDeviceCount;
    void *physicalDevices[32];
    u32 subsetAllocation;
} VkPhysicalDeviceGroupPropertiesHead;
#define VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_GROUP_PROPERTIES 1000070000
typedef int (*enum_groups_fn)(void *, u32 *, VkPhysicalDeviceGroupPropertiesHead *);
static enum_groups_fn r_groups, r_groups_khr;

static int w_groups_common(enum_groups_fn f, void *instance, u32 *count,
                           VkPhysicalDeviceGroupPropertiesHead *out) {
    if (!is_chromium_gpu() || !count) return f(instance, count, out);
    VkPhysicalDeviceGroupPropertiesHead groups_all[PD_MAX];
    u32 n = PD_MAX;
    for (u32 i = 0; i < n; i++) {
        memset(&groups_all[i], 0, sizeof groups_all[i]);
        groups_all[i].sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_GROUP_PROPERTIES;
    }
    int rc = f(instance, &n, groups_all);
    if (rc < 0) return rc;
    u32 k = 0;
    for (u32 i = 0; i < n; i++) {
        int ok = groups_all[i].physicalDeviceCount > 0;
        for (u32 j = 0; j < groups_all[i].physicalDeviceCount && ok; j++)
            ok = has_ahb(instance, groups_all[i].physicalDevices[j]);
        if (ok) groups_all[k++] = groups_all[i];
    }
    if (!out) {
        *count = k;
        return 0;
    }
    u32 w = *count < k ? *count : k;
    for (u32 i = 0; i < w; i++) {      /* keep the caller's sType / pNext */
        out[i].physicalDeviceCount = groups_all[i].physicalDeviceCount;
        memcpy(out[i].physicalDevices, groups_all[i].physicalDevices, sizeof out[i].physicalDevices);
        out[i].subsetAllocation = groups_all[i].subsetAllocation;
    }
    *count = w;
    return w < k ? VK_INCOMPLETE : 0;
}
static int w_groups(void *i, u32 *c, VkPhysicalDeviceGroupPropertiesHead *o) { return w_groups_common(r_groups, i, c, o); }
static int w_groups_khr(void *i, u32 *c, VkPhysicalDeviceGroupPropertiesHead *o) { return w_groups_common(r_groups_khr, i, c, o); }

static PFN_vkVoidFunction w_gipa(void *instance, const char *name) {
    PFN_vkVoidFunction f = r_gipa(instance, name);
    if (!f || !name) return f;
    if (!strcmp(name, "vkEnumeratePhysicalDevices")) {
        r_enum_pd = (enum_pd_fn)f;
        return (PFN_vkVoidFunction)w_enum_pd;
    }
    if (!strcmp(name, "vkEnumeratePhysicalDeviceGroups")) {
        r_groups = (enum_groups_fn)f;
        return (PFN_vkVoidFunction)w_groups;
    }
    if (!strcmp(name, "vkEnumeratePhysicalDeviceGroupsKHR")) {
        r_groups_khr = (enum_groups_fn)f;
        return (PFN_vkVoidFunction)w_groups_khr;
    }
    if (!strcmp(name, "vkGetPhysicalDeviceProperties")) {
        r_props = (props_fn)f;
        return (PFN_vkVoidFunction)w_props;
    }
    if (!strcmp(name, "vkGetPhysicalDeviceProperties2")) {
        r_props2 = (props_fn)f;
        return (PFN_vkVoidFunction)w_props2;
    }
    if (!strcmp(name, "vkGetPhysicalDeviceProperties2KHR")) {
        r_props2khr = (props_fn)f;
        return (PFN_vkVoidFunction)w_props2khr;
    }
    if (!strcmp(name, "vkEnumerateDeviceExtensionProperties")) {
        r_enum = (enum_fn)f;
        return (PFN_vkVoidFunction)w_enum;
    }
    return f;
}

static hwvulkan_device_t wrapped;
static struct hw_device_t *real_dev;

static int w_close(struct hw_device_t *d) {
    (void)d;
    return real_dev && real_dev->close ? real_dev->close(real_dev) : 0;
}

static int w_open(const struct hw_module_t *module, const char *id, struct hw_device_t **out) {
    char path[128];
    size_t n = sizeof(HW_DIR) - 1, m = strlen(redro_vk_cfg.real_hal);
    if (!m || n + m >= sizeof path) return -22;
    memcpy(path, HW_DIR, n);
    memcpy(path + n, redro_vk_cfg.real_hal, m + 1);
    void *h = dlopen(path, RTLD_NOW);
    if (!h) return -2;
    struct hw_module_t *real_mod = (struct hw_module_t *)dlsym(h, "HMI");
    if (!real_mod || !real_mod->methods || !real_mod->methods->open) return -2;
    int rc = real_mod->methods->open(real_mod, id, &real_dev);
    if (rc || !real_dev) return rc ? rc : -2;
    memcpy(&wrapped, real_dev, sizeof wrapped);
    r_gipa = wrapped.GetInstanceProcAddr;
    wrapped.GetInstanceProcAddr = w_gipa;
    wrapped.common.close = w_close;
    wrapped.common.module = (struct hw_module_t *)module;
    *out = &wrapped.common;
    return 0;
}

static struct hw_module_methods_t methods = {w_open};

#define MAKE_TAG(A, B, C, D) (((u32)(A) << 24) | ((u32)(B) << 16) | ((u32)(C) << 8) | (u32)(D))
EXPORT struct hw_module_t HMI = {
    .tag = MAKE_TAG('H', 'W', 'M', 'T'),
    .module_api_version = 0x0001, /* HWVULKAN_MODULE_API_VERSION_0_1 */
    .hal_api_version = 0x0100,    /* HARDWARE_HAL_API_VERSION */
    .id = "vulkan",
    .name = "Vulkan HAL",
    .author = "",
    .methods = &methods,
};
