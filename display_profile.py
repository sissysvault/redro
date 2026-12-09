"""Report a profile's refresh rate through app-facing Display APIs."""

import re
import struct


DISPLAY = "Landroid/view/Display;"
MODE = "Landroid/view/Display$Mode;"
METHODS = {
    "getRefreshRate": "F",
    "getSupportedRefreshRates": "[F",
    "getMode": MODE,
    "getSupportedModes": f"[{MODE}",
    # Derived from the real vsync period; it would reveal the render rate.
    "getPresentationDeadlineNanos": "J",
}


def refresh_rate_bits(rate):
    return int.from_bytes(struct.pack(">f", rate), "big")


def patch_display_smali(path, refresh_hz, supported_refresh_hz=None, *, api=33):
    text = path.read_text()
    if "redroProfileRefreshRate()I" in text:
        raise RuntimeError("Display refresh reporting is already patched. Use an unpatched base image.")
    declarations = {}
    for name, result in METHODS.items():
        original = re.compile(
            rf"(?m)^(\.method public (?:final )?(?:whitelist )?(?:test-api )?)"
            rf"{name}\(\){re.escape(result)}$"
        )
        match = original.search(text)
        if match is None:
            raise RuntimeError(f"Display.{name}() was not found in framework.jar")
        declarations[name] = match[1]
        text, count = original.subn(f".method private redroOriginal_{name}(){result}", text)
        if count != 1:
            raise RuntimeError(f"Expected exactly one public Display.{name}() in framework.jar")
    rates = supported_refresh_hz if supported_refresh_hz is not None else [refresh_hz]
    wrappers = _wrappers(refresh_hz, rates, declarations, api)
    path.write_text(text.rstrip() + "\n\n" + wrappers.strip() + "\n")


def _wrappers(refresh_hz, rates, declarations, api):
    # DEX array payloads store the float representation as raw 32-bit words.
    active_rate = refresh_rate_bits(refresh_hz)
    rate_words = "\n".join(f"        0x{refresh_rate_bits(rate):08x}" for rate in rates)
    constructor = f"    invoke-direct {{v0, v1, v2, v3, v4}}, {MODE}-><init>(IIIF)V"
    deadline = round(1e9 / refresh_hz) - 1_000_000    # one frame, less SurfaceFlinger's usual 1 ms
    if api >= 35:
        # The platform models vsync separately from refresh rate; the base mode's vsync is
        # the render rate, so report the mode's own rate as on a phone without frame skipping.
        constructor = f"""    move v5, v4
    invoke-virtual {{p0}}, {MODE}->isSynthetic()Z
    move-result v6
    const/4 v7, 0x0
    new-array v7, v7, [F
    invoke-virtual {{p0}}, {MODE}->getSupportedHdrTypes()[I
    move-result-object v8
    invoke-direct/range {{v0 .. v8}}, {MODE}-><init>(IIIFFZ[F[I)V"""
    elif api >= 34:
        # Keep the base mode's HDR types. The simulated rates do not carry
        # a guarantee that the compositor can switch between them seamlessly.
        constructor = f"""    const/4 v5, 0x0
    new-array v5, v5, [F
    invoke-virtual {{p0}}, {MODE}->getSupportedHdrTypes()[I
    move-result-object v6
    invoke-direct/range {{v0 .. v6}}, {MODE}-><init>(IIIF[F[I)V"""
    return f"""
.method private redroProfileRefreshRate()I
    .locals 2
    iget v0, p0, {DISPLAY}->mDisplayId:I
    if-nez v0, :original
    iget v0, p0, {DISPLAY}->mType:I
    const/4 v1, 0x1
    if-ne v0, v1, :original

    invoke-static {{}}, Landroid/os/Process;->myUid()I
    move-result v0
    invoke-static {{v0}}, Landroid/os/UserHandle;->isApp(I)Z
    move-result v0
    if-eqz v0, :original

    const v0, 0x{active_rate:08x}
    return v0

    :original
    const/4 v0, 0x0
    return v0
.end method

{declarations["getRefreshRate"]}getRefreshRate()F
    .locals 1
    invoke-direct {{p0}}, {DISPLAY}->redroProfileRefreshRate()I
    move-result v0
    if-eqz v0, :original
    invoke-static {{v0}}, Ljava/lang/Float;->intBitsToFloat(I)F
    move-result v0
    return v0
    :original
    invoke-direct {{p0}}, {DISPLAY}->redroOriginal_getRefreshRate()F
    move-result v0
    return v0
.end method

{declarations["getSupportedRefreshRates"]}getSupportedRefreshRates()[F
    .locals 1
    invoke-direct {{p0}}, {DISPLAY}->redroProfileRefreshRate()I
    move-result v0
    if-eqz v0, :original
    invoke-static {{}}, {DISPLAY}->redroProfileRefreshRates()[F
    move-result-object v0
    return-object v0
    :original
    invoke-direct {{p0}}, {DISPLAY}->redroOriginal_getSupportedRefreshRates()[F
    move-result-object v0
    return-object v0
.end method

.method private static redroProfileRefreshRates()[F
    .locals 1
    const/16 v0, {len(rates)}
    new-array v0, v0, [F
    fill-array-data v0, :rates
    return-object v0

    :rates
    .array-data 4
{rate_words}
    .end array-data
.end method

{declarations["getMode"]}getMode(){MODE}
    .locals 3
    invoke-direct {{p0}}, {DISPLAY}->redroOriginal_getMode(){MODE}
    move-result-object v0
    invoke-direct {{p0}}, {DISPLAY}->redroProfileRefreshRate()I
    move-result v1
    if-eqz v1, :original
    if-eqz v0, :original
    invoke-static {{v1}}, Ljava/lang/Float;->intBitsToFloat(I)F
    move-result v1
    invoke-virtual {{v0}}, {MODE}->getModeId()I
    move-result v2
    invoke-static {{v0, v2, v1}}, {DISPLAY}->redroModeWithRefreshRate({MODE}IF){MODE}
    move-result-object v0
    :original
    return-object v0
.end method

{declarations["getSupportedModes"]}getSupportedModes()[{MODE}
    .locals 10
    invoke-direct {{p0}}, {DISPLAY}->redroOriginal_getSupportedModes()[{MODE}
    move-result-object v0
    invoke-direct {{p0}}, {DISPLAY}->redroProfileRefreshRate()I
    move-result v1
    if-eqz v1, :result
    invoke-direct {{p0}}, {DISPLAY}->redroOriginal_getMode(){MODE}
    move-result-object v2
    if-eqz v2, :result
    invoke-static {{v1}}, Ljava/lang/Float;->intBitsToFloat(I)F
    move-result v1
    invoke-virtual {{v2}}, {MODE}->getModeId()I
    move-result v3
    move v4, v3

    # Keep the active mode's real ID. Allocate additional IDs above the native set.
    const/4 v5, 0x0
    array-length v6, v0
    :find_max_id
    if-ge v5, v6, :load_rates
    aget-object v7, v0, v5
    invoke-virtual {{v7}}, {MODE}->getModeId()I
    move-result v7
    invoke-static {{v4, v7}}, Ljava/lang/Math;->max(II)I
    move-result v4
    add-int/lit8 v5, v5, 0x1
    goto :find_max_id

    :load_rates
    invoke-static {{}}, {DISPLAY}->redroProfileRefreshRates()[F
    move-result-object v5
    array-length v6, v5
    new-array v0, v6, [{MODE}
    const/4 v7, 0x0
    :build_modes
    if-ge v7, v6, :result
    aget v8, v5, v7
    cmpl-float v9, v8, v1
    if-nez v9, :allocate_id
    move v9, v3
    goto :create_mode

    :allocate_id
    add-int/lit8 v4, v4, 0x1
    move v9, v4

    :create_mode
    invoke-static {{v2, v9, v8}}, {DISPLAY}->redroModeWithRefreshRate({MODE}IF){MODE}
    move-result-object v9
    aput-object v9, v0, v7
    add-int/lit8 v7, v7, 0x1
    goto :build_modes

    :result
    return-object v0
.end method

{declarations["getPresentationDeadlineNanos"]}getPresentationDeadlineNanos()J
    .locals 2
    invoke-direct {{p0}}, {DISPLAY}->redroProfileRefreshRate()I
    move-result v0
    if-eqz v0, :original
    const-wide v0, {deadline}L
    return-wide v0
    :original
    invoke-direct {{p0}}, {DISPLAY}->redroOriginal_getPresentationDeadlineNanos()J
    move-result-wide v0
    return-wide v0
.end method

.method private static redroModeWithRefreshRate({MODE}IF){MODE}
    .locals {9 if api >= 35 else 7}
    move v1, p1
    invoke-virtual {{p0}}, {MODE}->getPhysicalWidth()I
    move-result v2
    invoke-virtual {{p0}}, {MODE}->getPhysicalHeight()I
    move-result v3
    move v4, p2
    new-instance v0, {MODE}
{constructor}
    return-object v0
.end method
"""
