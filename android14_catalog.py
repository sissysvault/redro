"""Move every mobile_fingerprints.json entry to Android 14 (SDK 34).

One Android 14 base image then serves the whole catalog. Entries already on
SDK 34 with an Android 14 build ID are unchanged. The others receive Android 14 build values in their
brand's format; these are synthetic and need not match a shipped firmware.

    python3 android14_catalog.py mobile_fingerprints.json mobile_fingerprints_a14.json
"""
import collections
import json
import re
import sys

SDK = 34
RELEASE = "14"
FALLBACK_BUILD_ID = "UP1A.231005.007"
# Android 14 shipped from October 2023; an older patch level cannot accompany it.
MIN_PATCH = "2023-10-01"
AOSP_BUILD_ID = re.compile(r"[A-Z][A-Z0-9]{3}\.\d{6}\.\d{3}(\.[A-Z0-9]+)?")  # TP1A.220624.014, UKQ1.231003.002
# Android 14 releases: U* (UP1A, UQ1A, UKQ1) and the 2024 AP1A / AP2A builds.
ANDROID14_BUILD_ID = re.compile(r"U|AP[12]A")
FAMILY = {"redmi": "xiaomi", "poco": "xiaomi"}


def _family(entry):
    brand = entry.get("brand", "").lower()
    return FAMILY.get(brand, brand)


def _split(fp):
    head, tags = fp.rsplit(":", 1)          # ...:user/release-keys
    prefix, rest = head.split(":", 1)       # brand/product/device : release/id/incremental
    _release, build_id, incremental = rest.split("/", 2)
    return prefix, build_id, incremental, tags


def donor_values(entries):
    """Per brand family: the most common Android 14 AOSP build ID and incremental."""
    ids, incrementals = collections.defaultdict(collections.Counter), {}
    for e in entries:
        if e.get("sdk_version") != SDK:
            continue
        _, build_id, incremental, _ = _split(e["build_fingerprint"])
        if AOSP_BUILD_ID.fullmatch(build_id) and ANDROID14_BUILD_ID.match(build_id):
            ids[_family(e)][build_id] += 1
        incrementals.setdefault(_family(e), incremental)
    return {f: c.most_common(1)[0][0] for f, c in ids.items()}, incrementals


def android14_incremental(family, incremental, donor):
    if family == "xiaomi":
        # MIUI V14.0.7.0.TLBMIXM -> HyperOS V816.0.7.0.ULBMIXM: the letter after the
        # last dot names the Android release.
        m = re.fullmatch(r"V[\d.]+?\.(\d+)\.0\.[A-Z]([A-Z0-9]+)", incremental)
        if m:
            return f"V816.0.{m[1]}.0.U{m[2]}"
    if family == "google":
        return donor or incremental      # Pixel incrementals are build numbers of one release
    return incremental


def android14_build_id(family, build_id, donor):
    if AOSP_BUILD_ID.fullmatch(build_id):
        return donor or FALLBACK_BUILD_ID
    if family == "motorola":
        # T1SJ33.117-30-3 -> U1SJ34.117-30-3: release letter plus API level.
        return re.sub(r"^[A-Z](\w*?)\d\d\.", rf"U\g<1>{SDK}.", build_id, count=1)
    return build_id                      # e.g. HONORREA-NX9 carries no release


def is_android14(entry):
    build_id = _split(entry["build_fingerprint"])[1]
    return (entry.get("sdk_version") == SDK
            and not (AOSP_BUILD_ID.fullmatch(build_id) and not ANDROID14_BUILD_ID.match(build_id)))


def to_android14(entry, donor_ids, donor_incrementals):
    # Some SDK 34 entries carry an Android 13 build ID (TP1A...); those are rewritten too.
    if is_android14(entry):
        return entry
    e = dict(entry)
    family = _family(e)
    prefix, build_id, incremental, tags = _split(e["build_fingerprint"])
    build_id = android14_build_id(family, build_id, donor_ids.get(family))
    incremental = android14_incremental(family, incremental, donor_incrementals.get(family))
    e["build_fingerprint"] = f"{prefix}:{RELEASE}/{build_id}/{incremental}:{tags}"
    e["android_version"] = RELEASE
    e["sdk_version"] = SDK
    e["build_id"] = build_id
    e["security_patch"] = max(e.get("security_patch") or MIN_PATCH, MIN_PATCH)
    return e


def convert(entries):
    ids, incrementals = donor_values(entries)
    return [to_android14(e, ids, incrementals) for e in entries]


def main(argv):
    if len(argv) != 3:
        sys.exit(__doc__.strip().splitlines()[-1].strip())
    with open(argv[1]) as source:
        entries = json.load(source)
    with open(argv[2], "w") as target:
        json.dump(convert(entries), target, indent=2, ensure_ascii=False)
        target.write("\n")
    print(f"{len(entries)} profiles -> Android {RELEASE} (SDK {SDK}): {argv[2]}")


if __name__ == "__main__":
    main(sys.argv)
