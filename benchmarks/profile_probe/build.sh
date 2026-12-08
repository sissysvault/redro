#!/usr/bin/env bash
set -euo pipefail

if (( $# != 1 )); then
    echo "Usage: bash benchmarks/profile_probe/build.sh OUTPUT_DIRECTORY" >&2
    exit 2
fi

sdk=${ANDROID_SDK_ROOT:?Set ANDROID_SDK_ROOT to the Android SDK directory}
tools="$sdk/build-tools/${ANDROID_BUILD_TOOLS_VERSION:-36.1.0}"
android_jar="$sdk/platforms/${ANDROID_PLATFORM:-android-36}/android.jar"
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
mkdir -p -- "$1"
output=$(cd -- "$1" && pwd)
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

mkdir "$work/classes"
compiler=(javac)
if [[ -n ${ECJ_JAR:-} ]]; then
    compiler=(java -jar "$ECJ_JAR")
fi
"${compiler[@]}" -source 8 -target 8 -bootclasspath "$android_jar" \
    -d "$work/classes" "$source_dir/ProbeActivity.java"
"$tools/d8" --min-api 27 --lib "$android_jar" --output "$work" \
    "$work/classes/dev/redro/profileprobe/ProbeActivity.class"
"$tools/aapt" package -M "$source_dir/AndroidManifest.xml" -I "$android_jar" -F "$work/unsigned.apk"
(cd "$work" && "$tools/aapt" add unsigned.apk classes.dex)
"$tools/zipalign" -f 4 "$work/unsigned.apk" "$work/aligned.apk"

keystore="$output/profile-probe.keystore"
if [[ ! -f $keystore ]]; then
    keytool -genkeypair -keystore "$keystore" -alias profile-probe -keyalg RSA -keysize 2048 \
        -validity 10000 -dname 'CN=Redro Profile Probe' -storepass android -keypass android
fi
"$tools/apksigner" sign --ks "$keystore" --ks-key-alias profile-probe --ks-pass pass:android \
    --v4-signing-enabled false --out "$work/profile-probe.apk" "$work/aligned.apk"
"$tools/apksigner" verify "$work/profile-probe.apk"
mv -- "$work/profile-probe.apk" "$output/profile-probe.apk"
printf '%s\n' "$output/profile-probe.apk"
