"""Boot-time fixes for a base image (`base` runs this; `optimize` applies it to an
existing image). Together they take a phone's boot from ~8 s to ~3.5 s.

1. Boot image. The base build patches framework.jar (and two mainline jars), so
   the ART boot image shipped in the image no longer matches: its oat files name
   the old dex checksums. Zygote then rejects the whole image on every boot,
   compiles a verify-only one in memory (~1 s, in both zygotes) and runs the
   framework interpreted and JIT-compiled, in system_server and in every app.
   `refresh_boot_image` rebuilds it for the jars as they are now, as the platform
   build does: the shipped boot profiles are dumped to text against the original
   framework.jar (a binary profile is keyed by dex checksum), turned back into a
   binary profile against the patched jars, and dex2oat compiles the primary
   image and the mainline extension for both ABIs with it. dex2oat and profman
   are the image's own, so this runs inside a temporary phone. system_server's
   jars are compiled against the new image too; their shipped odex files name
   the old one, so system_server ran interpreted.

2. netd. netd keeps a persistent iptables-restore child. On a host without the
   legacy iptables tables (nftables hosts such as Fedora) every rule batch fails
   and netd restarts the child after ~100 ms: 39 batches, 4 s during which
   system_server waits for netd. `IPTABLES_WRAPPERS` acknowledge the batches at
   once in that case and run the real tool whenever its tables work.
"""
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
LABEL = "io.redro.boot-image"      # sha256 of the framework.jar the boot image was built for
WORK = "/data/local/tmp/redro-bootimage"


def _wrapper(tool):
    return f'''#!/system/bin/sh
# redro: netd feeds rule batches to a persistent {tool}-restore child. Where the
# kernel has no legacy {tool} tables (nftables hosts) each batch failed and netd
# restarted the child ~100 ms later, which cost ~4 s of every boot. Run the real
# tool when its tables work; otherwise acknowledge each batch at once: netd waits
# for its "#PING" comment lines, which `-v` echoes. No rule applied either way.
if (exec -a {tool} /system/bin/iptables -w -t filter -S) >/dev/null 2>&1 </dev/null; then
  exec -a {tool}-restore /system/bin/iptables "$@"
fi
while IFS= read -r line; do
  case "$line" in "#"*) echo "$line" ;; esac
done
'''.encode()


# Android raises the kernel's free-memory watermark for itself through this script
# (init runs it when ActivityManager sets sys.sysctl.extra_free_kbytes). In a
# privileged container vm.watermark_scale_factor is the HOST's, and the script adds
# to the current value, so every phone boot raised it further: after a day of boots
# it stood at 2036 (default 10), the kernel held ~4.8 GB "free" in reserve and
# swapped everything else out. A phone in a container must not tune host memory.
EXTRA_FREE_KBYTES = b"""#!/system/bin/sh
# redro: intentionally does nothing (see boot_speed.py): vm.watermark_scale_factor
# belongs to the host here.
exit 0
"""

IPTABLES_WRAPPERS = {
    "system/bin/extra_free_kbytes.sh": EXTRA_FREE_KBYTES,
    "system/bin/iptables-restore": _wrapper("iptables"),
    "system/bin/ip6tables-restore": _wrapper("ip6tables"),
}

# Runs inside the phone. $1 = work dir holding orig/framework.jar.
SCRIPT = r'''set -e
B=$1
ART=/apex/com.android.art/bin
var() { sed -n "s/^export $1 //p" /data/system/environ/classpath; }
PRIMARY=$(var DEX2OATBOOTCLASSPATH)
BCP=$(var BOOTCLASSPATH)
[ -n "$PRIMARY" ] && [ -n "$BCP" ]

# 1. shipped profiles -> text, resolving framework.jar against the original jar
for P in /apex/com.android.art/etc/boot-image.prof /system/etc/boot-image.prof; do
  [ -f $P ] || continue
  A=""
  for J in $(echo $PRIMARY | tr ':' ' '); do
    F=$J; [ $J = /system/framework/framework.jar ] && F=$B/orig/framework.jar
    A="$A --apk=$F --dex-location=$J"
  done
  $ART/profman --dump-classes-and-methods --profile-file=$P $A
done | sort -u > $B/profile.txt
[ $(wc -l < $B/profile.txt) -gt 1000 ]

# 2. text -> binary boot profile for the jars as they are now
A=""
for J in $(echo $PRIMARY | tr ':' ' '); do A="$A --apk=$J --dex-location=$J"; done
$ART/profman --output-profile-type=boot --create-profile-from=$B/profile.txt $A \
  --reference-profile-file=$B/boot-image.prof

S=$B/stage/system/framework
rm -rf $B/stage
for ISA in x86_64 x86; do
  [ -d /system/framework/$ISA ] || continue
  [ $ISA = x86_64 ] && D=$ART/dex2oat64 || D=$ART/dex2oat32
  COMMON="--runtime-arg -Xms64m --runtime-arg -Xmx256m
    --image-format=lz4 --avoid-storing-invocation --generate-mini-debug-info
    --instruction-set=$ISA --instruction-set-variant=x86_64 --instruction-set-features=default
    --android-root=/system --abort-on-hard-verifier-error"
  O=$B/primary/$ISA; rm -rf $O; mkdir -p $O $S/$ISA
  A=""
  for J in $(echo $PRIMARY | tr ':' ' '); do A="$A --dex-file=$J --dex-location=$J"; done
  # 3. the primary boot image (the DEX2OATBOOTCLASSPATH jars), from the profile
  $D $COMMON --runtime-arg -Xbootclasspath:$PRIMARY --runtime-arg -Xbootclasspath-locations:$PRIMARY \
     --base=0x70000000 $A --image=$O/boot.art --oat-file=$O/boot.oat \
     --oat-location=/system/framework/$ISA/boot.oat \
     --compiler-filter=speed-profile --profile-file=$B/boot-image.prof \
     --dirty-image-objects=/system/etc/dirty-image-objects
  # 4. the mainline extension (the rest of BOOTCLASSPATH), on top of it. The new
  #    primary image has to be where the extension will look for it at run time.
  /system/bin/cp $O/*.art $O/*.oat /system/framework/$ISA/
  /system/bin/cp $O/*.vdex /system/framework/
  E=$B/ext/$ISA; rm -rf $E; mkdir -p $E
  A=""
  for J in $(echo $BCP | tr ':' ' '); do
    case ":$PRIMARY:" in *":$J:"*) ;; *) A="$A --dex-file=$J --dex-location=$J" ;; esac
  done
  if [ -n "$A" ]; then
    $D $COMMON --runtime-arg -Xbootclasspath:$BCP --runtime-arg -Xbootclasspath-locations:$BCP \
       --boot-image=/system/framework/boot.art $A --single-image \
       --image=$E/boot.art --oat-file=$E/boot.oat --oat-location=/system/framework/$ISA/boot.oat \
       --compiler-filter=verify
    /system/bin/cp $E/*.art $E/*.oat $S/$ISA/
    /system/bin/cp $E/*.art $E/*.oat /system/framework/$ISA/
    /system/bin/cp $E/*.vdex /system/framework/
    [ $ISA = x86_64 ] && /system/bin/cp $E/*.vdex $S/
  fi
  /system/bin/cp $O/*.art $O/*.oat $S/$ISA/
  [ $ISA = x86_64 ] && /system/bin/cp $O/*.vdex $S/
done
# 5. system_server's jars. Their shipped odex files name the old boot image, so
#    system_server ran from the vdex alone (interpreted). Compiled in classpath
#    order, each with the jars before it as its class loader context.
ISA=x86_64
SSCP=$(var SYSTEMSERVERCLASSPATH)
O=$S/oat/$ISA; mkdir -p $O
CLC=""
for J in $(echo $SSCP | tr ':' ' '); do
  case $J in
    /apex/*) N=$(echo ${J#/} | tr '/' '@')@classes ;;
    *) N=$(basename $J .jar) ;;
  esac
  F="--compiler-filter=speed"
  [ -f $J.prof ] && F="--compiler-filter=speed-profile --profile-file=$J.prof"
  $ART/dex2oat64 --runtime-arg -Xbootclasspath:$BCP --runtime-arg -Xbootclasspath-locations:$BCP \
    --runtime-arg -Xms64m --runtime-arg -Xmx512m \
    --boot-image=/system/framework/boot.art:/system/framework/boot-framework-adservices.art \
    --dex-file=$J --dex-location=$J --oat-file=$O/$N.odex --app-image-file=$O/$N.art \
    --class-loader-context="PCL[$CLC]" $F --image-format=lz4 --generate-mini-debug-info \
    --instruction-set=$ISA --instruction-set-variant=x86_64 --instruction-set-features=default \
    --android-root=/system --avoid-storing-invocation
  CLC="${CLC:+$CLC:}$J"
done
chown -R root:root $B/stage
chmod -R u=rwX,go=rX $B/stage
echo done
'''


def _run(cmd, **kw):
    r = subprocess.run(cmd, capture_output=True, **kw)
    if r.returncode:
        err = (r.stderr or r.stdout or b"")
        err = err.decode(errors="replace") if isinstance(err, bytes) else err
        raise RuntimeError(f"{' '.join(cmd[:4])}…: {err.strip()[-600:]}")
    return r.stdout


def _file_from_image(image, path):
    cid = _run(["docker", "create", image]).decode().strip()
    try:
        data = _run(["docker", "cp", f"{cid}:{path}", "-"])
    finally:
        subprocess.run(["docker", "rm", cid], capture_output=True)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        return tar.extractfile(tar.getmembers()[0]).read()


def _label(image):
    out = subprocess.run(["docker", "image", "inspect", "-f", f'{{{{index .Config.Labels "{LABEL}"}}}}', image],
                         capture_output=True, text=True)
    return out.stdout.strip() if out.returncode == 0 else ""


def wrappers_tar():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for path, data in IPTABLES_WRAPPERS.items():
            info = tarfile.TarInfo(path)
            info.size, info.mode, info.uid, info.gid = len(data), 0o755, 0, 2000
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def refresh_boot_image(image, upstream, pool, log=print):
    """The rebuilt boot image for `image` as a tar of /system/framework files."""
    original = _file_from_image(upstream, "/system/framework/framework.jar")
    name = f"redro-bootimage-{os.getpid()}"
    data = tempfile.mkdtemp(prefix="bootimage-", dir=os.path.expanduser("~/.cache/redroid"))
    os.chmod(data, 0o755)
    port = "5797"
    try:
        log(f"[*] boot image: starting a temporary phone ({name})")
        r = subprocess.run([sys.executable, os.path.join(HERE, "redroid_identity.py"), "run", "--from", pool, "0",
                            "--image", image, "--name", name, "--port", port, "--data", data,
                            "--gpu", "guest", "--hal-rename", "--webcam", "off", "--force"],
                           capture_output=True, text=True, cwd=HERE)
        if r.returncode:
            raise RuntimeError(f"temporary phone did not start: {(r.stderr or r.stdout).strip()[-500:]}")
        deadline = time.time() + 240
        while subprocess.run(["docker", "exec", name, "getprop", "sys.boot_completed"],
                             capture_output=True, text=True).stdout.strip() != "1":
            if time.time() > deadline:
                raise RuntimeError("temporary phone did not boot")
            time.sleep(1)
        _run(["docker", "exec", name, "mkdir", "-p", f"{WORK}/orig"])
        _run(["docker", "exec", "-i", name, "sh", "-c", f"cat > {WORK}/orig/framework.jar"], input=original)
        _run(["docker", "exec", "-i", name, "sh", "-c", f"cat > {WORK}/build.sh"], input=SCRIPT.encode())
        log("[*] boot image: compiling (profile, primary image, mainline extension; both ABIs)")
        started = time.time()
        _run(["docker", "exec", name, "sh", f"{WORK}/build.sh", WORK])
        tar = _run(["docker", "exec", name, "tar", "-C", f"{WORK}/stage", "-cf", "-", "system"])
        with tarfile.open(fileobj=io.BytesIO(tar)) as t:
            files = [m for m in t.getmembers() if m.isfile()]
        if not any(m.name.endswith("/x86_64/boot-framework.oat") for m in files):
            raise RuntimeError("the compile produced no boot-framework.oat")
        log(f"[*] boot image: {len(files)} files, {len(tar) // 2**20} MiB, compiled in {time.time() - started:.0f} s")
        return tar
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        # Android's files belong to container uids; delete them from a container
        subprocess.run(["docker", "run", "--rm", "--security-opt", "label=disable",
                        "-v", f"{os.path.dirname(data)}:/p", "alpine:latest", "rm", "-rf",
                        f"/p/{os.path.basename(data)}"], capture_output=True)
        shutil.rmtree(data, ignore_errors=True)


def optimize(image, upstream, pool, log=print, force=False):
    """Add the boot image for `image`'s jars and the netd wrappers as a new layer of `image`."""
    key = hashlib.sha256(_file_from_image(image, "/system/framework/framework.jar")).hexdigest()[:24]
    if not force and _label(image) == key:
        log(f"[*] boot image: {image} is up to date")
        return False
    boot_image = refresh_boot_image(image, upstream, pool, log)
    with tempfile.TemporaryDirectory(prefix="redro-optimize-") as ctx:
        with open(os.path.join(ctx, "bootimage.tar"), "wb") as f:
            f.write(boot_image)
        with open(os.path.join(ctx, "wrappers.tar"), "wb") as f:
            f.write(wrappers_tar())
        with open(os.path.join(ctx, "Dockerfile"), "w") as f:
            f.write(f"FROM {image}\nADD bootimage.tar /\nADD wrappers.tar /\nLABEL {LABEL}=\"{key}\"\n")
        _run(["docker", "build", "-t", image, ctx])
    log(f"[+] {image}: boot image rebuilt for its framework, netd wrappers added")
    return True
