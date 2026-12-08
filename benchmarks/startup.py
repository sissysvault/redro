"""Measure Redro startup phases independently (python3 -m benchmarks.startup)."""

import argparse
import json
import re
import subprocess
import time
import uuid

import block_rootfs


def docker(*args, timeout=None):
    result = subprocess.run(
        ["docker", *args], text=True, capture_output=True, timeout=timeout
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip())
    return result.stdout.strip()


def android(container, *args, timeout=10):
    return docker("exec", container, *args, timeout=timeout)


def elapsed_ms(start):
    return round((time.monotonic() - start) * 1000)


def boot_milestones(container):
    """Report offsets from Android init using Android's own monotonic clock."""
    try:
        init_ns = android(container, "getprop", "ro.boottime.init", timeout=3)
        events = android(container, "logcat", "-b", "events", "-d", timeout=5)
    except (RuntimeError, subprocess.TimeoutExpired):
        return {}
    if not init_ns.isdecimal():
        return {}
    init_ms = int(init_ns) // 1_000_000
    milestones = {}
    for name, uptime_ms in re.findall(r"\b(boot_progress_\w+):\s+(\d+)\s*$",
                                     events, re.MULTILINE):
        offset = int(uptime_ms) - init_ms
        if offset >= 0:
            milestones.setdefault(name, offset)
    return milestones


def boot_exit_state(container, timeout):
    try:
        state = json.loads(docker("inspect", "--format", "{{json .State}}", container,
                                  timeout=timeout))
    except (RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return None
    if state["Status"] not in {"exited", "dead"}:
        return None
    return {"status": state["Status"], "exit_code": state["ExitCode"],
            "oom_killed": state["OOMKilled"]}


def measure_boot(container, timeout):
    if docker("inspect", "--format", "{{.State.Status}}", container, timeout=10) not in {
        "created", "exited"
    }:
        raise RuntimeError("Boot benchmarking requires a created or stopped container.")
    start = time.monotonic()
    docker("start", container, timeout=timeout)
    report = {"docker_start_ms": elapsed_ms(start), "android_boot_completed_ms": None}
    while (remaining := timeout - (time.monotonic() - start)) > 0:
        try:
            booted = android(container, "getprop", "sys.boot_completed",
                             timeout=min(remaining, 5))
        except RuntimeError:
            remaining = timeout - (time.monotonic() - start)
            if remaining > 0:
                exit_state = boot_exit_state(container, timeout=min(remaining, 2))
                if exit_state is not None:
                    report["container_exit"] = exit_state
                    break
            booted = ""
        except subprocess.TimeoutExpired:
            booted = ""
        if booted == "1":
            report["android_boot_completed_ms"] = elapsed_ms(start)
            break
        remaining = timeout - (time.monotonic() - start)
        if remaining > 0:
            time.sleep(min(remaining, 0.5))
    report["android_init_milestones_ms"] = {} if "container_exit" in report else boot_milestones(container)
    return report


def measure_launch(container, component, timeout):
    start = time.monotonic()
    output = android(
        container, "am", "start", "-S", "-W", "--user", "current",
        "-a", "android.intent.action.MAIN", "-c", "android.intent.category.LAUNCHER",
        "-n", component, timeout=timeout,
    )
    fields = dict(line.split(": ", 1) for line in output.splitlines() if ": " in line)
    launch_state = fields.get("LaunchState")
    total_time = fields.get("TotalTime", "")
    cold_time = None
    if fields.get("Status") == "ok" and launch_state == "COLD" and total_time.isdecimal():
        cold_time = int(total_time) or None
    return {
        "android_cold_launch_ms": cold_time,
        "command_wall_ms": elapsed_ms(start),
        "android_output": output,
    }


def wait_for_display(container, timeout):
    """Wake the guest and wait for its display before starting the launch timer."""
    deadline = time.monotonic() + timeout
    android(container, "input", "keyevent", "KEYCODE_WAKEUP", timeout=timeout)
    if (remaining := deadline - time.monotonic()) > 0:
        android(container, "wm", "dismiss-keyguard", timeout=remaining)
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            windows = android(container, "dumpsys", "window", timeout=min(remaining, 5))
        except subprocess.TimeoutExpired:
            continue
        if re.search(r"\bmScreenOnFully=true\b", windows):
            return
        time.sleep(0.25)
    raise RuntimeError("The guest display did not turn fully on before the launch.")


def measure_process(container, component, timeout):
    """Time the Android launch request through creation of the app process."""
    package = component.split("/", 1)[0]
    marker = f"launch-{uuid.uuid4().hex}"
    deadline = time.monotonic() + timeout
    output = android(
        container, "/system/bin/sh", "-c",
        'am force-stop --user current "$1" && '
        '/system/bin/log -t RedroStartup "$2" && '
        'am start --user current -n "$3"',
        "sh", package, marker, component, timeout=timeout,
    )
    process_ms = None
    if "Error:" not in output:
        while (remaining := deadline - time.monotonic()) > 0:
            events = android(
                container, "logcat", "-b", "main", "-b", "events", "-d", "-t", "2500",
                "-v", "epoch", "-v", "usec", "-s", "RedroStartup", "am_proc_start",
                timeout=remaining,
            )
            process_ms = process_event_time(events, marker, package)
            if process_ms is not None:
                break
            time.sleep(0.25)
    return {"android_process_start_ms": process_ms, "android_output": output}


def process_event_time(events, marker, package):
    started_at = None
    for line in events.splitlines():
        timestamp = re.match(r"^\s*(\d+\.\d+)\s", line)
        if not timestamp:
            continue
        if line.endswith(f"RedroStartup: {marker}"):
            started_at = float(timestamp[1])
            continue
        if started_at is None:
            continue
        event = re.search(r"\bam_proc_start:\s*\[[^,]+,[^,]+,[^,]+,([^,]+),([^,]+),", line)
        if event and event[1].split(":", 1)[0] == package and event[2].endswith("activity"):
            elapsed = float(timestamp[1]) - started_at
            if elapsed >= 0:
                return round(elapsed * 1000, 1)
    return None


def diagnose_launch(container, timeout):
    """Collect recent launch evidence from an existing guest."""
    report = {"container": container}
    errors = {}
    queries = (
        ("docker_status", docker, ("inspect", "--format", "{{.State.Status}}", container)),
        ("boot_completed", android, (container, "getprop", "sys.boot_completed")),
        ("model", android, (container, "getprop", "ro.product.model")),
        ("window_state", android, (container, "dumpsys", "window")),
        ("logcat", android, (container, "logcat", "-b", "main", "-b", "system", "-b", "crash",
                             "-d", "-t", "250", "-v", "threadtime")),
    )
    for field, command, args in queries:
        try:
            report[field] = command(*args, timeout=timeout)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
            errors[field] = str(error)
    if "window_state" in report:
        keys = ("mCurrentFocus=", "mFocusedApp=", "mScreenOnFully=")
        report["window_state"] = [
            line.strip() for line in report["window_state"].splitlines()
            if any(key in line for key in keys)
        ]
    if errors:
        report["errors"] = errors
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="phase", required=True)
    prepare = sub.add_parser("prepare", help="measure ext4 preparation for an image")
    prepare.add_argument("image")
    boot = sub.add_parser("boot", help="start a stopped container and time Android boot")
    boot.add_argument("container")
    boot.add_argument("--timeout", type=int, default=180)
    launch = sub.add_parser("launch", help="force-stop and launch an installed app")
    launch.add_argument("container")
    launch.add_argument("component", help="Android launcher component (package/activity)")
    launch.add_argument("--runs", type=int, default=3)
    launch.add_argument("--timeout", type=int, default=60)
    launch.add_argument("--wake-display", action="store_true",
                        help="wake the display and dismiss the keyguard before each timed launch")
    process = sub.add_parser("process", help="time creation of an app process, without waiting for UI")
    process.add_argument("container")
    process.add_argument("component")
    process.add_argument("--runs", type=int, default=3)
    process.add_argument("--timeout", type=int, default=20)
    diagnose = sub.add_parser("diagnose", help="collect boot, window and log state after an app launch")
    diagnose.add_argument("container")
    diagnose.add_argument("--timeout", type=int, default=10, help="timeout in seconds per query")
    args = parser.parse_args()
    if getattr(args, "timeout", 1) < 1 or getattr(args, "runs", 1) < 1:
        parser.error("--timeout and --runs must be positive")
    try:
        if args.phase == "prepare":
            start = time.monotonic()
            volume = block_rootfs.prepare(args.image)
            report = {"image": args.image, "volume": volume, "prepare_ms": elapsed_ms(start)}
        elif args.phase == "boot":
            report = measure_boot(args.container, args.timeout)
        elif args.phase == "process":
            report = {"component": args.component, "process_starts": [
                measure_process(args.container, args.component, args.timeout)
                for _ in range(args.runs)
            ]}
        elif args.phase == "diagnose":
            report = diagnose_launch(args.container, args.timeout)
        else:
            launches = []
            for _ in range(args.runs):
                if args.wake_display:
                    wait_for_display(args.container, args.timeout)
                launches.append(measure_launch(args.container, args.component, args.timeout))
            report = {"component": args.component, "launches": launches}
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(report, indent=2))
    if args.phase == "boot" and report["android_boot_completed_ms"] is None:
        if "container_exit" in report:
            parser.exit(1, "The container stopped before Android reported boot completion.\n")
        parser.exit(1, f"Android did not report boot completion within {args.timeout}s.\n")


if __name__ == "__main__":
    main()
