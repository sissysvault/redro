"""Prepare loop-backed ext4 volumes for Android."""
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import tempfile


GIB = 1024 ** 3
PREP_IMAGE = "busybox:1.36.1"
PIVOT_SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rootfs_pivot.c")
LOOP_DIO_SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "loop_direct_io.c")


def _run(command, *, capture=False):
    result = subprocess.run(command, text=True, capture_output=capture)
    if result.returncode:
        detail = (result.stderr or result.stdout).strip() if capture else ""
        raise RuntimeError(f"command failed ({result.returncode}): {' '.join(command)}"
                           + (f"\n{detail}" if detail else ""))
    return result.stdout.strip() if capture else ""


def _static_helper(source, name, cache_dir):
    """Compile a tiny static helper, content-addressed by its source so an
    unchanged helper is never rebuilt. A matching prebuilt binary dropped in the
    cache (e.g. copied from a host that has static libc) is reused as-is, so a
    machine without glibc-static can still assemble the image."""
    os.makedirs(cache_dir, exist_ok=True)
    key = hashlib.sha256(open(source, "rb").read()).hexdigest()[:16]
    output = os.path.join(cache_dir, name)
    cached = f"{output}.{key}"
    if not os.path.exists(cached):
        compiler = shutil.which("gcc") or shutil.which("cc")
        if not compiler:
            raise RuntimeError("--block-rootfs requires gcc or cc with static libc support "
                               f"(or a prebuilt {os.path.basename(cached)} in {cache_dir})")
        _run([compiler, "-static", "-O2", "-s", source, "-o", cached])
    shutil.copyfile(cached, output)
    os.chmod(output, 0o755)
    return output


def _rootfs_cache_dir():
    return os.path.join(os.path.expanduser("~"), ".cache", "redroid", "rootfs")


def build_pivot_helper():
    """Build the static x86_64 PID 1 wrapper used by the block-rootfs image."""
    return _static_helper(PIVOT_SOURCE, "redroid-rootfs-pivot", _rootfs_cache_dir())


def _build_loop_dio_helper(cache_dir):
    """Build a small static ioctl helper to enable direct I/O on loop files."""
    return _static_helper(LOOP_DIO_SOURCE, "redroid-loop-direct-io", cache_dir)


def inspect_image(image):
    return json.loads(_run(["docker", "image", "inspect", image], capture=True))[0]


def _volume_info(name):
    result = subprocess.run(["docker", "volume", "inspect", name],
                            text=True, capture_output=True)
    return json.loads(result.stdout)[0] if result.returncode == 0 else None


def _find_loop_device(image_path):
    losetup = shutil.which("losetup")
    if not losetup:
        return None
    result = subprocess.run([losetup, "-j", image_path], text=True,
                            capture_output=True)
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.strip().splitlines()[0].split(":", 1)[0]

    # The loop device can be attached from the BusyBox helper container, where
    # losetup records that container's path instead of the host cache path.
    # Match the image's unique cache filename so a second launch reuses the
    # existing device instead of trying to attach an already-busy loop.
    result = subprocess.run(
        [losetup, "--list", "--noheadings", "--raw", "--output",
         "NAME,BACK-FILE"], text=True, capture_output=True)
    if result.returncode == 0:
        filename = os.path.basename(image_path)
        for line in result.stdout.splitlines():
            fields = line.split(None, 1)
            if len(fields) == 2 and os.path.basename(fields[1].strip()) == filename:
                return fields[0]
    return None


def _loop_direct_io_enabled(device):
    name = os.path.basename(device)
    path = f"/sys/block/{name}/loop/dio"
    try:
        with open(path) as f:
            return f.read().strip() == "1"
    except OSError:
        return False


def _enable_loop_direct_io(cache_dir, device):
    if _loop_direct_io_enabled(device):
        return
    helper = _build_loop_dio_helper(cache_dir)
    container_helper = "/redroid-rootfs-cache/" + os.path.basename(helper)
    _run([
        "docker", "run", "--rm", "--privileged",
        "-v", f"{cache_dir}:/redroid-rootfs-cache",
        "--entrypoint", container_helper, PREP_IMAGE, device,
    ])
    if not _loop_direct_io_enabled(device):
        raise RuntimeError(f"direct I/O was not enabled on {device}")


def _attach_loop(cache_dir, image_path, requested=None):
    attached = _find_loop_device(image_path)
    if attached:
        if requested and attached != requested:
            raise RuntimeError(f"rootfs image is attached to {attached}, expected {requested}")
        _enable_loop_direct_io(cache_dir, attached)
        return attached

    helper = _build_loop_dio_helper(cache_dir)
    container_cache = "/redroid-rootfs-cache/"
    shell = """
set -eu
device=$1
if [ -z "$device" ]; then
    device=$(losetup -f)
fi
losetup "$device" "$2"
if ! "$3" "$device"; then
    losetup -d "$device"
    exit 1
fi
printf '%s\n' "$device"
"""
    result = _run([
        "docker", "run", "--rm", "--privileged",
        "-v", f"{cache_dir}:{container_cache}",
        "--entrypoint", "/bin/sh", PREP_IMAGE, "-c", shell,
        "redroid-attach", requested or "",
        container_cache + os.path.basename(image_path),
        container_cache + os.path.basename(helper),
    ], capture=True)
    device = result.splitlines()[-1].strip() if result else ""
    if not device.startswith("/dev/loop"):
        raise RuntimeError(f"could not attach ext4 root image to a loop device: {result}")
    if not _loop_direct_io_enabled(device):
        raise RuntimeError(f"direct I/O was not enabled on {device}")
    return device


def _populate_volume(image, volume):
    """Stream the exported root into ext4 without staging a tar on disk."""
    script = (
        "tar -xpf - -C /redroid-rootfs "
        "&& rm -rf /redroid-rootfs/lost+found "
        "&& mkdir -p /redroid-rootfs/.redroid-oldroot /redroid-rootfs/etc "
        "&& touch /redroid-rootfs/etc/resolv.conf"
    )
    cid = _run(["docker", "create", image], capture=True)
    try:
        with subprocess.Popen(["docker", "export", cid], stdout=subprocess.PIPE) as exporter:
            try:
                extracted = subprocess.run([
                    "docker", "run", "--rm", "-i", "--user", "0:0",
                    "-v", f"{volume}:/redroid-rootfs",
                    "--entrypoint", "/bin/sh", PREP_IMAGE, "-c", script,
                ], stdin=exporter.stdout)
            finally:
                exporter.stdout.close()
            exported = exporter.wait()
        if exported or extracted.returncode:
            raise RuntimeError(
                f"rootfs stream failed (export: {exported}, extract: {extracted.returncode})")
    finally:
        subprocess.run(["docker", "rm", "-v", cid], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)


def _finish_population(image, volume, metadata, metadata_path):
    _populate_volume(image, volume)
    metadata["populated"] = True
    with open(metadata_path, "w") as f:
        json.dump(metadata, f, indent=2)
        f.write("\n")


def prepare(image, *, image_info=None):
    """Return a Docker volume containing ``image`` on a loop-backed ext4 FS."""
    if image_info is None:
        image_info = inspect_image(image)
    image_id = image_info["Id"].split(":", 1)[-1]
    image_size = int(image_info.get("Size") or 0)
    export_image = f"sha256:{image_id}"
    short_id = image_id[:16]
    cache_dir = os.path.join(os.path.expanduser("~"), ".cache", "redroid", "rootfs")
    os.makedirs(cache_dir, exist_ok=True)
    image_path = os.path.join(cache_dir, short_id + ".ext4")
    metadata_path = os.path.join(cache_dir, short_id + ".json")
    volume = "redroid-rootfs-" + short_id
    volume_info = _volume_info(volume)

    if volume_info is not None:
        if not os.path.isfile(image_path) or not os.path.isfile(metadata_path):
            raise RuntimeError(f"rootfs volume {volume} exists without its image metadata")
        metadata = json.load(open(metadata_path))
        if metadata.get("image_id") != image_id:
            raise RuntimeError(f"rootfs metadata does not match image {image}")
        labels = volume_info.get("Labels") or {}
        if labels.get("io.redro.rootfs-image-id") != image_id:
            raise RuntimeError(f"rootfs volume {volume} does not match image {image}")
        _attach_loop(cache_dir, image_path, metadata.get("loop_device"))
        if not metadata.get("populated"):
            _finish_population(export_image, volume, metadata, metadata_path)
        return volume

    mkfs = shutil.which("mkfs.ext4")
    if not mkfs:
        raise RuntimeError("--block-rootfs requires mkfs.ext4")
    available = shutil.disk_usage(cache_dir).free
    if available < max(image_size, GIB) + GIB:
        raise RuntimeError("not enough free space to prepare the ext4 root")

    # Leave headroom for first-boot generated files while keeping the disk image
    # sparse until Docker populates it.
    filesystem_size = max(4 * GIB, int(image_size * 1.4) + GIB)
    with open(image_path, "wb") as image_file:
        image_file.truncate(filesystem_size)
    _run([mkfs, "-F", "-q", "-m", "0", "-L", "redroid-root", image_path])
    loop_device = _attach_loop(cache_dir, image_path)
    metadata = {"image_id": image_id, "loop_device": loop_device,
                "filesystem_size": filesystem_size, "populated": False}
    with open(metadata_path, "w") as f:
        json.dump(metadata, f, indent=2)
        f.write("\n")

    _run(["docker", "volume", "create", "--driver", "local",
          "--opt", "type=ext4", "--opt", f"device={loop_device}",
          "--label", f"io.redro.rootfs-image-id={image_id}", volume], capture=True)

    _finish_population(export_image, volume, metadata, metadata_path)
    return volume


def prepare_data(name, capacity_gb):
    """Return a dedicated ext4 data volume, preserving existing guest data."""
    size = capacity_gb * 10 ** 9
    disk_id = hashlib.sha256(name.encode()).hexdigest()[:24]
    volume = f"redroid-data-{disk_id}"
    cache_dir = os.path.join(os.path.expanduser("~"), ".cache", "redroid", "data")
    os.makedirs(cache_dir, exist_ok=True)
    image = os.path.join(cache_dir, f"{volume}.ext4")
    label_key = "io.redro.data-size-bytes"
    with open(image + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        info = _volume_info(volume)
        if os.path.isfile(image):
            if os.path.getsize(image) != size:
                raise RuntimeError(f"{volume} already has a different capacity. Use a new guest name.")
        elif info is not None:
            raise RuntimeError(f"{volume} exists without its backing file")
        else:
            mkfs = shutil.which("mkfs.ext4")
            if not mkfs:
                raise RuntimeError("profile storage requires mkfs.ext4")
            with tempfile.NamedTemporaryFile(dir=cache_dir) as pending:
                pending.truncate(size)
                _run([mkfs, "-F", "-q", "-m", "0", "-L", "android-data", pending.name])
                # Publish the backing file only after formatting succeeds.
                os.link(pending.name, image)

        if info is not None:
            options = info.get("Options") or {}
            labels = info.get("Labels") or {}
            device = options.get("device", "")
            if (options.get("type") != "ext4" or not device.startswith("/dev/loop")
                    or labels.get(label_key) != str(size)):
                raise RuntimeError(f"{volume} is not the expected profile data volume")
            _attach_loop(cache_dir, image, device)
        else:
            device = _attach_loop(cache_dir, image)
            _run(["docker", "volume", "create", "--driver", "local",
                  "--opt", "type=ext4", "--opt", f"device={device}",
                  "--label", f"{label_key}={size}", volume], capture=True)
    return volume


def _detach_loop(cache_dir, image_path):
    device = _find_loop_device(image_path)
    if device:
        _run(["docker", "run", "--rm", "--privileged", "--entrypoint", "losetup",
              PREP_IMAGE, "-d", device], capture=True)


def prepare_container(image, name, overlay, *, image_info=None):
    """Return a volume with this container's own copy of ``image``'s ext4 root,
    with ``overlay`` (a tar of profile files) written in.

    Containers launched from one base image carry different profiles, so they
    cannot share the image's root. The copy is sparse; a relaunch under the same
    name starts again from the image, as a new Docker container would."""
    if image_info is None:
        image_info = inspect_image(image)
    prepare(image, image_info=image_info)
    cache_dir = os.path.join(os.path.expanduser("~"), ".cache", "redroid", "rootfs")
    source = os.path.join(cache_dir, image_info["Id"].split(":", 1)[-1][:16] + ".ext4")
    key = hashlib.sha256(name.encode()).hexdigest()[:16]
    image_path = os.path.join(cache_dir, f"container-{key}.ext4")
    volume = f"redroid-rootfs-container-{key}"
    if _volume_info(volume) is not None:
        _run(["docker", "volume", "rm", volume], capture=True)
    _detach_loop(cache_dir, image_path)
    _run(["cp", "--sparse=always", "--reflink=auto", source, image_path])
    loop_device = _attach_loop(cache_dir, image_path)
    _run(["docker", "volume", "create", "--driver", "local",
          "--opt", "type=ext4", "--opt", f"device={loop_device}",
          "--label", f"io.redro.rootfs-container={name}", volume], capture=True)
    extracted = subprocess.run([
        "docker", "run", "--rm", "-i", "--user", "0:0", "-v", f"{volume}:/redroid-rootfs",
        "--entrypoint", "/bin/sh", PREP_IMAGE, "-c", "tar -xpf - -C /redroid-rootfs",
    ], input=overlay, capture_output=True)
    if extracted.returncode:
        raise RuntimeError("profile files could not be written to the ext4 root: "
                           + extracted.stderr.decode(errors="replace").strip())
    return volume
