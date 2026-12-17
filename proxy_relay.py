"""Transparent egress for one redro instance, run inside its network sidecar.

The Android container joins this container's network namespace (docker
--network container:<sidecar>), so the rules below see every packet Android
sends. Started as root: it installs the rules, then drops to uid 65534 (no
Android uid uses it) and relays:

  * every outgoing TCP connection -> HTTP CONNECT <original ip:port> through the
    upstream proxy (credentials from /run/redro/proxy.url, never on a command line);
  * every UDP DNS query -> DNS-over-HTTPS at 1.1.1.1, itself through the proxy, so
    names resolve from the proxy's side and no lookup leaves from the host;
  * STUN binding requests (WebRTC's "what is my public address") are answered here
    with the proxy's egress address. An HTTP proxy carries no UDP, so the request
    cannot reach a real STUN server; unanswered, a page's WebRTC probe finds no
    public address at all, which a phone behind a normal network never shows;
  * anything else Android sends (QUIC, other UDP, ICMP, IPv6) is rejected, so apps
    fall back to TCP and nothing reaches the network from the host's address.

Only the relay's own uid bypasses the rules (its connections to the proxy).
"""
import asyncio
import base64
import os
import random
import socket
import ssl
import struct
import subprocess
import sys
import time
import urllib.parse

UID = 65534
TCP_PORT = 12345
DNS_PORT = 5353
STUN_PORT = 5354
STUN_PORTS = (3478, 19302)          # the standard port and Google's public servers
STUN_COOKIE = 0x2112A442
EGRESS_CACHE_S = 120
SO_ORIGINAL_DST = 80
DOH_IP, DOH_HOST = "1.1.1.1", "cloudflare-dns.com"
DNS_CACHE_S = 60
DOH_POOL = 4


def log(*a):
    print(*a, flush=True)


# Only netfilter modules the host already has loaded can be used: a container's
# network namespace cannot make the kernel autoload one. On a stock Fedora host with
# Docker that rules out xt_owner, xt_mark, REDIRECT and REJECT (iptables or nft), so:
# native nft (meta skuid, meta mark, ct state) marks the relay's own packets and is
# the filter that admits them, and iptables-nft's DNAT (xt_nat, loaded by Docker)
# redirects everything else. The NAT rules cannot see that mark, so the relay's
# sockets use source ports above the kernel's ephemeral range (32768-60999), which
# NAT passes through; anything else using those ports still lacks the mark and is
# dropped by the filter. The mark is one high bit, clear of Android's netd fwmark
# fields (netId and flags, bits 0-21).
MARK = 0x40000000
OWN_PORTS = (61000, 64999)
NFT = f"""
table ip redro {{
    chain tag {{
        type route hook output priority -150;
        meta skuid {UID} meta mark set meta mark | {MARK:#x}
    }}
    chain guard {{
        type filter hook output priority 0;
        oifname "lo" accept
        ip daddr 127.0.0.0/8 accept
        meta mark & {MARK:#x} == {MARK:#x} accept
        ct state established,related accept
        drop
    }}
}}
table ip6 redro {{
    chain guard {{
        type filter hook output priority 0;
        oifname "lo" accept
        drop
    }}
}}
"""


def rules():
    subprocess.run(["nft", "-f", "-"], input=NFT.encode(), check=True)
    to = lambda port: ["-j", "DNAT", "--to-destination", f"127.0.0.1:{port}"]
    nat = [
        ["-N", "REDRO"],
        ["-A", "OUTPUT", "-j", "REDRO"],
        ["-A", "REDRO", "-p", "tcp", "--sport", "%d:%d" % OWN_PORTS, "-j", "RETURN"],
        ["-A", "REDRO", "-p", "udp", "--sport", "%d:%d" % OWN_PORTS, "-j", "RETURN"],
        ["-A", "REDRO", "-d", "127.0.0.0/8", "-j", "RETURN"],
        ["-A", "REDRO", "-p", "udp", "--dport", "53", *to(DNS_PORT)],
        ["-A", "REDRO", "-p", "tcp", *to(TCP_PORT)],
        *(["-A", "REDRO", "-p", "udp", "--dport", str(port), *to(STUN_PORT)] for port in STUN_PORTS),
        # other UDP (QUIC, STUN, ...) to a closed local port: an immediate ICMP
        # unreachable, so apps fall back to TCP at once instead of timing out
        ["-A", "REDRO", "-p", "udp", *to(9)],
    ]
    for r in nat:
        subprocess.run(["iptables", "-w", "-t", "nat", *r], check=True)


def own_socket(kind, dest, timeout=20):
    """A socket from the relay's own port range, connected to dest (blocking connect)."""
    for _ in range(64):
        s = socket.socket(socket.AF_INET, kind)
        try:
            s.bind(("0.0.0.0", random.randint(*OWN_PORTS)))
        except OSError:
            s.close()
            continue
        s.settimeout(timeout)
        try:
            s.connect(dest)
        except OSError:
            s.close()
            raise
        s.setblocking(False)
        return s
    raise OSError("no free port in the relay's range")


def nameservers():
    out = []
    for line in open("/etc/resolv.conf"):
        f = line.split()
        if len(f) >= 2 and f[0] == "nameserver" and ":" not in f[1]:
            out.append(f[1])
    return out or ["8.8.8.8"]


def resolve_a(name):
    """A records for the proxy's own host name: plain UDP DNS from the relay's port
    range (getaddrinfo would pick an ephemeral port and be redirected to ourselves)."""
    qid = random.randint(0, 0xFFFF)
    q = struct.pack("!HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    q += b"".join(bytes([len(p)]) + p.encode() for p in name.rstrip(".").split(".")) + b"\0"
    q += struct.pack("!HH", 1, 1)
    for ns in nameservers():
        try:
            s = own_socket(socket.SOCK_DGRAM, (ns, 53), timeout=3)
            s.setblocking(True)
            s.settimeout(3)
            s.send(q)
            resp = s.recv(2048)
            s.close()
        except OSError:
            continue
        if struct.unpack("!H", resp[:2])[0] != qid:
            continue
        an = struct.unpack("!H", resp[6:8])[0]
        i = len(q)
        addrs = []
        for _ in range(an):
            while True:                      # skip the (possibly compressed) name
                if resp[i] >= 0xC0:
                    i += 2
                    break
                if resp[i] == 0:
                    i += 1
                    break
                i += resp[i] + 1
            rtype, _, _, rdlen = struct.unpack("!HHIH", resp[i:i + 10])
            i += 10
            if rtype == 1 and rdlen == 4:
                addrs.append(socket.inet_ntoa(resp[i:i + 4]))
            i += rdlen
        if addrs:
            return addrs
    raise OSError(f"cannot resolve {name}")


class Upstream:
    def __init__(self, url):
        u = urllib.parse.urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            sys.exit(f"proxy must be http(s)://[user:pass@]host:port, got scheme {u.scheme!r}")
        self.host, self.port = u.hostname, u.port or (443 if u.scheme == "https" else 8080)
        self.tls = ssl.create_default_context() if u.scheme == "https" else None
        self.auth = None
        if u.username is not None:
            cred = f"{urllib.parse.unquote(u.username)}:{urllib.parse.unquote(u.password or '')}"
            self.auth = base64.b64encode(cred.encode()).decode()
        self.addr, self.addr_t = None, 0.0

    async def _resolve(self):
        if self.addr is None or time.monotonic() - self.addr_t > 300:
            try:
                socket.inet_aton(self.host)
                addrs = [self.host]
            except OSError:
                addrs = await asyncio.to_thread(resolve_a, self.host)
            self.addr, self.addr_t = random.choice(addrs), time.monotonic()
        return self.addr

    async def connect(self, ip, port):
        """A stream to ip:port tunnelled through the proxy."""
        addr = await self._resolve()
        try:
            sock = await asyncio.to_thread(own_socket, socket.SOCK_STREAM, (addr, self.port))
            r, w = await asyncio.wait_for(asyncio.open_connection(
                sock=sock, ssl=self.tls, server_hostname=self.host if self.tls else None), 20)
        except OSError:
            self.addr = None
            raise
        req = f"CONNECT {ip}:{port} HTTP/1.1\r\nHost: {ip}:{port}\r\n"
        if self.auth:
            req += f"Proxy-Authorization: Basic {self.auth}\r\n"
        w.write((req + "\r\n").encode())
        head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 30)
        status = head.split(b"\r\n", 1)[0]
        if b" 200" not in status:
            w.close()
            raise ConnectionError(f"CONNECT {ip}:{port}: {status.decode(errors='replace')}")
        return r, w


async def pipe(r, w):
    try:
        while True:
            data = await r.read(65536)
            if not data:
                break
            w.write(data)
            await w.drain()
    except (OSError, asyncio.IncompleteReadError):
        pass
    finally:
        try:
            if w.can_write_eof():
                w.write_eof()
        except OSError:
            pass


async def handle_tcp(up, cr, cw):
    sock = cw.get_extra_info("socket")
    try:
        raw = sock.getsockopt(socket.SOL_IP, SO_ORIGINAL_DST, 16)
        port, packed = struct.unpack("!2xH4s8x", raw)
        ip = socket.inet_ntoa(packed)
        if ip.startswith("127.") and port == TCP_PORT:
            raise ConnectionError("direct connection to the relay")
        ur, uw = await up.connect(ip, port)
    except Exception as e:
        log(f"tcp: {e}")
        cw.close()
        return
    await asyncio.gather(pipe(cr, uw), pipe(ur, cw))
    for w in (cw, uw):
        w.close()


class DoH:
    """DNS-over-HTTPS (RFC 8484 POST) through the proxy, on a few kept-alive tunnels."""

    def __init__(self, up):
        self.up = up
        self.idle = []
        self.cache = {}
        self.tls = ssl.create_default_context()

    async def _conn(self):
        while self.idle:
            r, w = self.idle.pop()
            if not w.is_closing():
                return r, w
        r, w = await self.up.connect(DOH_IP, 443)
        await w.start_tls(self.tls, server_hostname=DOH_HOST)   # TLS with the DoH server, inside the tunnel
        return r, w

    async def query(self, q):
        key = q[2:]
        hit = self.cache.get(key)
        if hit and hit[0] > time.monotonic():
            return q[:2] + hit[1][2:]
        for attempt in range(2):
            r, w = await self._conn()
            try:
                w.write((f"POST /dns-query HTTP/1.1\r\nHost: {DOH_HOST}\r\n"
                         f"Content-Type: application/dns-message\r\nAccept: application/dns-message\r\n"
                         f"Content-Length: {len(q)}\r\n\r\n").encode() + q)
                head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 15)
                lines = head.decode(errors="replace").split("\r\n")
                if " 200" not in lines[0]:
                    raise ConnectionError(lines[0])
                length = next(int(l.split(":", 1)[1]) for l in lines if l.lower().startswith("content-length:"))
                body = await asyncio.wait_for(r.readexactly(length), 15)
                if len(self.idle) < DOH_POOL:
                    self.idle.append((r, w))
                else:
                    w.close()
                if len(self.cache) > 4096:
                    self.cache.clear()
                self.cache[key] = (time.monotonic() + DNS_CACHE_S, body)
                return q[:2] + body[2:]
            except Exception as e:
                w.close()
                if attempt:
                    raise
                log(f"doh retry: {e}")


class DnsServer(asyncio.DatagramProtocol):
    def __init__(self, doh):
        self.doh = doh

    def connection_made(self, transport):
        self.t = transport

    def datagram_received(self, data, addr):
        asyncio.ensure_future(self._answer(data, addr))

    async def _answer(self, data, addr):
        if len(data) < 12:
            return
        try:
            self.t.sendto(await self.doh.query(data), addr)
        except Exception as e:
            log(f"dns: {e}")
            # SERVFAIL, so the resolver retries rather than waiting out its timeout
            self.t.sendto(data[:2] + bytes([0x81, 0x82]) + data[4:12], addr)


class Egress:
    """The address sites see: asked of ipinfo.io through the proxy, cached briefly."""

    def __init__(self, up):
        self.up = up
        self.ip, self.at = None, 0.0
        self.pending = None

    async def _fetch(self):
        r, w = await self.up.connect("ipinfo.io", 80)       # the proxy resolves the name
        try:
            w.write(b"GET /ip HTTP/1.1\r\nHost: ipinfo.io\r\nUser-Agent: curl/8\r\nConnection: close\r\n\r\n")
            data = await asyncio.wait_for(r.read(4096), 15)
        finally:
            w.close()
        ip = data.split(b"\r\n\r\n", 1)[-1].strip().decode(errors="replace")
        socket.inet_aton(ip)                                # raises on anything else
        self.ip, self.at = ip, time.monotonic()

    async def address(self):
        if self.ip is None or time.monotonic() - self.at > EGRESS_CACHE_S:
            if self.pending is None or self.pending.done():
                self.pending = asyncio.ensure_future(self._fetch())
            try:
                await asyncio.shield(self.pending)
            except Exception as e:
                log(f"egress: {e}")
        return self.ip


class StunServer(asyncio.DatagramProtocol):
    """Answer RFC 8489 binding requests with the egress address."""

    def __init__(self, egress):
        self.egress = egress

    def connection_made(self, transport):
        self.t = transport

    def datagram_received(self, data, addr):
        if len(data) < 20 or data[0] & 0xC0:
            return
        kind, _length, cookie = struct.unpack("!HHI", data[:8])
        if kind == 0x0001 and cookie == STUN_COOKIE:
            asyncio.ensure_future(self._answer(data[8:20], addr))

    async def _answer(self, transaction, addr):
        ip = await self.egress.address()
        if ip is None:
            return
        port = addr[1] ^ (STUN_COOKIE >> 16)
        packed = struct.unpack("!I", socket.inet_aton(ip))[0] ^ STUN_COOKIE
        attr = struct.pack("!HHBBHI", 0x0020, 8, 0, 0x01, port, packed)      # XOR-MAPPED-ADDRESS
        self.t.sendto(struct.pack("!HHI", 0x0101, len(attr), STUN_COOKIE) + transaction + attr, addr)


async def main():
    url = open("/run/redro/proxy.url").read().strip()
    up = Upstream(url)
    rules()
    loop = asyncio.get_running_loop()
    tcp = await asyncio.start_server(lambda r, w: handle_tcp(up, r, w), "0.0.0.0", TCP_PORT,
                                     reuse_address=True, backlog=512)
    await loop.create_datagram_endpoint(lambda: DnsServer(DoH(up)), local_addr=("127.0.0.1", DNS_PORT))
    await loop.create_datagram_endpoint(lambda: StunServer(Egress(up)), local_addr=("127.0.0.1", STUN_PORT))
    os.setgroups([])
    os.setgid(UID)
    os.setuid(UID)
    log(f"ready: tcp -> CONNECT via {up.host}:{up.port}, dns -> DoH {DOH_IP} via proxy, "
        f"stun -> egress address")
    async with tcp:
        await tcp.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
