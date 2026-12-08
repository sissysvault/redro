"""Check a RedroProfileProbe report against the profile used to build the guest."""

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from camera_profile import camera_ids_for_profile
from display_profile import refresh_rate_bits
from memory_profile import ram_mib
from redroid_identity import fingerprint, load_pool, select, valid_refresh_rate, validate


def read_report(lines):
    report = None
    for line in lines:
        if line.lstrip().startswith("{"):
            report = json.loads(line)
    if report is None:
        raise ValueError("No JSON report from RedroProfileProbe")
    return report


def check_report(profile, report):
    expected = {
        "sdk": int(profile["sdk"]),
        "model": profile["model"],
        "camera_permission": False,
        "camera_any": True,
        "camera_back": True,
        "camera_front": True,
        "camera_ids": list(camera_ids_for_profile(profile)),
        "display_present": True,
        "display_id": 0,
        "density_dpi": int(profile.get("dpi") or 320),
    }
    if "build_fingerprint" in report:
        expected["build_fingerprint"] = fingerprint(profile)
    if "mode_width" in report or "mode_height" in report:
        expected["mode_width"] = int(profile.get("width") or 720)
        expected["mode_height"] = int(profile.get("height") or 1280)

    mismatches = []
    for field, value in expected.items():
        observed = report.get(field)
        if type(observed) is not type(value) or observed != value:
            mismatches.append(f"{field} expected {value!r}, observed {observed!r}")

    uid = report.get("uid")
    if type(uid) is not int or not 10000 <= uid % 100000 <= 19999:
        mismatches.append(f"uid expected an Android app UID, observed {uid!r}")
    if "mode_width" not in expected:
        geometry = (report.get("width"), report.get("height"))
        dimensions = (int(profile.get("width") or 720), int(profile.get("height") or 1280))
        if geometry not in (dimensions, dimensions[::-1]):
            mismatches.append(f"display geometry expected {dimensions!r}, observed {geometry!r}")

    capacity = ram_mib(profile)
    if "memory" in report and capacity is not None:
        memory = report["memory"]
        if isinstance(memory, dict):
            total = capacity * 1024 ** 2
            fields = ["total_bytes"]
            if int(profile["sdk"]) >= 34:
                fields.append("advertised_bytes")
            for field in fields:
                observed = memory.get(field)
                if type(observed) is not int or observed != total:
                    mismatches.append(f"memory.{field} expected {total}, observed {observed!r}")
        else:
            mismatches.append(f"memory expected an Android memory report, observed {memory!r}")

    rate = profile.get("refresh_hz")
    if rate is not None:
        for field in ("refresh_hz", "active_mode_hz"):
            observed = report.get(field)
            if not valid_refresh_rate(observed) or refresh_rate_bits(observed) != refresh_rate_bits(rate):
                mismatches.append(f"{field} expected {rate!r}, observed {observed!r}")

        modes = profile.get("supported_refresh_hz") or [rate]
        mode_bits = sorted(map(refresh_rate_bits, modes))
        for field in ("supported_refresh_hz", "supported_mode_hz"):
            observed = report.get(field)
            if (not isinstance(observed, list)
                    or any(not valid_refresh_rate(value) for value in observed)
                    or sorted(map(refresh_rate_bits, observed)) != mode_bits):
                mismatches.append(f"{field} expected {modes!r}, observed {observed!r}")
    return mismatches


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", help="profile name, ID or zero-based index")
    parser.add_argument("--from", dest="from_file", help="profile catalog used to launch the guest")
    args = parser.parse_args()
    profile = select(load_pool(args.from_file), args)
    validate(profile)
    try:
        report = read_report(sys.stdin)
    except ValueError as error:
        parser.error(str(error))
    mismatches = check_report(profile, report)
    if mismatches:
        for mismatch in mismatches:
            print(mismatch, file=sys.stderr)
        return 1
    print(f"Profile probe matches {profile['marketname']} (SDK {profile['sdk']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
