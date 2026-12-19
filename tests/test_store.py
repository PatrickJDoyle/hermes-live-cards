#!/usr/bin/env python3
"""The card store and "not set up yet": tiers, toggles without a restart, the Set up face for every card that has
requirements, guided-setup values, tap-only approvals and the hook route.

  python3 -m unittest tests.test_store -v
"""
import json, sys, tempfile, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import ADMIN, REPO, Hub, StubHermes, http, token, wait_for  # noqa: E402

CORE = {"job", "inbox", "vault", "calls", "cards"}
RECOMMENDED = {"today", "routines", "library", "draft", "email"}
EXTRAS = {"prices", "deploys", "health", "update"}

# A throwaway card app that needs things: one required requirement (a flag file), one optional with a section,
# a guided-setup value, a tap-only action, an agent action and a hook.
NEEDY = '''
import os
from aiohttp import web
import hub
KINDS = ["needy"]; CID = "needy"; ICON = "N"; TIER = "extra"; TITLE = "Needy"; BLURB = "Needs a flag before it works."
FLAG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "flag")
REQUIRES = [
    {"id": "flag", "label": "The flag file", "why": "Nothing works without the flag.", "how": "touch the flag file",
     "check": lambda: os.path.exists(FLAG), "verify": lambda: _verify()},
    {"id": "extra", "label": "Extra feed", "why": "Adds the extra section.", "how": "save feed_name", "optional": True, "section": "extra",
     "check": lambda: bool(hub.conf("needy").get("feed_name"))},
]
SETUP = [{"id": "feed_name", "label": "Feed", "hint": "letters only", "pattern": "[a-z]+"},
         {"id": "hosts", "label": "Hosts", "type": "list", "pattern": "[a-z.]+"},
         {"id": "limit", "label": "Limit", "type": "number"},
         {"id": "api_token", "label": "never accepted"}]
TAP_ONLY = ("fire",)
AGENT_ACTIONS = ("note",)
async def _verify():
    return True, "flag verified"
async def state(cid, m):
    if not os.path.exists(FLAG):
        raise RuntimeError("state() must never run while a required requirement is missing")
    return {"v": f"{m.get('fired')}-{m.get('note')}-{hub.conf('needy').get('feed_name')}", "fired": bool(m.get("fired")), "note": m.get("note"),
            "feed": hub.conf("needy").get("feed_name"), "greeting": hub.conf("needy").get("greeting")}
async def act(cid, action, body):
    if action == "fire":
        hub.upd(cid, fired=True); return "fired"
    if action == "note":
        hub.upd(cid, note=str(body.get("text"))[:50]); return "noted"
    return None
async def http(req, tail):
    if tail == "open" and req.method == "POST":
        return web.json_response(hub.singleton(CID, TITLE, "needy.html"))
    raise web.HTTPNotFound()
async def hook(req, tail):
    if tail != "ok-token":
        raise web.HTTPForbidden(text="bad hook token")
    return web.json_response({"hooked": True})
async def startup():
    hub.singleton(CID, TITLE, "needy.html")
'''
NEEDY_HTML = ('<!doctype html><html><head><meta charset=utf-8><!--GLASS--></head><body><div class="wrap g-stage"><div class="glass g-card">'
              '<div id=main>main</div><div data-sec=extra id=extra>extra</div></div></div><!--GLASSJS-->'
              "<script>G.live({interval:1500,onData(d,st){if(st)G.$('main').textContent='fired:'+st.fired}})</script></body></html>")


def needy_dir():
    d = Path(tempfile.mkdtemp(prefix="cardhub-needy-"))
    (d / "apps").mkdir(); (d / "templates").mkdir()
    (d / "apps" / "needy.py").write_text(NEEDY)
    (d / "templates" / "needy.html").write_text(NEEDY_HTML)
    return d


class TestTiersAndStore(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hub = Hub(apps={"takeover": True})

    @classmethod
    def tearDownClass(cls):
        cls.hub.close()

    def cards(self):
        return {c["name"]: c for c in self.hub.poll("cards")["state"]["cards"]}

    def test_tiers_defaults_and_listing(self):
        c = self.cards()
        self.assertEqual({n for n, x in c.items() if x["tier"] == "core"}, CORE)
        self.assertEqual({n for n, x in c.items() if x["tier"] == "recommended"}, RECOMMENDED)
        self.assertEqual({n for n, x in c.items() if x["tier"] == "extra"}, EXTRAS)
        for n, x in c.items():
            want_on = n in CORE | RECOMMENDED
            self.assertEqual(x["enabled"], want_on, f"{n}: core and recommended are on at install, extras off")
            self.assertEqual(x["locked"], n in CORE, n)
            self.assertTrue(x["blurb"] and x["title"] and x["icon"], f"{n} needs a title, an icon and a one-line description")
            self.assertLessEqual(len(x["blurb"]), 110, f"{n}: the description is one line")
            for r in x["requires"]:
                self.assertTrue(r["label"] and r["why"], f"{n}/{r['id']}: every requirement says what it is and why it is needed")
                self.assertNotIn("how", r, "the card only gets what it shows")
        kinds = set(self.hub.anon("/health")[1]["apps"])
        self.assertTrue({"inbox", "vault", "call", "cards", "today", "routines", "library", "draft", "email", "takeover"} <= kinds, kinds)
        self.assertFalse(kinds & EXTRAS, "extras are not loaded until switched on")

    def test_takeover_is_never_in_the_store_and_cannot_be_switched(self):
        for listing in (self.hub.poll("cards")["state"]["cards"], self.hub.admin("/api/cards")[1]["cards"]):
            self.assertFalse([c for c in listing if "takeover" in c["name"] or "browser" in c["title"].lower()],
                             "takeover is on in this hub, and still never listed")
        for on in (True, False):
            self.assertEqual(self.hub.act("cards", "toggle", {"app": "takeover", "on": on})[0], 403)
            self.assertEqual(self.hub.admin("/api/cards", {"app": "takeover", "on": on})[0], 403)
        self.assertIn("takeover", self.hub.anon("/health")[1]["apps"], "still on: only config.json decides")
        h = Hub()        # default config: takeover off
        try:
            self.assertEqual(h.act("cards", "toggle", {"app": "takeover", "on": True})[0], 403)
            self.assertEqual(h.admin("/api/cards", {"app": "takeover", "on": True})[0], 403)
            self.assertNotIn("takeover", h.anon("/health")[1]["apps"])
            self.assertEqual(h.admin("/x/takeover/open", {})[0], 404)
            self.assertFalse((h.state / "data" / "apps.json").exists(), "a refused switch writes nothing")
        finally:
            h.close()

    def test_core_cards_cannot_be_switched_off(self):
        for name in ("inbox", "vault", "calls", "cards"):
            st, t = self.hub.act("cards", "toggle", {"app": name, "on": False})
            self.assertEqual(st, 403, name); self.assertIn("always on", t)
        self.assertEqual(self.hub.act("cards", "toggle", {"app": "no_such_card", "on": True})[0], 403)

    def test_toggle_loads_and_unloads_without_a_restart(self):
        pid = self.hub.proc.pid
        self.assertEqual(self.hub.admin("/x/health/open", {})[0], 404, "an extra that is off has no entry point")
        self.assertEqual(self.hub.act("cards", "toggle", {"app": "health", "on": True}), (200, "ok"))
        self.assertIn("health", self.hub.anon("/health")[1]["apps"])
        st, d = self.hub.admin("/x/health/open", {})
        self.assertEqual(st, 200, d)
        self.assertIsInstance(self.hub.poll("health").get("state"), dict, "the card works at once")
        self.assertTrue(self.cards()["health"]["enabled"])
        self.assertEqual(self.hub.mode(self.hub.state / "data" / "apps.json"), 0o600)
        # off again: unloaded, its card says so instead of failing, and its buttons do nothing
        self.assertEqual(self.hub.act("cards", "toggle", {"app": "health", "on": False})[0], 200)
        self.assertNotIn("health", self.hub.anon("/health")[1]["apps"])
        p = self.hub.poll("health")
        self.assertEqual(p["off"], {"app": "health", "title": "Server health"}); self.assertNotIn("state", p)
        self.assertEqual(self.hub.act("health", "refresh")[0], 409)
        self.assertEqual(self.hub.admin("/x/health/open", {})[0], 404)
        # a recommended card can be switched off and on again too
        self.assertEqual(self.hub.act("cards", "toggle", {"app": "library", "on": False})[0], 200)
        self.assertNotIn("library", self.hub.anon("/health")[1]["apps"])
        self.assertIn("off", self.hub.poll("library"))
        self.assertEqual(self.hub.act("cards", "toggle", {"app": "library", "on": True})[0], 200)
        self.assertIsInstance(self.hub.poll("library").get("state"), dict)
        self.assertEqual(self.hub.proc.pid, pid); self.assertIsNone(self.hub.proc.poll(), "the service never restarted")

    def test_toggles_survive_a_restart(self):
        self.hub.act("cards", "toggle", {"app": "prices", "on": True})
        self.hub.act("cards", "toggle", {"app": "routines", "on": False})
        self.hub.restart()
        kinds = self.hub.anon("/health")[1]["apps"]
        self.assertIn("prices", kinds); self.assertNotIn("routines", kinds)
        self.hub.act("cards", "toggle", {"app": "routines", "on": True}); self.hub.act("cards", "toggle", {"app": "prices", "on": False})

    def test_only_the_store_card_can_toggle(self):
        cid = self.hub.admin("/api/new", {"title": "x"})[1]["id"]
        self.hub.act(cid, "toggle", {"app": "update", "on": True})        # a job card's "toggle" is just a custom event
        self.assertFalse(self.cards()["update"]["enabled"])
        self.assertEqual(self.hub.card(cid, "/k/cards/act/toggle", {"app": "update", "on": True})[0], 403, "another card's token")
        self.assertEqual(self.hub.anon("/k/cards/act/toggle", {"app": "update", "on": True})[0], 403)
        self.assertEqual(self.hub.card(cid, "/api/cards", {"app": "update", "on": True})[0], 403)

    def test_admin_listing_carries_the_how_and_settable_values(self):
        cards = {c["name"]: c for c in self.hub.admin("/api/cards")[1]["cards"]}
        calls = cards["calls"]
        self.assertFalse(calls["ready"])
        self.assertTrue(all(r["how"] for r in calls["requires"]), "the agent is told how to get each thing")
        self.assertTrue(any(f["id"] == "agent_id" for f in calls["settable"]))
        self.assertEqual(self.hub.anon("/api/cards")[0], 403)

    def test_show_card_entry_points(self):
        for name, c in self.cards().items():
            if c["open"] and c["enabled"]:
                st, d = self.hub.admin(f"/x/{name}/open", {})
                self.assertEqual(st, 200, name); self.assertTrue(Path(d["card"]).exists(), name)


class TestSetUpFace(unittest.TestCase):
    """Generic behaviour, proven with a throwaway app, then every shipped card that has a required requirement."""

    @classmethod
    def setUpClass(cls):
        cls.dir = needy_dir()
        cls.hub = Hub(cfg={"app_dirs": [str(cls.dir)], "needy": {"greeting": "from config"}}, apps={"needy": True})

    @classmethod
    def tearDownClass(cls):
        cls.hub.close()

    def setUp(self):
        (self.dir / "flag").unlink(missing_ok=True)
        self.hub.admin("/api/setup/needy", {"values": {"feed_name": "", "hosts": "", "limit": ""}})
        wait_for(lambda: self.hub.poll("needy").get("setup", {}).get("ready") is False, timeout=6)

    def test_missing_requirement_gives_a_checklist_not_an_error(self):
        st, d = self.hub.admin("/x/needy/open", {})
        self.assertEqual(st, 200, "the card can always be opened")
        p = self.hub.poll("needy")
        self.assertNotIn("state", p, "the app's own code is not run while it can't work")
        su = p["setup"]
        self.assertEqual((su["app"], su["title"], su["ready"]), ("needy", "Needy", False))
        self.assertEqual([(i["id"], i["ok"], i["optional"]) for i in su["items"]], [("flag", False, False), ("extra", False, True)])
        self.assertEqual(su["items"][0]["why"], "Nothing works without the flag.")
        self.assertNotIn("how", su["items"][0])
        self.assertNotIn("RuntimeError", self.hub.logtext())
        # satisfied: the same card works on its next poll, and only the optional part still shows as a hint
        (self.dir / "flag").write_text("")
        p = wait_for(lambda: (lambda x: x if "state" in x else None)(self.hub.poll("needy")), timeout=8)
        self.assertEqual(p["state"]["fired"], False)
        self.assertEqual((p["setup"]["ready"], [i["id"] for i in p["setup"]["items"] if not i["ok"]]), (True, ["extra"]))
        self.assertEqual(p["setup"]["items"][1]["section"], "extra")
        # everything satisfied: no setup block at all
        self.assertEqual(self.hub.admin("/api/setup/needy", {"values": {"feed_name": "news"}})[0], 200)
        p = self.hub.poll("needy")
        self.assertNotIn("setup", p); self.assertEqual(p["state"]["feed"], "news")
        self.hub.admin("/api/setup/needy", {"values": {"feed_name": ""}})

    def test_guided_setup_values_are_validated_and_never_secrets(self):
        st, d = self.hub.admin("/api/setup/needy", {"values": {"feed_name": "news", "hosts": "a.example, b.example", "limit": "5"}})
        self.assertEqual(st, 200, d); self.assertEqual(d["saved"], ["feed_name", "hosts", "limit"])
        saved = json.loads((self.hub.state / "data" / "setup.json").read_text())["needy"]
        self.assertEqual(saved, {"feed_name": "news", "hosts": ["a.example", "b.example"], "limit": 5})
        self.assertEqual(self.hub.mode(self.hub.state / "data" / "setup.json"), 0o600)
        for bad in ({"api_token": "abc"}, {"undeclared": "x"}, {"feed_name": "Not Letters!"}, {"hosts": ["ok.example", "-oProxyCommand=x"]}, {"limit": "many"}):
            st, t = self.hub.admin("/api/setup/needy", {"values": bad})
            self.assertEqual(st, 400, bad)
        self.assertIn("plugins config live-cards", self.hub.admin("/api/setup/needy", {"values": {"api_token": "abc"}})[1])
        self.assertEqual(json.loads((self.hub.state / "data" / "setup.json").read_text())["needy"], saved, "a refused save changes nothing")
        self.assertEqual(self.hub.card("needy", "/api/setup/needy", {"values": {"feed_name": "x"}})[0], 403, "a card can't save setup values")
        self.assertEqual(self.hub.admin("/api/setup/takeover", {"values": {"x": 1}})[0], 404)
        (self.dir / "flag").write_text("")
        self.assertEqual(wait_for(lambda: self.hub.poll("needy").get("state"), timeout=8)["greeting"], "from config", "config.json values still apply underneath")
        st, d = self.hub.admin("/api/setup/needy", {"verify": True})
        flag = next(r for r in d["requires"] if r["id"] == "flag")
        self.assertEqual((d["ready"], flag["verified"], flag["detail"], bool(flag["how"])), (True, True, "flag verified", True))
        self.hub.admin("/api/setup/needy", {"values": {"feed_name": "", "hosts": "", "limit": ""}})

    def test_outside_world_approvals_need_a_tap_not_the_admin_key(self):
        (self.dir / "flag").write_text("")
        wait_for(lambda: "state" in self.hub.poll("needy"), timeout=8)
        st, t = self.hub.admin("/k/needy/act/fire", {})
        self.assertEqual((st, t), (403, "Only a tap in the card can do that."))
        self.assertFalse(self.hub.poll("needy")["state"]["fired"])
        self.assertEqual(self.hub.admin("/api/act/needy", {"action": "fire"})[0], 403, "not an agent action either")
        self.assertEqual(self.hub.act("needy", "fire"), (200, "fired"))           # the card's own token = a tap
        self.assertEqual(self.hub.admin("/api/act/needy", {"action": "note", "text": "hi"}), (200, "noted"))
        self.assertEqual(self.hub.poll("needy")["state"]["note"], "hi")
        self.assertEqual(self.hub.card("needy", "/api/act/needy", {"action": "note"})[0], 403)

    def test_hook_route_is_the_apps_to_authenticate(self):
        self.assertEqual(self.hub.anon("/hook/needy/ok-token", {})[1], {"hooked": True})
        self.assertEqual(self.hub.anon("/hook/needy/wrong", {})[0], 403)
        self.assertEqual(self.hub.anon("/hook/today/anything", {})[0], 404, "an app without hook() exposes nothing")
        self.assertEqual(self.hub.anon("/hook/nope/x", {})[0], 404)
        self.assertEqual(self.hub.anon("/hook/needy/ok-token")[0], 403, "POST only")

    def test_every_shipped_card_with_requirements_shows_set_up_on_a_bare_install(self):
        h = Hub(apps={"prices": True, "deploys": True, "health": True, "update": True})
        try:
            cards = {c["name"]: c for c in h.admin("/api/cards")[1]["cards"]}
            needing = sorted(n for n, c in cards.items() if any(not r["optional"] for r in c["requires"]))
            self.assertEqual(needing, ["calls", "deploys", "email", "update"], "cards with a required requirement")
            self.assertNotIn("usage", cards, "the Claude usage card was cut in 1.1.1")
            # Calls is core but hidden until it is set up: no card is made for it, so it can't nag in the chat
            st, d = h.admin("/x/calls/new", {"to": "+15550100", "name": "Main Street Dental", "brief": "Book a check-up."})
            self.assertEqual(st, 409, d); self.assertTrue(d["setup_needed"]); self.assertNotIn("card", d)
            self.assertFalse(any(m.name.startswith("call_") for m in (h.state / "cards").iterdir()), "no call card on disk")
            opened = {}
            for n in ("deploys", "email", "update"):
                opened[n] = h.admin(f"/x/{n}/open", {})
            for n, (st, d) in opened.items():
                self.assertEqual(st, 200, f"{n}: opening a card that isn't set up must not fail ({d})")
                p = h.poll(d["id"])
                self.assertIn("setup", p, n); self.assertNotIn("state", p, n)
                self.assertFalse(p["setup"]["ready"], n); self.assertEqual(p["setup"]["app"], n)
                missing = [i for i in p["setup"]["items"] if not i["ok"] and not i["optional"]]
                self.assertTrue(missing and all(i["label"] and i["why"] for i in missing), f"{n}: a tick or cross and a reason per requirement")
                self.assertTrue(Path(d["card"]).exists())
            self.assertEqual(h.anon("/health")[1].get("failed"), None)
            log = h.logtext()
            self.assertNotIn("Traceback", log); self.assertNotIn("act error", log)
            # cards whose requirements are all optional keep working and only carry hints
            for n in ("today", "prices", "health"):
                p = h.poll(h.admin(f"/x/{n}/open", {})[1]["id"])
                self.assertIsInstance(p.get("state"), dict, n)
                self.assertTrue(p["setup"]["ready"] and all(i["optional"] and i["section"] for i in p["setup"]["items"] if not i["ok"]), n)
        finally:
            h.close()

    def test_config_reload_applies_app_options_but_never_keys_or_takeover(self):
        (self.dir / "flag").write_text("")
        cfg = json.loads(self.hub.cfg_path.read_text())
        cfg["needy"] = {"greeting": "changed"}; cfg["apps"]["takeover"] = True; cfg["admin_key"] = "x" * 40
        self.hub.cfg_path.write_text(json.dumps(cfg))
        try:
            self.assertEqual(self.hub.admin("/admin/reload", {"config": True, "startup": True})[0], 200)
            self.assertEqual(wait_for(lambda: self.hub.poll("needy").get("state", {}).get("greeting") == "changed" and "changed", timeout=8), "changed")
            self.assertNotIn("takeover", self.hub.anon("/health")[1]["apps"], "takeover needs a restart on the server")
            self.assertEqual(self.hub.admin("/health")[1].get("cards", -1) >= 0, True, "the old admin key still works until a restart")
        finally:
            cfg["needy"] = {"greeting": "from config"}; cfg["apps"].pop("takeover"); cfg["admin_key"] = ADMIN
            self.hub.cfg_path.write_text(json.dumps(cfg))
            self.hub.admin("/admin/reload", {"config": True, "startup": True})


if __name__ == "__main__":
    unittest.main(verbosity=2)
