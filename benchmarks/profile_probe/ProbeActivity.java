package dev.redro.profileprobe;

import android.app.Activity;
import android.content.pm.PackageManager;
import android.hardware.camera2.CameraManager;
import android.hardware.display.DisplayManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Process;
import android.os.Vibrator;
import android.util.DisplayMetrics;
import android.util.Log;
import android.view.Display;
import java.util.Arrays;
import org.json.JSONArray;
import org.json.JSONObject;

public final class ProbeActivity extends Activity {
    private static final String TAG = "RedroProfileProbe";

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
            Log.i(TAG, report.toString());
        } catch (Exception error) {
            Log.e(TAG, "Profile probe failed", error);
        } finally {
            finish();
        }
    }
}
