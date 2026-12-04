"""First-boot Google Services Framework check-in trigger."""

SCRIPT = """#!/system/bin/sh
# Retry the platform check-in broadcast until GSF records an Android ID.
DONE="$(/system/bin/getprop persist.redro.gms_checkin_done)"
[ "$DONE" = "1" ] && exit 0

if ! /system/bin/pm path com.google.android.gsf >/dev/null 2>&1; then
    /system/bin/setprop sys.redro.gms_checkin_status no_gsf
    exit 0
fi

i=0
while [ "$i" -lt 120 ]; do
    android_id=$(/system/bin/content query \\
        --uri content://com.google.android.gsf.gservices \\
        --projection value --where "name='android_id'" 2>/dev/null |
        /system/bin/sed -n 's/.*value=//p' | /system/bin/head -1)
    case "$android_id" in
        ""|0|null)
            if /system/bin/dumpsys connectivity 2>/dev/null | /system/bin/grep -q VALIDATED; then
                /system/bin/am broadcast --user 0 -f 0x20 \\
                    -a android.server.checkin.CHECKIN >/dev/null 2>&1
                /system/bin/setprop sys.redro.gms_checkin_status requested
            fi
            ;;
        *)
            /system/bin/setprop persist.redro.gms_checkin_done 1
            /system/bin/setprop sys.redro.gms_checkin_status complete
            exit 0
            ;;
    esac
    /system/bin/sleep 30
    i=$((i + 1))
done

/system/bin/setprop sys.redro.gms_checkin_status timeout
"""

INIT_RC = """\
service redro-gms-checkin /system/bin/redro-gms-checkin.sh
    class late_start
    user root
    group root
    seclabel u:r:init:s0
    disabled
    oneshot

on property:sys.boot_completed=1
    start redro-gms-checkin
"""


def files():
    return {
        "system/bin/redro-gms-checkin.sh": (SCRIPT, 0o755),
        "system/etc/init/zz_redro_gms_checkin.rc": (INIT_RC, 0o644),
    }
