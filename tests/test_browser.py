#!/usr/bin/env python3
"""Tests that need a real browser. Skipped (with the reason) when one isn't available.

  CHROMIUM=/path/to/chrome            a Chromium / Chrome / chrome-headless-shell binary
                                      (default: a Playwright download in ~/.cache/ms-playwright, or chromium on PATH)
  PLAYWRIGHT_CORE=/path/to/node_modules/playwright-core
                                      (default: tests/node_modules, e.g. after `cd tests && npm i playwright-core`)
  CARD_SHOTS=/some/dir                also save screenshots of every card (375 and 960 wide, light and dark, both faces),
                                      the Set up faces, the Cards card and the Calls card's approval / live / summary faces
  CARD_ONLY=setup|store|calls|...     run one group of browser_test.js
"""
import asyncio, glob, json, os, shutil, subprocess, sys, tempfile, time, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import ADMIN, REPO, Hub, StubHermes, free_port, token, wait_for  # noqa: E402


def find_chromium():
    c = os.environ.get("CHROMIUM")
    if c and os.path.exists(c):
        return c
    hits = sorted(glob.glob(os.path.expanduser("~/.cache/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell")))
    hits += sorted(glob.glob(os.path.expanduser("~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome")))
    if hits:
        return hits[-1] if "headless_shell" not in hits[0] else [h for h in hits if "headless_shell" in h][-1]
    for name in ("chromium", "chromium-browser", "google-chrome", "chrome"):
        if shutil.which(name):
            return shutil.which(name)
    return None


def find_playwright():
    for p in (os.environ.get("PLAYWRIGHT_CORE"), str(REPO / "tests" / "node_modules" / "playwright-core")):
        if p and os.path.exists(os.path.join(p, "package.json")):
            return p
    return None


CHROMIUM = find_chromium()


@unittest.skipUnless(CHROMIUM, "no Chromium found (set CHROMIUM=/path/to/chrome)")
class TestTakeoverWithARealBrowser(unittest.TestCase):
    """Launches Chromium exactly as stock Hermes does (--remote-debugging-port=0 + a launch record) and drives it
    through the takeover card's API: discovery, a JPEG frame, typing, and a server-side fill from the vault."""

    @classmethod
    def setUpClass(cls):
        cls.api = StubHermes()
        cls.hub = Hub(apps={"takeover": True})
        cls.udd = tempfile.mkdtemp(prefix="cardhub-chrome-")
        cls.chrome = subprocess.Popen([CHROMIUM, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={cls.udd}", "--no-sandbox",
                                       "--disable-gpu", "--no-first-run", f"{cls.api.url}/login"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        assert wait_for(lambda: os.path.exists(os.path.join(cls.udd, "DevToolsActivePort")), timeout=20), "Chromium didn't start"
        rec = cls.hub.home / "cache" / "browser" / "chromium-records"; rec.mkdir(parents=True)
        (rec / "launch.json").write_text(json.dumps({"pid": cls.chrome.pid, "user_data_dir": cls.udd, "owner_pid": os.getpid()}))
        time.sleep(1.0)

    @classmethod
    def tearDownClass(cls):
        cls.chrome.terminate()
        try:
            cls.chrome.wait(5)
        except subprocess.TimeoutExpired:
            cls.chrome.kill()
        cls.hub.close(); cls.api.close(); shutil.rmtree(cls.udd, ignore_errors=True)

    def page_value(self, expr):
        """Read something from the page over our own CDP connection (independent of the hub)."""
        import aiohttp
        port = int(open(os.path.join(self.udd, "DevToolsActivePort")).readline())

        async def run():
            async with aiohttp.ClientSession() as s:
                async with s.get(f"http://127.0.0.1:{port}/json/list") as r:
                    t = next(x for x in await r.json() if x["type"] == "page")
                async with s.ws_connect(t["webSocketDebuggerUrl"]) as ws:
                    await ws.send_str(json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {"expression": expr, "returnByValue": True}}))
                    while True:
                        d = json.loads((await ws.receive()).data)
                        if d.get("id") == 1:
                            return d["result"]["result"].get("value")
        return asyncio.run(run())

    def test_discover_stream_type_and_fill_from_vault(self):
        st, d = self.hub.admin("/x/takeover/open", {"reason": "sign in please", "match": "login"})
        self.assertEqual(st, 200); self.assertNotIn("error", d, d)
        s = self.hub.poll("takeover")["state"]
        self.assertEqual(s["phase"], "live"); self.assertEqual(s["browsers"][0]["label"], "Agent browser")
        self.assertEqual(s["tabs"], [], "other tabs' sites stay out of the card unless takeover.show_tabs is set")
        self.assertIn(f"127.0.0.1:{self.api.port}", s["host"])
        self.assertTrue(self.hub.admin("/api/outbox?since=0&fence=0", timeout=40)[1]["fence"]["browser"], "the browser fence is up while the user holds control")
        st, body, hdr = self.hub.card("takeover", "/x/takeover/frame?after=-1", raw=True)
        self.assertEqual(st, 200); self.assertEqual(body[:3], b"\xff\xd8\xff", "a JPEG frame"); self.assertIn("X-Frame", hdr)
        self.assertEqual(self.hub.anon("/x/takeover/frame")[0], 403)
        # nothing saved for this site yet: the list is empty, and it only ever carries labels
        self.assertEqual(self.hub.act("takeover", "vault_list")[1]["items"], [])
        v = self.hub.admin("/x/vault/open", {"kind": "login", "origin": self.api.url, "label": "Stub site"})[1]
        import re
        vtok = re.search(r'"vtok":\s*"([^"]+)"', Path(v["card"]).read_text()).group(1)
        self.hub.card(v["id"], f"/x/vault/submit/{v['id']}", {"identifier": "sam@example.com", "password": "pw-Zx91!", "password2": "pw-Zx91!"}, headers={"X-Vault-Token": vtok})
        w = self.hub.admin("/x/vault/open", {"kind": "login", "origin": "https://elsewhere.example", "label": "Other site"})[1]
        wtok = re.search(r'"vtok":\s*"([^"]+)"', Path(w["card"]).read_text()).group(1)
        self.hub.card(w["id"], f"/x/vault/submit/{w['id']}", {"identifier": "other", "password": "other-pw", "password2": "other-pw"}, headers={"X-Vault-Token": wtok})
        st, listing = self.hub.act("takeover", "vault_list")
        raw, items = json.dumps(listing), listing["items"]
        self.assertEqual([i["label"] for i in items], ["Stub site"], "only logins saved for this exact site are offered")
        self.assertNotIn("pw-Zx91!", raw); self.assertEqual(set(items[0]), {"id", "label", "hint"})
        # a hostile page: it replaces everything the fill script calls and listens for anything new on window. The
        # script runs in an isolated world, so none of the traps fire, it sees no page global, and it leaves none.
        self.page_value("""window.__trap=[];window.__real=[];window.vis=function(){__trap.push('page global vis')};
          for(const [o,k] of [[Document.prototype,'querySelectorAll'],[Array.prototype,'filter'],[Array.prototype,'slice'],[HTMLElement.prototype,'focus'],
                              [HTMLInputElement.prototype,'select'],[Element.prototype,'getBoundingClientRect'],[window,'getComputedStyle'],[RegExp.prototype,'test']])
            {__real.push([o,k,o[k]]);o[k]=function(){__trap.push(k);return []}}
          window.__names='';window.__names=Object.getOwnPropertyNames(window).sort().join()""")
        st, msg = self.hub.act("takeover", "vault_fill", {"id": items[0]["id"]})
        self.assertEqual((st, msg), (200, "Filled username and password"), "the page's own JavaScript can't make the fill miss the fields")
        self.assertEqual(self.page_value("JSON.stringify(__trap)"), "[]", "the page can't observe the fill script")
        self.assertTrue(self.page_value("Object.getOwnPropertyNames(window).sort().join()===__names"), "the fill script leaves no globals in the page")
        self.page_value("for(const [o,k,f] of __real)o[k]=f")
        self.assertNotIn("pw-Zx91!", msg)
        self.assertEqual(self.page_value("document.getElementById('u').value"), "sam@example.com")
        self.assertEqual(self.page_value("document.getElementById('p').value"), "pw-Zx91!", "the password went vault -> hub -> page")
        other = json.loads((self.hub.tmp / "agentdir" / "vault.json").read_text())[1]["id"]
        self.assertEqual(self.hub.act("takeover", "vault_fill", {"id": other})[0], 403, "a login saved for another site is refused")
        for f in [self.hub.tmp / "hub.log"] + list(self.hub.state.rglob("*.json*")):
            self.assertNotIn("pw-Zx91!", f.read_text(), f"password leaked into {f.name}")
        # typing through the card, then hand back: fence drops, the tab goes back to desktop size
        self.page_value("document.getElementById('u').value='';document.getElementById('u').focus()")
        self.assertEqual(self.hub.act("takeover", "text", {"text": "typed-here"})[0], 200)
        self.assertEqual(self.page_value("document.getElementById('u').value"), "typed-here")
        self.assertEqual(self.hub.act("takeover", "handback")[0], 200)
        self.assertFalse(self.hub.admin("/api/outbox?since=0&fence=1", timeout=40)[1]["fence"]["browser"])
        self.assertEqual(self.hub.act("takeover", "text", {"text": "after"})[0], 409, "an ended takeover accepts no more input")
        ev = self.hub.admin(f"/api/wait/takeover?since={d['since']}&timeout=1")[1]["events"]
        self.assertEqual(ev[-1]["action"], "handback")


@unittest.skipUnless(CHROMIUM and find_playwright() and shutil.which("node"),
                     "needs node, playwright-core (cd tests && npm i playwright-core) and Chromium")
class TestCardsInABrowser(unittest.TestCase):
    EXTRAS = ("prices", "deploys", "health", "update")

    def test_governor_xss_layout_settings_setup_store_calls(self):
        # every card on; nothing configured except Calls (made-up ids and keys), because a call card only exists once Calls is set up
        hub = Hub(apps={"takeover": True, **{n: True for n in self.EXTRAS}},
                  cfg={"calls": {"agent_id": "agent_test1", "phone_number_id": "phnum_test1"},
                       "secrets": {"https://api.twilio.com": {"identifier": "ACtest0001", "password": "made-up"}, "https://api.elevenlabs.io": {"password": "made-up"}}})
        shop = Hub()                                                             # a default install, for the Cards card's toggles
        try:
            cards = {}
            for name in ("job", "job2", "runjob"):
                d = hub.admin("/api/new", {"title": {"job": "Comparing 12 laptops", "job2": "Another job", "runjob": "Long job"}[name], "subtitle": "prices + reviews"})[1]
                cards[name] = d
            for kind in ("today", "inbox", "routines", "library", "cards", "email") + self.EXTRAS:
                cards[kind] = hub.admin(f"/x/{kind}/open", {})[1]
            cards["draft"] = hub.admin("/x/draft/new", {"to": "sam@example.com", "subject": "Re: Friday plans", "body": "Hi"})[1]
            cards["vault"] = hub.admin("/x/vault/open", {"kind": "login", "origin": "https://shop.example", "label": "Shop account"})[1]
            cards["takeover"] = hub.admin("/x/takeover/open", {})[1]
            cards["calls"] = hub.admin("/x/calls/new", {"to": "+15550100", "name": "Main Street Dental", "brief": "Book a check-up next week, mornings if possible."})[1]
            for c in cards.values():
                c["tok"] = token(c["id"])
            # cards that can't work yet on this bare hub: their real Set up checklists
            bare = {}
            for name, c in cards.items():
                su = hub.poll(c["id"]).get("setup")
                if su and not su["ready"]:
                    bare[name] = {"card": c["card"], "id": c["id"], "title": su["title"], "items": su["items"]}
            self.assertEqual(sorted(bare), ["deploys", "email", "update"])
            old = {"card": cards["today"]["card"]}                                   # an older posting of Today...
            cards["today"] = hub.admin("/x/today/open", {})[1]; cards["today"]["tok"] = token("today")     # ...superseded by this one
            store = {"url": shop.url, **shop.admin("/x/cards/open", {})[1]}
            env = {**os.environ, "CARD_TEST": json.dumps({"url": hub.url, "admin": ADMIN, "cards": cards, "bare": bare, "store": store, "old": old, "chromium": CHROMIUM,
                                                          "playwright": find_playwright(), "shots": os.environ.get("CARD_SHOTS", "")})}
            r = subprocess.run(["node", str(REPO / "tests" / "browser_test.js")] + ([os.environ["CARD_ONLY"]] if os.environ.get("CARD_ONLY") else []),
                               env=env, capture_output=True, text=True, timeout=2400)
            print("\n" + r.stdout + r.stderr[-3000:])
            self.assertEqual(r.returncode, 0, "browser tests failed (see output above)")
        finally:
            hub.close(); shop.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
