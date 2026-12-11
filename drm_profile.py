"""Answer Widevine MediaDrm identity queries without a DRM HAL.

Stock Redroid runs no DRM service, so new MediaDrm(WIDEVINE_UUID) fails. For app
UIDs the patched framework accepts the Widevine UUID without native setup and
answers the identity queries apps make: scheme support, deviceUniqueId (unique per
guest serial) and the plugin's descriptive string properties. Sessions, keys and
decryption remain unavailable.
"""

import re

from runtime_profile import field

MEDIA_DRM = "Landroid/media/MediaDrm;"
_UUID = "Ljava/util/UUID;"
_STRING = "Ljava/lang/String;"
_WIDEVINE_MSB = 0xEDEF8BA979D64ACE
_WIDEVINE_LSB = 0xA3C827DCD51D21ED

# getPropertyByteArray and getPropertyString are registered from libmedia_jni.so by
# name. The natives are renamed to equal-length names there and here, freeing the
# public names for the Java wrappers.
NATIVE_RENAMES = {
    "getPropertyByteArray": "redroPropertyByteArr",
    "getPropertyString": "redroPropertyStr_",
}
MEDIA_JNI = ("system/lib64/libmedia_jni.so", "system/lib/libmedia_jni.so")
_CDM_VERSION = {33: "16.0.0", 34: "17.0.0", 35: "18.0.0"}


def _signed64(value):
    return value - (1 << 64) if value >= 1 << 63 else value


def patch_media_jni(data):
    """Rename the two property natives in libmedia_jni.so's registration table."""
    for old, new in NATIVE_RENAMES.items():
        assert len(old) == len(new)
        key = old.encode() + b"\0"
        if data.count(key) != 1:
            raise RuntimeError(f"Expected one {old} registration name in libmedia_jni.so")
        data = data.replace(key, new.encode() + b"\0")
    return data


def _string_properties(api):
    """Fixed CDM strings; systemId is per profile (runtime_profile)."""
    return {
        "vendor": "Google",
        "version": _CDM_VERSION.get(api, "17.0.0"),
        "description": "Widevine CDM",
        "algorithms": "{AES/CBC/NoPadding,HmacSHA256}",
        "securityLevel": "L1",
    }


def patch_media_drm_smali(path, api):
    """Answer for app UIDs when zygote loaded a Widevine salt (runtime_profile)."""
    text = path.read_text()
    if "redroWidevine" in text:
        raise RuntimeError("MediaDrm is already patched. Use an unpatched base image.")

    # 1. Rename the property natives (their JNI names change in libmedia_jni.so).
    flags = {}
    for old, new in NATIVE_RENAMES.items():
        pattern = re.compile(rf"(?m)^\.method public native ((?:\S+ )*?){old}\({_STRING}\)(\S+)$")
        match = pattern.search(text)
        if match is None or len(pattern.findall(text)) != 1:
            raise RuntimeError(f"Expected one native MediaDrm.{old}(String)")
        flags[old] = match[1]                      # hidden-API list, e.g. "whitelist "
        text = pattern.sub(rf".method private native \1{new}({_STRING})\2", text)

    # 2. Rename the public scheme queries so wrappers can take their names.
    declarations = {}
    for signature in (f"isCryptoSchemeSupported({_UUID})Z",
                      f"isCryptoSchemeSupported({_UUID}{_STRING})Z",
                      f"isCryptoSchemeSupported({_UUID}{_STRING}I)Z",
                      "getSupportedCryptoSchemes()Ljava/util/List;"):
        pattern = re.compile(rf"(?m)^(\.method public static final (?:\S+ )*?){re.escape(signature)}$")
        match = pattern.search(text)
        if match is None:
            raise RuntimeError(f"MediaDrm.{signature} was not found")
        declarations[signature] = match[1]
        text, _ = pattern.subn(f".method private static redroOriginal_{signature}", text, count=1)

    # 3. Constructor: skip native setup for an app's Widevine request.
    ctor = re.search(rf"(?ms)^\.method public constructor (?:\S+ )*?<init>\({_UUID}\)V$.*?^\.end method$", text)
    if ctor is None:
        raise RuntimeError("MediaDrm(UUID) constructor was not found")
    body = ctor[0]
    registers = re.search(r"\.registers (\d+)", body)
    setup = re.search(rf"(?m)^(\s+)(invoke-direct \{{p0, v\d+, v\d+, v\d+\}}, {re.escape(MEDIA_DRM)}->native_setup\([^)]*\)V)$", body)
    if registers is None or setup is None:
        raise RuntimeError("MediaDrm constructor layout is not recognized")
    count = int(registers[1])
    temp = f"v{count - 2}"            # first register freed by adding one (2 parameter slots)
    indent = setup[1]
    replacement = (f"{indent}invoke-static {{p1}}, {MEDIA_DRM}->redroSpoofWidevine({_UUID})Z\n"
                   f"{indent}move-result {temp}\n"
                   f"{indent}if-eqz {temp}, :redro_native_setup\n"
                   f"{indent}iput-boolean {temp}, p0, {MEDIA_DRM}->redroWidevine:Z\n"
                   f"{indent}goto :redro_setup_done\n"
                   f"{indent}:redro_native_setup\n"
                   f"{indent}{setup[2]}\n"
                   f"{indent}:redro_setup_done")
    body = body.replace(registers[0], f".registers {count + 1}", 1).replace(setup[0], replacement, 1)
    text = text.replace(ctor[0], body, 1)
    text = text.replace("# instance fields\n", f"# instance fields\n.field private redroWidevine:Z\n", 1) \
        if "# instance fields\n" in text else re.sub(r"(?m)^(\.field )", r".field private redroWidevine:Z\n\1", text, count=1)

    properties = _string_properties(api)
    lookups = "\n".join(f"""    const-string v0, "{key}"
    invoke-virtual {{v0, p0}}, {_STRING}->equals(Ljava/lang/Object;)Z
    move-result v0
    if-eqz v0, :not_{key}
    const-string v0, "{value}"
    return-object v0
    :not_{key}""" for key, value in properties.items()) + f"""
    const-string v0, "systemId"
    invoke-virtual {{v0, p0}}, {_STRING}->equals(Ljava/lang/Object;)Z
    move-result v0
    if-eqz v0, :not_systemId
    sget-object v0, {field("redroWidevineSystemId")}
    return-object v0
    :not_systemId"""

    def scheme_wrapper(signature, params):
        regs = len(params) + 1
        args = ", ".join(f"p{i}" for i in range(len(params)))
        return f"""{declarations[signature]}{signature}
    .registers {regs}
    invoke-static {{p0}}, {MEDIA_DRM}->redroSpoofWidevine({_UUID})Z
    move-result v0
    if-eqz v0, :original
    return v0
    :original
    invoke-static {{{args}}}, {MEDIA_DRM}->redroOriginal_{signature}
    move-result v0
    return v0
.end method
"""

    text = text.rstrip() + "\n\n" + f"""
.method private static redroWidevineUuid(){_UUID}
    .registers 5
    new-instance v0, {_UUID}
    const-wide v1, {_signed64(_WIDEVINE_MSB):#x}L
    const-wide v3, {_signed64(_WIDEVINE_LSB):#x}L
    invoke-direct {{v0, v1, v2, v3, v4}}, {_UUID}-><init>(JJ)V
    return-object v0
.end method

.method private static redroSpoofWidevine({_UUID})Z
    .registers 3
    const/4 v0, 0x0
    if-eqz p0, :done
    sget-object v1, {field("redroWidevineSalt")}
    if-eqz v1, :done
    invoke-virtual {{v1}}, {_STRING}->isEmpty()Z
    move-result v1
    if-nez v1, :done
    invoke-static {{}}, {MEDIA_DRM}->redroWidevineUuid(){_UUID}
    move-result-object v1
    invoke-virtual {{v1, p0}}, {_UUID}->equals(Ljava/lang/Object;)Z
    move-result v1
    if-eqz v1, :done
    invoke-static {{}}, Landroid/os/Process;->myUid()I
    move-result v1
    invoke-static {{v1}}, Landroid/os/UserHandle;->isApp(I)Z
    move-result v0
    :done
    return v0
.end method

.method private static redroHexBytes({_STRING})[B
    .registers 8
    invoke-virtual {{p0}}, {_STRING}->length()I
    move-result v0
    div-int/lit8 v0, v0, 0x2
    new-array v1, v0, [B
    const/4 v2, 0x0
    :redro_hex_loop
    if-ge v2, v0, :redro_hex_end
    mul-int/lit8 v3, v2, 0x2
    invoke-virtual {{p0, v3}}, {_STRING}->charAt(I)C
    move-result v4
    const/16 v5, 0x10
    invoke-static {{v4, v5}}, Ljava/lang/Character;->digit(II)I
    move-result v4
    shl-int/lit8 v4, v4, 0x4
    add-int/lit8 v3, v3, 0x1
    invoke-virtual {{p0, v3}}, {_STRING}->charAt(I)C
    move-result v6
    invoke-static {{v6, v5}}, Ljava/lang/Character;->digit(II)I
    move-result v6
    or-int/2addr v4, v6
    int-to-byte v4, v4
    aput-byte v4, v1, v2
    add-int/lit8 v2, v2, 0x1
    goto :redro_hex_loop
    :redro_hex_end
    return-object v1
.end method

.method private static redroDeviceUniqueId()[B
    .registers 3
    sget-object v0, {field("redroWidevineDeviceId")}
    if-eqz v0, :redro_wv_compute
    invoke-virtual {{v0}}, {_STRING}->isEmpty()Z
    move-result v1
    if-nez v1, :redro_wv_compute
    invoke-static {{v0}}, {MEDIA_DRM}->redroHexBytes({_STRING})[B
    move-result-object v0
    return-object v0
    :redro_wv_compute
    const-string v0, "ro.serialno"
    invoke-static {{v0}}, Landroid/os/SystemProperties;->get({_STRING}){_STRING}
    move-result-object v0
    new-instance v1, Ljava/lang/StringBuilder;
    sget-object v2, {field("redroWidevineSalt")}
    invoke-direct {{v1, v2}}, Ljava/lang/StringBuilder;-><init>({_STRING})V
    const-string v2, ":"
    invoke-virtual {{v1, v2}}, Ljava/lang/StringBuilder;->append({_STRING})Ljava/lang/StringBuilder;
    invoke-virtual {{v1, v0}}, Ljava/lang/StringBuilder;->append({_STRING})Ljava/lang/StringBuilder;
    invoke-virtual {{v1}}, Ljava/lang/StringBuilder;->toString(){_STRING}
    move-result-object v0
    invoke-virtual {{v0}}, {_STRING}->getBytes()[B
    move-result-object v0
    const-string v1, "SHA-256"
    invoke-static {{v1}}, Ljava/security/MessageDigest;->getInstance({_STRING})Ljava/security/MessageDigest;
    move-result-object v1
    invoke-virtual {{v1, v0}}, Ljava/security/MessageDigest;->digest([B)[B
    move-result-object v0
    return-object v0
.end method

.method private static redroWidevineProperty({_STRING}){_STRING}
    .registers 2
{lookups}
    const/4 v0, 0x0
    return-object v0
.end method

.method private static redroUnknownProperty({_STRING})Ljava/lang/IllegalStateException;
    .registers 4
    new-instance v0, Ljava/lang/IllegalStateException;
    new-instance v1, Ljava/lang/StringBuilder;
    const-string v2, "Failed to get property "
    invoke-direct {{v1, v2}}, Ljava/lang/StringBuilder;-><init>({_STRING})V
    invoke-virtual {{v1, p0}}, Ljava/lang/StringBuilder;->append({_STRING})Ljava/lang/StringBuilder;
    invoke-virtual {{v1}}, Ljava/lang/StringBuilder;->toString(){_STRING}
    move-result-object v1
    invoke-direct {{v0, v1}}, Ljava/lang/IllegalStateException;-><init>({_STRING})V
    return-object v0
.end method

.method public {flags["getPropertyByteArray"]}getPropertyByteArray({_STRING})[B
    .registers 3
    iget-boolean v0, p0, {MEDIA_DRM}->redroWidevine:Z
    if-eqz v0, :native
    const-string v0, "deviceUniqueId"
    invoke-virtual {{v0, p1}}, {_STRING}->equals(Ljava/lang/Object;)Z
    move-result v0
    if-eqz v0, :unknown
    invoke-static {{}}, {MEDIA_DRM}->redroDeviceUniqueId()[B
    move-result-object v0
    return-object v0
    :unknown
    invoke-static {{p1}}, {MEDIA_DRM}->redroUnknownProperty({_STRING})Ljava/lang/IllegalStateException;
    move-result-object v0
    throw v0
    :native
    invoke-direct {{p0, p1}}, {MEDIA_DRM}->{NATIVE_RENAMES["getPropertyByteArray"]}({_STRING})[B
    move-result-object v0
    return-object v0
.end method

.method public {flags["getPropertyString"]}getPropertyString({_STRING}){_STRING}
    .registers 3
    iget-boolean v0, p0, {MEDIA_DRM}->redroWidevine:Z
    if-eqz v0, :native
    invoke-static {{p1}}, {MEDIA_DRM}->redroWidevineProperty({_STRING}){_STRING}
    move-result-object v0
    if-eqz v0, :unknown
    return-object v0
    :unknown
    invoke-static {{p1}}, {MEDIA_DRM}->redroUnknownProperty({_STRING})Ljava/lang/IllegalStateException;
    move-result-object v0
    throw v0
    :native
    invoke-direct {{p0, p1}}, {MEDIA_DRM}->{NATIVE_RENAMES["getPropertyString"]}({_STRING}){_STRING}
    move-result-object v0
    return-object v0
.end method

{scheme_wrapper(f"isCryptoSchemeSupported({_UUID})Z", [_UUID])}
{scheme_wrapper(f"isCryptoSchemeSupported({_UUID}{_STRING})Z", [_UUID, _STRING])}
{scheme_wrapper(f"isCryptoSchemeSupported({_UUID}{_STRING}I)Z", [_UUID, _STRING, "I"])}
{declarations["getSupportedCryptoSchemes()Ljava/util/List;"]}getSupportedCryptoSchemes()Ljava/util/List;
    .registers 3
    invoke-static {{}}, {MEDIA_DRM}->redroOriginal_getSupportedCryptoSchemes()Ljava/util/List;
    move-result-object v0
    invoke-static {{}}, {MEDIA_DRM}->redroWidevineUuid(){_UUID}
    move-result-object v1
    invoke-static {{v1}}, {MEDIA_DRM}->redroSpoofWidevine({_UUID})Z
    move-result v2
    if-eqz v2, :done
    invoke-interface {{v0, v1}}, Ljava/util/List;->contains(Ljava/lang/Object;)Z
    move-result v2
    if-nez v2, :done
    new-instance v2, Ljava/util/ArrayList;
    invoke-direct {{v2, v0}}, Ljava/util/ArrayList;-><init>(Ljava/util/Collection;)V
    invoke-interface {{v2, v1}}, Ljava/util/List;->add(Ljava/lang/Object;)Z
    move-object v0, v2
    :done
    return-object v0
.end method
"""
    path.write_text(text)
