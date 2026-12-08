"""Apply a profile's RAM capacity to app-facing ActivityManager queries."""

import re


ACTIVITY_MANAGER = "Landroid/app/ActivityManager;"
MEMORY_INFO = "Landroid/app/ActivityManager$MemoryInfo;"
_SIGNATURE = f"getMemoryInfo({MEMORY_INFO})V"
_ORIGINAL = f"redroOriginal_{_SIGNATURE}"
_METHOD = re.compile(
    rf"(?m)^(\.method public (?:final )?(?:whitelist )?(?:test-api )?){re.escape(_SIGNATURE)}$"
)
_SCALED_FIELDS = ("availMem", "threshold", "hiddenAppThreshold", "secondaryServerThreshold",
                  "visibleAppThreshold", "foregroundAppThreshold")


def ram_mib(profile):
    """Use an exact RAM override when supplied, then the catalog's coarse value."""
    if profile.get("ram_mb") is not None:
        return profile["ram_mb"]
    catalog_gib = profile.get("memory")
    if type(catalog_gib) in (int, float) and 0.25 <= catalog_gib <= 256:
        return int(catalog_gib * 1024)
    return None


def patch_memory_smali(path, capacity_mib, api):
    text = path.read_text()
    if _ORIGINAL in text:
        raise RuntimeError("Memory reporting is already patched. Use an unpatched base image.")
    match = _METHOD.search(text)
    text, count = _METHOD.subn(f".method private {_ORIGINAL}", text)
    if count != 1:
        raise RuntimeError("Expected one public ActivityManager.getMemoryInfo(MemoryInfo)")
    # Android 14 introduced the separate advertisedMem field.
    advertised = f"    iput-wide v1, p1, {MEMORY_INFO}->advertisedMem:J\n" if api >= 34 else ""
    fields = "\n".join(f"""    iget-wide v3, p1, {MEMORY_INFO}->{field}:J
    long-to-double v3, v3
    mul-double/2addr v3, v1
    double-to-long v3, v3
    iput-wide v3, p1, {MEMORY_INFO}->{field}:J
""" for field in _SCALED_FIELDS)
    wrapper = f"""{match[1]}{_SIGNATURE}
    .locals 7
    invoke-direct {{p0, p1}}, {ACTIVITY_MANAGER}->{_ORIGINAL}

    invoke-static {{}}, Landroid/os/Process;->myUid()I
    move-result v0
    invoke-static {{v0}}, Landroid/os/UserHandle;->isApp(I)Z
    move-result v0
    if-eqz v0, :done

    const-wide v1, {capacity_mib * 1024 ** 2}L
    iget-wide v3, p1, {MEMORY_INFO}->totalMem:J
    iput-wide v1, p1, {MEMORY_INFO}->totalMem:J
{advertised}
    const-wide/16 v5, 0x0
    cmp-long v0, v3, v5
    if-lez v0, :done
    long-to-double v1, v1
    long-to-double v3, v3
    div-double/2addr v1, v3

{fields}
    :done
    return-void
.end method
"""
    path.write_text(text.rstrip() + "\n\n" + wrapper)
