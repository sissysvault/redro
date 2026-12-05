"""Report a profile's refresh rate through app-facing Display APIs."""

import re


DISPLAY = "Landroid/view/Display;"
MODE = "Landroid/view/Display$Mode;"
METHODS = {
    "getRefreshRate": "F",
    "getSupportedRefreshRates": "[F",
    "getMode": MODE,
    "getSupportedModes": f"[{MODE}",
}


def patch_display_smali(path, refresh_hz):
    text = path.read_text()
    if "redroProfileRefreshRate()I" in text:
        raise RuntimeError("Display refresh reporting is already patched. Use an unpatched base image.")
    declarations = {}
    for name, result in METHODS.items():
        original = re.compile(rf"(?m)^(\.method public (?:final )?(?:whitelist )?){name}\(\){re.escape(result)}$")
        match = original.search(text)
        if match is None:
            raise RuntimeError(f"Display.{name}() was not found in framework.jar")
        declarations[name] = match[1]
        text, count = original.subn(f".method private redroOriginal_{name}(){result}", text)
        if count != 1:
            raise RuntimeError(f"Expected exactly one public Display.{name}() in framework.jar")
    path.write_text(text.rstrip() + "\n\n" + _wrappers(refresh_hz, declarations).strip() + "\n")


def _wrappers(refresh_hz, declarations):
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

    const/16 v0, {refresh_hz}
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
    int-to-float v0, v0
    return v0
    :original
    invoke-direct {{p0}}, {DISPLAY}->redroOriginal_getRefreshRate()F
    move-result v0
    return v0
.end method

{declarations["getSupportedRefreshRates"]}getSupportedRefreshRates()[F
    .locals 3
    invoke-direct {{p0}}, {DISPLAY}->redroProfileRefreshRate()I
    move-result v0
    if-eqz v0, :original
    int-to-float v0, v0
    const/4 v1, 0x1
    new-array v1, v1, [F
    const/4 v2, 0x0
    aput v0, v1, v2
    return-object v1
    :original
    invoke-direct {{p0}}, {DISPLAY}->redroOriginal_getSupportedRefreshRates()[F
    move-result-object v1
    return-object v1
.end method

{declarations["getMode"]}getMode(){MODE}
    .locals 2
    invoke-direct {{p0}}, {DISPLAY}->redroOriginal_getMode(){MODE}
    move-result-object v0
    invoke-direct {{p0}}, {DISPLAY}->redroProfileRefreshRate()I
    move-result v1
    if-eqz v1, :original
    int-to-float v1, v1
    invoke-static {{v0, v1}}, {DISPLAY}->redroModeWithRefreshRate({MODE}F){MODE}
    move-result-object v0
    :original
    return-object v0
.end method

{declarations["getSupportedModes"]}getSupportedModes()[{MODE}
    .locals 5
    invoke-direct {{p0}}, {DISPLAY}->redroOriginal_getSupportedModes()[{MODE}
    move-result-object v0
    invoke-direct {{p0}}, {DISPLAY}->redroProfileRefreshRate()I
    move-result v1
    if-eqz v1, :result
    int-to-float v1, v1
    array-length v2, v0
    const/4 v3, 0x0
    :next
    if-ge v3, v2, :result
    aget-object v4, v0, v3
    invoke-static {{v4, v1}}, {DISPLAY}->redroModeWithRefreshRate({MODE}F){MODE}
    move-result-object v4
    aput-object v4, v0, v3
    add-int/lit8 v3, v3, 0x1
    goto :next
    :result
    return-object v0
.end method

.method private static redroModeWithRefreshRate({MODE}F){MODE}
    .locals 5
    if-eqz p0, :original
    invoke-virtual {{p0}}, {MODE}->getModeId()I
    move-result v1
    invoke-virtual {{p0}}, {MODE}->getPhysicalWidth()I
    move-result v2
    invoke-virtual {{p0}}, {MODE}->getPhysicalHeight()I
    move-result v3
    move v4, p1
    new-instance v0, {MODE}
    invoke-direct {{v0, v1, v2, v3, v4}}, {MODE}-><init>(IIIF)V
    return-object v0
    :original
    return-object p0
.end method
"""
