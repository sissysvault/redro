/*
 * Camera provider HAL (AIDL android.hardware.camera.provider@2) that turns the host's
 * V4L2 webcam into the profile's phone cameras.
 *
 *  - Cameras are reported only while a capture-capable /dev/video* exists. With no
 *    webcam the provider lists nothing, and redro's CameraManager fallback keeps
 *    reporting the profile's camera IDs (--camera-spoof), exactly as before.
 *  - Each configured camera (normally "0" = back, "1" = front) is a phone sensor: a
 *    4:3 landscape "sensor" frame with the phone's SENSOR_ORIENTATION. The webcam's
 *    upright view is cropped to portrait and rotated into that frame, so apps that
 *    rotate by the sensor orientation show it upright, and the front camera's preview
 *    is mirrored by the framework as on a phone.
 *  - Frames: MJPEG 30 fps (YUYV fallback) -> I420 (libyuv) -> per-stream crop/scale to
 *    RGBA (preview), YUV_420_888 (ImageReader) or JPEG (libjpeg, with EXIF).
 *
 * Config: /vendor/etc/camera/camera_info.cfg, lines "camera.<id>.<key>=<value>".
 */
#include <aidl/android/hardware/camera/provider/BnCameraProvider.h>
#include <aidl/android/hardware/camera/provider/ICameraProviderCallback.h>
#include <aidl/android/hardware/camera/device/BnCameraDevice.h>
#include <aidl/android/hardware/camera/device/BnCameraDeviceSession.h>
#include <aidl/android/hardware/camera/device/ICameraDeviceCallback.h>
#include <aidl/android/hardware/camera/common/Status.h>

#include <android/hardware_buffer.h>
#include <android/log.h>
#include <system/camera_metadata.h>

#include <linux/videodev2.h>

#include <dirent.h>
#include <fcntl.h>
#include <poll.h>
#include <setjmp.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/system_properties.h>
#include <time.h>
#include <unistd.h>

#include <algorithm>
#include <atomic>
#include <condition_variable>
#include <deque>
#include <fstream>
#include <map>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

extern "C" {
#include <jpeglib.h>

typedef struct native_handle {
    int version, numFds, numInts;
    int data[0];
} native_handle_t;
int AHardwareBuffer_createFromHandle(const AHardwareBuffer_Desc* desc, const native_handle_t* handle,
                                     int32_t method, AHardwareBuffer** out);
binder_status_t AServiceManager_addService(AIBinder* binder, const char* instance);
bool ABinderProcess_setThreadPoolMaxThreadCount(uint32_t n);
void ABinderProcess_startThreadPool(void);
void ABinderProcess_joinThreadPool(void);

/* libyuv (C linkage) */
int MJPGToI420(const uint8_t* sample, size_t sample_size, uint8_t* y, int sy, uint8_t* u, int su,
               uint8_t* v, int sv, int src_w, int src_h, int dst_w, int dst_h);
int YUY2ToI420(const uint8_t* src, int src_stride, uint8_t* y, int sy, uint8_t* u, int su, uint8_t* v,
               int sv, int w, int h);
int I420Scale(const uint8_t* sy_, int ssy, const uint8_t* su_, int ssu, const uint8_t* sv_, int ssv,
              int sw, int sh, uint8_t* dy, int dsy, uint8_t* du, int dsu, uint8_t* dv, int dsv, int dw,
              int dh, int filter);
int I420Rotate(const uint8_t* sy_, int ssy, const uint8_t* su_, int ssu, const uint8_t* sv_, int ssv,
               uint8_t* dy, int dsy, uint8_t* du, int dsu, uint8_t* dv, int dsv, int w, int h, int mode);
int I420ToABGR(const uint8_t* sy_, int ssy, const uint8_t* su_, int ssu, const uint8_t* sv_, int ssv,
               uint8_t* dst, int dst_stride, int w, int h);
}
#define CREATE_FROM_HANDLE_METHOD_CLONE 3
enum {   /* system/graphics.h */
    HAL_PIXEL_FORMAT_RGBA_8888 = 1,
    HAL_PIXEL_FORMAT_BLOB = 0x21,
    HAL_PIXEL_FORMAT_IMPLEMENTATION_DEFINED = 0x22,
    HAL_PIXEL_FORMAT_YCbCr_420_888 = 0x23,
};
#define FILTER_BILINEAR 2

using namespace aidl::android::hardware::camera;
using aidl::android::hardware::common::NativeHandle;
using aidl::android::hardware::common::fmq::MQDescriptor;
using aidl::android::hardware::common::fmq::SynchronizedReadWrite;
using aidl::android::hardware::graphics::common::BufferUsage;
using aidl::android::hardware::graphics::common::Dataspace;
using aidl::android::hardware::graphics::common::PixelFormat;
using common::Status;
using ndk::ScopedAStatus;

#define LOG_TAG "CameraProvider"
#define ALOGI(...) __android_log_print(ANDROID_LOG_INFO, LOG_TAG, __VA_ARGS__)
#define ALOGW(...) __android_log_print(ANDROID_LOG_WARN, LOG_TAG, __VA_ARGS__)
#define ALOGE(...) __android_log_print(ANDROID_LOG_ERROR, LOG_TAG, __VA_ARGS__)

static ScopedAStatus fail(Status s) { return ScopedAStatus::fromServiceSpecificError((int32_t)s); }

static int64_t boottime_ns() {
    timespec ts;
    clock_gettime(CLOCK_BOOTTIME, &ts);
    return (int64_t)ts.tv_sec * 1000000000LL + ts.tv_nsec;
}

// ------------------------------------------------------------------ config

struct CamCfg {
    std::string id;
    bool front = false;
    int orientation = 90;
    int pw = 4000, ph = 3000;           // pixel array
    float focal = 6.3f, aperture = 1.7f;
    float sw_mm = 9.6f, sh_mm = 7.2f;   // physical sensor size
    float min_focus = 10.0f;            // diopters
    bool flash = true;
};

static std::vector<CamCfg> load_config() {
    std::map<std::string, CamCfg> cams;
    std::ifstream f("/vendor/etc/camera/camera_info.cfg");
    std::string line;
    while (std::getline(f, line)) {
        if (line.empty() || line[0] == '#') continue;
        auto eq = line.find('=');
        if (eq == std::string::npos || line.compare(0, 7, "camera.") != 0) continue;
        std::string key = line.substr(7, eq - 7), val = line.substr(eq + 1);
        auto dot = key.find('.');
        if (dot == std::string::npos) continue;
        std::string id = key.substr(0, dot), k = key.substr(dot + 1);
        CamCfg& c = cams[id];
        c.id = id;
        if (k == "facing") c.front = (val == "front");
        else if (k == "orientation") c.orientation = atoi(val.c_str());
        else if (k == "pixel_array") sscanf(val.c_str(), "%dx%d", &c.pw, &c.ph);
        else if (k == "focal_length") c.focal = strtof(val.c_str(), nullptr);
        else if (k == "aperture") c.aperture = strtof(val.c_str(), nullptr);
        else if (k == "physical_size") sscanf(val.c_str(), "%fx%f", &c.sw_mm, &c.sh_mm);
        else if (k == "min_focus") c.min_focus = strtof(val.c_str(), nullptr);
        else if (k == "flash") c.flash = (val == "1" || val == "true");
    }
    std::vector<CamCfg> out;
    for (auto& [id, c] : cams) out.push_back(c);
    if (out.empty()) {   // the two cameras every phone profile declares
        CamCfg b; b.id = "0";
        CamCfg fr; fr.id = "1"; fr.front = true; fr.orientation = 270; fr.pw = 3648; fr.ph = 2736;
        fr.focal = 3.0f; fr.aperture = 2.2f; fr.sw_mm = 5.8f; fr.sh_mm = 4.3f; fr.flash = false;
        out = {b, fr};
    }
    std::sort(out.begin(), out.end(), [](auto& a, auto& b) { return a.id < b.id; });
    return out;
}

// ------------------------------------------------------------------ metadata

struct Meta {
    struct Entry { uint8_t type; size_t count; std::vector<uint8_t> data; };
    std::map<uint32_t, Entry> e;

    template <typename T> void set(uint32_t tag, const T* v, size_t n) {
        int type = get_camera_metadata_tag_type(tag);
        if (type < 0) return;
        Entry& x = e[tag];
        x.type = (uint8_t)type;
        x.count = n;
        x.data.assign((const uint8_t*)v, (const uint8_t*)v + n * sizeof(T));
    }
    template <typename T> void set(uint32_t tag, std::initializer_list<T> v) { set(tag, v.begin(), v.size()); }
    void set1u8(uint32_t tag, uint8_t v) { set(tag, &v, 1); }
    void set1i32(uint32_t tag, int32_t v) { set(tag, &v, 1); }
    void set1i64(uint32_t tag, int64_t v) { set(tag, &v, 1); }
    void set1f(uint32_t tag, float v) { set(tag, &v, 1); }
    bool has(uint32_t tag) const { return e.count(tag) != 0; }
    template <typename T> T get(uint32_t tag, T def, size_t i = 0) const {
        auto it = e.find(tag);
        if (it == e.end() || it->second.count <= i) return def;
        T v;
        memcpy(&v, it->second.data.data() + i * sizeof(T), sizeof(T));
        return v;
    }

    std::vector<uint8_t> serialize() const {
        size_t data = 0;
        for (auto& [t, x] : e) data += calculate_camera_metadata_entry_data_size(x.type, x.count);
        camera_metadata_t* m = allocate_camera_metadata(e.size() + 1, data + 16);
        for (auto& [t, x] : e) add_camera_metadata_entry(m, t, x.data.data(), x.count);
        sort_camera_metadata(m);
        const uint8_t* p = (const uint8_t*)m;
        std::vector<uint8_t> out(p, p + get_camera_metadata_size(m));
        free_camera_metadata(m);
        return out;
    }
    static bool parse(const std::vector<uint8_t>& raw, Meta* out) {
        if (raw.empty()) return false;
        std::vector<uint64_t> aligned((raw.size() + 7) / 8);
        memcpy(aligned.data(), raw.data(), raw.size());
        auto* m = (const camera_metadata_t*)aligned.data();
        size_t expected = raw.size();
        if (validate_camera_metadata_structure(m, &expected) != 0) return false;
        size_t n = get_camera_metadata_entry_count(m);
        for (size_t i = 0; i < n; i++) {
            camera_metadata_ro_entry_t en;
            if (get_camera_metadata_ro_entry(m, i, &en) != 0) continue;
            Entry& x = out->e[en.tag];
            x.type = en.type;
            x.count = en.count;
            static const size_t kTypeSize[] = {1, 4, 4, 8, 8, 8};   // byte int32 float int64 double rational
            if (en.type >= sizeof kTypeSize / sizeof *kTypeSize) continue;
            size_t bytes = kTypeSize[en.type] * en.count;
            x.data.assign(en.data.u8, en.data.u8 + bytes);
        }
        return true;
    }
};

// ------------------------------------------------------------------ webcam

static bool is_capture_device(const char* path, bool* mjpeg) {
    int fd = open(path, O_RDWR | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) return false;
    v4l2_capability cap{};
    bool ok = ioctl(fd, VIDIOC_QUERYCAP, &cap) == 0 &&
              ((cap.capabilities & V4L2_CAP_DEVICE_CAPS) ? cap.device_caps : cap.capabilities) &
                      V4L2_CAP_VIDEO_CAPTURE;
    bool yuyv = false, mj = false;
    for (int i = 0; ok; i++) {
        v4l2_fmtdesc d{};
        d.index = i;
        d.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
        if (ioctl(fd, VIDIOC_ENUM_FMT, &d) != 0) break;
        if (d.pixelformat == V4L2_PIX_FMT_MJPEG) mj = true;
        if (d.pixelformat == V4L2_PIX_FMT_YUYV) yuyv = true;
    }
    close(fd);
    if (mjpeg) *mjpeg = mj;
    return ok && (mj || yuyv);
}

static std::string find_webcam() {
    std::vector<std::string> nodes;
    if (DIR* d = opendir("/dev")) {
        while (dirent* e = readdir(d))
            if (!strncmp(e->d_name, "video", 5)) nodes.push_back(std::string("/dev/") + e->d_name);
        closedir(d);
    }
    std::sort(nodes.begin(), nodes.end(), [](auto& a, auto& b) {
        return atoi(a.c_str() + 10) < atoi(b.c_str() + 10);
    });
    for (auto& n : nodes) {
        chmod(n.c_str(), 0660);   // docker copies host nodes as root:video
        chown(n.c_str(), 1000 /*system*/, 1006 /*camera*/);
        if (is_capture_device(n.c_str(), nullptr)) return n;
    }
    return "";
}

struct I420 {
    int w = 0, h = 0;
    std::vector<uint8_t> buf;
    void alloc(int W, int H) {
        w = W; h = H;
        buf.assign((size_t)w * h * 3 / 2, 0);
        memset(buf.data(), 16, (size_t)w * h);
        memset(buf.data() + (size_t)w * h, 128, (size_t)w * h / 2);
    }
    uint8_t* y() { return buf.data(); }
    uint8_t* u() { return buf.data() + (size_t)w * h; }
    uint8_t* v() { return buf.data() + (size_t)w * h * 5 / 4; }
};

// Sensor frame size (landscape, 4:3): the portrait slice of a 1280x720 webcam view.
static constexpr int kSensorW = 960, kSensorH = 720;

class Webcam {
  public:
    bool start(const std::string& node, bool front) {
        stop();
        front_ = front;
        fd_ = open(node.c_str(), O_RDWR | O_CLOEXEC);
        if (fd_ < 0) return false;
        bool mjpeg = false;
        is_capture_device(node.c_str(), &mjpeg);
        if (!configure(mjpeg ? V4L2_PIX_FMT_MJPEG : V4L2_PIX_FMT_YUYV)) {
            if (!mjpeg || !configure(V4L2_PIX_FMT_YUYV)) { close(fd_); fd_ = -1; return false; }
        }
        {
            std::lock_guard<std::mutex> lk(mu_);
            frame_.alloc(kSensorW, kSensorH);
            seq_ = 0;
        }
        run_ = true;
        th_ = std::thread([this] { loop(); });
        ALOGI("webcam %s %dx%d %s", node.c_str(), cw_, ch_, fmt_ == V4L2_PIX_FMT_MJPEG ? "MJPEG" : "YUYV");
        return true;
    }
    void stop() {
        run_ = false;
        if (th_.joinable()) th_.join();
        if (fd_ >= 0) {
            int type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
            ioctl(fd_, VIDIOC_STREAMOFF, &type);
            for (auto& m : maps_) munmap(m.first, m.second);
            maps_.clear();
            close(fd_);
            fd_ = -1;
        }
    }
    // Copy the newest sensor frame (waits up to 200 ms for one newer than *seq).
    int64_t latest(I420* out, uint64_t* seq) {
        std::unique_lock<std::mutex> lk(mu_);
        cv_.wait_for(lk, std::chrono::milliseconds(200), [&] { return seq_ > *seq; });
        *seq = seq_;
        *out = frame_;
        return ts_ ? ts_ : boottime_ns();
    }
    ~Webcam() { stop(); }

  private:
    bool configure(uint32_t fourcc) {
        // the largest size up to 1280x720 that is not slower than the best rate
        v4l2_frmsizeenum fs{};
        int bw = 0, bh = 0;
        for (fs.index = 0, fs.pixel_format = fourcc; ioctl(fd_, VIDIOC_ENUM_FRAMESIZES, &fs) == 0; fs.index++) {
            if (fs.type != V4L2_FRMSIZE_TYPE_DISCRETE) continue;
            int w = fs.discrete.width, h = fs.discrete.height;
            if (w > 1280 || h > 720) continue;
            if (fourcc == V4L2_PIX_FMT_YUYV && (long)w * h > 640L * 480) continue;   // YUYV is slow above VGA
            if ((long)w * h > (long)bw * bh) { bw = w; bh = h; }
        }
        if (!bw) return false;
        v4l2_format f{};
        f.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
        f.fmt.pix.width = bw;
        f.fmt.pix.height = bh;
        f.fmt.pix.pixelformat = fourcc;
        f.fmt.pix.field = V4L2_FIELD_ANY;
        if (ioctl(fd_, VIDIOC_S_FMT, &f) != 0 || f.fmt.pix.pixelformat != fourcc) return false;
        cw_ = f.fmt.pix.width;
        ch_ = f.fmt.pix.height;
        stride_ = f.fmt.pix.bytesperline;
        fmt_ = fourcc;
        // hold the frame rate in low light, as a phone preview does
        v4l2_control ctl{V4L2_CID_EXPOSURE_AUTO_PRIORITY, 0};
        ioctl(fd_, VIDIOC_S_CTRL, &ctl);
        v4l2_streamparm p{};
        p.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
        p.parm.capture.timeperframe = {1, 30};
        ioctl(fd_, VIDIOC_S_PARM, &p);
        v4l2_requestbuffers rb{};
        rb.count = 4;
        rb.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
        rb.memory = V4L2_MEMORY_MMAP;
        if (ioctl(fd_, VIDIOC_REQBUFS, &rb) != 0 || rb.count < 2) return false;
        for (uint32_t i = 0; i < rb.count; i++) {
            v4l2_buffer b{};
            b.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
            b.memory = V4L2_MEMORY_MMAP;
            b.index = i;
            if (ioctl(fd_, VIDIOC_QUERYBUF, &b) != 0) return false;
            void* m = mmap(nullptr, b.length, PROT_READ | PROT_WRITE, MAP_SHARED, fd_, b.m.offset);
            if (m == MAP_FAILED) return false;
            maps_.push_back({m, b.length});
            ioctl(fd_, VIDIOC_QBUF, &b);
        }
        int type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
        return ioctl(fd_, VIDIOC_STREAMON, &type) == 0;
    }

    void loop() {
        I420 cam, slice, sensor;
        cam.alloc(cw_, ch_);
        // portrait slice: full height, width = height * 3/4
        int sh = ch_ & ~1, sw = (sh * 3 / 4) & ~1;
        if (sw > cw_) sw = cw_ & ~1;
        int sx = ((cw_ - sw) / 2) & ~1;
        sensor.alloc(kSensorW, kSensorH);
        I420 rotated;
        rotated.alloc(sh, sw);   // after rotation: landscape sh x sw
        while (run_) {
            pollfd p{fd_, POLLIN, 0};
            if (poll(&p, 1, 200) <= 0) continue;
            v4l2_buffer b{};
            b.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
            b.memory = V4L2_MEMORY_MMAP;
            if (ioctl(fd_, VIDIOC_DQBUF, &b) != 0) continue;
            int64_t ts = boottime_ns();
            const uint8_t* src = (const uint8_t*)maps_[b.index].first;
            int r;
            if (fmt_ == V4L2_PIX_FMT_MJPEG)
                r = MJPGToI420(src, b.bytesused, cam.y(), cw_, cam.u(), cw_ / 2, cam.v(), cw_ / 2, cw_, ch_, cw_, ch_);
            else
                r = YUY2ToI420(src, stride_, cam.y(), cw_, cam.u(), cw_ / 2, cam.v(), cw_ / 2, cw_, ch_);
            ioctl(fd_, VIDIOC_QBUF, &b);
            if (r != 0) continue;
            // crop the centred portrait slice and rotate it into the sensor's landscape frame:
            // back (orientation 90) needs the scene turned 90 CCW, front (270, mirrored by
            // the framework) 90 CW.
            const uint8_t* y0 = cam.y() + sx;
            const uint8_t* u0 = cam.u() + sx / 2;
            const uint8_t* v0 = cam.v() + sx / 2;
            I420Rotate(y0, cw_, u0, cw_ / 2, v0, cw_ / 2, rotated.y(), sh, rotated.u(), sh / 2, rotated.v(), sh / 2,
                       sw, sh, front_ ? 90 : 270);
            I420Scale(rotated.y(), sh, rotated.u(), sh / 2, rotated.v(), sh / 2, sh, sw, sensor.y(), kSensorW,
                      sensor.u(), kSensorW / 2, sensor.v(), kSensorW / 2, kSensorW, kSensorH, FILTER_BILINEAR);
            {
                std::lock_guard<std::mutex> lk(mu_);
                std::swap(frame_.buf, sensor.buf);
                ts_ = ts;
                seq_++;
            }
            cv_.notify_all();
        }
    }

    int fd_ = -1, cw_ = 0, ch_ = 0, stride_ = 0;
    uint32_t fmt_ = 0;
    bool front_ = false;
    std::vector<std::pair<void*, size_t>> maps_;
    std::atomic<bool> run_{false};
    std::thread th_;
    std::mutex mu_;
    std::condition_variable cv_;
    I420 frame_;
    uint64_t seq_ = 0;
    int64_t ts_ = 0;
};

// ------------------------------------------------------------------ jpeg

struct JpegErr {
    jpeg_error_mgr mgr;
    jmp_buf jb;
};
static void jpeg_fail(j_common_ptr c) { longjmp(((JpegErr*)c->err)->jb, 1); }

static void put16(std::vector<uint8_t>& b, uint16_t v) { b.push_back(v >> 8); b.push_back(v & 0xff); }
static void put32(std::vector<uint8_t>& b, uint32_t v) { put16(b, v >> 16); put16(b, v & 0xffff); }

// Minimal EXIF (big-endian TIFF, IFD0): Make, Model, Orientation, DateTime.
static std::vector<uint8_t> make_exif(int orientation_deg) {
    char make[PROP_VALUE_MAX] = "", model[PROP_VALUE_MAX] = "";
    __system_property_get("ro.product.manufacturer", make);
    __system_property_get("ro.product.model", model);
    char dt[20];
    time_t now = time(nullptr);
    struct tm tm;
    localtime_r(&now, &tm);
    strftime(dt, sizeof dt, "%Y:%m:%d %H:%M:%S", &tm);
    uint16_t orient = orientation_deg == 90 ? 6 : orientation_deg == 180 ? 3 : orientation_deg == 270 ? 8 : 1;
    struct Ascii { uint16_t tag; std::string s; };
    std::vector<Ascii> strs = {{0x010F, make}, {0x0110, model}, {0x0132, dt}};
    const uint16_t n = 4;
    uint32_t data_off = 8 + 2 + n * 12 + 4;
    std::vector<uint8_t> t = {'M', 'M', 0, 42};
    put32(t, 8);
    put16(t, n);
    std::vector<uint8_t> data;
    auto ascii = [&](const Ascii& a) {
        uint32_t len = a.s.size() + 1;
        put16(t, a.tag); put16(t, 2); put32(t, len);
        if (len <= 4) { for (uint32_t i = 0; i < 4; i++) t.push_back(i < a.s.size() ? a.s[i] : 0); }
        else { put32(t, data_off + data.size()); data.insert(data.end(), a.s.begin(), a.s.end()); data.push_back(0);
               if (data.size() & 1) data.push_back(0); }
    };
    ascii(strs[0]);
    ascii(strs[1]);
    put16(t, 0x0112); put16(t, 3); put32(t, 1); put16(t, orient); put16(t, 0);
    ascii(strs[2]);
    put32(t, 0);
    t.insert(t.end(), data.begin(), data.end());
    std::vector<uint8_t> exif = {'E', 'x', 'i', 'f', 0, 0};
    exif.insert(exif.end(), t.begin(), t.end());
    return exif;
}

// Encode I420 (stride == width, width/height even) into dst; returns bytes or 0.
static size_t encode_jpeg(I420& img, int quality, int orientation, uint8_t* dst, size_t cap) {
    jpeg_compress_struct c{};
    JpegErr err;
    c.err = jpeg_std_error(&err.mgr);
    err.mgr.error_exit = jpeg_fail;
    unsigned char* out = nullptr;
    unsigned long outsize = 0;
    if (setjmp(err.jb)) {
        jpeg_destroy_compress(&c);
        free(out);
        return 0;
    }
    jpeg_create_compress(&c);
    jpeg_mem_dest(&c, &out, &outsize);
    c.image_width = img.w;
    c.image_height = img.h;
    c.input_components = 3;
    c.in_color_space = JCS_YCbCr;
    jpeg_set_defaults(&c);
    jpeg_set_quality(&c, quality, TRUE);
    c.raw_data_in = TRUE;
    c.dct_method = JDCT_ISLOW;
    c.comp_info[0].h_samp_factor = 2; c.comp_info[0].v_samp_factor = 2;
    c.comp_info[1].h_samp_factor = 1; c.comp_info[1].v_samp_factor = 1;
    c.comp_info[2].h_samp_factor = 1; c.comp_info[2].v_samp_factor = 1;
    jpeg_start_compress(&c, TRUE);
    auto exif = make_exif(orientation);
    jpeg_write_marker(&c, JPEG_APP0 + 1, exif.data(), exif.size());
    JSAMPROW yr[16], ur[8], vr[8];
    JSAMPARRAY planes[3] = {yr, ur, vr};
    int cw = img.w / 2, ch = img.h / 2;
    // raw input reads whole MCUs: pad to 16 columns with a scratch row copy where needed
    int padw = (img.w + 15) & ~15;
    std::vector<uint8_t> ypad(padw * 16), upad(padw / 2 * 8), vpad(padw / 2 * 8);
    while (c.next_scanline < c.image_height) {
        int row = c.next_scanline;
        for (int i = 0; i < 16; i++) {
            int r = std::min(row + i, img.h - 1);
            memcpy(&ypad[i * padw], img.y() + (size_t)r * img.w, img.w);
            memset(&ypad[i * padw + img.w], ypad[i * padw + img.w - 1], padw - img.w);
            yr[i] = &ypad[i * padw];
        }
        for (int i = 0; i < 8; i++) {
            int r = std::min(row / 2 + i, ch - 1);
            memcpy(&upad[i * padw / 2], img.u() + (size_t)r * cw, cw);
            memcpy(&vpad[i * padw / 2], img.v() + (size_t)r * cw, cw);
            memset(&upad[i * padw / 2 + cw], upad[i * padw / 2 + cw - 1], padw / 2 - cw);
            memset(&vpad[i * padw / 2 + cw], vpad[i * padw / 2 + cw - 1], padw / 2 - cw);
            ur[i] = &upad[i * padw / 2];
            vr[i] = &vpad[i * padw / 2];
        }
        jpeg_write_raw_data(&c, planes, 16);
    }
    jpeg_finish_compress(&c);
    jpeg_destroy_compress(&c);
    size_t n = outsize <= cap ? outsize : 0;
    if (n) memcpy(dst, out, n);
    free(out);
    return n;
}

// ------------------------------------------------------------------ stream sizes

struct Size { int w, h; };
static std::vector<Size> processed_sizes(const CamCfg& c) {
    static const Size all[] = {{1920, 1440}, {1920, 1080}, {1440, 1080}, {1280, 960}, {1280, 720},
                               {1088, 1088}, {1024, 768}, {960, 720}, {800, 600}, {720, 480},
                               {640, 480}, {640, 360}, {352, 288}, {320, 240}, {176, 144}};
    std::vector<Size> v;
    for (auto s : all) if (s.w <= c.pw && s.h <= c.ph) v.push_back(s);
    return v;
}
static std::vector<Size> jpeg_sizes(const CamCfg& c) {
    std::vector<Size> v = {{c.pw, c.ph}, {c.pw, (c.pw * 9 / 16) & ~1}, {c.ph, c.ph}};
    for (auto s : processed_sizes(c)) v.push_back(s);
    return v;
}
static int32_t jpeg_max_size(const CamCfg& c) {
    int64_t n = (int64_t)c.pw * c.ph * 3 / 4 + 65536;
    return (int32_t)std::min<int64_t>(n, 24 << 20);
}

// ------------------------------------------------------------------ characteristics

static Meta characteristics(const CamCfg& c) {
    Meta m;
    using u8 = uint8_t;
    m.set1u8(ANDROID_INFO_SUPPORTED_HARDWARE_LEVEL, ANDROID_INFO_SUPPORTED_HARDWARE_LEVEL_LIMITED);
    m.set1u8(ANDROID_LENS_FACING, c.front ? ANDROID_LENS_FACING_FRONT : ANDROID_LENS_FACING_BACK);
    m.set1i32(ANDROID_SENSOR_ORIENTATION, c.orientation);
    m.set<u8>(ANDROID_REQUEST_AVAILABLE_CAPABILITIES, {ANDROID_REQUEST_AVAILABLE_CAPABILITIES_BACKWARD_COMPATIBLE});

    m.set<u8>(ANDROID_COLOR_CORRECTION_AVAILABLE_ABERRATION_MODES,
              {ANDROID_COLOR_CORRECTION_ABERRATION_MODE_OFF, ANDROID_COLOR_CORRECTION_ABERRATION_MODE_FAST,
               ANDROID_COLOR_CORRECTION_ABERRATION_MODE_HIGH_QUALITY});
    m.set<u8>(ANDROID_CONTROL_AE_AVAILABLE_ANTIBANDING_MODES,
              {ANDROID_CONTROL_AE_ANTIBANDING_MODE_OFF, ANDROID_CONTROL_AE_ANTIBANDING_MODE_50HZ,
               ANDROID_CONTROL_AE_ANTIBANDING_MODE_60HZ, ANDROID_CONTROL_AE_ANTIBANDING_MODE_AUTO});
    if (c.flash)
        m.set<u8>(ANDROID_CONTROL_AE_AVAILABLE_MODES,
                  {ANDROID_CONTROL_AE_MODE_ON, ANDROID_CONTROL_AE_MODE_ON_AUTO_FLASH,
                   ANDROID_CONTROL_AE_MODE_ON_ALWAYS_FLASH});
    else
        m.set<u8>(ANDROID_CONTROL_AE_AVAILABLE_MODES, {ANDROID_CONTROL_AE_MODE_ON});
    m.set<int32_t>(ANDROID_CONTROL_AE_AVAILABLE_TARGET_FPS_RANGES, {15, 15, 15, 30, 24, 24, 30, 30});
    m.set<int32_t>(ANDROID_CONTROL_AE_COMPENSATION_RANGE, {-12, 12});
    camera_metadata_rational_t step = {1, 6};
    m.set(ANDROID_CONTROL_AE_COMPENSATION_STEP, &step, 1);
    m.set1u8(ANDROID_CONTROL_AE_LOCK_AVAILABLE, ANDROID_CONTROL_AE_LOCK_AVAILABLE_TRUE);
    m.set<u8>(ANDROID_CONTROL_AF_AVAILABLE_MODES,
              {ANDROID_CONTROL_AF_MODE_OFF, ANDROID_CONTROL_AF_MODE_AUTO, ANDROID_CONTROL_AF_MODE_CONTINUOUS_VIDEO,
               ANDROID_CONTROL_AF_MODE_CONTINUOUS_PICTURE});
    m.set<u8>(ANDROID_CONTROL_AWB_AVAILABLE_MODES,
              {ANDROID_CONTROL_AWB_MODE_AUTO, ANDROID_CONTROL_AWB_MODE_INCANDESCENT,
               ANDROID_CONTROL_AWB_MODE_FLUORESCENT, ANDROID_CONTROL_AWB_MODE_DAYLIGHT,
               ANDROID_CONTROL_AWB_MODE_CLOUDY_DAYLIGHT});
    m.set1u8(ANDROID_CONTROL_AWB_LOCK_AVAILABLE, ANDROID_CONTROL_AWB_LOCK_AVAILABLE_TRUE);
    m.set<u8>(ANDROID_CONTROL_AVAILABLE_EFFECTS, {ANDROID_CONTROL_EFFECT_MODE_OFF});
    m.set<u8>(ANDROID_CONTROL_AVAILABLE_MODES, {ANDROID_CONTROL_MODE_OFF, ANDROID_CONTROL_MODE_AUTO});
    m.set<u8>(ANDROID_CONTROL_AVAILABLE_SCENE_MODES, {ANDROID_CONTROL_SCENE_MODE_DISABLED});
    m.set<u8>(ANDROID_CONTROL_AVAILABLE_VIDEO_STABILIZATION_MODES, {ANDROID_CONTROL_VIDEO_STABILIZATION_MODE_OFF});
    m.set<int32_t>(ANDROID_CONTROL_MAX_REGIONS, {1, 0, 1});
    m.set<u8>(ANDROID_EDGE_AVAILABLE_EDGE_MODES,
              {ANDROID_EDGE_MODE_OFF, ANDROID_EDGE_MODE_FAST, ANDROID_EDGE_MODE_HIGH_QUALITY});
    m.set1u8(ANDROID_FLASH_INFO_AVAILABLE,
             c.flash ? ANDROID_FLASH_INFO_AVAILABLE_TRUE : ANDROID_FLASH_INFO_AVAILABLE_FALSE);
    m.set<u8>(ANDROID_HOT_PIXEL_AVAILABLE_HOT_PIXEL_MODES, {ANDROID_HOT_PIXEL_MODE_OFF, ANDROID_HOT_PIXEL_MODE_FAST});
    m.set<int32_t>(ANDROID_JPEG_AVAILABLE_THUMBNAIL_SIZES, {0, 0, 176, 144, 240, 144, 256, 144, 240, 160, 256, 154,
                                                            246, 184, 240, 240, 320, 240});
    m.set1i32(ANDROID_JPEG_MAX_SIZE, jpeg_max_size(c));
    m.set<float>(ANDROID_LENS_INFO_AVAILABLE_APERTURES, {c.aperture});
    m.set<float>(ANDROID_LENS_INFO_AVAILABLE_FILTER_DENSITIES, {0.0f});
    m.set<float>(ANDROID_LENS_INFO_AVAILABLE_FOCAL_LENGTHS, {c.focal});
    m.set<u8>(ANDROID_LENS_INFO_AVAILABLE_OPTICAL_STABILIZATION, {ANDROID_LENS_OPTICAL_STABILIZATION_MODE_OFF});
    m.set1u8(ANDROID_LENS_INFO_FOCUS_DISTANCE_CALIBRATION, ANDROID_LENS_INFO_FOCUS_DISTANCE_CALIBRATION_APPROXIMATE);
    m.set1f(ANDROID_LENS_INFO_HYPERFOCAL_DISTANCE, 0.2f);
    m.set1f(ANDROID_LENS_INFO_MINIMUM_FOCUS_DISTANCE, c.min_focus);
    m.set<u8>(ANDROID_NOISE_REDUCTION_AVAILABLE_NOISE_REDUCTION_MODES,
              {ANDROID_NOISE_REDUCTION_MODE_OFF, ANDROID_NOISE_REDUCTION_MODE_FAST,
               ANDROID_NOISE_REDUCTION_MODE_HIGH_QUALITY});
    m.set1i32(ANDROID_REQUEST_PARTIAL_RESULT_COUNT, 1);
    m.set1u8(ANDROID_REQUEST_PIPELINE_MAX_DEPTH, 8);
    m.set<int32_t>(ANDROID_REQUEST_MAX_NUM_OUTPUT_STREAMS, {0, 3, 1});
    m.set1i32(ANDROID_REQUEST_MAX_NUM_INPUT_STREAMS, 0);
    m.set1f(ANDROID_SCALER_AVAILABLE_MAX_DIGITAL_ZOOM, 8.0f);
    m.set1u8(ANDROID_SCALER_CROPPING_TYPE, ANDROID_SCALER_CROPPING_TYPE_CENTER_ONLY);

    std::vector<int32_t> cfg, mindur, stall;
    auto add = [&](int32_t fmt, Size s, int64_t dur, int64_t st) {
        cfg.insert(cfg.end(), {fmt, s.w, s.h, ANDROID_SCALER_AVAILABLE_STREAM_CONFIGURATIONS_OUTPUT});
        int64_t d[4] = {fmt, s.w, s.h, dur};
        mindur.insert(mindur.end(), (int32_t*)d, (int32_t*)(d + 4));
        int64_t s2[4] = {fmt, s.w, s.h, st};
        stall.insert(stall.end(), (int32_t*)s2, (int32_t*)(s2 + 4));
    };
    for (auto s : processed_sizes(c)) {
        add(HAL_PIXEL_FORMAT_IMPLEMENTATION_DEFINED, s, 33333333, 0);
        add(HAL_PIXEL_FORMAT_YCbCr_420_888, s, 33333333, 0);
    }
    for (auto s : jpeg_sizes(c)) add(HAL_PIXEL_FORMAT_BLOB, s, 33333333, (int64_t)s.w * s.h * 20);
    m.set(ANDROID_SCALER_AVAILABLE_STREAM_CONFIGURATIONS, cfg.data(), cfg.size());
    m.set(ANDROID_SCALER_AVAILABLE_MIN_FRAME_DURATIONS, (int64_t*)mindur.data(), mindur.size() / 2);
    m.set(ANDROID_SCALER_AVAILABLE_STALL_DURATIONS, (int64_t*)stall.data(), stall.size() / 2);

    m.set<int32_t>(ANDROID_SENSOR_INFO_ACTIVE_ARRAY_SIZE, {0, 0, c.pw, c.ph});
    m.set<int32_t>(ANDROID_SENSOR_INFO_PRE_CORRECTION_ACTIVE_ARRAY_SIZE, {0, 0, c.pw, c.ph});
    m.set<int32_t>(ANDROID_SENSOR_INFO_PIXEL_ARRAY_SIZE, {c.pw, c.ph});
    m.set<float>(ANDROID_SENSOR_INFO_PHYSICAL_SIZE, {c.sw_mm, c.sh_mm});
    m.set<int32_t>(ANDROID_SENSOR_INFO_SENSITIVITY_RANGE, {50, 3200});
    m.set<int64_t>(ANDROID_SENSOR_INFO_EXPOSURE_TIME_RANGE, {13000LL, 400000000LL});
    m.set1i64(ANDROID_SENSOR_INFO_MAX_FRAME_DURATION, 400000000LL);
    m.set1u8(ANDROID_SENSOR_INFO_COLOR_FILTER_ARRANGEMENT, ANDROID_SENSOR_INFO_COLOR_FILTER_ARRANGEMENT_GRBG);
    m.set1i32(ANDROID_SENSOR_INFO_WHITE_LEVEL, 1023);
    m.set1u8(ANDROID_SENSOR_INFO_TIMESTAMP_SOURCE, ANDROID_SENSOR_INFO_TIMESTAMP_SOURCE_REALTIME);
    m.set<int32_t>(ANDROID_SENSOR_AVAILABLE_TEST_PATTERN_MODES, {ANDROID_SENSOR_TEST_PATTERN_MODE_OFF});
    m.set1i32(ANDROID_SENSOR_MAX_ANALOG_SENSITIVITY, 800);
    m.set<u8>(ANDROID_SHADING_AVAILABLE_MODES, {ANDROID_SHADING_MODE_OFF, ANDROID_SHADING_MODE_FAST});
    m.set<u8>(ANDROID_STATISTICS_INFO_AVAILABLE_FACE_DETECT_MODES, {ANDROID_STATISTICS_FACE_DETECT_MODE_OFF});
    m.set1i32(ANDROID_STATISTICS_INFO_MAX_FACE_COUNT, 0);
    m.set<u8>(ANDROID_STATISTICS_INFO_AVAILABLE_HOT_PIXEL_MAP_MODES, {ANDROID_STATISTICS_HOT_PIXEL_MAP_MODE_OFF});
    m.set<u8>(ANDROID_STATISTICS_INFO_AVAILABLE_LENS_SHADING_MAP_MODES,
              {ANDROID_STATISTICS_LENS_SHADING_MAP_MODE_OFF});
    m.set1i32(ANDROID_SYNC_MAX_LATENCY, ANDROID_SYNC_MAX_LATENCY_PER_FRAME_CONTROL);
    m.set<u8>(ANDROID_TONEMAP_AVAILABLE_TONE_MAP_MODES, {ANDROID_TONEMAP_MODE_FAST, ANDROID_TONEMAP_MODE_HIGH_QUALITY});
    m.set1i32(ANDROID_TONEMAP_MAX_CURVE_POINTS, 64);

    static const int32_t req[] = {
        ANDROID_COLOR_CORRECTION_ABERRATION_MODE, ANDROID_CONTROL_AE_ANTIBANDING_MODE,
        ANDROID_CONTROL_AE_EXPOSURE_COMPENSATION, ANDROID_CONTROL_AE_LOCK, ANDROID_CONTROL_AE_MODE,
        ANDROID_CONTROL_AE_PRECAPTURE_TRIGGER, ANDROID_CONTROL_AE_REGIONS, ANDROID_CONTROL_AE_TARGET_FPS_RANGE,
        ANDROID_CONTROL_AF_MODE, ANDROID_CONTROL_AF_REGIONS, ANDROID_CONTROL_AF_TRIGGER, ANDROID_CONTROL_AWB_LOCK,
        ANDROID_CONTROL_AWB_MODE, ANDROID_CONTROL_CAPTURE_INTENT, ANDROID_CONTROL_EFFECT_MODE, ANDROID_CONTROL_MODE,
        ANDROID_CONTROL_SCENE_MODE, ANDROID_CONTROL_VIDEO_STABILIZATION_MODE, ANDROID_EDGE_MODE, ANDROID_FLASH_MODE,
        ANDROID_HOT_PIXEL_MODE, ANDROID_JPEG_GPS_COORDINATES, ANDROID_JPEG_GPS_PROCESSING_METHOD,
        ANDROID_JPEG_GPS_TIMESTAMP, ANDROID_JPEG_ORIENTATION, ANDROID_JPEG_QUALITY, ANDROID_JPEG_THUMBNAIL_QUALITY,
        ANDROID_JPEG_THUMBNAIL_SIZE, ANDROID_LENS_APERTURE, ANDROID_LENS_FILTER_DENSITY, ANDROID_LENS_FOCAL_LENGTH,
        ANDROID_LENS_FOCUS_DISTANCE, ANDROID_LENS_OPTICAL_STABILIZATION_MODE, ANDROID_NOISE_REDUCTION_MODE,
        ANDROID_REQUEST_ID, ANDROID_SCALER_CROP_REGION, ANDROID_SENSOR_TEST_PATTERN_MODE, ANDROID_SHADING_MODE,
        ANDROID_STATISTICS_FACE_DETECT_MODE, ANDROID_STATISTICS_HOT_PIXEL_MAP_MODE,
        ANDROID_STATISTICS_LENS_SHADING_MAP_MODE, ANDROID_TONEMAP_MODE};
    m.set(ANDROID_REQUEST_AVAILABLE_REQUEST_KEYS, req, sizeof req / sizeof *req);
    std::vector<int32_t> res(req, req + sizeof req / sizeof *req);
    res.insert(res.end(), {ANDROID_CONTROL_AE_STATE, ANDROID_CONTROL_AF_STATE, ANDROID_CONTROL_AWB_STATE,
                           ANDROID_FLASH_STATE, ANDROID_LENS_STATE, ANDROID_REQUEST_PIPELINE_DEPTH,
                           ANDROID_SENSOR_TIMESTAMP, ANDROID_SENSOR_EXPOSURE_TIME, ANDROID_SENSOR_FRAME_DURATION,
                           ANDROID_SENSOR_SENSITIVITY, ANDROID_SENSOR_ROLLING_SHUTTER_SKEW,
                           ANDROID_STATISTICS_SCENE_FLICKER});
    m.set(ANDROID_REQUEST_AVAILABLE_RESULT_KEYS, res.data(), res.size());
    std::vector<int32_t> keys;
    for (auto& [t, x] : m.e) keys.push_back((int32_t)t);
    keys.push_back(ANDROID_REQUEST_AVAILABLE_CHARACTERISTICS_KEYS);
    m.set(ANDROID_REQUEST_AVAILABLE_CHARACTERISTICS_KEYS, keys.data(), keys.size());
    return m;
}

static Meta default_request(const CamCfg& c, device::RequestTemplate t) {
    Meta m;
    using RT = device::RequestTemplate;
    uint8_t intent = ANDROID_CONTROL_CAPTURE_INTENT_PREVIEW, af = ANDROID_CONTROL_AF_MODE_CONTINUOUS_PICTURE;
    int32_t fps[2] = {15, 30};
    uint8_t quality = ANDROID_NOISE_REDUCTION_MODE_FAST;
    switch (t) {
        case RT::PREVIEW: break;
        case RT::STILL_CAPTURE: intent = ANDROID_CONTROL_CAPTURE_INTENT_STILL_CAPTURE;
            quality = ANDROID_NOISE_REDUCTION_MODE_HIGH_QUALITY; break;
        case RT::VIDEO_RECORD: intent = ANDROID_CONTROL_CAPTURE_INTENT_VIDEO_RECORD;
            af = ANDROID_CONTROL_AF_MODE_CONTINUOUS_VIDEO; fps[0] = 30; break;
        case RT::VIDEO_SNAPSHOT: intent = ANDROID_CONTROL_CAPTURE_INTENT_VIDEO_SNAPSHOT;
            af = ANDROID_CONTROL_AF_MODE_CONTINUOUS_VIDEO; fps[0] = 30; break;
        default: return m;
    }
    m.set1u8(ANDROID_CONTROL_CAPTURE_INTENT, intent);
    m.set1u8(ANDROID_CONTROL_MODE, ANDROID_CONTROL_MODE_AUTO);
    m.set1u8(ANDROID_CONTROL_AE_MODE, ANDROID_CONTROL_AE_MODE_ON);
    m.set1u8(ANDROID_CONTROL_AE_LOCK, ANDROID_CONTROL_AE_LOCK_OFF);
    m.set1i32(ANDROID_CONTROL_AE_EXPOSURE_COMPENSATION, 0);
    m.set(ANDROID_CONTROL_AE_TARGET_FPS_RANGE, fps, 2);
    m.set1u8(ANDROID_CONTROL_AE_ANTIBANDING_MODE, ANDROID_CONTROL_AE_ANTIBANDING_MODE_AUTO);
    m.set1u8(ANDROID_CONTROL_AE_PRECAPTURE_TRIGGER, ANDROID_CONTROL_AE_PRECAPTURE_TRIGGER_IDLE);
    m.set1u8(ANDROID_CONTROL_AF_MODE, af);
    m.set1u8(ANDROID_CONTROL_AF_TRIGGER, ANDROID_CONTROL_AF_TRIGGER_IDLE);
    m.set1u8(ANDROID_CONTROL_AWB_MODE, ANDROID_CONTROL_AWB_MODE_AUTO);
    m.set1u8(ANDROID_CONTROL_AWB_LOCK, ANDROID_CONTROL_AWB_LOCK_OFF);
    m.set1u8(ANDROID_CONTROL_EFFECT_MODE, ANDROID_CONTROL_EFFECT_MODE_OFF);
    m.set1u8(ANDROID_CONTROL_SCENE_MODE, ANDROID_CONTROL_SCENE_MODE_DISABLED);
    m.set1u8(ANDROID_CONTROL_VIDEO_STABILIZATION_MODE, ANDROID_CONTROL_VIDEO_STABILIZATION_MODE_OFF);
    m.set1u8(ANDROID_FLASH_MODE, ANDROID_FLASH_MODE_OFF);
    m.set1u8(ANDROID_COLOR_CORRECTION_ABERRATION_MODE, ANDROID_COLOR_CORRECTION_ABERRATION_MODE_FAST);
    m.set1u8(ANDROID_NOISE_REDUCTION_MODE, quality);
    m.set1u8(ANDROID_EDGE_MODE, quality == ANDROID_NOISE_REDUCTION_MODE_FAST ? ANDROID_EDGE_MODE_FAST
                                                                           : ANDROID_EDGE_MODE_HIGH_QUALITY);
    m.set1u8(ANDROID_HOT_PIXEL_MODE, ANDROID_HOT_PIXEL_MODE_FAST);
    m.set1u8(ANDROID_SHADING_MODE, ANDROID_SHADING_MODE_FAST);
    m.set1u8(ANDROID_TONEMAP_MODE, ANDROID_TONEMAP_MODE_FAST);
    m.set1u8(ANDROID_LENS_OPTICAL_STABILIZATION_MODE, ANDROID_LENS_OPTICAL_STABILIZATION_MODE_OFF);
    m.set1f(ANDROID_LENS_APERTURE, c.aperture);
    m.set1f(ANDROID_LENS_FOCAL_LENGTH, c.focal);
    m.set1f(ANDROID_LENS_FILTER_DENSITY, 0.0f);
    m.set1u8(ANDROID_STATISTICS_FACE_DETECT_MODE, ANDROID_STATISTICS_FACE_DETECT_MODE_OFF);
    m.set1u8(ANDROID_STATISTICS_HOT_PIXEL_MAP_MODE, ANDROID_STATISTICS_HOT_PIXEL_MAP_MODE_OFF);
    m.set1u8(ANDROID_STATISTICS_LENS_SHADING_MAP_MODE, ANDROID_STATISTICS_LENS_SHADING_MAP_MODE_OFF);
    m.set1i32(ANDROID_SENSOR_TEST_PATTERN_MODE, ANDROID_SENSOR_TEST_PATTERN_MODE_OFF);
    m.set<int32_t>(ANDROID_SCALER_CROP_REGION, {0, 0, c.pw, c.ph});
    m.set1u8(ANDROID_JPEG_QUALITY, 95);
    m.set1u8(ANDROID_JPEG_THUMBNAIL_QUALITY, 85);
    m.set<int32_t>(ANDROID_JPEG_THUMBNAIL_SIZE, {320, 240});
    m.set1i32(ANDROID_JPEG_ORIENTATION, 0);
    return m;
}

// ------------------------------------------------------------------ buffers

static native_handle_t* to_native(const NativeHandle& h) {
    auto* nh = (native_handle_t*)malloc(sizeof(native_handle_t) + sizeof(int) * (h.fds.size() + h.ints.size()));
    nh->version = sizeof(native_handle_t);
    nh->numFds = h.fds.size();
    nh->numInts = h.ints.size();
    for (size_t i = 0; i < h.fds.size(); i++) nh->data[i] = dup(h.fds[i].get());
    for (size_t i = 0; i < h.ints.size(); i++) nh->data[h.fds.size() + i] = h.ints[i];
    return nh;
}
static void free_native(native_handle_t* nh) {
    for (int i = 0; i < nh->numFds; i++) close(nh->data[i]);
    free(nh);
}

struct StreamInfo {
    int32_t id, w, h, format, bufferSize;
    uint64_t usage;
};

struct CachedBuffer {
    AHardwareBuffer* ahb = nullptr;
    int pitch = 0;   // bytes per row for RGBA
};

static void wait_fence(const NativeHandle& f) {
    if (f.fds.empty()) return;
    pollfd p{f.fds[0].get(), POLLIN, 0};
    poll(&p, 1, 3000);
}

static bool streams_supported(const CamCfg& cfg, const device::StreamConfiguration& in, std::string* why) {
    int processed = 0, stall = 0;
    for (auto& s : in.streams) {
        if (s.streamType != device::StreamType::OUTPUT) { *why = "input streams"; return false; }
        int32_t fmt = (int32_t)s.format;
        if (fmt != HAL_PIXEL_FORMAT_BLOB && fmt != HAL_PIXEL_FORMAT_YCbCr_420_888 &&
            fmt != HAL_PIXEL_FORMAT_IMPLEMENTATION_DEFINED) { *why = "format " + std::to_string(fmt); return false; }
        const auto sizes = fmt == HAL_PIXEL_FORMAT_BLOB ? jpeg_sizes(cfg) : processed_sizes(cfg);
        bool ok = false;
        for (auto z : sizes) ok |= (z.w == s.width && z.h == s.height);
        if (!ok) { *why = "size " + std::to_string(s.width) + "x" + std::to_string(s.height); return false; }
        (fmt == HAL_PIXEL_FORMAT_BLOB ? stall : processed)++;
    }
    if (processed > 3 || stall > 1) { *why = "too many streams"; return false; }
    return true;
}

// ------------------------------------------------------------------ session

class Provider;

class Session : public device::BnCameraDeviceSession {
  public:
    Session(const CamCfg& cfg, std::shared_ptr<device::ICameraDeviceCallback> cb, Provider* prov,
            const std::string& node)
        : cfg_(cfg), cb_(std::move(cb)), prov_(prov) {
        cam_.start(node, cfg_.front);
        worker_ = std::thread([this] { work(); });
    }
    ~Session() override { shutdown(); }

    ScopedAStatus close() override;

    ScopedAStatus configureStreams(const device::StreamConfiguration& in,
                                   std::vector<device::HalStream>* out) override {
        std::string why;
        if (!supported(in, &why)) {
            ALOGE("configureStreams: %s", why.c_str());
            return fail(Status::ILLEGAL_ARGUMENT);
        }
        drain();
        std::lock_guard<std::mutex> lk(mu_);
        std::map<int32_t, StreamInfo> streams;
        out->clear();
        for (auto& s : in.streams) {
            device::HalStream hs;
            hs.id = s.id;
            int32_t fmt = (int32_t)s.format;
            if (fmt == HAL_PIXEL_FORMAT_IMPLEMENTATION_DEFINED)
                fmt = ((int64_t)s.usage & (int64_t)BufferUsage::VIDEO_ENCODER) ? HAL_PIXEL_FORMAT_YCbCr_420_888
                                                                              : HAL_PIXEL_FORMAT_RGBA_8888;
            hs.overrideFormat = (PixelFormat)fmt;
            hs.producerUsage = (BufferUsage)((int64_t)BufferUsage::CPU_WRITE_OFTEN | (int64_t)BufferUsage::CAMERA_OUTPUT);
            hs.consumerUsage = (BufferUsage)0;
            hs.maxBuffers = 6;
            hs.overrideDataSpace = s.dataSpace;
            hs.supportOffline = false;
            out->push_back(hs);
            streams[s.id] = {s.id, s.width, s.height, fmt,
                             s.bufferSize > 0 ? s.bufferSize : jpeg_max_size(cfg_),
                             (uint64_t)((int64_t)s.usage | (int64_t)hs.producerUsage)};
        }
        for (auto it = cache_.begin(); it != cache_.end();) {
            if (!streams.count(it->first.first)) { AHardwareBuffer_release(it->second.ahb); it = cache_.erase(it); }
            else ++it;
        }
        streams_ = streams;
        return ScopedAStatus::ok();
    }

    ScopedAStatus constructDefaultRequestSettings(device::RequestTemplate t, device::CameraMetadata* out) override {
        Meta m = default_request(cfg_, t);
        if (m.e.empty()) return fail(Status::ILLEGAL_ARGUMENT);
        out->metadata = m.serialize();
        return ScopedAStatus::ok();
    }

    ScopedAStatus flush() override {
        std::deque<Req> dropped;
        {
            std::lock_guard<std::mutex> lk(mu_);
            dropped.swap(queue_);
        }
        for (auto& r : dropped) fail_request(r);
        drain();
        return ScopedAStatus::ok();
    }

    ScopedAStatus getCaptureRequestMetadataQueue(MQDescriptor<int8_t, SynchronizedReadWrite>* out) override {
        *out = {};
        return ScopedAStatus::ok();
    }
    ScopedAStatus getCaptureResultMetadataQueue(MQDescriptor<int8_t, SynchronizedReadWrite>* out) override {
        *out = {};
        return ScopedAStatus::ok();
    }
    ScopedAStatus isReconfigurationRequired(const device::CameraMetadata&, const device::CameraMetadata&,
                                            bool* out) override {
        *out = false;
        return ScopedAStatus::ok();
    }

    ScopedAStatus processCaptureRequest(const std::vector<device::CaptureRequest>& reqs,
                                        const std::vector<device::BufferCache>& remove, int32_t* out) override {
        std::unique_lock<std::mutex> lk(mu_);
        for (auto& c : remove) {
            auto it = cache_.find({c.streamId, c.bufferId});
            if (it != cache_.end()) { AHardwareBuffer_release(it->second.ahb); cache_.erase(it); }
        }
        int32_t n = 0;
        for (auto& r : reqs) {
            Req q;
            q.frame = r.frameNumber;
            if (!r.settings.metadata.empty()) {
                Meta m;
                if (!Meta::parse(r.settings.metadata, &m)) return fail(Status::ILLEGAL_ARGUMENT);
                last_ = m;
            } else if (last_.e.empty()) {
                return fail(Status::ILLEGAL_ARGUMENT);
            }
            q.settings = last_;
            for (auto& b : r.outputBuffers) {
                auto st = streams_.find(b.streamId);
                if (st == streams_.end()) return fail(Status::ILLEGAL_ARGUMENT);
                auto key = std::make_pair(b.streamId, b.bufferId);
                if (!b.buffer.fds.empty()) {
                    auto old = cache_.find(key);
                    if (old != cache_.end()) { AHardwareBuffer_release(old->second.ahb); cache_.erase(old); }
                    CachedBuffer cb;
                    if (!import(st->second, b.buffer, &cb)) return fail(Status::ILLEGAL_ARGUMENT);
                    cache_[key] = cb;
                } else if (!cache_.count(key)) {
                    return fail(Status::ILLEGAL_ARGUMENT);
                }
                Out o;
                o.stream = b.streamId;
                o.bufferId = b.bufferId;
                if (!b.acquireFence.fds.empty()) o.fence.fds.emplace_back(dup(b.acquireFence.fds[0].get()));
                q.outs.push_back(std::move(o));
            }
            queue_.push_back(std::move(q));
            n++;
        }
        *out = n;
        cv_.notify_all();
        return ScopedAStatus::ok();
    }

    ScopedAStatus signalStreamFlush(const std::vector<int32_t>&, int32_t) override { return ScopedAStatus::ok(); }
    ScopedAStatus switchToOffline(const std::vector<int32_t>&, device::CameraOfflineSessionInfo*,
                                  std::shared_ptr<device::ICameraOfflineSession>*) override {
        return fail(Status::OPERATION_NOT_SUPPORTED);
    }
    ScopedAStatus repeatingRequestEnd(int32_t, const std::vector<int32_t>&) override { return ScopedAStatus::ok(); }

    bool supported(const device::StreamConfiguration& in, std::string* why) const {
        return streams_supported(cfg_, in, why);
    }

  private:
    struct Out {
        int32_t stream;
        int64_t bufferId;
        NativeHandle fence;
    };
    struct Req {
        int32_t frame;
        Meta settings;
        std::vector<Out> outs;
    };

    bool import(const StreamInfo& s, const NativeHandle& h, CachedBuffer* out) {
        AHardwareBuffer_Desc d{};
        d.layers = 1;
        d.format = s.format;
        d.usage = s.usage;
        if (s.format == HAL_PIXEL_FORMAT_BLOB) { d.width = s.bufferSize; d.height = 1; }
        else { d.width = s.w; d.height = s.h; }
        d.stride = d.width;
        out->pitch = s.w * 4;
        // gbm gralloc handle: ints[0] magic, ints[6] = pitch in bytes
        if (s.format == HAL_PIXEL_FORMAT_RGBA_8888 && h.ints.size() > 6 && (uint32_t)h.ints[0] == 0x60585350u) {
            out->pitch = h.ints[6];
            d.stride = out->pitch / 4;
        }
        native_handle_t* nh = to_native(h);
        int r = AHardwareBuffer_createFromHandle(&d, nh, CREATE_FROM_HANDLE_METHOD_CLONE, &out->ahb);
        free_native(nh);
        if (r != 0) ALOGE("import stream %d (%dx%d fmt %#x) failed: %d", s.id, s.w, s.h, s.format, r);
        return r == 0;
    }

    // crop window (sensor frame coordinates) for an output of w x h under this request's crop region
    void crop_for(const Meta& m, int w, int h, int* cx, int* cy, int* cw, int* ch) const {
        double sx = (double)kSensorW / cfg_.pw, sy = (double)kSensorH / cfg_.ph;
        int rx = m.get<int32_t>(ANDROID_SCALER_CROP_REGION, 0, 0), ry = m.get<int32_t>(ANDROID_SCALER_CROP_REGION, 0, 1);
        int rw = m.get<int32_t>(ANDROID_SCALER_CROP_REGION, cfg_.pw, 2), rh = m.get<int32_t>(ANDROID_SCALER_CROP_REGION, cfg_.ph, 3);
        if (rw <= 0 || rh <= 0) { rx = ry = 0; rw = cfg_.pw; rh = cfg_.ph; }
        double x = rx * sx, y = ry * sy, W = rw * sx, H = rh * sy;
        double aspect = (double)w / h;
        if (W / H > aspect) { double nw = H * aspect; x += (W - nw) / 2; W = nw; }
        else { double nh = W / aspect; y += (H - nh) / 2; H = nh; }
        *cx = std::clamp((int)x & ~1, 0, kSensorW - 2);
        *cy = std::clamp((int)y & ~1, 0, kSensorH - 2);
        *cw = std::clamp((int)W & ~1, 2, kSensorW - *cx);
        *ch = std::clamp((int)H & ~1, 2, kSensorH - *cy);
    }

    void scale_to(I420& src, const Meta& m, int w, int h, uint8_t* dy, int sy, uint8_t* du, int su, uint8_t* dv,
                  int sv) const {
        int cx, cy, cw, ch;
        crop_for(m, w, h, &cx, &cy, &cw, &ch);
        I420Scale(src.y() + cy * src.w + cx, src.w, src.u() + (cy / 2) * (src.w / 2) + cx / 2, src.w / 2,
                  src.v() + (cy / 2) * (src.w / 2) + cx / 2, src.w / 2, cw, ch, dy, sy, du, su, dv, sv, w, h,
                  FILTER_BILINEAR);
    }

    bool fill(const StreamInfo& s, CachedBuffer& b, I420& frame, const Meta& m) {
        if (s.format == HAL_PIXEL_FORMAT_RGBA_8888) {
            I420 tmp;
            tmp.alloc(s.w, s.h);
            scale_to(frame, m, s.w, s.h, tmp.y(), s.w, tmp.u(), s.w / 2, tmp.v(), s.w / 2);
            void* p = nullptr;
            if (AHardwareBuffer_lock(b.ahb, AHARDWAREBUFFER_USAGE_CPU_WRITE_OFTEN, -1, nullptr, &p) != 0 || !p)
                return false;
            I420ToABGR(tmp.y(), s.w, tmp.u(), s.w / 2, tmp.v(), s.w / 2, (uint8_t*)p, b.pitch, s.w, s.h);
            AHardwareBuffer_unlock(b.ahb, nullptr);
            return true;
        }
        if (s.format == HAL_PIXEL_FORMAT_YCbCr_420_888) {
            AHardwareBuffer_Planes pl{};
            if (AHardwareBuffer_lockPlanes(b.ahb, AHARDWAREBUFFER_USAGE_CPU_WRITE_OFTEN, -1, nullptr, &pl) != 0 ||
                pl.planeCount < 3)
                return false;
            if (pl.planes[1].pixelStride == 1) {
                scale_to(frame, m, s.w, s.h, (uint8_t*)pl.planes[0].data, pl.planes[0].rowStride,
                         (uint8_t*)pl.planes[1].data, pl.planes[1].rowStride, (uint8_t*)pl.planes[2].data,
                         pl.planes[2].rowStride);
            } else {   // semi-planar: scale to I420 and interleave
                I420 tmp;
                tmp.alloc(s.w, s.h);
                scale_to(frame, m, s.w, s.h, tmp.y(), s.w, tmp.u(), s.w / 2, tmp.v(), s.w / 2);
                for (int y = 0; y < s.h; y++)
                    memcpy((uint8_t*)pl.planes[0].data + (size_t)y * pl.planes[0].rowStride, tmp.y() + y * s.w, s.w);
                for (int y = 0; y < s.h / 2; y++)
                    for (int x = 0; x < s.w / 2; x++) {
                        ((uint8_t*)pl.planes[1].data)[y * pl.planes[1].rowStride + x * pl.planes[1].pixelStride] =
                                tmp.u()[y * s.w / 2 + x];
                        ((uint8_t*)pl.planes[2].data)[y * pl.planes[2].rowStride + x * pl.planes[2].pixelStride] =
                                tmp.v()[y * s.w / 2 + x];
                    }
            }
            AHardwareBuffer_unlock(b.ahb, nullptr);
            return true;
        }
        if (s.format == HAL_PIXEL_FORMAT_BLOB) {
            I420 tmp;
            tmp.alloc(s.w, s.h);
            scale_to(frame, m, s.w, s.h, tmp.y(), s.w, tmp.u(), s.w / 2, tmp.v(), s.w / 2);
            void* p = nullptr;
            if (AHardwareBuffer_lock(b.ahb, AHARDWAREBUFFER_USAGE_CPU_WRITE_OFTEN, -1, nullptr, &p) != 0 || !p)
                return false;
            int q = m.get<uint8_t>(ANDROID_JPEG_QUALITY, 95);
            int orient = m.get<int32_t>(ANDROID_JPEG_ORIENTATION, 0);
            size_t cap = s.bufferSize - 8;
            size_t n = encode_jpeg(tmp, q, orient, (uint8_t*)p, cap);
            int32_t blob[2] = {0x00FF /* CameraBlobId::JPEG */, (int32_t)n};
            memcpy((uint8_t*)p + s.bufferSize - sizeof blob, blob, sizeof blob);
            AHardwareBuffer_unlock(b.ahb, nullptr);
            return n > 0;
        }
        return false;
    }

    Meta result_for(const Req& r, int64_t ts) {
        Meta m = r.settings;
        uint8_t afMode = m.get<uint8_t>(ANDROID_CONTROL_AF_MODE, ANDROID_CONTROL_AF_MODE_OFF);
        uint8_t trig = m.get<uint8_t>(ANDROID_CONTROL_AF_TRIGGER, ANDROID_CONTROL_AF_TRIGGER_IDLE);
        if (trig == ANDROID_CONTROL_AF_TRIGGER_START) af_locked_ = true;
        if (trig == ANDROID_CONTROL_AF_TRIGGER_CANCEL) af_locked_ = false;
        uint8_t afState = ANDROID_CONTROL_AF_STATE_INACTIVE;
        if (af_locked_ && afMode != ANDROID_CONTROL_AF_MODE_OFF) afState = ANDROID_CONTROL_AF_STATE_FOCUSED_LOCKED;
        else if (afMode == ANDROID_CONTROL_AF_MODE_CONTINUOUS_PICTURE || afMode == ANDROID_CONTROL_AF_MODE_CONTINUOUS_VIDEO)
            afState = ANDROID_CONTROL_AF_STATE_PASSIVE_FOCUSED;
        m.set1u8(ANDROID_CONTROL_AF_STATE, afState);
        m.set1u8(ANDROID_CONTROL_AE_STATE, m.get<uint8_t>(ANDROID_CONTROL_AE_LOCK, 0) ? ANDROID_CONTROL_AE_STATE_LOCKED
                                                                                      : ANDROID_CONTROL_AE_STATE_CONVERGED);
        m.set1u8(ANDROID_CONTROL_AWB_STATE, m.get<uint8_t>(ANDROID_CONTROL_AWB_LOCK, 0) ? ANDROID_CONTROL_AWB_STATE_LOCKED
                                                                                        : ANDROID_CONTROL_AWB_STATE_CONVERGED);
        m.set1u8(ANDROID_FLASH_STATE, cfg_.flash ? ANDROID_FLASH_STATE_READY : ANDROID_FLASH_STATE_UNAVAILABLE);
        m.set1u8(ANDROID_LENS_STATE, ANDROID_LENS_STATE_STATIONARY);
        m.set1f(ANDROID_LENS_APERTURE, cfg_.aperture);
        m.set1f(ANDROID_LENS_FOCAL_LENGTH, cfg_.focal);
        m.set1f(ANDROID_LENS_FOCUS_DISTANCE, 1.0f);
        m.set1u8(ANDROID_REQUEST_PIPELINE_DEPTH, 4);
        m.set1i64(ANDROID_SENSOR_TIMESTAMP, ts);
        m.set1i64(ANDROID_SENSOR_EXPOSURE_TIME, 16666666);
        m.set1i64(ANDROID_SENSOR_FRAME_DURATION, 33333333);
        m.set1i32(ANDROID_SENSOR_SENSITIVITY, 200);
        m.set1i64(ANDROID_SENSOR_ROLLING_SHUTTER_SKEW, 10000000);
        m.set1u8(ANDROID_STATISTICS_SCENE_FLICKER, ANDROID_STATISTICS_SCENE_FLICKER_NONE);
        if (!m.has(ANDROID_SCALER_CROP_REGION)) m.set<int32_t>(ANDROID_SCALER_CROP_REGION, {0, 0, cfg_.pw, cfg_.ph});
        return m;
    }

    void fail_request(Req& r) {
        device::NotifyMsg msg;
        msg.set<device::NotifyMsg::error>(device::ErrorMsg{r.frame, -1, device::ErrorCode::ERROR_REQUEST});
        cb_->notify({msg});
        device::CaptureResult res;
        res.frameNumber = r.frame;
        res.inputBuffer.streamId = -1;
        for (auto& o : r.outs) {
            device::StreamBuffer sb;
            sb.streamId = o.stream;
            sb.bufferId = o.bufferId;
            sb.status = device::BufferStatus::ERROR;
            sb.releaseFence = std::move(o.fence);   // consumer waits on the unused acquire fence
            res.outputBuffers.push_back(std::move(sb));
        }
        std::vector<device::CaptureResult> v;
        v.push_back(std::move(res));
        cb_->processCaptureResult(v);
    }

    void work() {
        I420 frame;
        frame.alloc(kSensorW, kSensorH);
        uint64_t seq = 0;
        while (true) {
            Req r;
            {
                std::unique_lock<std::mutex> lk(mu_);
                cv_.wait(lk, [&] { return stop_ || !queue_.empty(); });
                if (stop_ && queue_.empty()) break;
                r = std::move(queue_.front());
                queue_.pop_front();
                busy_ = true;
            }
            int64_t ts = cam_.latest(&frame, &seq);
            device::NotifyMsg msg;
            msg.set<device::NotifyMsg::shutter>(device::ShutterMsg{r.frame, ts, ts});
            cb_->notify({msg});
            device::CaptureResult res;
            res.frameNumber = r.frame;
            res.partialResult = 1;
            res.inputBuffer.streamId = -1;
            for (auto& o : r.outs) {
                wait_fence(o.fence);
                bool ok = false;
                {
                    std::lock_guard<std::mutex> lk(mu_);
                    auto st = streams_.find(o.stream);
                    auto bf = cache_.find({o.stream, o.bufferId});
                    if (st != streams_.end() && bf != cache_.end()) ok = fill(st->second, bf->second, frame, r.settings);
                }
                device::StreamBuffer sb;
                sb.streamId = o.stream;
                sb.bufferId = o.bufferId;
                sb.status = ok ? device::BufferStatus::OK : device::BufferStatus::ERROR;
                if (!ok) {
                    device::NotifyMsg em;
                    em.set<device::NotifyMsg::error>(device::ErrorMsg{r.frame, o.stream, device::ErrorCode::ERROR_BUFFER});
                    cb_->notify({em});
                }
                res.outputBuffers.push_back(std::move(sb));
            }
            res.result.metadata = result_for(r, ts).serialize();
            std::vector<device::CaptureResult> v;
            v.push_back(std::move(res));
            cb_->processCaptureResult(v);
            {
                std::lock_guard<std::mutex> lk(mu_);
                busy_ = false;
            }
            idle_.notify_all();
        }
    }

    void drain() {
        std::unique_lock<std::mutex> lk(mu_);
        idle_.wait(lk, [&] { return queue_.empty() && !busy_; });
    }

    void shutdown() {
        {
            std::lock_guard<std::mutex> lk(mu_);
            if (closed_) return;
            closed_ = true;
        }
        flush();
        {
            std::lock_guard<std::mutex> lk(mu_);
            stop_ = true;
        }
        cv_.notify_all();
        if (worker_.joinable()) worker_.join();
        cam_.stop();
        for (auto& [k, b] : cache_) AHardwareBuffer_release(b.ahb);
        cache_.clear();
    }

    CamCfg cfg_;
    std::shared_ptr<device::ICameraDeviceCallback> cb_;
    Provider* prov_;
    Webcam cam_;
    std::mutex mu_;
    std::condition_variable cv_, idle_;
    std::deque<Req> queue_;
    bool busy_ = false, stop_ = false, closed_ = false, af_locked_ = false;
    std::map<int32_t, StreamInfo> streams_;
    std::map<std::pair<int32_t, int64_t>, CachedBuffer> cache_;
    Meta last_;
    std::thread worker_;
};

// ------------------------------------------------------------------ device + provider

class Provider : public provider::BnCameraProvider {
  public:
    Provider() : cams_(load_config()) {
        node_ = find_webcam();
        ALOGI("%zu cameras configured; webcam %s", cams_.size(), node_.empty() ? "absent" : node_.c_str());
        poll_ = std::thread([this] { hotplug(); });
        poll_.detach();
    }

    std::string name(const CamCfg& c) const { return "device@1.1/internal/" + c.id; }

    ScopedAStatus setCallback(const std::shared_ptr<provider::ICameraProviderCallback>& cb) override {
        std::lock_guard<std::mutex> lk(mu_);
        cb_ = cb;
        return ScopedAStatus::ok();
    }
    ScopedAStatus getVendorTags(std::vector<common::VendorTagSection>* out) override {
        out->clear();
        return ScopedAStatus::ok();
    }
    ScopedAStatus getCameraIdList(std::vector<std::string>* out) override {
        std::lock_guard<std::mutex> lk(mu_);
        out->clear();
        if (!node_.empty())
            for (auto& c : cams_) out->push_back(name(c));
        return ScopedAStatus::ok();
    }
    ScopedAStatus getCameraDeviceInterface(const std::string& dev, std::shared_ptr<device::ICameraDevice>* out) override;
    ScopedAStatus notifyDeviceStateChange(int64_t) override { return ScopedAStatus::ok(); }
    ScopedAStatus getConcurrentCameraIds(std::vector<provider::ConcurrentCameraIdCombination>* out) override {
        out->clear();
        return ScopedAStatus::ok();
    }
    ScopedAStatus isConcurrentStreamCombinationSupported(const std::vector<provider::CameraIdAndStreamCombination>&,
                                                         bool* out) override {
        *out = false;
        return ScopedAStatus::ok();
    }

    // one webcam: only one session at a time
    bool acquire(Session* s, std::string* node) {
        std::lock_guard<std::mutex> lk(mu_);
        if (active_ || node_.empty()) return false;
        active_ = s;
        *node = node_;
        return true;
    }
    void release(Session* s) {
        std::lock_guard<std::mutex> lk(mu_);
        if (active_ == s) active_ = nullptr;
    }
    const std::vector<CamCfg>& cams() const { return cams_; }
    void torch(const CamCfg& c, bool on) {
        std::shared_ptr<provider::ICameraProviderCallback> cb;
        {
            std::lock_guard<std::mutex> lk(mu_);
            cb = cb_;
        }
        // Never call back from inside setTorchMode: cameraserver calls setTorchMode(false)
        // while it holds its provider lock (adding a hot-plugged camera that has a flash),
        // and torchModeStatusChange takes that same lock -> the nested binder call lands on
        // the waiting thread and cameraserver deadlocks for good. Notify afterwards instead.
        if (!cb) return;
        std::string id = name(c);
        std::thread([cb, id, on] {
            cb->torchModeStatusChange(id, on ? common::TorchModeStatus::AVAILABLE_ON
                                             : common::TorchModeStatus::AVAILABLE_OFF);
        }).detach();
    }

  private:
    void hotplug() {
        while (true) {
            sleep(2);
            std::string now = find_webcam();
            std::shared_ptr<provider::ICameraProviderCallback> cb;
            bool changed = false;
            {
                std::lock_guard<std::mutex> lk(mu_);
                if (active_) continue;   // the open session owns the node
                if (now.empty() != node_.empty()) changed = true;
                node_ = now;
                cb = cb_;
            }
            if (changed && cb) {
                ALOGI("webcam %s", now.empty() ? "removed" : now.c_str());
                for (auto& c : cams_)
                    cb->cameraDeviceStatusChange(name(c), now.empty() ? common::CameraDeviceStatus::NOT_PRESENT
                                                                      : common::CameraDeviceStatus::PRESENT);
            }
        }
    }

    std::vector<CamCfg> cams_;
    std::mutex mu_;
    std::string node_;
    Session* active_ = nullptr;
    std::shared_ptr<provider::ICameraProviderCallback> cb_;
    std::thread poll_;
};

ScopedAStatus Session::close() {
    shutdown();
    prov_->release(this);
    return ScopedAStatus::ok();
}

class Device : public device::BnCameraDevice {
  public:
    Device(const CamCfg& c, Provider* p) : cfg_(c), prov_(p), chars_(characteristics(c)) {}

    ScopedAStatus getCameraCharacteristics(device::CameraMetadata* out) override {
        out->metadata = chars_.serialize();
        return ScopedAStatus::ok();
    }
    ScopedAStatus getPhysicalCameraCharacteristics(const std::string&, device::CameraMetadata*) override {
        return fail(Status::ILLEGAL_ARGUMENT);
    }
    ScopedAStatus getResourceCost(common::CameraResourceCost* out) override {
        out->resourceCost = 100;
        out->conflictingDevices.clear();
        for (auto& c : prov_->cams())
            if (c.id != cfg_.id) out->conflictingDevices.push_back(prov_->name(c));
        return ScopedAStatus::ok();
    }
    ScopedAStatus isStreamCombinationSupported(const device::StreamConfiguration& s, bool* out) override {
        std::string why;
        *out = streams_supported(cfg_, s, &why);
        return ScopedAStatus::ok();
    }
    ScopedAStatus open(const std::shared_ptr<device::ICameraDeviceCallback>& cb,
                       std::shared_ptr<device::ICameraDeviceSession>* out) override {
        if (!cb) return fail(Status::ILLEGAL_ARGUMENT);
        std::string node;
        // reserve before starting capture; the session pointer is filled right after
        static Session* const kPending = reinterpret_cast<Session*>(1);
        if (!prov_->acquire(kPending, &node)) return fail(Status::CAMERA_IN_USE);
        auto s = ndk::SharedRefBase::make<Session>(cfg_, cb, prov_, node);
        prov_->release(kPending);
        prov_->acquire(s.get(), &node);
        *out = s;
        return ScopedAStatus::ok();
    }
    ScopedAStatus openInjectionSession(const std::shared_ptr<device::ICameraDeviceCallback>&,
                                       std::shared_ptr<device::ICameraInjectionSession>*) override {
        return fail(Status::OPERATION_NOT_SUPPORTED);
    }
    ScopedAStatus setTorchMode(bool on) override {
        if (!cfg_.flash) return fail(Status::OPERATION_NOT_SUPPORTED);
        prov_->torch(cfg_, on);
        return ScopedAStatus::ok();
    }
    ScopedAStatus turnOnTorchWithStrengthLevel(int32_t) override { return fail(Status::OPERATION_NOT_SUPPORTED); }
    ScopedAStatus getTorchStrengthLevel(int32_t*) override { return fail(Status::OPERATION_NOT_SUPPORTED); }

  private:
    CamCfg cfg_;
    Provider* prov_;
    Meta chars_;
};

ScopedAStatus Provider::getCameraDeviceInterface(const std::string& dev, std::shared_ptr<device::ICameraDevice>* out) {
    for (auto& c : cams_)
        if (dev == name(c)) {
            *out = ndk::SharedRefBase::make<Device>(c, this);
            return ScopedAStatus::ok();
        }
    return fail(Status::ILLEGAL_ARGUMENT);
}

int main() {
    signal(SIGPIPE, SIG_IGN);
    ABinderProcess_setThreadPoolMaxThreadCount(6);
    ABinderProcess_startThreadPool();
    auto p = ndk::SharedRefBase::make<Provider>();
    const char* inst = "android.hardware.camera.provider.ICameraProvider/internal/0";
    if (AServiceManager_addService(p->asBinder().get(), inst) != STATUS_OK) {
        ALOGE("could not register %s", inst);
        return 1;
    }
    ABinderProcess_joinThreadPool();
    return 0;
}
