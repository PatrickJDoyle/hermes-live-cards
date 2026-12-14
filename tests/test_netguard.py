#!/usr/bin/env python3
"""The outbound fetch guard (cardhub/netguard.py) and the two apps that fetch links from outside: the Today card's
calendar feed and Price watch's shop pages. Redirects into the machine or its network, cloud metadata addresses,
odd spellings of 127.0.0.1 and DNS rebinding are all refused, and nothing is dialled that wasn't vetted.

A pretend internet, in-process: DNS is a table (Net.dns) and every outgoing connect is intercepted (Net.dialled).
A connect to a "public" address in Net.routes lands on a stub on 127.0.0.1, a connect to 127.0.0.1 goes through
(that is the attack succeeding), anything else is refused before a packet leaves. No real lookup, no real network.

  python3 -m unittest tests.test_netguard -v
"""
import asyncio, contextlib, socket, sys, unittest
from pathlib import Path
from unittest import mock
from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parent))
from inproc import load  # noqa: E402

hub, _ = load()
import netguard  # noqa: E402
from apps import prices, today  # noqa: E402

PUBLIC, PUBLIC2 = "1.1.1.1", "9.9.9.9"       # stand-ins for "some public address": never really dialled (see Net)
CAL = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:1\r\nDTSTART:20200101T120000\r\nSUMMARY:Internal\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
PAGE = ('<html><head><title>Shop</title><script type="application/ld+json">{"@type": "Product", "name": "Standing desk", '
        '"offers": {"@type": "Offer", "price": 400, "priceCurrency": "EUR"}}</script></head></html>')
LOOPBACK = ("127.0.0.1", "::1", "::ffff:127.0.0.1")


class Net:
    """The pretend internet. dns: {name: [answer, answer, ...]}, each answer a list of addresses; the last answer
    repeats. routes: {(address, port): local port}. Records .asked (names looked up) and .dialled (address, port)."""

    def __init__(self, dns=None, routes=None):
        self.dns, self.routes, self.asked, self.dialled = dict(dns or {}), dict(routes or {}), [], []

    async def _getaddrinfo(self, host, port, *, family=0, type=0, proto=0, flags=0):
        host = host.decode() if isinstance(host, bytes) else host
        try:        # a number, in any spelling the C library takes: parsed, not looked up
            return socket.getaddrinfo(host, port, family, type, proto, flags | socket.AI_NUMERICHOST)
        except socket.gaierror:
            if flags & socket.AI_NUMERICHOST or host.lower() not in self.dns:
                raise
        self.asked.append(host.lower())
        answers = self.dns[host.lower()]
        addrs = answers.pop(0) if len(answers) > 1 else answers[0]
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (a, port, 0, 0)) if ":" in a else (socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port))
                for a in addrs]

    def __enter__(self):
        real, net = socket.socket.connect, self

        def connect(sock, address):
            net.dialled.append(address[:2])
            if address[:2] in net.routes:
                return real(sock, ("127.0.0.1", net.routes[address[:2]]))
            if address[0] in LOOPBACK:
                return real(sock, address)
            raise ConnectionRefusedError("the pretend internet has nothing there")
        self._patches = [mock.patch.object(asyncio.base_events.BaseEventLoop, "getaddrinfo", lambda loop, *a, **kw: net._getaddrinfo(*a, **kw)),
                         mock.patch.object(socket.socket, "connect", connect)]
        for p in self._patches:
            p.start()
        hub._HTTP = None        # the hub's shared session belongs to whichever loop made it: a fresh one per test
        return self

    def __exit__(self, *exc):
        for p in self._patches:
            p.stop()


@contextlib.asynccontextmanager
async def site(handler):
    """A stub web server on 127.0.0.1 in the running loop. handler(request) -> web.Response. Yields (port, calls):
    calls is every request it received, as "Host header + path"."""
    calls = []

    async def handle(req):
        calls.append(req.headers.get("Host", "") + req.path)
        return handler(req)
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handle)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    s = web.TCPSite(runner, "127.0.0.1", 0)
    await s.start()
    try:
        yield runner.addresses[0][1], calls
    finally:
        await runner.cleanup()


def redirect(to):
    return lambda req: web.Response(status=302, headers={"Location": to(req) if callable(to) else to})


def config(**apps):
    """config.json as the hub loaded it, with these app sections."""
    return mock.patch.dict(hub.CFG, apps)


class TestAddresses(unittest.TestCase):
    def test_only_public_addresses_pass(self):
        for a in ("127.0.0.1", "127.8.8.8", "10.0.0.5", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1", "100.127.255.254",
                  "0.0.0.0", "224.0.0.1", "239.255.255.250", "240.0.0.1", "255.255.255.255", "192.0.2.10", "198.18.0.1",
                  "::", "::1", "fe80::1", "fe80::1%eth0", "fc00::1", "fd00:ec2::254", "fd12:3456::1", "ff02::1", "2001:db8::1",
                  "::ffff:127.0.0.1", "::ffff:7f00:1", "::ffff:169.254.169.254", "::ffff:10.0.0.5", "::ffff:100.64.0.1",      # IPv4-mapped
                  "::7f00:1", "64:ff9b::7f00:1", "64:ff9b::a9fe:a9fe", "64:ff9b:1::1", "2002:7f00:1::1", "2002:a00:5::1",      # compatible, NAT64, 6to4
                  "2001:0:4136:e378:8000:63bf:f5ff:fffa",                                                                      # Teredo around 10.0.0.5
                  "not-an-address", ""):
            self.assertFalse(netguard.is_public(a), a)
        for a in ("1.1.1.1", "9.9.9.9", "100.63.255.255", "100.128.0.1", "2606:4700:4700::1111", "::ffff:1.1.1.1", "64:ff9b::101:101"):
            self.assertTrue(netguard.is_public(a), a)

    def test_numeric_hosts_are_judged_by_the_address_they_mean_and_schemes_are_fenced(self):
        async def go():
            for host in ("2130706433", "0x7f000001", "0x7f.1", "0177.0.0.1", "017700000001", "127.1", "0", "[::ffff:127.0.0.1]", "[::ffff:7f00:1]",
                         "[::1]", "[0:0:0:0:0:0:0:1]", "2852039166", "0xa9fea9fe", "[fd00:ec2::254]", "[::ffff:a9fe:a9fe]", "internal.example", "localhost"):
                with self.assertRaises(netguard.Refused, msg=host) as r:
                    await netguard.vet(f"http://{host}/x")
                self.assertEqual(r.exception.code, "private", host)
            # with the override the odd spelling is still pinned to the plain address before aiohttp sees it
            u, host, addrs = await netguard.vet("http://0x7f.1:8080/x", allow_private=True)
            self.assertEqual((str(u), host, addrs), ("http://127.0.0.1:8080/x", "127.0.0.1", ["127.0.0.1"]))
            for url, code in (("ftp://shop.example/x", "scheme"), ("file:///etc/passwd", "scheme"), ("gopher://127.0.0.1/", "scheme"),
                              ("http:///x", "url"), ("shop.example/x", "scheme"), ("http://nowhere.example/", "dns"), ("http://[::1/", "url")):
                with self.assertRaises(netguard.Refused, msg=url) as r:
                    await netguard.vet(url)
                self.assertEqual(r.exception.code, code, url)
            # every address a name resolves to must be public: one private answer among public ones refuses it
            with self.assertRaises(netguard.Refused):
                await netguard.vet("http://mixed.example/")
            self.assertEqual((await netguard.vet("http://shop.example/"))[2], [PUBLIC, "2606:4700:4700::1111"])
        with Net({"internal.example": [["10.0.0.5"]], "localhost": [["127.0.0.1"]], "mixed.example": [[PUBLIC, "10.0.0.5"]],
                  "shop.example": [[PUBLIC, "2606:4700:4700::1111"]]}) as net:
            asyncio.run(go())
        self.assertEqual(net.dialled, [], "vetting never connects")

    def test_the_override_is_config_json_only(self):
        self.assertFalse(netguard.override({}, "prices"))
        self.assertFalse(netguard.override({"prices": {"allow_private": "true"}}, "prices"), "only a JSON true")
        self.assertFalse(netguard.override({"prices": True}, "prices"))
        self.assertTrue(netguard.override({"prices": {"allow_private": True}}, "prices"))

        async def go():
            async with site(lambda req: web.Response(text=PAGE, content_type="text/html")) as (port, calls):
                # what guided setup (the agent's setup API) saves is overlaid on hub.conf(): it must not reach the guard
                with mock.patch.dict(hub._SETUP, {"prices": {"allow_private": True}, "today": {"allow_private": True}}):
                    self.assertTrue(hub.conf("prices").get("allow_private"))
                    self.assertEqual(await prices.fetch_page(f"http://127.0.0.1:{port}/desk"), (None, prices.WHY["private"]))
                    self.assertEqual(await prices._refuse(f"http://127.0.0.1:{port}/desk"), prices.WHY["private"])
                self.assertEqual(calls, [])
        with Net() as net:
            asyncio.run(go())
        self.assertEqual(net.dialled, [])


class TestCalendarFeed(unittest.TestCase):
    """today._fetch_feed(): a feed link on a public site that redirects inward."""

    def fetch(self, location, dns=None, cfg=None):
        """Fetch http://calendar.example/feed.ics, which answers 302 -> location(inside port). Returns
        (feed text or the error, requests the public site got, requests the inside service got, the Net)."""
        async def go():
            async with site(lambda req: web.Response(text=CAL, content_type="text/calendar")) as (inside, got_inside):
                async with site(redirect(location(inside) if callable(location) else location)) as (pub, got_pub):
                    net.routes[(PUBLIC, pub)] = pub
                    net.routes[("169.254.169.254", 80)] = inside        # if anything dials the metadata address, it answers
                    link = f"http://calendar.example:{pub}/feed-SECRETTOKEN.ics"
                    with mock.patch.object(hub, "get_secret", mock.AsyncMock(return_value={"identifier": "", "password": link})):
                        try:
                            out = await today._fetch_feed()
                        except RuntimeError as e:
                            out = e
                    return out, got_pub, got_inside
        with Net({"calendar.example": [[PUBLIC]], **(dns or {})}) as net, config(today={"allow_http_feed": True} if cfg is None else cfg):
            return (*asyncio.run(go()), net)

    def refused(self, location, why="private network", dns=None):
        out, got_pub, got_inside, net = self.fetch(location, dns)
        self.assertIsInstance(out, RuntimeError, f"{location}: the feed was read from the inside service")
        self.assertIn(why, str(out)); self.assertNotIn("SECRETTOKEN", str(out)); self.assertNotIn("calendar.example", str(out))
        self.assertEqual(len(got_pub), 1, "the public link itself was fetched")
        self.assertEqual(got_inside, [], "the inside service must never see a request")
        self.assertEqual([a for a, _ in net.dialled], [PUBLIC], "only the vetted public address was ever dialled")

    def test_a_redirect_to_loopback_is_refused(self):
        self.refused(lambda port: f"http://127.0.0.1:{port}/admin")
        self.refused(lambda port: f"http://localhost:{port}/admin", dns={"localhost": [["127.0.0.1"]]})

    def test_a_redirect_to_cloud_metadata_is_refused(self):
        self.refused("http://169.254.169.254/latest/meta-data/iam/security-credentials/")
        self.refused("http://[fd00:ec2::254]/latest/meta-data/")
        self.refused("http://[::ffff:169.254.169.254]/latest/meta-data/")
        self.refused("http://2852039166/latest/meta-data/")       # 169.254.169.254 as one decimal number

    def test_a_redirect_to_an_odd_spelling_of_loopback_is_refused(self):
        for host in ("2130706433", "0x7f000001", "0x7f.1", "017700000001", "127.1", "[::ffff:127.0.0.1]", "[::ffff:7f00:1]", "[::1]"):
            with self.subTest(host=host):
                self.refused(lambda port: f"http://{host}:{port}/admin")

    def test_a_redirect_to_a_private_name_or_another_scheme_is_refused(self):
        self.refused(lambda port: f"http://intranet.example:{port}/", dns={"intranet.example": [["192.168.1.10"]]})
        self.refused("file:///etc/passwd", why="isn't https://")
        self.refused("ftp://files.example/feed.ics", why="isn't https://")
        # without allow_http_feed the scheme fence is https only, at every hop: the plain http link is never fetched
        out, got_pub, got_inside, net = self.fetch("https://calendar.example/feed.ics", cfg={})
        self.assertIn("https://", str(out)); self.assertEqual((got_pub, got_inside, net.dialled), ([], [], []))

    def test_redirects_stop_after_a_few_hops(self):
        async def go():
            async with site(redirect(lambda req: f"/hop{len(calls)}")) as (pub, calls):
                net.routes[(PUBLIC, pub)] = pub
                with mock.patch.object(hub, "get_secret", mock.AsyncMock(return_value={"password": f"http://calendar.example:{pub}/feed.ics"})):
                    with self.assertRaises(RuntimeError) as r:
                        await today._fetch_feed()
                self.assertIn("too many times", str(r.exception)); self.assertEqual(len(calls), netguard.HOPS + 1)
        with Net({"calendar.example": [[PUBLIC]]}) as net, config(today={"allow_http_feed": True}):
            asyncio.run(go())

    def test_a_public_feed_and_a_public_redirect_still_work(self):
        async def go():
            async with site(lambda req: web.Response(text=CAL, content_type="text/calendar")) as (feed, got_feed):
                async with site(redirect(lambda req: f"http://feeds.example:{feed}/moved.ics")) as (pub, got_pub):
                    net.routes[(PUBLIC, pub)] = pub; net.routes[(PUBLIC2, feed)] = feed
                    with mock.patch.object(hub, "get_secret", mock.AsyncMock(return_value={"password": f"http://calendar.example:{pub}/feed.ics"})), \
                            config(today={"allow_http_feed": True}):
                        self.assertEqual(await today._fetch_feed(), CAL)
                    # the connection goes to the vetted address, the request still names the host
                    self.assertEqual(got_pub, [f"calendar.example:{pub}/feed.ics"]); self.assertEqual(got_feed, [f"feeds.example:{feed}/moved.ics"])
                    self.assertEqual(net.dialled[-2:], [(PUBLIC, pub), (PUBLIC2, feed)])
                    # the explicit override: a feed on this machine, as the other tests' stubs are
                    with mock.patch.object(hub, "get_secret", mock.AsyncMock(return_value={"password": f"http://127.0.0.1:{feed}/local.ics"})), \
                            config(today={"allow_http_feed": True, "allow_private": True}):
                        self.assertEqual(await today._fetch_feed(), CAL)
        with Net({"calendar.example": [[PUBLIC]], "feeds.example": [[PUBLIC2]]}) as net:
            asyncio.run(go())

    def test_a_feed_bigger_than_one_network_read_arrives_whole(self):
        big = CAL.replace("END:VCALENDAR", "".join(f"BEGIN:VEVENT\r\nUID:x{i}\r\nDTSTART:20200101T120000\r\nSUMMARY:{'x' * 900}\r\nEND:VEVENT\r\n"
                                                    for i in range(600)) + "END:VCALENDAR")

        async def go():
            async with site(lambda req: web.Response(text=big, content_type="text/calendar")) as (feed, _):
                with mock.patch.object(hub, "get_secret", mock.AsyncMock(return_value={"password": f"http://127.0.0.1:{feed}/big.ics"})):
                    self.assertEqual(len(await today._fetch_feed()), len(big))
        with Net(), config(today={"allow_http_feed": True, "allow_private": True}):
            asyncio.run(go())


class TestShopPages(unittest.TestCase):
    """prices.fetch_page(): DNS rebinding and redirects."""

    def test_dns_rebinding_never_reaches_loopback(self):
        """rebind.example answers with a public address when it is checked and 127.0.0.1 on every later lookup."""
        async def go():
            async with site(lambda req: web.Response(text=PAGE, content_type="text/html")) as (inside, got_inside):
                page, why = await prices.fetch_page(f"http://rebind.example:{inside}/desk")
                self.assertIsNone(page, "the page came from the service on 127.0.0.1")
                self.assertIn("Couldn't reach", why)
                self.assertEqual(got_inside, [], "the service on 127.0.0.1 must never see a request")
                self.assertEqual(net.dialled, [(PUBLIC, inside)], "the connection goes to the address that was checked, nowhere else")
                self.assertEqual(net.asked, ["rebind.example"], "the name is looked up once: there is no second answer to swap in")
        with Net({"rebind.example": [[PUBLIC], ["127.0.0.1"]]}) as net:
            asyncio.run(go())

    def test_dns_rebinding_on_a_redirect_hop_never_reaches_loopback(self):
        async def go():
            async with site(lambda req: web.Response(text=PAGE, content_type="text/html")) as (inside, got_inside):
                async with site(redirect(f"http://rebind.example:{inside}/desk")) as (pub, got_pub):
                    net.routes[(PUBLIC, pub)] = pub
                    page, why = await prices.fetch_page(f"http://shop.example:{pub}/go")
                    self.assertIsNone(page, "the page came from the service on 127.0.0.1")
                    self.assertEqual((len(got_pub), got_inside), (1, []))
                    self.assertEqual(net.dialled, [(PUBLIC, pub), (PUBLIC2, inside)])
                    self.assertEqual(net.asked, ["shop.example", "rebind.example"])
        with Net({"shop.example": [[PUBLIC]], "rebind.example": [[PUBLIC2], ["127.0.0.1"]]}) as net:
            asyncio.run(go())

    def test_redirects_inward_and_odd_hosts_are_refused(self):
        async def go():
            async with site(lambda req: web.Response(text=PAGE, content_type="text/html")) as (inside, got_inside):
                async with site(redirect(lambda req: req.query["to"])) as (pub, got_pub):
                    net.routes[(PUBLIC, pub)] = pub
                    net.routes[("169.254.169.254", 80)] = inside
                    inward = [f"http://{h}:{inside}/desk" for h in ("127.0.0.1", "localhost", "2130706433", "0x7f.1", "017700000001", "127.1",
                                                                     "[::ffff:127.0.0.1]", "[::ffff:7f00:1]", "[::1]", "intranet.example")]
                    inward += ["http://169.254.169.254/latest/meta-data/", "http://[fd00:ec2::254]/latest/", "http://[::ffff:a9fe:a9fe]/latest/"]
                    for to in inward:
                        self.assertEqual(await prices.fetch_page(to), (None, prices.WHY["private"]), to)       # asked for directly
                        self.assertEqual(await prices.fetch_page(f"http://shop.example:{pub}/go?to={to}"), (None, prices.WHY["private"]), to)   # or by redirect
                    self.assertEqual(await prices.fetch_page(f"http://shop.example:{pub}/go?to=file:///etc/passwd"), (None, prices.WHY["scheme"]))
                    self.assertEqual(got_inside, [], "the inside service must never see a request")
                    self.assertEqual(len(got_pub), len(inward) + 1)
                    self.assertEqual({a for a, _ in net.dialled}, {PUBLIC})
        with Net({"shop.example": [[PUBLIC]], "localhost": [["127.0.0.1"]], "intranet.example": [["10.0.0.5"]]}) as net:
            asyncio.run(go())

    def test_a_public_shop_still_works_and_so_does_a_local_one_under_the_override(self):
        async def go():
            async with site(lambda req: web.Response(text=PAGE, content_type="text/html")) as (shop, got):
                async with site(redirect(lambda req: f"http://shop.example:{shop}/desk")) as (short, _):
                    net.routes[(PUBLIC, shop)] = shop; net.routes[(PUBLIC2, short)] = short
                    self.assertEqual(await prices.fetch_page(f"http://shop.example:{shop}/desk"), (PAGE, None))
                    self.assertEqual(await prices.fetch_page(f"http://link.example:{short}/abc"), (PAGE, None), "a public redirect is followed")
                    self.assertEqual(got, [f"shop.example:{shop}/desk"] * 2, "connected by address, asked for by name")
                    self.assertIsNone(await prices._refuse(f"http://shop.example:{shop}/desk"))
                    self.assertEqual((await prices.fetch_page(f"http://127.0.0.1:{shop}/desk"))[1], prices.WHY["private"])
                    with config(prices={"allow_private": True}):      # config.json's explicit switch, as the stub-shop tests use
                        self.assertEqual(await prices.fetch_page(f"http://127.0.0.1:{shop}/desk"), (PAGE, None))
                        self.assertEqual(await prices.fetch_page(f"http://localhost:{shop}/desk"), (PAGE, None))
                        self.assertEqual(await prices.fetch_page(f"http://2130706433:{shop}/desk"), (PAGE, None))
                    self.assertEqual(len(got), 5)
        with Net({"shop.example": [[PUBLIC]], "link.example": [[PUBLIC2]], "localhost": [["127.0.0.1"]]}) as net:
            asyncio.run(go())


if __name__ == "__main__":
    unittest.main(verbosity=2)
