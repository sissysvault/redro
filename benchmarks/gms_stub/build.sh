#!/usr/bin/env bash
# Build the non-GMS Advertising ID stub (package com.google.android.gms).
set -euo pipefail

if (( $# != 1 )); then
    echo "Usage: bash benchmarks/gms_stub/build.sh OUTPUT_DIRECTORY" >&2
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
    -d "$work/classes" "$source_dir/com/google/android/gms/RedroAdIdService.java"
"$tools/d8" --min-api 27 --lib "$android_jar" --output "$work" \
    "$work/classes/com/google/android/gms/"*.class
"$tools/aapt" package -M "$source_dir/AndroidManifest.xml" -I "$android_jar" -F "$work/unsigned.apk"
(cd "$work" && "$tools/aapt" add unsigned.apk classes.dex)
"$tools/zipalign" -f 4 "$work/unsigned.apk" "$work/aligned.apk"

keystore="$output/gms-stub.keystore"
if [[ ! -f $keystore ]]; then
    keytool -genkeypair -keystore "$keystore" -alias gms-stub -keyalg RSA -keysize 2048 \
        -validity 10000 -dname 'CN=Redro GMS Stub' -storepass android -keypass android
fi
"$tools/apksigner" sign --ks "$keystore" --ks-key-alias gms-stub --ks-pass pass:android \
    --v4-signing-enabled false --out "$work/gms-stub.apk" "$work/aligned.apk"
"$tools/apksigner" verify "$work/gms-stub.apk"
mv -- "$work/gms-stub.apk" "$output/gms-stub.apk"
printf '%s\n' "$output/gms-stub.apk"
