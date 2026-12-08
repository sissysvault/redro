package dev.redro.profileprobe;

import android.app.Activity;
import android.content.pm.PackageManager;
import android.hardware.camera2.CameraManager;
import android.hardware.display.DisplayManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.Process;
import android.os.Vibrator;
import android.util.DisplayMetrics;
import android.util.Log;
import android.view.Choreographer;
import android.view.Display;
import android.view.WindowManager;
import java.util.Arrays;
import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

public final class ProbeActivity extends Activity {
    private static final String TAG = "RedroProfileProbe";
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
                report.put("refresh_hz", display.getRefreshRate());
                Display.Mode activeMode = display.getMode();
                report.put("active_mode_hz", activeMode.getRefreshRate());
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
            if (getIntent().getBooleanExtra("measure_frames", false)) {
                frameReport = report;
                frameIntervalsNs = new long[FRAME_INTERVAL_COUNT];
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
        stopFrameSampling();
        try {
            frameReport.put("frame_sampling_status", status);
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
}
