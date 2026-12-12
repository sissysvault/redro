package com.google.android.gms;

import android.app.Service;
import android.content.Intent;
import android.os.Binder;
import android.os.IBinder;
import android.os.Parcel;
import android.os.RemoteException;

import java.security.MessageDigest;

/**
 * A minimal, non-GMS implementation of the Advertising ID service contract.
 *
 * Apps call AdvertisingIdClient.getAdvertisingIdInfo(), which binds
 * "com.google.android.gms.ads.identifier.service.START" in package
 * com.google.android.gms and talks the IAdvertisingIdService Binder protocol.
 * Stock Redroid has no GMS, so that returns nothing. This stub answers with a
 * GAID derived from ro.serialno, so the advertising id is a deterministic
 * function of the --seed (serial = serialno(seed)) just like the other
 * identifiers. No Play Services, no network, no tracking: one stable UUID.
 *
 * The derivation mirrors seed_identity.gaid_from_serial byte-for-byte.
 */
public class RedroAdIdService extends Service {
    static final String DESCRIPTOR =
            "com.google.android.gms.ads.identifier.internal.IAdvertisingIdService";

    @Override
    public IBinder onBind(Intent intent) {
        return new AdBinder();
    }

    static String serial() {
        try {
            Class<?> sp = Class.forName("android.os.SystemProperties");
            String s = (String) sp.getMethod("get", String.class).invoke(null, "ro.serialno");
            if (s != null && !s.isEmpty()) return s;
        } catch (Throwable ignored) {
        }
        return android.os.Build.SERIAL == null ? "" : android.os.Build.SERIAL;
    }

    // An --identity-pinned advertising id, written by the boot script into this
    // app's own files dir (owned by this uid, 0400 -> unreadable by other apps,
    // and no app-visible ro.redro.* prop). Present only when gaid was pinned.
    static String pinnedGaid() {
        java.io.FileInputStream in = null;
        try {
            in = new java.io.FileInputStream("/data/data/com.google.android.gms/files/redro_gaid");
            byte[] buf = new byte[64];
            int n = in.read(buf);
            if (n > 0) {
                String s = new String(buf, 0, n, "UTF-8").trim();
                if (s.matches("[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"))
                    return s;
            }
        } catch (Throwable ignored) {
        } finally {
            if (in != null) try { in.close(); } catch (Throwable ignored) {}
        }
        return null;
    }

    static String gaid() {
        String pinned = pinnedGaid();
        if (pinned != null) return pinned;
        try {
            byte[] h = MessageDigest.getInstance("SHA-256")
                    .digest(("advertising_id:" + serial()).getBytes("UTF-8"));
            byte[] b = new byte[16];
            System.arraycopy(h, 0, b, 0, 16);
            b[6] = (byte) ((b[6] & 0x0f) | 0x40);   // UUID version 4
            b[8] = (byte) ((b[8] & 0x3f) | 0x80);   // UUID variant
            StringBuilder s = new StringBuilder();
            for (byte x : b) s.append(String.format("%02x", x));
            String u = s.toString();
            return u.substring(0, 8) + "-" + u.substring(8, 12) + "-" + u.substring(12, 16)
                    + "-" + u.substring(16, 20) + "-" + u.substring(20, 32);
        } catch (Throwable t) {
            return "00000000-0000-0000-0000-000000000000";
        }
    }

    static class AdBinder extends Binder {
        @Override
        protected boolean onTransact(int code, Parcel data, Parcel reply, int flags)
                throws RemoteException {
            switch (code) {
                case INTERFACE_TRANSACTION:
                    reply.writeString(DESCRIPTOR);
                    return true;
                case 1:                                   // String getId()
                    data.enforceInterface(DESCRIPTOR);
                    reply.writeNoException();
                    reply.writeString(gaid());
                    return true;
                case 2:                                   // boolean isLimitAdTrackingEnabled(boolean)
                    data.enforceInterface(DESCRIPTOR);
                    data.readInt();                       // caller's default
                    reply.writeNoException();
                    reply.writeInt(0);                    // tracking not limited
                    return true;
                default:
                    return super.onTransact(code, data, reply, flags);
            }
        }
    }
}
