#!/usr/bin/env python3
"""One-command redro image builder.

  ./build-image.sh                 # build/refresh the profile-independent base image (redro-base:35)
  ./build-image.sh <profile>       # build a complete profile image (identity + layers + GApps)
  ./build-image.sh --from pool.json <profile>
"""
import argparse
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gapps

FULL_LAYERS = [
    "--abi-decouple", "--uname-spoof", "--hal-rename", "--disp-rename",
    "--gl-spoof", "--sensors", "--health", "--gnss", "--nfc", "--lights",
    "--vibrator", "--audio", "--widevine", "--fingerprint", "--camera-spoof",
    "--gms-checkin",
]


def run(cmd, **kw):
    print("[*]", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, **kw)


def image_exists(tag):
    return subprocess.run(["docker", "image", "inspect", tag], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0


def profile_sdk(args):
    cmd = ["python3", os.path.join(HERE, "redroid_identity.py"), "preview"]
    if args.from_pool:
        cmd += ["--from", args.from_pool]
    if args.random:
        cmd += ["--random"]
    else:
        cmd += [args.profile]
    out = subprocess.run(cmd, check=True, text=True, capture_output=True).stdout
    m = re.search(r"# .*?\bsdk\s+(\d+)\b", out)
    return m.group(1) if m else "34"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("profile", nargs="?", help="device profile for a self-contained image; omit to build the base image")
    ap.add_argument("--from", dest="from_pool", help="mobile_fingerprints JSON pool")
    ap.add_argument("--random", action="store_true")
    ap.add_argument("--sdk", default="34", help="base Android SDK (default 34)")
    ap.add_argument("--base", help="starting Docker image (default: redro-base:35 for base/SDK 34, else stock redroid)")
    ap.add_argument("--tag", help="output image tag (default: redro-base:35 or redro-image:<profile>)")
    ap.add_argument("--seed", help="deterministic per-instance seed")
    ap.add_argument("--gapps-zip", help="local MindTheGapps zip; else cache or auto-download")
    ap.add_argument("--no-gapps", action="store_true", help="skip MindTheGapps (keeps RedroGmsAdId stub)")
    ap.add_argument("--no-block-rootfs", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--pull", action="store_true", help="always pull the stock redroid base before building")
    args = ap.parse_args()

    if not args.no_gapps:
        archive = gapps.ensure_zip(args.gapps_zip)
    else:
        archive = None
    rid = "python3 " + os.path.join(HERE, "redroid_identity.py")
    gapps_args = [] if args.no_gapps else ["--gapps-zip", archive]

    if not args.profile and not args.random:
        tag = args.tag or "redro-base:35"
        base = args.base
        if not base:
            base = "redroid/redroid:14.0.0-latest" if args.sdk != "34" else "redro-base:35-nogapps"
            if base == "redro-base:35-nogapps" and not image_exists(base):
                base = "redroid/redroid:14.0.0-latest"
        if args.pull or not image_exists(base):
            run(["docker", "pull", base])
        cmd = ["python3", os.path.join(HERE, "redroid_identity.py"), "base",
               "--sdk", args.sdk, "--base", base, "--tag", tag] + gapps_args
        run(cmd)
        print(f"[+] ready: {tag}  (launcher profiles can now use it)")
        return

    sdk = args.sdk
    if args.profile:
        sdk = profile_sdk(args)
    if args.random and not args.profile:
        # --random without a preview selector: stock release default is SDK 34
        sdk = args.sdk
    stock = f"redroid/redroid:{_release(sdk)}-latest"
    if args.base:
        base = args.base
    elif sdk == "34" and image_exists("redro-base:35"):
        base = "redro-base:35"
    else:
        base = stock
    if args.pull or not image_exists(base):
        run(["docker", "pull", base])
    tag = args.tag or ("redro-image:" + (args.profile or "random").replace("/", "_").replace(" ", "_").lower())
    cmd = ["python3", os.path.join(HERE, "redroid_identity.py"), "build"]
    if args.from_pool:
        cmd += ["--from", args.from_pool]
    if args.random:
        cmd += ["--random"]
    else:
        cmd += [args.profile]
    cmd += ["--base", base, "--tag", tag]
    if args.force:
        cmd += ["--force"]
    if args.seed:
        cmd += ["--seed", args.seed]
    cmd += FULL_LAYERS
    if not args.no_block_rootfs:
        cmd += ["--block-rootfs"]
    cmd += gapps_args
    run(cmd)
    print(f"[+] ready: {tag}")


def _release(sdk):
    return {"27": "8.1.0", "28": "9.0.0", "29": "10.0.0", "30": "11.0.0",
            "31": "12.0.0", "33": "13.0.0", "34": "14.0.0", "35": "15.0.0",
            "36": "16.0.0"}.get(str(sdk), "14.0.0")


if __name__ == "__main__":
    main()
