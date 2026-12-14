#!/usr/bin/env python3
"""Price watch: reading prices from structured data, drop pushes, the SSRF guard, and the approval-gated Buy.
Shops are a StubSite on 127.0.0.1; nothing here reaches a real shop and nothing is ever bought."""
import json, sys, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Hub, StubHermes, StubSite, wait_for  # noqa: E402

LD = '<html><head><title>Shop</title><script type="application/ld+json">%s</script></head><body>x</body></html>'


class Shop:
    """Product pages whose prices the test can move."""

    def __init__(self):
        self.price = {"desk": 400.0, "lamp": "1.249,00", "chair": "89.50"}
        self.site = StubSite(self.handle)
        self.url = self.site.url

    def handle(self, method, path, query, body, headers):
        if path == "/desk":      # JSON-LD Product with an offer list
            return 200, LD % json.dumps({"@context": "https://schema.org", "@type": "Product", "name": "Standing desk",
                                         "offers": [{"@type": "Offer", "price": self.price["desk"], "priceCurrency": "EUR"}]})
        if path == "/graph":     # Product inside @graph, AggregateOffer with lowPrice as a string
            return 200, LD % json.dumps({"@graph": [{"@type": "WebPage", "name": "x"}, {"@type": ["Product"], "name": "Monitor arm",
                                         "offers": {"@type": "AggregateOffer", "lowPrice": "59.99", "priceCurrency": "usd"}}]})
        if path == "/lamp":      # meta tags, European number format
            return 200, ('<html><head><meta property="og:title" content="Desk lamp &amp; shade"><meta content="%s" property="product:price:amount">'
                         '<meta property="product:price:currency" content="EUR"></head></html>' % self.price["lamp"])
        if path == "/chair":     # itemprop text
            return 200, '<html><title>Chair</title><span itemprop="price">%s</span><meta itemprop="priceCurrency" content="GBP"></html>' % self.price["chair"]
        if path == "/none":
            return 200, "<html><title>Just a blog post</title><p>Costs about 12 or so</p></html>"
        if path == "/broken":
            return 500, "<html>oops</html>"
        return None


class TestParsing(unittest.TestCase):
    def test_numbers_and_structured_data(self):
        from inproc import load
        load()
        from apps import prices as P
        for raw, want in (("1,249.00", 1249.0), ("1.249,00", 1249.0), ("€ 1 249", 1249.0), ("89,5", 89.5), ("1,249", 1249.0),
                          (1249, 1249.0), ("12.50", 12.5), ("1.249.000", 1249000.0), ("free", None), (True, None), (None, None)):
            self.assertEqual(P.to_number(raw), want, raw)
        s = Shop()
        try:
            self.assertEqual(P.parse_price(s.handle("GET", "/desk", {}, None, {})[1]), (400.0, "EUR", "Standing desk"))
            self.assertEqual(P.parse_price(s.handle("GET", "/graph", {}, None, {})[1]), (59.99, "USD", "Monitor arm"))
            self.assertEqual(P.parse_price(s.handle("GET", "/lamp", {}, None, {})[1]), (1249.0, "EUR", "Desk lamp & shade"))
            self.assertEqual(P.parse_price(s.handle("GET", "/chair", {}, None, {})[1]), (89.5, "GBP", "Chair"))
            self.assertEqual(P.parse_price(s.handle("GET", "/none", {}, None, {})[1])[0], None, "a number is never guessed from prose")
            self.assertEqual(P.parse_price('<script type="application/ld+json">{not json</script>')[0], None)
        finally:
            s.site.close()


class TestPriceWatch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.shop = Shop()
        cls.api = StubHermes()
        cls.hub = Hub(api=cls.api, apps={"prices": True}, cfg={"prices": {"allow_private": True}})

    @classmethod
    def tearDownClass(cls):
        cls.hub.close(); cls.api.close(); cls.shop.site.close()

    def items(self):
        return {i["title"]: i for i in self.hub.poll("prices")["state"]["items"]}

    def pushes(self):
        return [c for c in self.hub.hermes_calls() if c.startswith("send -t push") and "🏷" in c]

    def test_1_watch_read_and_drop(self):
        h = self.hub
        self.assertIn("prices", h.anon("/health")[1]["apps"])
        self.assertEqual(h.admin("/x/prices/open", {})[0], 200)
        d = h.poll("prices")
        self.assertNotIn("setup", d, "with the API server configured nothing is missing")
        self.assertEqual(d["state"]["items"], [])
        st, t = h.act("prices", "add", {"url": self.shop.url + "/desk"})
        self.assertEqual(st, 200, t); self.assertIn("Standing desk", t); self.assertIn("400.00 EUR", t)
        self.assertEqual(h.act("prices", "add", {"url": self.shop.url + "/desk"})[1], "already watching that")
        self.assertEqual(h.act("prices", "add", {"url": self.shop.url + "/lamp", "target": "1,300"})[0], 200)
        self.assertEqual(h.act("prices", "add", {"url": self.shop.url + "/none"})[0], 200)
        self.assertEqual(h.act("prices", "add", {"url": self.shop.url + "/broken", "title": "Broken shop"})[0], 200)
        self.assertEqual(h.act("prices", "add", {"url": ""})[0], 400)
        self.assertEqual(h.act("prices", "add", {"url": self.shop.url + "/desk2", "target": "cheap"})[0], 400)
        it = self.items()
        self.assertEqual((it["Standing desk"]["price"], it["Standing desk"]["currency"], it["Standing desk"]["host"]), (400.0, "EUR", "127.0.0.1"))
        self.assertIsNone(it["Standing desk"]["drop"], "adding an item is quiet")
        self.assertEqual(it["Just a blog post"]["price"], None); self.assertEqual(it["Just a blog post"]["error"], "No price found on that page.")
        self.assertIn("500", it["Broken shop"]["error"])
        # already at or below its target when added: that one is news
        self.assertEqual(it["Desk lamp & shade"]["drop"]["why"], "target")
        self.assertTrue(wait_for(lambda: len(self.pushes()) == 1), self.pushes())
        self.assertIn("Desk lamp", self.pushes()[0]); self.assertIn("target", self.pushes()[0])
        # a small move is not news; a 10% drop is
        self.shop.price["desk"] = 392.0
        self.assertEqual(h.act("prices", "refresh")[0], 200)
        self.assertIsNone(self.items()["Standing desk"]["drop"]); self.assertEqual(self.items()["Standing desk"]["price"], 392.0)
        self.shop.price["desk"] = 350.0
        h.act("prices", "refresh")
        it = self.items()["Standing desk"]
        self.assertEqual((it["drop"]["why"], it["drop"]["from"], it["drop"]["to"], it["low"], it["prev"]), ("drop", 392.0, 350.0, 350.0, 392.0))
        self.assertEqual(it["spark"], [400.0, 392.0, 350.0])
        self.assertTrue(wait_for(lambda: len(self.pushes()) == 2), self.pushes())
        self.assertIn("Standing desk", self.pushes()[1]); self.assertIn("350.00 EUR", self.pushes()[1])
        self.assertTrue(any(s["id"] == "prices" for s in h.poll("today")["state"]["sections"]), "today's drops show on Today")
        h.act("prices", "refresh")
        self.assertEqual(len(self.pushes()), 2, "the same price again is not pushed again")
        self.assertEqual(h.act("prices", "set_target", {"id": it["id"], "target": "300"})[0], 200)
        self.assertEqual(self.items()["Standing desk"]["target"], 300.0)
        gone = self.items()["Broken shop"]["id"]
        self.assertEqual(h.act("prices", "remove", {"id": gone})[0], 200)
        self.assertNotIn("Broken shop", self.items())
        self.assertEqual(h.mode(h.state / "data" / "prices" / "items.json"), 0o600)
        h.restart()
        self.assertEqual(self.items()["Standing desk"]["price"], 350.0, "items survive a restart")

    def test_2_buy_needs_a_tap(self):
        h, api = self.hub, self.api
        desk = self.items()["Standing desk"]
        runs = len(api.runs)
        self.assertEqual(h.act("prices", "buy", {"id": self.items()["Just a blog post"]["id"]})[0], 409, "no price, nothing to buy")
        self.assertEqual(h.act("prices", "approve_buy")[0], 409, "nothing staged")
        self.assertEqual(h.act("prices", "buy", {"id": desk["id"]})[1], "staged")
        p = h.poll("prices")["state"]["pending"]
        self.assertEqual((p["title"], p["price"], p["currency"]), ("Standing desk", desk["price"], "EUR"))
        self.assertNotIn("url", p)
        self.assertEqual(len(api.runs), runs, "staging starts nothing")
        inbox = [i for i in h.poll("inbox")["state"]["items"] if i["app"] == "prices"]
        self.assertEqual(len(inbox), 1); self.assertFalse(inbox[0]["low_risk"]); self.assertIn("Standing desk", inbox[0]["title"])
        # the admin key (the agent's side) cannot approve a purchase: only the card's own token can
        self.assertEqual(h.admin("/k/prices/act/approve_buy", {})[0], 403)
        self.assertEqual(h.admin("/api/act/prices", {"action": "approve_buy"})[0], 403)
        self.assertEqual(h.admin("/api/act/prices", {"action": "buy", "id": desk["id"]})[0], 403)
        self.assertEqual(len(api.runs), runs)
        # Cancel = nothing happens
        self.assertEqual(h.act("prices", "cancel_buy")[1], "cancelled")
        self.assertIsNone(h.poll("prices")["state"]["pending"]); self.assertEqual(len(api.runs), runs)
        self.assertEqual(h.act("prices", "approve_buy")[0], 409)
        # dry run: the approval path, with nothing started
        h.act("prices", "buy", {"id": desk["id"]})
        self.assertEqual(h.act("prices", "approve_buy", {"dry_run": True})[1], "dry_run ok")
        s = h.poll("prices")["state"]
        self.assertIsNone(s["pending"]); self.assertIn("DRY RUN", s["note"]); self.assertEqual(len(api.runs), runs)
        # the inbox shows it but can't buy: the real tap happens in the Price watch card itself
        h.act("prices", "buy", {"id": desk["id"]})
        it = [i for i in h.poll("inbox")["state"]["items"] if i["app"] == "prices"][0]
        ok = next(a for a in it["actions"] if a["action"] == "approve_buy")
        self.assertTrue(ok["tap"]); self.assertNotIn("tok", it); self.assertNotIn("payload", ok)
        self.assertEqual(h.act("inbox", "press", {"item": it["id"], "i": it["actions"].index(ok), "action": "approve_buy"})[0], 403)
        self.assertEqual(len(api.runs), runs, "nothing was bought from the inbox")
        st, t = h.act("prices", "approve_buy", {"id": h.poll("prices")["state"]["pending"]["id"]})
        self.assertEqual((st, t), (200, "started"))
        self.assertEqual(len(api.runs), runs + 1)
        prompt = api.runs[api.last_run()]["input"]
        self.assertIn(self.shop.url + "/desk", prompt); self.assertIn("350.00 EUR", prompt); self.assertIn("STOP", prompt); self.assertIn("vault", prompt)
        s = h.poll("prices")["state"]
        self.assertIsNone(s["pending"]); self.assertTrue(next(i for i in s["items"] if i["id"] == desk["id"])["buying"])
        self.assertEqual(h.act("prices", "approve_buy")[0], 409, "an approval is single use")
        self.assertEqual(len(api.runs), runs + 1)
        api.finish(api.last_run(), output="Ordered. Reference AB12, total 350.00 EUR.")

    def test_3_the_agent_can_add_and_remove_but_nothing_else(self):
        h = self.hub
        st, t = h.admin("/api/act/prices", {"action": "add", "url": self.shop.url + "/chair", "title": "Office chair", "target": 80})
        self.assertEqual(st, 200, t)
        it = self.items()["Office chair"]
        self.assertEqual((it["price"], it["currency"], it["target"]), (89.5, "GBP", 80.0))
        self.assertEqual(h.admin("/api/act/prices", {"action": "refresh"})[0], 200)
        self.assertEqual(h.admin("/api/act/prices", {"action": "remove", "id": it["id"]})[0], 200)
        self.assertEqual(h.admin("/api/act/prices", {"action": "set_target", "id": "x", "target": 1})[0], 403)
        self.assertEqual(h.anon("/api/act/prices", {"action": "add", "url": self.shop.url + "/chair"})[0], 403)


class TestGuardsAndDefaults(unittest.TestCase):
    def test_off_until_switched_on_private_addresses_refused_and_no_buy_without_the_api(self):
        shop = Shop()
        h = Hub()
        try:
            self.assertNotIn("prices", h.anon("/health")[1]["apps"], "an extra is off by default")
            self.assertEqual(h.admin("/x/prices/open", {})[0], 404)
            st, d = h.admin("/api/cards", {"app": "prices", "on": True})
            self.assertEqual(st, 200, d)
            self.assertIn("prices", h.anon("/health")[1]["apps"])
            self.assertEqual(h.admin("/x/prices/open", {})[0], 200)
            port = shop.url.rsplit(":", 1)[1]
            odd = [f"http://{host}:{port}/desk" for host in ("2130706433", "0x7f000001", "0x7f.1", "017700000001", "127.1", "[::ffff:127.0.0.1]",
                                                             "[::ffff:7f00:1]", "[::1]", "0", "LOCALHOST")]      # 127.0.0.1, spelled other ways
            for url in [shop.url + "/desk", "http://localhost:1/x", "http://169.254.169.254/latest", "http://[fd00:ec2::254]/latest", "http://10.0.0.5/p",
                        "http://100.64.0.9/p", "ftp://shop.example/p", "file:///etc/passwd"] + odd:
                st, t = h.act("prices", "add", {"url": url})
                self.assertEqual(st, 400, f"{url} -> {st} {t}")
            self.assertEqual(shop.site.calls, [], "a refused address is never fetched")
            d = h.poll("prices")
            self.assertEqual(d["state"]["items"], [])
            # optional requirement: the card works, Buy is just not offered
            self.assertTrue(d["setup"]["ready"])
            api = next(i for i in d["setup"]["items"] if i["id"] == "api")
            self.assertEqual((api["ok"], api["optional"], api["section"]), (False, True, "buy"))
            self.assertFalse(d["state"]["can_buy"])
            self.assertEqual(h.act("prices", "buy", {"id": "nope"})[0], 404)
        finally:
            h.close(); shop.site.close()


class TestNoApi(unittest.TestCase):
    def test_buy_is_refused_without_the_api_server_and_unreachable_shops_say_so(self):
        shop = Shop()
        h = Hub(apps={"prices": True}, cfg={"prices": {"allow_private": True}})
        try:
            self.assertEqual(h.act("prices", "add", {"url": shop.url + "/desk"})[0], 200)
            self.assertEqual(h.act("prices", "add", {"url": "http://127.0.0.1:1/unreachable", "title": "Gone"})[0], 200)
            s = h.poll("prices")["state"]
            by = {i["title"]: i for i in s["items"]}
            self.assertIn("Couldn't reach", by["Gone"]["error"]); self.assertIsNone(by["Gone"]["price"])
            self.assertEqual(h.act("prices", "buy", {"id": by["Standing desk"]["id"]})[0], 409)
            self.assertIsNone(h.poll("prices")["state"]["pending"])
        finally:
            h.close(); shop.site.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
