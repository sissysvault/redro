package dev.redro.profileprobe;

import android.app.Activity;
import android.app.ActivityManager;
import android.bluetooth.BluetoothManager;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.PackageManager;
import android.hardware.Sensor;
import android.hardware.SensorManager;
import android.hardware.camera2.CameraManager;
import android.hardware.display.DisplayManager;
import android.hardware.fingerprint.FingerprintManager;
import android.media.AudioDeviceInfo;
import android.media.AudioManager;
import android.net.ConnectivityManager;
import android.net.LinkProperties;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.net.wifi.WifiManager;
import android.opengl.EGL14;
import android.opengl.EGLConfig;
import android.opengl.EGLContext;
import android.opengl.EGLDisplay;
import android.opengl.EGLSurface;
import android.opengl.GLES20;
import android.os.BatteryManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.Process;
import android.os.StatFs;
import android.os.Vibrator;
import android.telephony.TelephonyManager;
import android.util.DisplayMetrics;
import android.util.Log;
import android.view.Choreographer;
import android.view.Display;
import android.view.View;
import android.view.WindowManager;
import java.io.BufferedReader;
import java.io.FileReader;
import java.io.IOException;
import java.util.Arrays;
import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

public final class ProbeActivity extends Activity {
    private static final String TAG = "RedroProfileProbe";
    private static final String SENSOR_TAG = "RedroSensorProbe";
    private static final int FRAME_INTERVAL_COUNT = 30;
    private static final long FRAME_SAMPLE_TIMEOUT_MS = 10_000;

    private final Handler handler = new Handler(Looper.getMainLooper());
    private final Choreographer.FrameCallback frameCallback = new Choreographer.FrameCallback() {
        @Override
        public void doFrame(long frameTimeNanos) {
            recordFrame(frameTimeNanos);
        }
    };
    private final Runnable frameTimeout = new Runnable() {
        @Override
        public void run() {
            reportFrames("timeout");
        }
    };
    private Choreographer choreographer;
    private JSONObject frameReport;
    private long[] frameIntervalsNs;
    private long previousFrameNs;
    private int callbackCount;
    private int intervalCount;

    @Override
    protected void onCreate(Bundle savedState) {
        super.onCreate(savedState);
        try {
            JSONObject report = new JSONObject();
            report.put("sdk", Build.VERSION.SDK_INT);
            report.put("model", Build.MODEL);
            report.put("uid", Process.myUid());
            report.put("camera_permission", checkSelfPermission("android.permission.CAMERA")
                    == PackageManager.PERMISSION_GRANTED);
            PackageManager packages = getPackageManager();
            report.put("camera_any", packages.hasSystemFeature(PackageManager.FEATURE_CAMERA_ANY));
            report.put("camera_back", packages.hasSystemFeature(PackageManager.FEATURE_CAMERA));
            report.put("camera_front", packages.hasSystemFeature(PackageManager.FEATURE_CAMERA_FRONT));
            String[] cameraIds = getSystemService(CameraManager.class).getCameraIdList();
            report.put("camera_ids", new JSONArray(Arrays.asList(cameraIds)));

            Display display = getSystemService(DisplayManager.class).getDisplay(Display.DEFAULT_DISPLAY);
            report.put("display_present", display != null);
            if (display != null) {
                DisplayMetrics metrics = new DisplayMetrics();
                display.getRealMetrics(metrics);
                report.put("display_id", display.getDisplayId());
                report.put("display_state", display.getState());
                report.put("width", metrics.widthPixels);
                report.put("height", metrics.heightPixels);
                report.put("density_dpi", metrics.densityDpi);
                report.put("widevine", widevineIdentity());
                report.put("refresh_hz", display.getRefreshRate());
                report.put("presentation_deadline_ns", display.getPresentationDeadlineNanos());
                report.put("app_vsync_offset_ns", display.getAppVsyncOffsetNanos());
                Display.Mode activeMode = display.getMode();
                report.put("active_mode_hz", activeMode.getRefreshRate());
                report.put("mode_width", activeMode.getPhysicalWidth());
                report.put("mode_height", activeMode.getPhysicalHeight());
                if (Build.VERSION.SDK_INT >= 34) {
                    report.put("active_mode_hdr_types", new JSONArray(activeMode.getSupportedHdrTypes()));
                }
                JSONArray supportedRates = new JSONArray();
                for (float rate : display.getSupportedRefreshRates()) {
                    supportedRates.put(rate);
                }
                report.put("supported_refresh_hz", supportedRates);
                JSONArray modeRates = new JSONArray();
                for (Display.Mode mode : display.getSupportedModes()) {
                    modeRates.put(mode.getRefreshRate());
                }
                report.put("supported_mode_hz", modeRates);
            }
            Vibrator vibrator = getSystemService(Vibrator.class);
            report.put("has_vibrator", vibrator != null && vibrator.hasVibrator());
            if (getIntent().getBooleanExtra("measure_hardware", false)) {
                report.put("build_fingerprint", Build.FINGERPRINT);
                report.put("advertising_id", readAdvertisingId());
                report.put("phone_hardware", readPhoneHardware(packages));
                report.put("battery", readBattery());
                report.put("sensor_count", logSensors());
                report.put("memory", readMemory());
                StatFs storage = new StatFs(getDataDir().getAbsolutePath());
                report.put("app_data_total_bytes", storage.getTotalBytes());
                report.put("app_data_available_bytes", storage.getAvailableBytes());
            }
            if (getIntent().getBooleanExtra("measure_gles", false)) {
                report.put("gles", readGles());
            }
            if (getIntent().getBooleanExtra("measure_frames", false)) {
                frameReport = report;
                frameIntervalsNs = new long[FRAME_INTERVAL_COUNT];
                View surfaceTest = new View(this);
                surfaceTest.setBackgroundColor(0xff165a9f);
                setContentView(surfaceTest);
                getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
                handler.postDelayed(frameTimeout, FRAME_SAMPLE_TIMEOUT_MS);
                return;
            }
            Log.i(TAG, report.toString());
        } catch (Exception error) {
            Log.e(TAG, "Profile probe failed", error);
        }
        finish();
    }

    @SuppressWarnings("deprecation")
    private JSONObject readPhoneHardware(PackageManager packages) throws JSONException {
        JSONObject values = new JSONObject();
        values.put("telephony_feature", packages.hasSystemFeature(PackageManager.FEATURE_TELEPHONY));
        values.put("wifi_feature", packages.hasSystemFeature(PackageManager.FEATURE_WIFI));
        values.put("bluetooth_feature", packages.hasSystemFeature(PackageManager.FEATURE_BLUETOOTH));
        values.put("bluetooth_le_feature", packages.hasSystemFeature(PackageManager.FEATURE_BLUETOOTH_LE));
        values.put("fingerprint_feature", packages.hasSystemFeature(PackageManager.FEATURE_FINGERPRINT));

        TelephonyManager phone = getSystemService(TelephonyManager.class);
        values.put("telephony_service", phone != null);
        if (phone != null) {
            try {
                values.put("phone_type", phone.getPhoneType());
                values.put("network_operator", phone.getNetworkOperator());
                values.put("sim_state", phone.getSimState());
            } catch (SecurityException | UnsupportedOperationException error) {
                values.put("telephony_error", error.getClass().getSimpleName());
            }
        }

        WifiManager wifi = getApplicationContext().getSystemService(WifiManager.class);
        values.put("wifi_service", wifi != null);
        if (wifi != null) {
            values.put("wifi_enabled", wifi.isWifiEnabled());
        }
        ConnectivityManager connectivity = getSystemService(ConnectivityManager.class);
        Network network = connectivity != null ? connectivity.getActiveNetwork() : null;
        values.put("active_interface", JSONObject.NULL);
        if (network != null) {
            LinkProperties link = connectivity.getLinkProperties(network);
            NetworkCapabilities capabilities = connectivity.getNetworkCapabilities(network);
            if (link != null && link.getInterfaceName() != null) {
                values.put("active_interface", link.getInterfaceName());
            }
            if (capabilities != null) {
                values.put("active_transport_wifi", capabilities.hasTransport(NetworkCapabilities.TRANSPORT_WIFI));
                values.put("active_transport_cellular", capabilities.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR));
                values.put("active_transport_ethernet", capabilities.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET));
            }
        }

        // os.arch is a JVM property (invisible to getprop); reCAPTCHA reads it. ART
        // treats os.arch as unchangeable (set once at VM init from the real ISA), so
        // it reports the x86_64 execution ISA regardless of the arm64 Build ABI.
        values.put("os_arch", System.getProperty("os.arch"));
        // The app-visible Settings.Secure.ANDROID_ID (per-app SSAID on Android 8+).
        try {
            values.put("android_id", android.provider.Settings.Secure.getString(
                    getContentResolver(), android.provider.Settings.Secure.ANDROID_ID));
        } catch (Throwable t) { values.put("android_id", JSONObject.NULL); }
        // The MAC WifiInfo reports to the app (Android masks this to 02:00:00:00:00:00
        // for apps without special permission).
        try {
            android.net.wifi.WifiInfo wi = ((android.net.wifi.WifiManager)
                    getApplicationContext().getSystemService(WIFI_SERVICE)).getConnectionInfo();
            values.put("wifi_mac_app", wi == null ? JSONObject.NULL : wi.getMacAddress());
        } catch (Throwable t) { values.put("wifi_mac_app", JSONObject.NULL); }
        // Mimic AppsFlyer's anti-fraud read: reflect android.os.SystemProperties.get on
        // the raw CPU props. These must report the arm64 story, not the x86 runtime.
        try {
            java.lang.reflect.Method get = Class.forName("android.os.SystemProperties")
                    .getMethod("get", String.class);
            values.put("sysprop_abilist", get.invoke(null, "ro.product.cpu.abilist"));
            values.put("sysprop_abilist64", get.invoke(null, "ro.product.cpu.abilist64"));
            values.put("sysprop_abi", get.invoke(null, "ro.product.cpu.abi"));
        } catch (Throwable t) {
            values.put("sysprop_abilist", "exc:" + t.getClass().getSimpleName());
        }

        BluetoothManager bluetooth = getSystemService(BluetoothManager.class);
        values.put("bluetooth_adapter", bluetooth != null && bluetooth.getAdapter() != null);
        FingerprintManager fingerprint = getSystemService(FingerprintManager.class);
        try {
            values.put("fingerprint_hardware", fingerprint != null && fingerprint.isHardwareDetected());
        } catch (SecurityException error) {
            values.put("fingerprint_hardware", JSONObject.NULL);
        }

        AudioManager audio = getSystemService(AudioManager.class);
        if (audio != null) {
            JSONArray outputs = new JSONArray();
            for (AudioDeviceInfo device : audio.getDevices(AudioManager.GET_DEVICES_OUTPUTS)) {
                JSONObject output = new JSONObject();
                output.put("type", device.getType());
                output.put("sample_rates_hz", new JSONArray(device.getSampleRates()));
                outputs.put(output);
            }
            values.put("audio_outputs", outputs);
        }
        return values;
    }

    private JSONObject readMemory() throws JSONException {
        JSONObject values = new JSONObject();
        ActivityManager manager = getSystemService(ActivityManager.class);
        if (manager != null) {
            ActivityManager.MemoryInfo info = new ActivityManager.MemoryInfo();
            manager.getMemoryInfo(info);
            values.put("total_bytes", info.totalMem);
            values.put("available_bytes", info.availMem);
            if (Build.VERSION.SDK_INT >= 34) {
                values.put("advertised_bytes", info.advertisedMem);
            }
        }
        try (BufferedReader source = new BufferedReader(new FileReader("/proc/meminfo"))) {
            String line;
            while ((line = source.readLine()) != null) {
                if (line.startsWith("MemTotal:")) {
                    String[] fields = line.split("\\s+");
                    values.put("proc_memtotal_kib", Long.parseLong(fields[1]));
                    break;
                }
            }
        } catch (IOException | SecurityException error) {
            values.put("proc_memtotal_kib", JSONObject.NULL);
        }
        return values;
    }

    private JSONObject readGles() throws JSONException {
        JSONObject values = new JSONObject();
        values.put("process_is_64_bit", Process.is64Bit());
        EGLDisplay display = EGL14.eglGetDisplay(EGL14.EGL_DEFAULT_DISPLAY);
        if (EGL14.EGL_NO_DISPLAY.equals(display) ||
                !EGL14.eglInitialize(display, new int[1], 0, new int[1], 0)) {
            return glesError(values, "initialize");
        }
        EGLContext context = EGL14.EGL_NO_CONTEXT;
        EGLSurface surface = EGL14.EGL_NO_SURFACE;
        boolean current = false;
        try {
            int[] attributes = {
                EGL14.EGL_SURFACE_TYPE, EGL14.EGL_PBUFFER_BIT,
                EGL14.EGL_RENDERABLE_TYPE, EGL14.EGL_OPENGL_ES2_BIT,
                EGL14.EGL_NONE
            };
            EGLConfig[] configs = new EGLConfig[1];
            int[] count = new int[1];
            if (!EGL14.eglChooseConfig(display, attributes, 0, configs, 0, configs.length,
                    count, 0) || count[0] == 0) {
                return glesError(values, "choose_config");
            }
            context = EGL14.eglCreateContext(display, configs[0], EGL14.EGL_NO_CONTEXT,
                    new int[] {EGL14.EGL_CONTEXT_CLIENT_VERSION, 2, EGL14.EGL_NONE}, 0);
            if (EGL14.EGL_NO_CONTEXT.equals(context)) {
                return glesError(values, "create_context");
            }
            surface = EGL14.eglCreatePbufferSurface(display, configs[0],
                    new int[] {EGL14.EGL_WIDTH, 1, EGL14.EGL_HEIGHT, 1, EGL14.EGL_NONE}, 0);
            if (EGL14.EGL_NO_SURFACE.equals(surface)) {
                return glesError(values, "create_surface");
            }
            current = EGL14.eglMakeCurrent(display, surface, surface, context);
            if (!current) {
                return glesError(values, "make_current");
            }
            String vendor = GLES20.glGetString(GLES20.GL_VENDOR);
            String renderer = GLES20.glGetString(GLES20.GL_RENDERER);
            String version = GLES20.glGetString(GLES20.GL_VERSION);
            if (vendor == null || renderer == null || version == null) {
                values.put("failed_at", "get_string");
                values.put("gl_error", GLES20.glGetError());
                return values;
            }
            values.put("vendor", vendor);
            values.put("renderer", renderer);
            values.put("version", version);
            return values;
        } finally {
            if (current) {
                EGL14.eglMakeCurrent(display, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_SURFACE,
                        EGL14.EGL_NO_CONTEXT);
            }
            if (!EGL14.EGL_NO_SURFACE.equals(surface)) {
                EGL14.eglDestroySurface(display, surface);
            }
            if (!EGL14.EGL_NO_CONTEXT.equals(context)) {
                EGL14.eglDestroyContext(display, context);
            }
            EGL14.eglTerminate(display);
        }
    }

    private static JSONObject glesError(JSONObject values, String stage) throws JSONException {
        values.put("failed_at", stage);
        values.put("egl_error", EGL14.eglGetError());
        return values;
    }

    private JSONObject readBattery() throws JSONException {
        JSONObject values = new JSONObject();
        BatteryManager manager = getSystemService(BatteryManager.class);
        if (manager != null) {
            putBatteryProperty(values, manager, "charge_counter_uah",
                    BatteryManager.BATTERY_PROPERTY_CHARGE_COUNTER);
            putBatteryProperty(values, manager, "capacity_percent",
                    BatteryManager.BATTERY_PROPERTY_CAPACITY);
            putBatteryProperty(values, manager, "current_now_ua",
                    BatteryManager.BATTERY_PROPERTY_CURRENT_NOW);
            putBatteryProperty(values, manager, "current_average_ua",
                    BatteryManager.BATTERY_PROPERTY_CURRENT_AVERAGE);
        }
        Intent status = registerReceiver(null, new IntentFilter(Intent.ACTION_BATTERY_CHANGED));
        if (status != null) {
            putBatteryExtra(values, status, "health", BatteryManager.EXTRA_HEALTH);
            putBatteryExtra(values, status, "status", BatteryManager.EXTRA_STATUS);
            putBatteryExtra(values, status, "plugged", BatteryManager.EXTRA_PLUGGED);
            putBatteryExtra(values, status, "temperature_tenths_c", BatteryManager.EXTRA_TEMPERATURE);
            putBatteryExtra(values, status, "voltage_mv", BatteryManager.EXTRA_VOLTAGE);
        }
        return values;
    }

    private static void putBatteryProperty(JSONObject values, BatteryManager manager, String key,
            int property) throws JSONException {
        long value = manager.getLongProperty(property);
        values.put(key, value == Long.MIN_VALUE ? JSONObject.NULL : Long.valueOf(value));
    }

    private static void putBatteryExtra(JSONObject values, Intent status, String key, String extra)
            throws JSONException {
        if (status.hasExtra(extra)) {
            values.put(key, status.getIntExtra(extra, 0));
        }
    }

    private int logSensors() throws JSONException {
        SensorManager manager = getSystemService(SensorManager.class);
        if (manager == null) {
            return 0;
        }
        int count = 0;
        for (Sensor sensor : manager.getSensorList(Sensor.TYPE_ALL)) {
            JSONObject values = new JSONObject();
            values.put("type", sensor.getStringType());
            values.put("name", sensor.getName());
            values.put("vendor", sensor.getVendor());
            values.put("wake_up", sensor.isWakeUpSensor());
            putSensorNumber(values, "max_range", sensor.getMaximumRange());
            putSensorNumber(values, "resolution", sensor.getResolution());
            putSensorNumber(values, "power_ma", sensor.getPower());
            values.put("min_delay_us", sensor.getMinDelay());
            values.put("max_delay_us", sensor.getMaxDelay());
            Log.i(SENSOR_TAG, values.toString());
            count++;
        }
        return count;
    }

    private static void putSensorNumber(JSONObject values, String key, float value)
            throws JSONException {
        values.put(key, Float.isFinite(value) ? Float.valueOf(value) : JSONObject.NULL);
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (frameReport != null && hasFocus && choreographer == null) {
            choreographer = Choreographer.getInstance();
            choreographer.postFrameCallback(frameCallback);
        } else if (frameReport != null && !hasFocus && choreographer != null) {
            reportFrames("lost_focus");
        }
    }

    private void recordFrame(long frameTimeNanos) {
        callbackCount++;
        if (previousFrameNs != 0 && frameTimeNanos > previousFrameNs) {
            frameIntervalsNs[intervalCount++] = frameTimeNanos - previousFrameNs;
        }
        previousFrameNs = frameTimeNanos;
        if (intervalCount == FRAME_INTERVAL_COUNT) {
            reportFrames("complete");
        } else {
            choreographer.postFrameCallback(frameCallback);
        }
    }

    private void reportFrames(String status) {
        boolean focused = choreographer != null;
        stopFrameSampling();
        try {
            frameReport.put("frame_sampling_status", status);
            frameReport.put("frame_focus_acquired", focused);
            frameReport.put("frame_callbacks_sampled", callbackCount);
            frameReport.put("frame_intervals_sampled", intervalCount);
            if (intervalCount > 0) {
                Arrays.sort(frameIntervalsNs, 0, intervalCount);
                double lower = frameIntervalsNs[(intervalCount - 1) / 2];
                double upper = frameIntervalsNs[intervalCount / 2];
                frameReport.put("frame_interval_median_ms", (lower + upper) / 2_000_000);
                frameReport.put("frame_interval_max_ms", frameIntervalsNs[intervalCount - 1] / 1_000_000.0);
            }
            Log.i(TAG, frameReport.toString());
        } catch (JSONException error) {
            Log.e(TAG, "Frame probe failed", error);
        }
        frameReport = null;
        finish();
    }

    private void stopFrameSampling() {
        handler.removeCallbacks(frameTimeout);
        if (choreographer != null) {
            choreographer.removeFrameCallback(frameCallback);
            choreographer = null;
        }
    }

    @Override
    protected void onDestroy() {
        stopFrameSampling();
        super.onDestroy();
    }

    // Read the Advertising ID the way apps do: bind the GMS-contract service and
    // talk the IAdvertisingIdService protocol. The callback is delivered on a
    // background executor so the main thread can block for the (fast) result.
    private String readAdvertisingId() {
        // Retry: the provider process may cold-start on the first bind.
        String last = "unavailable";
        for (int attempt = 0; attempt < 3; attempt++) {
            last = bindAdvertisingId();
            if (last != null && last.length() == 36 && last.indexOf('-') == 8) return last;
            try { Thread.sleep(1000); } catch (InterruptedException ignored) { }
        }
        return last;
    }

    private String bindAdvertisingId() {
        final java.util.concurrent.CountDownLatch latch = new java.util.concurrent.CountDownLatch(1);
        final android.os.IBinder[] holder = new android.os.IBinder[1];
        android.content.ServiceConnection conn = new android.content.ServiceConnection() {
            public void onServiceConnected(android.content.ComponentName n, android.os.IBinder s) {
                holder[0] = s; latch.countDown();
            }
            public void onServiceDisconnected(android.content.ComponentName n) { }
        };
        Intent intent = new Intent("com.google.android.gms.ads.identifier.service.START");
        intent.setPackage("com.google.android.gms");
        java.util.concurrent.ExecutorService exec = java.util.concurrent.Executors.newSingleThreadExecutor();
        boolean bound = false;
        try {
            bound = bindService(intent, android.content.Context.BIND_AUTO_CREATE, exec, conn);
            if (!bound) return "bind_failed";
            if (!latch.await(12, java.util.concurrent.TimeUnit.SECONDS) || holder[0] == null) return "no_service";
            android.os.Parcel data = android.os.Parcel.obtain();
            android.os.Parcel reply = android.os.Parcel.obtain();
            try {
                data.writeInterfaceToken("com.google.android.gms.ads.identifier.internal.IAdvertisingIdService");
                holder[0].transact(1, data, reply, 0);
                reply.readException();
                String id = reply.readString();
                return id == null ? "null_id" : id;
            } finally {
                data.recycle(); reply.recycle();
            }
        } catch (Throwable t) {
            return "error:" + t;
        } finally {
            if (bound) { try { unbindService(conn); } catch (Throwable ignored) { } }
            exec.shutdownNow();
        }
    }

    private static JSONObject widevineIdentity() {
        JSONObject result = new JSONObject();
        java.util.UUID widevine = new java.util.UUID(0xEDEF8BA979D64ACEL, 0xA3C827DCD51D21EDL);
        try {
            result.put("supported", android.media.MediaDrm.isCryptoSchemeSupported(widevine));
            android.media.MediaDrm drm = new android.media.MediaDrm(widevine);
            byte[] id = drm.getPropertyByteArray(android.media.MediaDrm.PROPERTY_DEVICE_UNIQUE_ID);
            StringBuilder hex = new StringBuilder();
            for (byte b : id) hex.append(String.format("%02x", b));
            result.put("device_unique_id", hex.toString());
            for (String key : new String[] {"vendor", "version", "securityLevel", "systemId", "description"}) {
                result.put(key, drm.getPropertyString(key));
            }
            drm.close();
        } catch (Throwable t) {
            try { result.put("error", t.toString()); } catch (Exception ignored) { }
        }
        return result;
    }
}
