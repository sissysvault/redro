"""Profile battery: the bundled Cuttlefish health HAL, and a simulated power supply
that the base image's own health HAL reads."""

# Level of the static power supply that arch_spoof publishes without --health.
BATTERY_LEVEL = 85
DEFAULT_BATTERY_CAPACITY_MAH = 4_000


def battery_capacity_mah(profile):
    capacity = profile.get("battery_mah")
    return DEFAULT_BATTERY_CAPACITY_MAH if capacity is None else capacity


def charge_values(capacity_mah):
    full_uah = capacity_mah * 1000
    remaining_uah = full_uah * BATTERY_LEVEL // 100
    return full_uah, remaining_uah


SIMULATOR_SCRIPT = "system/bin/redro-battery.sh"
SIMULATOR_RC = "system/etc/init/zz_redro_battery.rc"

# The base health HAL (AOSP BatteryMonitor) reads /sys/class/power_supply. This
# service publishes a battery there that drains to a random 10-30%, charges to a
# random 80-90% (never full) and repeats; voltage, current and temperature follow.
_SIMULATOR = """#!/system/bin/sh
# "setup" publishes the battery and mounts it; without an argument the level changes over time.
# init services run with umask 077; the health HAL runs as system and must read these files.
# No "scope" file: BatteryMonitor skips Device-scoped supplies such as stylus batteries.
umask 022
MB=${{REDRO_TOYBOX:-/system/bin/toybox}}
BD=${{REDRO_BATTERY_DIR:-/dev/pwrsupply}}
FULL={full_uah}
w() {{ echo "$2" > $BD/$1; }}
update() {{
    w battery/capacity $level
    w battery/charge_counter $((FULL / 100 * level))
    w battery/voltage_now $((3500000 + level * 7500 + RANDOM % 20000))
    if [ $level -le 15 ]; then w battery/capacity_level Low; else w battery/capacity_level Normal; fi
    if [ $charging = 1 ]; then
        w battery/status Charging; w ac/online 1
        w battery/current_now $((1200000 + RANDOM % 600000)); w battery/temp $((330 + RANDOM % 50))
    else
        w battery/status Discharging; w ac/online 0
        w battery/current_now -$((250000 + RANDOM % 300000)); w battery/temp $((290 + RANDOM % 40))
    fi
}}
if [ "$1" = setup ]; then
    $MB mkdir -p $BD/battery $BD/ac $BD/usb
    for kv in "battery/present 1" "battery/health Good" "battery/technology Li-ion" \\
              "battery/type Battery" "battery/charge_full $FULL" \\
              "battery/charge_full_design $FULL" "battery/cycle_count {cycles}" \\
              "ac/type Mains" "ac/present 1" "usb/type USB" "usb/present 1" "usb/online 0"; do
        set -- $kv; w $1 "$2"
    done
    level=$((50 + RANDOM % 36)); charging=0
    update
    exec $MB mount -o bind $BD /sys/class/power_supply
fi
level=$(cat $BD/battery/capacity)
charging=0; [ "$(cat $BD/battery/status)" = Charging ] && charging=1
low=$((10 + RANDOM % 21)); high=$((80 + RANDOM % 11))
while true; do
    if [ $charging = 1 ]; then
        $MB sleep 60; level=$((level + 1))
        if [ $level -ge $high ]; then charging=0; high=$((80 + RANDOM % 11)); fi
    else
        $MB sleep 180; level=$((level - 1))
        if [ $level -le $low ]; then charging=1; low=$((10 + RANDOM % 21)); fi
    fi
    update
done
"""

# init runs the setup to completion, then restarts the base health HAL (which scanned
# power_supply before the mount) before the level starts changing.
_SIMULATOR_RC = """# Simulated power supply for the base health HAL.
service redro_battery_setup /system/bin/sh /{script} setup
    user root
    group root
    oneshot
    disabled
    seclabel u:r:init:s0

service redro_battery /system/bin/sh /{script}
    user root
    group root
    disabled
    seclabel u:r:init:s0

on post-fs-data
    exec_start redro_battery_setup
    restart {service}
    start redro_battery
"""


def simulator_files(profile, health_service):
    """Script and init file for the battery simulator; health_service is the base's HAL service."""
    full_uah, _ = charge_values(battery_capacity_mah(profile))
    cycles = 20 + sum(map(ord, profile.get("model", ""))) % 380
    return {
        SIMULATOR_SCRIPT: (_SIMULATOR.format(full_uah=full_uah, cycles=cycles), 0o755),
        SIMULATOR_RC: (_SIMULATOR_RC.format(script=SIMULATOR_SCRIPT, service=health_service), 0o644),
    }
