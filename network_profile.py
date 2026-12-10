"""App-visible network identity: a SIM carrier from the egress IP's country, and Wi-Fi.

Redroid's only network is Docker's eth0, which Android reports as Ethernet, and the
guest has no SIM or radio. Phones are on Wi-Fi with a carrier SIM, so for app UIDs:

  * TelephonyManager (framework.jar) reports a GSM phone with a ready SIM on the
    chosen carrier: operator and SIM operator, names, country, LTE, not roaming,
    data connected.
  * WifiManager (com.android.wifi's framework-wifi.jar) reports Wi-Fi enabled and
    connected; WifiInfo carries the SSID, BSSID, MAC, RSSI, frequency and link speed.
    Location-sensitive fields follow Android's redaction: SSID and BSSID only with a
    location permission, the MAC only with LOCAL_MAC_ADDRESS (02:00:00:00:00:00 to
    ordinary apps, as on a real phone).
  * ConnectivityManager (com.android.tethering's framework-connectivity.jar) reports
    the Ethernet network as Wi-Fi: NetworkCapabilities transports, transport info,
    signal strength and bandwidth, NetworkInfo type, and getNetworkInfo(TYPE_*).
    Requests an app sends for Wi-Fi are matched against the Ethernet network.

The values are runtime_profile properties (hidden, root-only), so the patched jars
hold none and one base serves every profile. System UIDs keep the real values.
"""

import json
import os
import re
import subprocess
import urllib.request

import runtime_profile
import seed_identity
from runtime_profile import field

HERE = os.path.dirname(os.path.abspath(__file__))
CARRIERS = os.path.join(HERE, "carriers.json")
GEOIP_URL = os.environ.get("REDRO_GEOIP_URL", "https://ipinfo.io/country")

TELEPHONY_MANAGER = "Landroid/telephony/TelephonyManager;"
WIFI_MANAGER = "Landroid/net/wifi/WifiManager;"
WIFI_INFO = "Landroid/net/wifi/WifiInfo;"
NETWORK_CAPABILITIES = "Landroid/net/NetworkCapabilities;"
NETWORK_CAPABILITIES_CREATOR = "Landroid/net/NetworkCapabilities$1;"
NETWORK_INFO = "Landroid/net/NetworkInfo;"
NETWORK_INFO_CREATOR = "Landroid/net/NetworkInfo$1;"
CONNECTIVITY_MANAGER = "Landroid/net/ConnectivityManager;"
LINK_PROPERTIES = "Landroid/net/LinkProperties;"

WIFI_JAR = "system/apex/com.android.wifi/javalib/framework-wifi.jar"
CONNECTIVITY_JAR = "system/apex/com.android.tethering/javalib/framework-connectivity.jar"

TELEPHONY_FEATURES = "vendor/etc/permissions/android.hardware.telephony.gsm.xml"
GSM_RC = "system/etc/init/zz_redro_telephony.rc"

NETWORK_TYPE_LTE = 13
REDACTED_MAC = "02:00:00:00:00:00"

# Default SSID style of common home routers, with OUIs those vendors hold in the
# IEEE registry. The SSID suffix comes from the BSSID, as these routers derive it.
ROUTERS = (
    ("TP-Link_{4}", ("50:C7:BF", "98:DA:C4", "B0:BE:76", "F4:F2:6D", "C0:25:E9")),
    ("NETGEAR{d}", ("A0:40:A0", "9C:3D:CF", "08:36:C9", "40:5D:82")),
    ("ASUS_{2}", ("04:D9:F5", "18:31:BF", "88:D7:F6")),
    ("Tenda_{6}", ("C8:3A:35", "B4:0F:3B", "CC:2D:21")),
    ("HUAWEI-{4}", ("E0:06:30", "D8:DA:F1", "5C:70:75")),
    ("Xiaomi_{4}", ("64:09:80", "CC:EB:5E", "B8:EA:98")),
    ("dlink-{4}", ("00:1E:58", "00:1C:F0", "00:17:9A")),
)
CHANNELS_24 = (2412, 2437, 2462)
CHANNELS_5 = (5180, 5200, 5220, 5240, 5745, 5765, 5785, 5805)
# (link speed Mbps, WifiInfo wifi standard: 4 = 802.11n, 5 = 802.11ac, 6 = 802.11ax)
RATES_24 = ((72, 4), (144, 4))
RATES_5 = ((433, 5), (866, 5), (1201, 6))


def load_carriers(path=CARRIERS):
    with open(path) as f:
        table = json.load(f)
    return {country: [tuple(entry) for entry in entries]
            for country, entries in table.items() if not country.startswith("_")}


def detect_country(docker_network=None, url=GEOIP_URL):
    """ISO country of the IP the guest reaches the internet from, lowercase.

    With a Docker network (for example a VPN or proxy container's), the lookup runs
    inside that network so it sees the guest's egress, not the host's."""
    if docker_network:
        r = subprocess.run(["docker", "run", "--rm", "--network", docker_network,
                            "alpine:latest", "wget", "-qO-", "-T", "10", url],
                           capture_output=True, text=True, timeout=60)
        if r.returncode:
            raise RuntimeError(f"country lookup in network {docker_network} failed: "
                               f"{(r.stderr or r.stdout).strip()}")
        text = r.stdout
    else:
        with urllib.request.urlopen(url, timeout=10) as response:
            text = response.read(64).decode(errors="replace")
    country = text.strip().lower()
    if not re.fullmatch(r"[a-z]{2}", country):
        raise RuntimeError(f"country lookup at {url} returned {text.strip()[:40]!r}")
    return country


def _pick(seed, label, options):
    return options[int.from_bytes(seed_identity.derive(seed, label, 8), "big") % len(options)]


def values(seed, country, carriers=None):
    """The SIM and Wi-Fi identity for one instance; the same seed and country repeat it."""
    carriers = load_carriers() if carriers is None else carriers
    country = country.lower()
    if country not in carriers:
        raise ValueError(f"no carriers for country {country!r} (have: {', '.join(sorted(carriers))})")
    numeric, name = _pick(seed, f"carrier:{country}", carriers[country])
    ssid_style, ouis = _pick(seed, "wifi:router", ROUTERS)
    tail = seed_identity.derive(seed, "wifi:bssid", 3)
    bssid = _pick(seed, "wifi:oui", ouis) + "".join(f":{b:02X}" for b in tail)
    hex_tail = bssid.replace(":", "")
    ssid = (ssid_style.replace("{d}", f"{tail[2] % 100:02d}")
            .replace("{2}", hex_tail[-2:]).replace("{4}", hex_tail[-4:]).replace("{6}", hex_tail[-6:]))
    five = seed_identity.derive(seed, "wifi:band", 1)[0] % 10 < 7
    freq = _pick(seed, "wifi:channel", CHANNELS_5 if five else CHANNELS_24)
    speed, standard = _pick(seed, "wifi:rate", RATES_5 if five else RATES_24)
    rssi = -42 - seed_identity.derive(seed, "wifi:rssi", 1)[0] % 27
    return {
        "country": country, "operator_numeric": numeric, "operator_name": name,
        "network_type": NETWORK_TYPE_LTE,
        "ssid": ssid, "bssid": bssid.lower(), "mac": seed_identity.mac_address(seed, "wlan0"),
        "rssi": rssi, "frequency": freq, "link_speed": speed, "wifi_standard": standard,
    }


def properties(v):
    """runtime_profile properties for values(); the framework reads these at boot."""
    p = runtime_profile.PREFIX
    return {
        p + "tel.numeric": v["operator_numeric"], p + "tel.name": v["operator_name"],
        p + "tel.country": v["country"], p + "tel.net_type": str(v["network_type"]),
        p + "wifi.ssid": v["ssid"], p + "wifi.bssid": v["bssid"], p + "wifi.mac": v["mac"],
        p + "wifi.rssi": str(v["rssi"]), p + "wifi.freq": str(v["frequency"]),
        p + "wifi.speed": str(v["link_speed"]), p + "wifi.std": str(v["wifi_standard"]),
    }


def _q(value):
    return f'"{value}"' if " " in value else value


def gsm_rc(v):
    """The gsm.* properties a phone with a ready SIM publishes, readable through getprop.
    Set after boot, once the phone process has written its no-SIM values."""
    props = {
        "gsm.sim.state": "READY", "gsm.current.phone-type": "1",
        "gsm.sim.operator.numeric": v["operator_numeric"], "gsm.sim.operator.alpha": v["operator_name"],
        "gsm.sim.operator.iso-country": v["country"],
        "gsm.operator.numeric": v["operator_numeric"], "gsm.operator.alpha": v["operator_name"],
        "gsm.operator.iso-country": v["country"], "gsm.operator.isroaming": "false",
        "gsm.network.type": "LTE",
    }
    lines = "".join(f"    setprop {k} {_q(val)}\n" for k, val in props.items())
    return f"on property:sys.boot_completed=1\n{lines}"


TELEPHONY_FEATURE_XML = """<?xml version="1.0" encoding="utf-8"?>
<permissions>
    <feature name="android.hardware.telephony" />
    <feature name="android.hardware.telephony.gsm" />
    <feature name="android.hardware.telephony.calling" />
    <feature name="android.hardware.telephony.data" />
    <feature name="android.hardware.telephony.messaging" />
    <feature name="android.hardware.telephony.radio.access" />
    <feature name="android.hardware.telephony.subscription" />
</permissions>
"""


def overlay_files(v):
    """Per-run files: path -> (content, mode)."""
    return {TELEPHONY_FEATURES: (TELEPHONY_FEATURE_XML, 0o644), GSM_RC: (gsm_rc(v), 0o600)}


# ---- smali -----------------------------------------------------------------

def _gate(on_field, skip, reg="v0"):
    """Branch to `skip` unless an app UID is calling and the layer's value is set."""
    return f"""    invoke-static {{}}, Landroid/os/Process;->myUid()I
    move-result {reg}
    invoke-static {{{reg}}}, Landroid/os/UserHandle;->isApp(I)Z
    move-result {reg}
    if-eqz {reg}, {skip}
    sget-object {reg}, {field(on_field)}
    invoke-static {{{reg}}}, Landroid/text/TextUtils;->isEmpty(Ljava/lang/CharSequence;)Z
    move-result {reg}
    if-nez {reg}, {skip}
"""


def _param_words(params):
    return sum(2 if t in ("J", "D") else 1 for t in re.findall(r"\[*(?:L[^;]+;|[ZBSCIJFD])", params))


def _rename(text, cls, signature):
    """Make the original method private under a new name; return (text, its declaration)."""
    pattern = re.compile(rf"(?m)^(\.method (?:public |protected )?(?:final )?(?:[a-z-]+ )*?){re.escape(signature)}$")
    match = pattern.search(text)
    if match is None or len(pattern.findall(text)) != 1:
        raise RuntimeError(f"Expected one {cls}->{signature}")
    if " static " in match[1]:
        raise RuntimeError(f"{cls}->{signature} is static")
    original = f"redroOriginal_{signature}"
    if original in text:
        raise RuntimeError(f"{cls}->{signature} is already patched. Use an unpatched base image.")
    return text[:match.start()] + f".method private {original}" + text[match.end():], match[1]


def _call_original(cls, signature):
    params, ret = re.fullmatch(r"[^(]+\((.*)\)(.+)", signature).groups()
    last = _param_words(params)
    call = f"    invoke-direct/range {{p0 .. p{last}}}, {cls}->redroOriginal_{signature}\n"
    if ret == "V":
        return call + "    return-void\n"
    wide = ret in ("J", "D")
    obj = ret.startswith(("L", "["))
    move = "move-result-wide" if wide else "move-result-object" if obj else "move-result"
    back = "return-wide" if wide else "return-object" if obj else "return"
    return call + f"    {move} v0\n    {back} v0\n"


def wrap(text, cls, signature, on_field, body):
    """Rename `signature`; the new method runs `body` (which returns) for app UIDs
    while `on_field` is set, else returns the original's result."""
    text, declaration = _rename(text, cls, signature)
    wrapper = f"""{declaration}{signature}
    .locals 6
{_gate(on_field, ":redro_original")}
{body}
    :redro_original
{_call_original(cls, signature)}.end method
"""
    return text.rstrip() + "\n\n" + wrapper


def _const(value):
    return f"    const/4 v0, {hex(value)}\n    return v0\n"


def _string(name):
    return f"    sget-object v0, {field(name)}\n    return-object v0\n"


def _int(name):
    return f"    sget v0, {field(name)}\n    return v0\n"


TELEPHONY = {
    "getPhoneType()I": _const(1),                       # PHONE_TYPE_GSM
    "getSimState()I": _const(5),                        # SIM_STATE_READY
    "getSimState(I)I": _const(5),
    "hasIccCard()Z": _const(1),
    "getPhoneCount()I": _const(1),
    "getActiveModemCount()I": _const(1),
    "getSupportedModemCount()I": _const(1),
    "isNetworkRoaming()Z": _const(0),
    "getDataState()I": _const(2),                       # DATA_CONNECTED
    "getSimOperator()Ljava/lang/String;": _string("redroTelNumeric"),
    "getNetworkOperator()Ljava/lang/String;": _string("redroTelNumeric"),
    "getSimOperatorName()Ljava/lang/String;": _string("redroTelName"),
    "getNetworkOperatorName()Ljava/lang/String;": _string("redroTelName"),
    "getSimCountryIso()Ljava/lang/String;": _string("redroTelCountry"),
    "getNetworkCountryIso()Ljava/lang/String;": _string("redroTelCountry"),
    "getNetworkType()I": _int("redroTelNetType"),
    "getDataNetworkType()I": _int("redroTelNetType"),
    "getVoiceNetworkType()I": _int("redroTelNetType"),
}


def patch_telephony_smali(path):
    text = path.read_text()
    for signature, body in TELEPHONY.items():
        text = wrap(text, TELEPHONY_MANAGER, signature, "redroTelNumeric", body)
    path.write_text(text)


def _permission(out, permission, label):
    """out = 1 when the WifiManager's context holds `permission`, else 0 (uses v1)."""
    return f"""    iget-object v1, p0, {WIFI_MANAGER}->mContext:Landroid/content/Context;
    const-string {out}, "{permission}"
    invoke-virtual {{v1, {out}}}, Landroid/content/Context;->checkSelfPermission(Ljava/lang/String;)I
    move-result {out}
    if-nez {out}, :{label}_denied
    const/4 {out}, 0x1
    goto :{label}_done
    :{label}_denied
    const/4 {out}, 0x0
    :{label}_done
"""


def patch_wifi_manager_smali(path):
    text = path.read_text()
    text = wrap(text, WIFI_MANAGER, "getWifiState()I", "redroWifiSsid", _const(3))  # ENABLED
    signature = "getConnectionInfo()Landroid/net/wifi/WifiInfo;"
    text, declaration = _rename(text, WIFI_MANAGER, signature)
    text = text.rstrip() + f"""

{declaration}{signature}
    .locals 4
    invoke-direct {{p0}}, {WIFI_MANAGER}->redroOriginal_{signature}
    move-result-object v0
{_gate("redroWifiSsid", ":redro_return", "v1")}
    if-nez v0, :redro_fill
    new-instance v0, {WIFI_INFO}
    invoke-direct {{v0}}, {WIFI_INFO}-><init>()V
    :redro_fill
{_permission("v2", "android.permission.ACCESS_FINE_LOCATION", "redro_location")}
{_permission("v3", "android.permission.LOCAL_MAC_ADDRESS", "redro_mac")}
    invoke-static {{v0, v2, v3}}, {WIFI_INFO}->redroFill({WIFI_INFO}ZZ)V
    :redro_return
    return-object v0
.end method
"""
    path.write_text(text)


def _setter(name, value_field, kind="I"):
    get = "sget-object" if kind != "I" else "sget"
    return (f"    {get} v0, {field(value_field)}\n"
            f"    invoke-virtual {{p0, v0}}, {WIFI_INFO}->{name}({kind})V\n")


WIFI_FILL = f"""
.method public static blacklist redroFill({WIFI_INFO}ZZ)V
    .registers 8
    if-eqz p1, :redro_redacted
    sget-object v0, {field("redroWifiSsid")}
    invoke-static {{v0}}, Landroid/net/wifi/WifiSsid;->fromUtf8Text(Ljava/lang/CharSequence;)Landroid/net/wifi/WifiSsid;
    move-result-object v0
    invoke-virtual {{p0, v0}}, {WIFI_INFO}->setSSID(Landroid/net/wifi/WifiSsid;)V
{_setter("setBSSID", "redroWifiBssid", "Ljava/lang/String;")}
    const/4 v0, 0x0
    invoke-virtual {{p0, v0}}, {WIFI_INFO}->setNetworkId(I)V
    goto :redro_mac
    :redro_redacted
    const-string v0, "{REDACTED_MAC}"
    invoke-virtual {{p0, v0}}, {WIFI_INFO}->setBSSID(Ljava/lang/String;)V
    const/4 v0, -0x1
    invoke-virtual {{p0, v0}}, {WIFI_INFO}->setNetworkId(I)V
    :redro_mac
    const-string v0, "{REDACTED_MAC}"
    if-eqz p2, :redro_set_mac
    sget-object v0, {field("redroWifiMac")}
    :redro_set_mac
    invoke-virtual {{p0, v0}}, {WIFI_INFO}->setMacAddress(Ljava/lang/String;)V

    # RSSI drifts within +/-2 dBm of the instance's level, changing every 4 s.
    sget v0, {field("redroWifiRssi")}
    invoke-static {{}}, Landroid/os/SystemClock;->uptimeMillis()J
    move-result-wide v1
    const-wide/16 v3, 0xfa0
    div-long/2addr v1, v3
    const-wide/16 v3, 0x5
    rem-long/2addr v1, v3
    long-to-int v1, v1
    add-int/2addr v0, v1
    add-int/lit8 v0, v0, -0x2
    invoke-virtual {{p0, v0}}, {WIFI_INFO}->setRssi(I)V
{_setter("setFrequency", "redroWifiFreq")}
{_setter("setLinkSpeed", "redroWifiSpeed")}
{_setter("setTxLinkSpeedMbps", "redroWifiSpeed")}
{_setter("setRxLinkSpeedMbps", "redroWifiSpeed")}
{_setter("setMaxSupportedTxLinkSpeedMbps", "redroWifiSpeed")}
{_setter("setMaxSupportedRxLinkSpeedMbps", "redroWifiSpeed")}
{_setter("setWifiStandard", "redroWifiStd")}
    const/4 v0, 0x2
    invoke-virtual {{p0, v0}}, {WIFI_INFO}->setCurrentSecurityType(I)V
    sget-object v0, Landroid/net/wifi/SupplicantState;->COMPLETED:Landroid/net/wifi/SupplicantState;
    invoke-virtual {{p0, v0}}, {WIFI_INFO}->setSupplicantState(Landroid/net/wifi/SupplicantState;)V

    # The interface's IPv4 address, as WifiInfo.getIpAddress() reports on a phone.
    :redro_ip_start
    const-string v0, "eth0"
    invoke-static {{v0}}, Ljava/net/NetworkInterface;->getByName(Ljava/lang/String;)Ljava/net/NetworkInterface;
    move-result-object v0
    if-eqz v0, :redro_ip_end
    invoke-virtual {{v0}}, Ljava/net/NetworkInterface;->getInetAddresses()Ljava/util/Enumeration;
    move-result-object v0
    :redro_ip_next
    invoke-interface {{v0}}, Ljava/util/Enumeration;->hasMoreElements()Z
    move-result v1
    if-eqz v1, :redro_ip_end
    invoke-interface {{v0}}, Ljava/util/Enumeration;->nextElement()Ljava/lang/Object;
    move-result-object v1
    instance-of v2, v1, Ljava/net/Inet4Address;
    if-eqz v2, :redro_ip_next
    check-cast v1, Ljava/net/InetAddress;
    invoke-virtual {{p0, v1}}, {WIFI_INFO}->setInetAddress(Ljava/net/InetAddress;)V
    :redro_ip_end
    .catch Ljava/lang/Exception; {{:redro_ip_start .. :redro_ip_end}} :redro_ip_failed
    return-void
    :redro_ip_failed
    return-void
.end method
"""


def patch_wifi_info_smali(path):
    text = path.read_text()
    if "redroFill(" in text:
        raise RuntimeError("WifiInfo is already patched. Use an unpatched base image.")
    path.write_text(text.rstrip() + "\n" + WIFI_FILL)


def _post_creator(path, creator, target, hook):
    """createFromParcel returns the original object after `hook` adjusts it."""
    text = path.read_text()
    signature = f"createFromParcel(Landroid/os/Parcel;){target}"
    text, declaration = _rename(text, creator, signature)
    path.write_text(text.rstrip() + f"""

{declaration}{signature}
    .locals 1
    invoke-direct {{p0, p1}}, {creator}->redroOriginal_{signature}
    move-result-object v0
    invoke-static {{v0}}, {target}->{hook}({target})V
    return-object v0
.end method
""")


NC_AS_WIFI = f"""
.method public static blacklist redroAsWifi({NETWORK_CAPABILITIES})V
    .registers 7
    if-eqz p0, :redro_done
{_gate("redroWifiSsid", ":redro_done")}
    iget-wide v0, p0, {NETWORK_CAPABILITIES}->mTransportTypes:J
    const-wide/16 v2, 0x8
    and-long/2addr v2, v0
    long-to-int v2, v2
    if-eqz v2, :redro_done
    const-wide/16 v2, -0x9
    and-long/2addr v0, v2
    const-wide/16 v2, 0x2
    or-long/2addr v0, v2
    iput-wide v0, p0, {NETWORK_CAPABILITIES}->mTransportTypes:J
    const/4 v0, 0x0
    iput-object v0, p0, {NETWORK_CAPABILITIES}->mNetworkSpecifier:Landroid/net/NetworkSpecifier;
    new-instance v0, {WIFI_INFO}
    invoke-direct {{v0}}, {WIFI_INFO}-><init>()V
    const/4 v1, 0x0
    invoke-static {{v0, v1, v1}}, {WIFI_INFO}->redroFill({WIFI_INFO}ZZ)V
    iput-object v0, p0, {NETWORK_CAPABILITIES}->mTransportInfo:Landroid/net/TransportInfo;
    sget v0, {field("redroWifiRssi")}
    iput v0, p0, {NETWORK_CAPABILITIES}->mSignalStrength:I
    sget v0, {field("redroWifiSpeed")}
    mul-int/lit16 v1, v0, 0x1f4
    iput v1, p0, {NETWORK_CAPABILITIES}->mLinkUpBandwidthKbps:I
    mul-int/lit16 v1, v0, 0x2bc
    iput v1, p0, {NETWORK_CAPABILITIES}->mLinkDownBandwidthKbps:I
    :redro_done
    return-void
.end method
"""

# An app's request for Wi-Fi goes to the service as Ethernet, the network that exists.
NC_WRITE = f"""
.method public whitelist writeToParcel(Landroid/os/Parcel;I)V
    .registers 9
{_gate("redroWifiSsid", ":redro_plain")}
    iget-wide v0, p0, {NETWORK_CAPABILITIES}->mTransportTypes:J
    const-wide/16 v2, 0x2
    and-long/2addr v2, v0
    long-to-int v2, v2
    if-eqz v2, :redro_plain
    const-wide/16 v2, -0x3
    and-long/2addr v2, v0
    const-wide/16 v4, 0x8
    or-long/2addr v2, v4
    iput-wide v2, p0, {NETWORK_CAPABILITIES}->mTransportTypes:J
    invoke-direct {{p0, p1, p2}}, {NETWORK_CAPABILITIES}->redroOriginal_writeToParcel(Landroid/os/Parcel;I)V
    iput-wide v0, p0, {NETWORK_CAPABILITIES}->mTransportTypes:J
    return-void
    :redro_plain
    invoke-direct {{p0, p1, p2}}, {NETWORK_CAPABILITIES}->redroOriginal_writeToParcel(Landroid/os/Parcel;I)V
    return-void
.end method
"""


def patch_network_capabilities_smali(path):
    text = path.read_text()
    if "redroAsWifi(" in text:
        raise RuntimeError("NetworkCapabilities is already patched. Use an unpatched base image.")
    text, _declaration = _rename(text, NETWORK_CAPABILITIES, "writeToParcel(Landroid/os/Parcel;I)V")
    path.write_text(text.rstrip() + "\n" + NC_AS_WIFI + NC_WRITE)


def patch_nc_creator_smali(path):
    _post_creator(path, NETWORK_CAPABILITIES_CREATOR, NETWORK_CAPABILITIES, "redroAsWifi")


NI_AS_WIFI = f"""
.method public static blacklist redroAsWifi({NETWORK_INFO})V
    .registers 3
    if-eqz p0, :redro_done
{_gate("redroWifiSsid", ":redro_done")}
    iget v0, p0, {NETWORK_INFO}->mNetworkType:I
    const/16 v1, 0x9
    if-ne v0, v1, :redro_done
    const/4 v0, 0x1
    iput v0, p0, {NETWORK_INFO}->mNetworkType:I
    const-string v0, "WIFI"
    iput-object v0, p0, {NETWORK_INFO}->mTypeName:Ljava/lang/String;
    const/4 v0, 0x0
    iput v0, p0, {NETWORK_INFO}->mSubtype:I
    iput-object v0, p0, {NETWORK_INFO}->mExtraInfo:Ljava/lang/String;
    const-string v0, ""
    iput-object v0, p0, {NETWORK_INFO}->mSubtypeName:Ljava/lang/String;
    :redro_done
    return-void
.end method
"""


def patch_network_info_smali(path):
    text = path.read_text()
    if "redroAsWifi(" in text:
        raise RuntimeError("NetworkInfo is already patched. Use an unpatched base image.")
    path.write_text(text.rstrip() + "\n" + NI_AS_WIFI)


def patch_ni_creator_smali(path):
    _post_creator(path, NETWORK_INFO_CREATOR, NETWORK_INFO, "redroAsWifi")


# getNetworkInfo(TYPE_WIFI) answers with the Ethernet network (reported as Wi-Fi);
# TYPE_ETHERNET has no network, as on a phone.
CM_NETWORK_INFO = f"""    const/16 v0, 0x9
    if-ne p1, v0, :redro_not_ethernet
    const/4 v0, 0x0
    return-object v0
    :redro_not_ethernet
    const/4 v0, 0x1
    if-ne p1, v0, :redro_original
    const/16 v0, 0x9
    invoke-direct {{p0, v0}}, {CONNECTIVITY_MANAGER}->redroOriginal_getNetworkInfo(I)Landroid/net/NetworkInfo;
    move-result-object v0
    return-object v0
"""


def patch_connectivity_manager_smali(path):
    text = path.read_text()
    text = wrap(text, CONNECTIVITY_MANAGER, "getNetworkInfo(I)Landroid/net/NetworkInfo;",
                "redroWifiSsid", CM_NETWORK_INFO)
    path.write_text(text)


# A phone's Wi-Fi link is wlan0, not Docker's eth0. ConnectivityManager.getLinkProperties
# (and NetworkCapabilities' transport info) read this; apps that cross-check the active
# network's interface name then see wlan0. Only the eth0 name is swapped, so stacked or
# other links keep their real names. (NetworkInterface.getNetworkInterfaces() still shows
# eth0 -- that lives in the ART module and needs the real OS rename, left out by choice.)
LP_IFACE = f"""    invoke-direct {{p0}}, {LINK_PROPERTIES}->redroOriginal_getInterfaceName()Ljava/lang/String;
    move-result-object v0
    const-string v1, "eth0"
    invoke-virtual {{v1, v0}}, Ljava/lang/String;->equals(Ljava/lang/Object;)Z
    move-result v1
    if-eqz v1, :redro_keep
    const-string v0, "wlan0"
    :redro_keep
    return-object v0
"""


def patch_link_properties_smali(path):
    text = path.read_text()
    text = wrap(text, LINK_PROPERTIES, "getInterfaceName()Ljava/lang/String;",
                "redroWifiSsid", LP_IFACE)
    path.write_text(text)


def _smali_path(descriptor):
    return descriptor[1:-1] + ".smali"


WIFI_PATCHES = {
    WIFI_MANAGER: patch_wifi_manager_smali,
    WIFI_INFO: patch_wifi_info_smali,
}
CONNECTIVITY_PATCHES = {
    NETWORK_CAPABILITIES: patch_network_capabilities_smali,
    NETWORK_CAPABILITIES_CREATOR: patch_nc_creator_smali,
    NETWORK_INFO: patch_network_info_smali,
    NETWORK_INFO_CREATOR: patch_ni_creator_smali,
    CONNECTIVITY_MANAGER: patch_connectivity_manager_smali,
    LINK_PROPERTIES: patch_link_properties_smali,
}


def pending(patches):
    return {descriptor: (_smali_path(descriptor), patcher) for descriptor, patcher in patches.items()}
