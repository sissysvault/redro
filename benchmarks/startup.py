"""Measure Redro startup phases independently (python3 -m benchmarks.startup)."""

import argparse
import json
import subprocess
import time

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


def measure_boot(container, timeout):
    if docker("inspect", "--format", "{{.State.Status}}", container, timeout=10) not in {
        "created", "exited"
    }:
        raise RuntimeError("Boot benchmarking requires a created or stopped container.")
    start = time.monotonic()
    docker("start", container, timeout=timeout)
    started_ms = elapsed_ms(start)
    while (remaining := timeout - (time.monotonic() - start)) > 0:
        try:
            booted = android(container, "getprop", "sys.boot_completed",
                             timeout=min(remaining, 5))
        except (RuntimeError, subprocess.TimeoutExpired):
            booted = ""
        if booted == "1":
            return {
                "docker_start_ms": started_ms,
                "android_boot_completed_ms": elapsed_ms(start),
            }
        remaining = timeout - (time.monotonic() - start)
        if remaining > 0:
            time.sleep(min(remaining, 0.5))
    raise RuntimeError(f"Android did not report boot completion within {timeout}s.")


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
        else:
            report = {"component": args.component, "launches": [
                measure_launch(args.container, args.component, args.timeout)
                for _ in range(args.runs)
            ]}
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
