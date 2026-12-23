"""MindTheGapps payload staging for redro base images.

The archive is kept outside git (it is large and third-party).  Put a
MindTheGapps arm64 zip in ~/.cache/redroid/gapps/ (or set REDRO_GAPPS_ZIP /
pass --gapps-zip).  Only the components needed for Play Store + Google account
sign-in are baked into the image: GmsCore, Phonesky, GoogleServicesFramework,
their overlays, permissions/sysconfig and the dialer support framework.
"""
import glob
import os
import zipfile

ENV_VAR = "REDRO_GAPPS_ZIP"
CACHE_DIR = os.path.join(os.path.expanduser("~"), ".cache", "redroid", "gapps")

# Keep the base lean: full MindTheGapps extras (Velvet, Wellbeing, ...) are not
# needed for Play Store and cost memory on every instance.
PREFIXES = (
    "system/system_ext/",
    "system/product/priv-app/Phonesky/",
    "system/product/priv-app/GmsCore/",
    "system/product/overlay/",
    "system/product/etc/",
    "system/product/framework/",
)
REQUIRED = (
    "system/product/priv-app/Phonesky/Phonesky.apk",
    "system/product/priv-app/GmsCore/GmsCore.apk",
    "system/system_ext/priv-app/GoogleServicesFramework/GoogleServicesFramework.apk",
    "system/product/etc/permissions/privapp-permissions-google-product.xml",
)
# The old base image shipped a stub com.google.android.gms advertising-ID app at
# this path.  Replacing it with a harmless overlay package prevents the stub
# from shadowing the real Google-signed GmsCore when a GApps-bearing base is
# built on top of an older redro-base image.
STUB_PATH = "system/app/RedroGmsAdId/RedroGmsAdId.apk"
STUB_REPLACEMENT = "system/product/overlay/GmsOverlay.apk"


def find_zip(explicit=None):
    """Return the MindTheGapps archive path, or None when none is configured."""
    candidates = []
    if explicit:
        candidates.append(explicit)
    if os.environ.get(ENV_VAR):
        candidates.append(os.environ[ENV_VAR])
    candidates.extend(sorted(glob.glob(os.path.join(CACHE_DIR, "*.zip"))))
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    if explicit or os.environ.get(ENV_VAR):
        raise FileNotFoundError(f"GApps zip not found: {explicit or os.environ.get(ENV_VAR)}")
    return None


def stage(archive):
    """Read the selected MindTheGapps files into {container_path: (bytes, mode)}."""
    files = {}
    with zipfile.ZipFile(archive) as z:
        names = set(z.namelist())
        missing = [p for p in REQUIRED if p not in names]
        if missing:
            raise ValueError(f"{archive}: not a usable MindTheGapps archive (missing {', '.join(missing)})")
        for name in sorted(names):
            if name.endswith("/") or not name.startswith(PREFIXES):
                continue
            files[name] = (z.read(name), 0o644)
        if STUB_REPLACEMENT in files:
            files[STUB_PATH] = files[STUB_REPLACEMENT]
    return files


# Pinned MindTheGapps Android 14 arm64 release used when no local archive is
# supplied.  Downloaded once into ~/.cache/redroid/gapps and verified.
DOWNLOAD_URL = "https://github.com/MindTheGapps/14.0.0-arm64/releases/download/MindTheGapps-14.0.0-arm64-20250203_200051/MindTheGapps-14.0.0-arm64-20250203_200051.zip"
DOWNLOAD_SHA256 = "6e1c3616862ce5b33e2b96074f86ae846eb1351a26a980e1ed140f8a7e7a4fd6"
ARCHIVE_NAME = "MindTheGapps-14.0.0-arm64-20250203_200051.zip"


def ensure_zip(explicit=None, download=True):
    """Find the GApps archive, downloading and checksum-verifying it if needed."""
    try:
        found = find_zip(explicit)
    except FileNotFoundError:
        if not download:
            raise
        found = None
    if found:
        return found
    if not download:
        return None
    import hashlib
    import tempfile
    import urllib.request
    os.makedirs(CACHE_DIR, exist_ok=True)
    dest = os.path.join(CACHE_DIR, ARCHIVE_NAME)
    print(f"[*] downloading MindTheGapps -> {dest}", flush=True)
    fd, tmp = tempfile.mkstemp(prefix=".gapps-", dir=CACHE_DIR)
    os.close(fd)
    try:
        with urllib.request.urlopen(DOWNLOAD_URL, timeout=120) as r, open(tmp, "wb") as f:
            h = hashlib.sha256()
            while True:
                chunk = r.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
                f.write(chunk)
        digest = h.hexdigest()
        if digest != DOWNLOAD_SHA256:
            raise RuntimeError(f"MindTheGapps checksum mismatch: got {digest}, expected {DOWNLOAD_SHA256}")
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return dest
