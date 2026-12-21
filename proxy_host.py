"""`run --proxy URL`: send one instance's traffic through an HTTP(S) proxy.

A sidecar container owns the instance's network namespace and runs
proxy_relay.py there. The Android container joins it with --network
container:<sidecar>, and the sidecar publishes the adb port. Every TCP
connection goes through the proxy, DNS is resolved over DoH through the proxy,
and other traffic is rejected. Apps cannot bypass this, unlike Android's
global http_proxy setting, which has no credentials and which many apps ignore.

The proxy URL, including its credentials, is kept in a 0600 file under
~/.config/redro/proxies and mounted read-only into the sidecar. It never
appears in a docker command line or in docker inspect.
"""
import json
import os
import subprocess
import time

IMAGE = "redro-proxy:2"
HERE = os.path.dirname(os.path.abspath(__file__))
RELAY = os.path.join(HERE, "proxy_relay.py")
CONF_DIR = os.path.expanduser("~/.config/redro/proxies")
DOCKERFILE = "FROM alpine:latest\nRUN apk add --no-cache python3 iptables nftables ca-certificates\n"
TZ_RC = "system/etc/init/zz_redro_tz.rc"


def sidecar(name):
    return f"{name}-net"


def _docker(*args, check=True, **kw):
    r = subprocess.run(["docker", *args], text=True, capture_output=True, **kw)
    if check and r.returncode:
        raise RuntimeError(f"docker {args[0]}: {(r.stderr or r.stdout).strip()}")
    return r


def ensure_image():
    if _docker("image", "inspect", IMAGE, check=False).returncode:
        print(f"[*] proxy   : building {IMAGE} (alpine + python3 + iptables + nftables)")
        r = subprocess.run(["docker", "build", "-t", IMAGE, "-"], input=DOCKERFILE,
                           text=True, capture_output=True)
        if r.returncode:
            raise RuntimeError(f"building {IMAGE}: {r.stderr.strip()[-400:]}")


def start(name, url, port):
    """(Re)start the sidecar for instance `name`; returns the docker --network value."""
    if _docker("container", "inspect", name, check=False).returncode == 0:
        raise RuntimeError(f"container {name} exists; remove it before relaunching with --proxy")
    ensure_image()
    os.makedirs(CONF_DIR, mode=0o700, exist_ok=True)
    conf = os.path.join(CONF_DIR, f"{name}.url")
    fd = os.open(conf, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(url.strip() + "\n")
    os.chmod(conf, 0o600)
    side = sidecar(name)
    _docker("rm", "-f", side, check=False)
    _docker("run", "-d", "--name", side, "--restart", "unless-stopped",
            "--cap-add", "NET_ADMIN", "--security-opt", "label=disable",
            "--sysctl", "net.ipv6.conf.all.disable_ipv6=1",
            "-v", f"{conf}:/run/redro/proxy.url:ro", "-v", f"{RELAY}:/relay.py:ro",
            "-p", f"{port}:5555", IMAGE, "python3", "-u", "/relay.py")
    for _ in range(50):
        logs = _docker("logs", side, check=False)
        out = (logs.stdout or "") + (logs.stderr or "")
        if "ready:" in out:
            break
        state = _docker("inspect", "-f", "{{.State.Running}}", side, check=False).stdout.strip()
        if state != "true":
            raise RuntimeError(f"proxy sidecar exited: {out.strip()[-400:]}")
        time.sleep(0.2)
    else:
        raise RuntimeError("proxy sidecar did not become ready")
    return f"container:{side}"


def egress(network):
    """{'ip', 'country' (lowercase ISO), 'timezone', 'city', 'org'} as seen through `network`.

    Uses GeoJS (get.geojs.io): ipinfo.io's free tier was returning an IANA zone that
    disagreed with the egress IP (e.g. UTC for an India egress), which browserscan flagged
    as a time-zone mismatch. The no-IP geo endpoint geolocates the caller, i.e. the proxy's
    egress, so the lookup still routes through `network`."""
    r = subprocess.run(["docker", "run", "--rm", "--network", network, "alpine:latest",
                        "wget", "-qO-", "-T", "20", "https://get.geojs.io/v1/ip/geo.json"],
                       capture_output=True, text=True, timeout=90)
    if r.returncode:
        raise RuntimeError(f"egress lookup through the proxy failed: {(r.stderr or r.stdout).strip()}")
    g = json.loads(r.stdout)
    return {
        "ip": g.get("ip"),
        "country": (g.get("country_code") or "").lower(),
        "timezone": g.get("timezone"),
        "city": g.get("city"),
        "org": g.get("organization_name") or g.get("organization"),
    }


def stage(ctx_stage, timezone):
    """Use the egress time zone. A post-fs-data trigger runs after init loads the
    persisted properties and before system_server reads persist.sys.timezone."""
    if not timezone or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789/_+-"
                           for c in timezone):
        return []
    rc = f"on post-fs-data\n    setprop persist.sys.timezone {timezone}\n"
    ctx_stage(TZ_RC, rc.encode(), 0o644)
    return [f"+ /{TZ_RC} (time zone {timezone}, from the proxy's egress)"]
