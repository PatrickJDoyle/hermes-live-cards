"""Outbound fetch guard (SSRF): for URLs that come from outside (a pasted shop link, a calendar feed link).

    async with netguard.fetch(url, allow_private=netguard.override(hub.CFG, "prices")) as r: ...

Every hop, the first URL and each redirect alike:
  - is parsed once (yarl, the parser aiohttp itself uses, so the guard and the request can't disagree on the host)
  - must use an allowed scheme
  - has its host resolved ONCE, off the event loop; every address it resolves to must be public
  - is then connected to through a resolver that hands aiohttp only those vetted addresses. The name is never
    looked up a second time, so a DNS answer that changes between the check and the connect (rebinding) has
    nothing to change. Host header, SNI and certificate checks still use the hostname.
Numeric hosts in any spelling getaddrinfo accepts (2130706433, 0x7f.1, 0177.0.0.1, 127.1) are rewritten to the
canonical address they mean before the check, so the address checked is the address dialled.

Not public: loopback, private, link-local (incl. the cloud metadata addresses 169.254.169.254 and fd00:ec2::254),
CGNAT, unique-local, multicast, unspecified, reserved and documentation ranges, and any IPv6 form that carries one
of those inside it (IPv4-mapped, IPv4-compatible, NAT64, 6to4, Teredo).

The only way around the address check is allow_private=True, which callers take from config.json alone
(override()): never from a card, a setting or guided setup. It exists for tests against 127.0.0.1 stubs and for
someone who really does watch a page on their own network.
"""
import asyncio, contextlib, ipaddress, socket
from aiohttp import ClientSession, ClientTimeout, TCPConnector
from aiohttp.abc import AbstractResolver
from yarl import URL

HOPS = 5
REDIRECTS = (301, 302, 303, 307, 308)
_NAT64 = ipaddress.ip_network("64:ff9b::/96")       # the well-known prefix: a plain translation of the IPv4 inside
_V4COMPAT = ipaddress.ip_network("::/96")


class Refused(Exception):
    """The guard said no. code: url | scheme | dns | private | redirects (callers word it for their own card)."""

    def __init__(self, code):
        super().__init__(code); self.code = code


def override(cfg, app):
    """config.json "<app>": {"allow_private": true}. Takes the raw config, not hub.conf(): that one is overlaid
    by what guided setup saved, and nothing the agent or a card can write may switch the guard off."""
    c = cfg.get(app)
    return isinstance(c, dict) and c.get("allow_private") is True


def is_public(addr):
    """True only for an address on the public internet. Anything unparseable is not public."""
    try:
        ip = addr if isinstance(addr, (ipaddress.IPv4Address, ipaddress.IPv6Address)) else ipaddress.ip_address(str(addr).split("%")[0])
    except ValueError:
        return False
    inner = []          # IPv4 addresses an IPv6 address carries inside it
    if ip.version == 6:
        low = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if ip.ipv4_mapped or ip in _NAT64:      # only another spelling of that IPv4 address: judged as it alone
            return is_public(ip.ipv4_mapped or low)
        inner = [a for a in (ip.sixtofour, *(ip.teredo or ()), low if ip in _V4COMPAT else None) if a is not None]
    # is_global is the IANA "globally reachable" table (so CGNAT, benchmarking, documentation are out too), but it
    # lets multicast through.
    if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified or ip.is_loopback or ip.is_link_local or ip.is_private:
        return False
    return all(is_public(a) for a in inner)     # 6to4 / Teredo / IPv4-compatible: a tunnel to the address inside


async def _lookup(host, port, flags=0):
    """Addresses for host, in resolver order, without duplicates. loop.getaddrinfo runs in the thread pool."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM, flags=flags)
    return list(dict.fromkeys(str(i[4][0]) for i in infos))


async def vet(url, allow_private=False, schemes=("http", "https")):
    """(URL to request, host name, vetted addresses) or raise Refused. One resolution: what is returned here is
    all the connection may use."""
    try:
        u = url if isinstance(url, URL) else URL(str(url))
        host, port = u.raw_host, u.port
    except (ValueError, TypeError):
        raise Refused("url")
    if u.scheme not in schemes:
        raise Refused("scheme")
    if not host or not port:
        raise Refused("url")
    try:        # a number in any spelling: no DNS involved. Pin the URL itself to the address it means.
        addrs = await _lookup(host, port, socket.AI_NUMERICHOST)
        u = u.with_host(addrs[0].split("%")[0])
    except (OSError, UnicodeError, ValueError, IndexError):
        try:
            addrs = await _lookup(host, port)
        except (OSError, UnicodeError):
            raise Refused("dns")
    if not addrs:
        raise Refused("dns")
    if not allow_private and not all(is_public(a) for a in addrs):      # one bad answer refuses the lot
        raise Refused("private")
    return u, u.raw_host, addrs


class _Pinned(AbstractResolver):
    """aiohttp's resolver for one fetch: answers only with the addresses vet() approved for the current hop."""

    def __init__(self):
        self.host, self.addrs = None, []

    def pin(self, host, addrs):
        self.host, self.addrs = (host or "").rstrip(".").lower(), list(addrs)

    async def resolve(self, host, port=0, family=socket.AF_INET):
        if (host or "").rstrip(".").lower() != self.host or not self.addrs:
            raise OSError(f"{host!r} was not vetted")
        return [{"hostname": host, "host": a, "port": port, "family": socket.AF_INET6 if ":" in a else socket.AF_INET,
                 "proto": 0, "flags": socket.AI_NUMERICHOST} for a in self.addrs]

    async def close(self):
        pass


@contextlib.asynccontextmanager
async def fetch(url, *, allow_private=False, schemes=("http", "https"), headers=None, timeout=15, hops=HOPS):
    """GET url, following up to `hops` redirects by hand, each one vetted and pinned like the first. Yields the
    final response (any status that isn't a followed redirect). Raises Refused, or aiohttp/asyncio errors.
    Its own short-lived session: no proxy from the environment (a proxy would do its own DNS) and no cookies
    shared with anything else the hub talks to."""
    pins = _Pinned()
    async with ClientSession(connector=TCPConnector(resolver=pins, use_dns_cache=False), timeout=ClientTimeout(total=timeout),
                             trust_env=False) as s:
        for _ in range(hops + 1):
            u, host, addrs = await vet(url, allow_private, schemes)
            pins.pin(host, addrs)
            async with s.get(u, headers=headers, allow_redirects=False) as r:
                if r.status in REDIRECTS and r.headers.get("Location"):
                    try:
                        url = u.join(URL(r.headers["Location"]))
                    except (ValueError, TypeError):
                        raise Refused("url")
                    continue
                yield r
                return
        raise Refused("redirects")


async def read(r, cap):
    """Up to cap bytes of the body (StreamReader.read(n) alone returns just the first chunk)."""
    buf = bytearray()
    async for chunk in r.content.iter_chunked(65536):
        buf += chunk
        if len(buf) >= cap:
            break
    return bytes(buf[:cap])
