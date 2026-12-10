"""Add profile camera IDs to an otherwise empty Camera2 enumeration."""

import re

from runtime_profile import field


CAMERA_MANAGER = "Landroid/hardware/camera2/CameraManager;"
DEFAULT_CAMERA_IDS = ("0", "1")


def camera_ids_for_profile(profile):
    """Default to the two cameras advertised by the feature declarations."""
    return tuple(profile.get("camera_ids") or DEFAULT_CAMERA_IDS)


def patch_camera_manager_smali(path):
    """Fill an empty app-side list with the IDs zygote loaded (runtime_profile)."""
    text = path.read_text()
    if "redroOriginal_getCameraIdList()" in text:
        raise RuntimeError("Camera ID reporting is already patched. Use an unpatched base image.")
    original = re.compile(
        r"(?m)^(\.method public (?:final )?(?:whitelist )?(?:test-api )?)"
        r"getCameraIdList\(\)\[Ljava/lang/String;$"
    )
    match = original.search(text)
    if match is None:
        raise RuntimeError("Expected a public CameraManager.getCameraIdList()")
    text, count = original.subn(
        ".method private redroOriginal_getCameraIdList()[Ljava/lang/String;", text
    )
    if count != 1:
        raise RuntimeError("Expected one public CameraManager.getCameraIdList()")
    wrapper = f"""
{match[1]}getCameraIdList()[Ljava/lang/String;
    .locals 3
    .annotation system Ldalvik/annotation/Throws;
        value = {{Landroid/hardware/camera2/CameraAccessException;}}
    .end annotation

    invoke-direct {{p0}}, {CAMERA_MANAGER}->redroOriginal_getCameraIdList()[Ljava/lang/String;
    move-result-object v0
    array-length v1, v0
    if-nez v1, :result
    invoke-static {{}}, Landroid/os/Process;->myUid()I
    move-result v1
    invoke-static {{v1}}, Landroid/os/UserHandle;->isApp(I)Z
    move-result v1
    if-eqz v1, :result
    sget-object v1, {field("redroCameraIds")}
    if-eqz v1, :result
    array-length v2, v1
    if-eqz v2, :result
    invoke-virtual {{v1}}, [Ljava/lang/String;->clone()Ljava/lang/Object;
    move-result-object v0
    check-cast v0, [Ljava/lang/String;
    :result
    return-object v0
.end method
"""
    path.write_text(text.rstrip() + "\n\n" + wrapper.strip() + "\n")
