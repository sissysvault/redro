"""Prepare an ext4-backed root for redroid's optional mount-table mode."""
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


def build_pivot_helper():
    """Build the static x86_64 PID 1 wrapper used by the block-rootfs image."""
    compiler = shutil.which("gcc") or shutil.which("cc")
    if not compiler:
        raise RuntimeError("--block-rootfs requires gcc or cc with static libc support")
    cache_dir = os.path.join(os.path.expanduser("~"), ".cache", "redroid", "rootfs")
    os.makedirs(cache_dir, exist_ok=True)
    output = os.path.join(cache_dir, "redroid-rootfs-pivot")
    _run([compiler, "-static", "-O2", "-s", PIVOT_SOURCE, "-o", output])
    os.chmod(output, 0o755)
    return output


def _build_loop_dio_helper(cache_dir):
    """Build a small static ioctl helper to enable direct I/O on loop files."""
    compiler = shutil.which("gcc") or shutil.which("cc")
    if not compiler:
        raise RuntimeError("--block-rootfs requires gcc or cc with static libc support")
    output = os.path.join(cache_dir, "redroid-loop-direct-io")
    _run([compiler, "-static", "-O2", "-s", LOOP_DIO_SOURCE, "-o", output])
    os.chmod(output, 0o755)
    return output


def _docker_image_info(image):
    raw = _run(["docker", "image", "inspect", image], capture=True)
    info = json.loads(raw)[0]
    image_id = info["Id"].split(":", 1)[-1]
    return image_id, int(info.get("Size") or 0)


def _volume_exists(name):
    return subprocess.run(["docker", "volume", "inspect", name],
                          stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0


def _volume_info(name):
    raw = _run(["docker", "volume", "inspect", name], capture=True)
    return json.loads(raw)[0]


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

    container_image_path = "/redroid-rootfs-cache/" + os.path.basename(image_path)
    if requested:
        shell = (f"losetup {requested} {container_image_path}"
                 f" && echo {requested}")
    else:
        shell = ("device=$(losetup -f) || exit $?; "
                 f"losetup \"$device\" {container_image_path} "
                 "|| exit $?; echo \"$device\"")
    result = _run([
        "docker", "run", "--rm", "--privileged",
        "-v", f"{cache_dir}:/redroid-rootfs-cache",
        "--entrypoint", "/bin/sh", PREP_IMAGE, "-c", shell,
    ], capture=True)
    device = result.splitlines()[-1].strip() if result else ""
    if not device.startswith("/dev/loop"):
        raise RuntimeError(f"could not attach ext4 root image to a loop device: {result}")
    _enable_loop_direct_io(cache_dir, device)
    return device


def _export_image(image, tar_path):
    cid = _run(["docker", "create", image], capture=True)
    try:
        _run(["docker", "export", "--output", tar_path, cid])
    finally:
        subprocess.run(["docker", "rm", "-v", cid], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)


def _populate_volume(volume, tar_path):
    script = (
        "tar -xpf /redroid-rootfs.tar -C /redroid-rootfs "
        "&& rm -rf /redroid-rootfs/lost+found "
        "&& mkdir -p /redroid-rootfs/.redroid-oldroot /redroid-rootfs/etc "
        "&& touch /redroid-rootfs/etc/resolv.conf"
    )
    _run([
        "docker", "run", "--rm", "--user", "0:0",
        "-v", f"{volume}:/redroid-rootfs",
        "-v", f"{tar_path}:/redroid-rootfs.tar:ro",
        "--entrypoint", "/bin/sh", PREP_IMAGE, "-c", script,
    ])


def prepare(image):
    """Return a Docker volume containing ``image`` on a loop-backed ext4 FS."""
    image_id, image_size = _docker_image_info(image)
    short_id = image_id[:16]
    cache_dir = os.path.join(os.path.expanduser("~"), ".cache", "redroid", "rootfs")
    os.makedirs(cache_dir, exist_ok=True)
    image_path = os.path.join(cache_dir, short_id + ".ext4")
    metadata_path = os.path.join(cache_dir, short_id + ".json")
    volume = "redroid-rootfs-" + short_id
    volume_exists = _volume_exists(volume)
    if subprocess.run(["docker", "image", "inspect", PREP_IMAGE],
                      stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL).returncode:
        _run(["docker", "pull", PREP_IMAGE])

    if volume_exists:
        if not os.path.isfile(image_path) or not os.path.isfile(metadata_path):
            raise RuntimeError(f"rootfs volume {volume} exists without its image metadata")
        metadata = json.load(open(metadata_path))
        if metadata.get("image_id") != image_id:
            raise RuntimeError(f"rootfs metadata does not match image {image}")
        volume_info = _volume_info(volume)
        labels = volume_info.get("Labels") or {}
        if labels.get("io.redro.rootfs-image-id") != image_id:
            raise RuntimeError(f"rootfs volume {volume} does not match image {image}")
        loop_device = _attach_loop(cache_dir, image_path,
                                   metadata.get("loop_device"))
        if not metadata.get("populated"):
            tar_path = os.path.join(cache_dir, short_id + ".tar")
            try:
                _export_image(image, tar_path)
                _populate_volume(volume, tar_path)
            finally:
                try:
                    os.unlink(tar_path)
                except FileNotFoundError:
                    pass
            metadata["populated"] = True
            with open(metadata_path, "w") as f:
                json.dump(metadata, f, indent=2)
                f.write("\n")
        return volume

    mkfs = shutil.which("mkfs.ext4")
    if not mkfs:
        raise RuntimeError("--block-rootfs requires mkfs.ext4")
    export_bytes = max(image_size, GIB)
    available = shutil.disk_usage(cache_dir).free
    if available < export_bytes * 2 + GIB:
        raise RuntimeError("not enough free space to export the image and prepare its ext4 root")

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

    fd, tar_path = tempfile.mkstemp(prefix="redroid-rootfs-", suffix=".tar",
                                    dir=cache_dir)
    os.close(fd)
    try:
        _export_image(image, tar_path)
        _populate_volume(volume, tar_path)
    finally:
        try:
            os.unlink(tar_path)
        except FileNotFoundError:
            pass

    metadata["populated"] = True
    with open(metadata_path, "w") as f:
        json.dump(metadata, f, indent=2)
        f.write("\n")
    return volume
