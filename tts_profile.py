"""A text-to-speech engine for the phone.

redroid ships none, so TextToSpeech has no engine and a browser's
speechSynthesis.getVoices() is empty, which sites read as a headless browser.
Chromium builds its voice list from the locales the default engine reports as
available, so any real engine fills it.

The engine is eSpeak NG (GPL-3.0), fetched once from F-Droid and checked against
a pinned SHA-256; it is not Google's engine, whose APK cannot be redistributed,
so the set of languages differs from a retail phone's. It is installed as a
system app, and a boot-time script unpacks its voice data, which the app would
otherwise unpack from an activity the first time a user opens it.
"""

import hashlib
import io
import os
import urllib.request
import zipfile

PACKAGE = "com.reecedunn.espeak"
URL = "https://f-droid.org/repo/com.reecedunn.espeak_22.apk"
SHA256 = "0a7822fec54d7f7ae759ffedc9afeaa77f809587b171fb2101998787821ec790"
CACHE = os.path.expanduser("~/.cache/redroid/tts/com.reecedunn.espeak_22.apk")

APP_DIR = "system/app/EspeakTts"
DATA_ZIP = "system/etc/redro-tts/espeak-ng-data.zip"
SCRIPT_PATH = "system/bin/redro-tts.sh"
RC_PATH = "system/etc/init/zz_redro_tts.rc"

RC = """\
service redro-tts /system/bin/redro-tts.sh
    class late_start
    user root
    group root
    seclabel u:r:init:s0
    disabled
    oneshot

on property:sys.boot_completed=1
    start redro-tts
"""

SCRIPT = """\
#!/system/bin/sh
# Unpack the speech engine's voice data into its own storage (see tts_profile.py).
D=/data/user_de/0/{package}
[ -d $D ] || exit 0
V=$D/app_voices/espeak-ng-data/version
[ "$(cat $V 2>/dev/null)" = "{version}" ] && exit 0
mkdir -p $D/app_voices
unzip -o -q /{data_zip} -d $D/app_voices || exit 1
printf %s "{version}" > $V
U=$(stat -c %u $D)
chown -R $U:$U $D/app_voices
chmod 771 $D/app_voices
"""


def fetch(path=CACHE):
    """The verified engine APK's bytes, downloading it on first use."""
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with urllib.request.urlopen(URL, timeout=120) as response:
            data = response.read()
        if hashlib.sha256(data).hexdigest() != SHA256:
            raise RuntimeError("the downloaded speech engine does not match its pinned SHA-256")
        with open(path + ".tmp", "wb") as target:
            target.write(data)
        os.replace(path + ".tmp", path)
    with open(path, "rb") as source:
        data = source.read()
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise RuntimeError(f"{path} does not match the pinned SHA-256; delete it to download again")
    return data


def files(apk):
    """Path -> (bytes, mode) to stage: the system app, its libraries, data and unpack script."""
    archive = zipfile.ZipFile(io.BytesIO(apk))
    staged = {f"{APP_DIR}/EspeakTts.apk": (apk, 0o644)}
    for abi in ("x86_64", "x86"):
        for name in archive.namelist():
            if name.startswith(f"lib/{abi}/") and name.endswith(".so"):
                staged[f"{APP_DIR}/lib/{abi}/{os.path.basename(name)}"] = (archive.read(name), 0o644)
    # The voice data is the APK's one nested zip; its marker is the 64-hex resource beside it.
    nested = [name for name in archive.namelist() if name.startswith("res/") and name.endswith(".zip")]
    markers = [archive.read(name).decode().strip() for name in archive.namelist()
               if name.startswith("res/") and archive.getinfo(name).file_size == 64]
    markers = [m for m in markers if len(m) == 64 and all(c in "0123456789abcdef" for c in m)]
    if len(nested) != 1 or len(markers) != 1:
        raise RuntimeError("the speech engine APK does not have the expected voice data layout")
    staged[DATA_ZIP] = (archive.read(nested[0]), 0o644)
    script = SCRIPT.format(package=PACKAGE, version=markers[0], data_zip=DATA_ZIP)
    staged[SCRIPT_PATH] = (script.encode(), 0o755)
    staged[RC_PATH] = (RC.encode(), 0o644)
    return staged
