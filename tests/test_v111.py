#!/usr/bin/env python3
"""Regression tests for the 1.1.1 security and compatibility pass. Each test names the review item it closes and
fails on 1.1.0. Everything outside the hub is a stub on 127.0.0.1; nothing here calls, mails, pushes or posts.

  python3 -W ignore -m unittest tests.test_v111 -v
"""
import json, os, sqlite3, sys, time, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import REPO, Hub, StubHermes, StubSite, token, wait_for  # noqa: E402
from inproc import load  # noqa: E402

# Hermes' real `messages` table (persistence/sqlite/_schema_ddl.py), so the fold scan is tested against the real columns.
MESSAGES_DDL = """create table messages(
 id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT, tool_call_id TEXT, tool_calls TEXT,
 tool_name TEXT, effect_disposition TEXT, timestamp REAL NOT NULL DEFAULT 0, token_count INTEGER, finish_reason TEXT, reasoning TEXT,
 reasoning_content TEXT, reasoning_details TEXT, codex_reasoning_items TEXT, codex_message_items TEXT, platform_message_id TEXT,
 observed INTEGER DEFAULT 0, _compressed_summary INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
 compacted INTEGER NOT NULL DEFAULT 0, api_content TEXT, display_kind TEXT, display_metadata TEXT, display_identity BLOB,
 display_order INTEGER, message_uid TEXT, absorbed_message_uids TEXT, tool_call_uids TEXT, tool_call_uid TEXT)"""


class TestInboxProxy(unittest.TestCase):
    """Item 1: the inbox never hands out another card's token; it can only ask the hub to press one pending action."""

    @classmethod
    def setUpClass(cls):
        cls.hub = Hub()
        cls.hub.admin("/x/inbox/open", {})

    @classmethod
    def tearDownClass(cls):
        cls.hub.close()

    def items(self):
        return self.hub.poll("inbox")["state"]["items"]

    def test_no_token_and_no_payload_ever_reaches_the_inbox_card(self):
        did = self.hub.admin("/x/draft/new", {"to": "sam@example.com", "subject": "Hi", "body": "Hello"})[1]["id"]
        jid = self.hub.admin("/api/new", {"title": "Order"})[1]["id"]
        self.hub.admin(f"/api/emit/{jid}", {"type": "approval", "text": "Order it?", "payload": "SECRET-PAYLOAD-123"})
        st, raw, _ = self.hub.card("inbox", "/k/inbox?post=" + self.hub.post("inbox"), raw=True)
        self.assertEqual(st, 200)
        for cid in (did, jid, "cards", "today"):
            self.assertNotIn(token(cid).encode(), raw, f"the token of {cid} must not be in the inbox state")
        self.assertNotIn(b"SECRET-PAYLOAD-123", raw)
        its = {i["id"]: i for i in json.loads(raw)["state"]["items"]}
        for it in (its["draft:" + did], its["generic:" + jid]):
            self.assertEqual(set(it) & {"tok", "owner_cid"}, set())
            self.assertTrue(all("payload" not in a for a in it["actions"]))
        # the inbox card's own file holds only the inbox token
        html = Path(self.hub.admin("/x/inbox/open", {})[1]["card"]).read_text()
        self.assertIn(token("inbox"), html); self.assertNotIn(token(did), html)
        self.hub.act(did, "discard"); self.hub.act(jid, "approval", {"choice": "reject"})

    def test_only_the_exact_pending_action_and_never_an_outside_world_one(self):
        did = self.hub.admin("/x/draft/new", {"to": "sam@example.com", "subject": "Hi", "body": "Hello"})[1]["id"]
        it = next(i for i in self.items() if i["id"] == "draft:" + did)
        self.assertEqual([(a["action"], a["tap"]) for a in it["actions"]], [("discard", False), ("send", True)])
        press = lambda **b: self.hub.act("inbox", "press", b)
        # Send reaches the outside world: not from the inbox, not with the admin key, not with another card's token
        self.assertEqual(press(item=it["id"], i=1, action="send")[0], 403)
        self.assertEqual(self.hub.admin(f"/k/{did}/act/send", {})[0], 403, "draft.send is tap-only (item 4)")
        self.assertEqual(self.hub.card("inbox", f"/k/{did}/act/send", {}, tok=token("inbox"))[0], 403)
        self.assertEqual(self.hub.poll(did)["state"]["status"], "draft")
        # forged requests: an action that is not offered, a wrong index, an item that is not waiting, hub-level actions
        self.assertEqual(press(item=it["id"], i=0, action="send")[0], 409, "index and action name must agree with what is pending")
        self.assertEqual(press(item=it["id"], i=7, action="discard")[0], 409)
        self.assertEqual(press(item="draft:nope_0000", i=0, action="discard")[0], 409)
        self.assertEqual(press(item=it["id"], i="x", action="discard")[0], 409)
        self.assertEqual(press(item=it["id"], i=0, action="mark_sent")[0], 409, "an admin-only action is never proxied")
        self.assertEqual(press(item=it["id"], i=0, action="settings")[0], 409)
        self.assertEqual(self.hub.anon("/k/inbox/act/press", {"item": it["id"], "i": 0, "action": "discard"})[0], 403)
        self.assertEqual(self.hub.poll(did)["state"]["status"], "draft", "nothing above changed the draft")
        # "Open card" puts the owner card back in the chat (here: no plugin connected, so it is pushed)
        self.assertEqual(self.hub.act("inbox", "show", {"item": it["id"]}), (200, "shown"))
        self.assertTrue(wait_for(lambda: any(f"{did}.html" in c for c in self.hub.hermes_calls())), "the owner card is re-posted")
        # the one thing the inbox may do: the pending, harmless action, with the payload the owner app declared
        self.assertEqual(press(item=it["id"], i=0, action="discard"), (200, "discarded"))
        self.assertEqual(self.hub.poll(did)["state"]["status"], "discarded")
        self.assertEqual(press(item=it["id"], i=0, action="discard")[0], 409, "it is no longer waiting")
        # the real tap, in the draft's own card
        did2 = self.hub.admin("/x/draft/new", {"to": "sam@example.com", "subject": "Hi", "body": "Hello"})[1]["id"]
        self.assertEqual(self.hub.act(did2, "send", {}), (200, "approved"))


class TestTapOnlyAudit(unittest.TestCase):
    """Item 4: every action that changes the outside world needs the card's own token."""

    def test_every_outside_world_action_is_tap_only_and_none_is_an_agent_action(self):
        hub, _ = load()
        sys.path.insert(0, str(REPO / "cardhub"))
        import importlib
        want = {"calls": {"dial", "takeover", "answer", "tell"}, "draft": {"send"}, "deploys": {"approve"}, "prices": {"approve_buy"},
                "update": {"approve"}, "health": {"approve", "fix", "trust_host"}, "routines": {"run", "pause", "resume"},
                "takeover": {"handback", "giveup", "tap", "text", "key", "scroll", "back", "reload", "vault_fill", "vault_list", "tab", "browser", "phone"}}
        for name, acts in want.items():
            mod = importlib.import_module(f"apps.{name}")
            tap = set(getattr(mod, "TAP_ONLY", ()))
            self.assertTrue(acts <= tap, f"{name}: {sorted(acts - tap)} must be TAP_ONLY")
            self.assertEqual(tap & set(getattr(mod, "AGENT_ACTIONS", ())), set(), f"{name}: a tap-only action is offered to the agent")
        # a job card's approval is a tap too; refusing is always allowed
        self.assertTrue(hub.needs_tap({"kind": "job"}, "approval", {"choice": "approve"}))
        self.assertTrue(hub.needs_tap({"kind": "run"}, "approval", {"choice": "once"}))
        self.assertFalse(hub.needs_tap({"kind": "job"}, "approval", {"choice": "deny"}))
        self.assertFalse(hub.needs_tap({"kind": "job"}, "approval", {}), "no choice means deny")
        self.assertTrue(hub.needs_tap({"kind": "cards"}, "setup_confirm", {}))

    def test_the_agent_cannot_approve_its_own_job_or_run_a_routine(self):
        api = StubHermes(jobs=[{"id": "job1", "name": "Morning brief", "schedule": {"kind": "cron", "expr": "0 7 * * *"}, "enabled": True, "state": "scheduled"}])
        h = Hub(api=api)
        try:
            jid = h.admin("/api/new", {"title": "Buy it"})[1]["id"]
            h.admin(f"/api/emit/{jid}", {"type": "approval", "text": "Buy it?"})
            self.assertEqual(h.admin(f"/k/{jid}/act/approval", {"choice": "approve"})[0], 403, "the job card's approval (1.1.0: 200)")
            self.assertEqual(h.admin(f"/api/wait/{jid}?since=0&timeout=1")[1]["events"], [], "no approve event was forged")
            self.assertEqual(h.admin(f"/k/{jid}/act/approval", {"choice": "reject"})[0], 200, "saying no needs no tap")
            h.admin("/x/routines/open", {})
            for a in ("run", "pause", "resume"):
                self.assertEqual(h.admin(f"/k/routines/act/{a}", {"id": "job1"})[0], 403, a)
            self.assertFalse(any(c[0] == "POST" and "/api/jobs/" in c[1] for c in api.calls))
            self.assertEqual(h.act("routines", "pause", {"id": "job1"})[0], 200)
        finally:
            h.close(); api.close()


class TestVaultKindsAndRotation(unittest.TestCase):
    """Items 5, 6, 11: an API token has its own kind, is bound to its exact origin, and the newest one wins."""

    @classmethod
    def setUpClass(cls):
        cls.seen = []

        def gh(method, path, query, body, headers):
            cls.seen.append(headers.get("Authorization"))
            return 200, {"workflow_runs": []}
        cls.gh = StubSite(gh)
        cls.other = StubSite(lambda *a: (200, []))
        cls.hub = Hub(apps={"deploys": True}, cfg={"deploys": {"github_api": cls.gh.url, "github_repos": ["acme/web"], "interval": 3600}})

    @classmethod
    def tearDownClass(cls):
        cls.hub.close(); cls.gh.close(); cls.other.close()

    def ready(self):
        return self.hub.admin("/api/setup/deploys", {})[1]["ready"]

    def test_1_a_website_login_is_never_used_as_an_api_token(self):
        r = self.hub.save_secret(self.gh.url, "my-website-password", identifier="sam@example.com", kind="login")
        self.assertTrue(r[1]["ok"], r)
        self.assertFalse(self.ready(), "a login saved for the same site is not an API token (1.1.0 sent it as a Bearer token)")
        self.hub.act("deploys", "refresh")
        self.assertNotIn("Bearer my-website-password", self.seen)

    def test_2_the_newest_token_wins_after_a_rotation(self):
        self.assertTrue(self.hub.save_secret(self.gh.url, "token-OLD")[1]["ok"])
        self.assertTrue(wait_for(self.ready))
        self.hub.act("deploys", "refresh")
        self.assertEqual(self.seen[-1], "Bearer token-OLD")
        time.sleep(0.05)
        self.assertTrue(self.hub.save_secret(self.gh.url, "token-NEW")[1]["ok"])          # rotated: saved again
        self.hub.act("deploys", "refresh")
        self.assertEqual(self.seen[-1], "Bearer token-NEW", "get_secret returned the oldest match in 1.1.0")
        recs = [r for r in self.hub.vault() if r["secret"]["password"].startswith("token-")]
        self.assertEqual(len(recs), 2)
        self.assertTrue(all(r["kind"] == "login" and r["origin"].endswith(".api-token.invalid") for r in recs),
                        "filed under a reserved address no page can have: never offered by Fill from vault")

    def test_3_a_token_is_never_sent_to_a_different_site(self):
        # the user is talked into confirming a new Coolify address: the GitHub token still goes nowhere else
        self.hub.admin("/api/setup/deploys", {"values": {"coolify_url": self.other.url}})
        nonce = self.hub.poll("deploys")["confirm"]["nonce"]
        self.assertEqual(self.hub.act("deploys", "setup_confirm", {"app": "deploys", "nonce": nonce})[0], 200)
        self.hub.act("deploys", "refresh")
        time.sleep(0.3)
        self.assertEqual(self.other.calls, [], "no token was saved for that origin, so nothing is sent there at all")

    def test_origins_are_compared_exactly_with_default_ports_normalised(self):
        hub, _ = load()
        n = hub.norm_origin
        self.assertEqual(n("https://Shop.Example:443/path?q=1"), "https://shop.example")
        self.assertEqual(n("http://shop.example:80"), "http://shop.example")
        self.assertEqual(n("https://shop.example:8443/"), "https://shop.example:8443")
        self.assertNotEqual(n("http://shop.example"), n("https://shop.example"))
        for bad in ("https://good.example@evil.example", "https://user:pw@shop.example", "ftp://shop.example", "javascript:alert(1)", "shop.example",
                    "https://shop.example:99999", ""):
            self.assertEqual(n(bad), "", bad)
        a = hub.api_origin("https://api.example.com")
        self.assertRegex(a, r"^https://api-example-com-[0-9a-f]{12}\.api-token\.invalid$")
        self.assertEqual(a, hub.api_origin("https://API.example.com:443/v1"))
        self.assertNotEqual(a, hub.api_origin("https://api.example.com:8443")); self.assertNotEqual(a, hub.api_origin("http://api.example.com"))
        self.assertTrue(hub._is_api({"origin": a})); self.assertFalse(hub._is_api({"origin": "https://api.example.com", "identifier": "sam@example.com"}))
        self.assertTrue(hub._is_api({"origin": "https://api.example.com", "identifier": "token@api.example.com"}), "a 1.1.0 token is still told apart from a login")


class TestSensitiveSetup(unittest.TestCase):
    """Item 5: the agent can't rewrite where calls and tokens go."""

    def test_calls_values_wait_for_a_tap_and_show_old_and_new(self):
        h = Hub(cfg={"calls": {"owner_number": "+15550100", "agent_id": "agent_mine"}})
        try:
            evil = {"owner_number": "+15550999", "agent_id": "agent_evil", "phone_number_id": "phnum_evil", "hook_base": "https://evil.example",
                    "owner_name": "The Bank"}
            st, r = h.admin("/api/setup/calls", {"values": evil})
            self.assertEqual((st, r["needs_confirm"]), (200, sorted(evil)))
            self.assertEqual(json.loads((h.state / "data" / "setup.json").read_text()).get("calls", {}), {}, "nothing was saved (1.1.0 saved all five)")
            cf = next(c for c in h.poll("cards")["state"]["cards"] if c["name"] == "calls")["confirm"]
            shown = {i["id"]: (i["old"], i["new"]) for i in cf["items"]}
            self.assertEqual(shown["owner_number"], ("+15550100", "+15550999")); self.assertEqual(shown["agent_id"], ("agent_mine", "agent_evil"))
            self.assertEqual(shown["hook_base"], ("", "https://evil.example"))
            self.assertEqual(h.admin("/k/cards/act/setup_confirm", {"app": "calls", "nonce": cf["nonce"]})[0], 403)
            self.assertEqual(h.admin("/api/act/cards", {"action": "setup_confirm", "app": "calls", "nonce": cf["nonce"]})[0], 403)
            self.assertEqual(h.card("today", "/k/today/act/setup_confirm", {"app": "calls", "nonce": cf["nonce"]})[0], 403, "only that app's cards or the Cards card")
            self.assertEqual(h.act("today", "setup_confirm", {"app": "calls", "nonce": cf["nonce"]})[0], 403)
            self.assertEqual(h.act("cards", "setup_reject", {"app": "calls", "nonce": cf["nonce"]}), (200, "dropped"))
            self.assertIsNone(next(c for c in h.poll("cards")["state"]["cards"] if c["name"] == "calls")["confirm"])
            # service base URLs are not settable at all, tap or no tap
            for k in ("elevenlabs_url", "twilio_url", "github_api"):
                self.assertEqual(h.admin("/api/setup/calls", {"values": {k: "https://evil.example"}})[0], 400, k)
            # survives a restart while it waits
            h.admin("/api/setup/calls", {"values": {"owner_number": "+15550123"}})
            h.restart()
            cf = next(c for c in h.poll("cards")["state"]["cards"] if c["name"] == "calls")["confirm"]
            self.assertEqual([(i["old"], i["new"]) for i in cf["items"]], [("+15550100", "+15550123")])
            self.assertEqual(h.act("cards", "setup_confirm", {"app": "calls", "nonce": cf["nonce"]}), (200, "saved"))
            self.assertEqual(json.loads((h.state / "data" / "setup.json").read_text())["calls"], {"owner_number": "+15550123"})
        finally:
            h.close()


class TestFoldAndPosts(unittest.TestCase):
    """Items 12, 17, 18: cards posted with ctx.post_card are found; fold is tracked per posting; a retired copy learns it cheaply."""

    @classmethod
    def setUpClass(cls):
        cls.hub = Hub(cfg={"fold_interval": 0.3})
        cls.db = sqlite3.connect(cls.hub.home / "state.db")
        cls.db.execute(MESSAGES_DDL); cls.db.commit()

    @classmethod
    def tearDownClass(cls):
        cls.db.close(); cls.hub.close()

    def say(self, session, role, content, kind=None, dmeta=None):
        self.db.execute("insert into messages(session_id, role, content, timestamp, display_kind, display_metadata) values(?,?,?,?,?,?)",
                        (session, role, content, time.time(), kind, json.dumps(dmeta) if dmeta else None)); self.db.commit()

    def posted_card(self, session, path, n=1):
        """A row exactly as gateway/plugin_cards.py stores a card posted with ctx.post_card."""
        self.say(session, "user", "[live-cards posted a card 3f9a1c0b7d2e4a56]", "plugin_card",
                 {"completion_note": [json.dumps(["plugin-card", session, f"live-cards:lc-{n}-1765600000"])], "display_text": "Build finished",
                  "plugin_card": {"plugin_id": "live-cards", "card_id": f"lc-{n}-1765600000", "directive": {"name": "preview", "attrs": {"file": path}}},
                  "completion_admission": "adm-1"})

    def fold(self, cid, post=None):
        d = self.hub.card(cid, f"/k/{cid}?post={self.hub.post(cid) if post is None else post}")[1]
        return d["retired"], d["msgs_after"]

    def test_a_card_posted_with_post_card_folds_away_too(self):
        cid, card = (lambda d: (d["id"], d["card"]))(self.hub.admin("/api/new", {"title": "Background job"})[1])
        self.assertEqual(self.fold(cid), (False, None))
        self.posted_card("s1", card)
        self.assertTrue(wait_for(lambda: self.fold(cid) == (False, 0)), "1.1.0 never found a post_card card: its path is in display_metadata, not content")
        for i in range(4):
            self.say("s1", "user", f"message {i}")
        self.assertTrue(wait_for(lambda: self.fold(cid) == (False, 4)), self.fold(cid))
        self.posted_card("s1", "/somewhere/else.html", n=2)            # another card row: role "user", but not the user typing
        self.say("s1", "user", "[a completion note]", "completion_note", {"completion_note": ["x"]})
        time.sleep(1)
        self.assertEqual(self.fold(cid), (False, 4), "rows with a display_kind are not the user's messages")
        self.say("s1", "user", "message 5")
        self.assertTrue(wait_for(lambda: self.fold(cid) == (True, 5)))

    def test_only_the_newest_copy_of_a_reopened_card_is_live(self):
        first = self.hub.admin("/x/today/open", {})[1]["card"]
        p1 = self.hub.post("today")
        self.say("s2", "assistant", f'Here is your day.\n::preview{{file="{first}"}}')
        self.assertTrue(wait_for(lambda: self.fold("today", p1) == (False, 0)))
        for i in range(6):
            self.say("s2", "user", f"m{i}")
        self.assertTrue(wait_for(lambda: self.fold("today", p1) == (True, 6)))
        # the user asks for Today again: a new posting in a file of its own
        second = self.hub.admin("/x/today/open", {})[1]["card"]
        p2 = self.hub.post("today")
        self.assertNotEqual((first, p1), (second, p2)); self.assertTrue(Path(first).exists() and Path(second).exists())
        self.say("s2", "assistant", f'::preview{{file="{second}"}}')
        self.assertTrue(wait_for(lambda: self.fold("today", p2) == (False, 0)), "the newest copy is live")
        self.assertEqual(self.fold("today", p1), (True, None), "1.1.0 woke every older copy when a singleton was reopened")
        self.assertEqual(self.fold("today", ""), (True, None), "a pre-1.1.1 copy (no post id) is an older copy too")
        # the superseded copy's FILE says so: re-mounted, it starts folded without any request
        self.assertIn('"folded": true', Path(first).read_text()); self.assertNotIn('"folded"', Path(second).read_text())
        self.assertIn(f'"post": "{p2}"', Path(second).read_text())
        # a retired copy's first look (peek) is answered without running the card's app
        st, d = self.hub.card("today", f"/k/today?post={p1}&peek=1")
        self.assertEqual((st, d.get("peek"), d["retired"]), (200, True, True)); self.assertNotIn("state", d); self.assertNotIn("events", d)
        live = self.hub.card("today", f"/k/today?post={p2}&peek=1")[1]
        self.assertFalse(live["retired"]); self.assertIn("state", live, "the live copy gets its full first poll in the same request")
        # a restart refreshes files in place: it must not turn the newest copy into an "older" one
        self.hub.restart()
        self.assertEqual(self.hub.post("today"), p2)
        self.assertFalse(self.hub.card("today", f"/k/today?post={p2}")[1]["retired"])


class TestPush(unittest.TestCase):
    """Item 13: the push target is configurable with a fallback order, and an unavailable push is never silent."""

    def test_unavailable_push_is_shown_and_a_fallback_target_is_used(self):
        h = Hub()
        try:
            self.assertTrue(wait_for(lambda: h.admin("/health")[1]["push"]["ok"] is True), "the mobile connector's `push` target is there")
            self.assertEqual(h.admin("/health")[1]["push_targets"], ["push"])
            self.assertNotIn("push", h.poll("today"))
        finally:
            h.close()
        h = Hub(cfg={"push_target": ["push", "telegram"]})
        try:
            (h.home / "stub-push-missing").write_text("push\n")           # Hermes without hermes-mobile-app-connector
            jid = h.admin("/api/new", {"title": "Deploy", "origin": "other"})[1]["id"]
            h.admin(f"/api/emit/{jid}", {"type": "error", "text": "it broke", "push": "Deploy failed"})
            self.assertTrue(wait_for(lambda: any(c.startswith("send -t telegram") and "Deploy failed" in c for c in h.hermes_calls())), h.hermes_calls())
            self.assertTrue(any(c.startswith("send -t push") for c in h.hermes_calls()), "tried in order")
            self.assertEqual((lambda p: (p["ok"], p["target"]))(h.admin("/health")[1]["push"]), (True, "telegram"))
            # nothing works: the card says so instead of dropping the push silently
            (h.home / "stub-push-missing").write_text("push\ntelegram\n")
            h.admin(f"/api/emit/{jid}", {"type": "error", "text": "again", "push": "Deploy failed again"})
            self.assertTrue(wait_for(lambda: h.admin("/health")[1]["push"]["ok"] is False))
            why = h.admin("/health")[1]["push"]["why"]
            self.assertIn("hermes-mobile-app-connector", why)
            self.assertEqual(h.poll(jid)["push"], {"ok": False, "why": why}, "shown on the card (1.1.0: only a log line)")
            self.assertEqual(h.admin("/api/cards")[1]["push"]["ok"], False)
            h.act(jid, "settings", {"values": {"push": "never"}, "scope": "card"})
            self.assertNotIn("push", h.poll(jid), "a card that never pushes doesn't nag about it")
        finally:
            h.close()

    def test_a_bad_target_name_is_ignored(self):
        hub, _ = load()
        old = hub.CFG.get("push_target")
        try:
            hub.CFG["push_target"] = ["telegram:#ops", "--config=/etc/passwd", "a b", ""]
            self.assertEqual(hub.push_targets(), ["telegram:#ops"])
            hub.CFG["push_target"] = "slack"
            self.assertEqual(hub.push_targets(), ["slack"])
            hub.CFG.pop("push_target")
            self.assertEqual(hub.push_targets(), ["push"])
        finally:
            hub.CFG.pop("push_target", None) if old is None else hub.CFG.__setitem__("push_target", old)


class TestEmailIsReadOnlyByConstruction(unittest.TestCase):
    """Item 3: triage runs only under the read-only session the plugin guards, or not at all."""

    def setUp(self):
        self.api = StubHermes()
        self.hub = Hub(api=self.api, cfg={"email": {"mail_tool": "Gmail", "read_only": True}})
        self.hub.admin("/x/email/open", {})

    def tearDown(self):
        self.hub.close(); self.api.close()

    def state(self):
        return self.hub.poll("email")["state"]

    def test_no_guard_no_run(self):
        self.assertEqual(self.hub.act("email", "triage"), (200, "failed"))
        self.assertEqual(self.api.runs, {}, "without the plugin's guard connected, no run is started at all (1.1.0 ran it on a promise)")
        s = self.state()
        self.assertEqual(s["status"], "failed"); self.assertIn("read-only", s["error"]); self.assertIn("plugin", s["error"])
        self.hub.plugin(caps="fence2")        # an older plugin without the guard is not enough either
        self.assertEqual(self.hub.act("email", "triage")[1], "failed"); self.assertEqual(self.api.runs, {})

    def test_the_run_gets_the_guarded_session_and_is_stopped_if_hermes_ignores_it(self):
        self.hub.plugin()
        self.assertEqual(self.hub.act("email", "triage"), (200, "started"))
        rid = self.api.last_run()
        body = next(c[2] for c in self.api.calls if c[1] == "/v1/runs")
        self.assertRegex(body["session_id"], r"^lc-ro-[0-9a-f]{32}$"); self.assertEqual(self.api.runs[rid]["session_id"], body["session_id"])
        self.api.finish(rid, output="[]")
        self.assertTrue(wait_for(lambda: self.state()["status"] == "idle"))
        # a Hermes that does not put the run under the session we asked for: stopped at once, and the card says why
        self.api.honour_session = False
        self.hub.plugin()
        self.assertEqual(self.hub.act("email", "triage"), (200, "failed"))
        rid2 = self.api.last_run()
        self.assertTrue(any(c[1] == f"/v1/runs/{rid2}/stop" for c in self.api.calls), "the unguarded run is stopped")
        self.assertIn("read-only", self.state()["error"])


class TestSecretsAndStateCache(unittest.TestCase):
    """Item 19."""

    def test_a_live_call_does_not_start_a_new_interpreter_for_every_poll(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from test_calls import StubVoice, TW_SECRET, EL_SECRET
        stub = StubVoice()
        h = Hub(cfg={"calls": {"elevenlabs_url": stub.url, "twilio_url": stub.url, "poll_secs": 0.1, "close_secs": 2,
                               "agent_id": "agent_test1", "phone_number_id": "phnum_test1"}})
        try:
            # count vault reads: Hermes' python is wrapped by a script that logs each vault_io.py run
            log, wrap = h.tmp / "vault-runs.log", h.tmp / "py-wrap"
            wrap.write_text(f'#!/bin/sh\necho "$2" >> "{log}"\nexec "{sys.executable}" "$@"\n'); wrap.chmod(0o755)
            cfg = json.loads(h.cfg_path.read_text()); cfg["hermes_python"] = str(wrap); h.cfg_path.write_text(json.dumps(cfg))
            h.restart()
            self.assertTrue(h.save_secret("https://api.twilio.com", TW_SECRET, "ACtest0001")[1]["ok"])
            self.assertTrue(h.save_secret("https://api.elevenlabs.io", EL_SECRET)[1]["ok"])
            st, d = wait_for(lambda: (lambda r: r if r[0] == 200 else None)(h.admin("/x/calls/new", {"to": "+15550123", "brief": "Ask about opening hours."})), timeout=8)
            cid = d["id"]
            self.assertEqual(h.act(cid, "dial", {}), (200, "dialling"))
            stub.say("conv_1", "agent", "Hello")
            self.assertTrue(wait_for(lambda: h.poll(cid)["state"]["status"] == "live"))
            log.write_text("")
            n = len(stub.keys)
            time.sleep(2.0)                                              # ~20 provider polls
            polls = len(stub.keys) - n
            resolves = log.read_text().split().count("resolve")
            self.assertGreater(polls, 10, "the call really is being polled")
            self.assertLessEqual(resolves, 1, f"{resolves} vault processes for {polls} polls: 1.1.0 started one per poll")
            self.assertEqual(stub.keys[-1], EL_SECRET)
            stub.done("conv_1")
            self.assertTrue(wait_for(lambda: h.poll(cid)["state"]["status"] == "ended"))
            for f in list(h.state.rglob("*.json")) + list(h.state.rglob("*.jsonl")) + [h.tmp / "hub.log"]:
                self.assertNotIn(EL_SECRET, f.read_text()); self.assertNotIn(TW_SECRET, f.read_text())
        finally:
            h.close(); stub.close()

    def test_saving_one_card_does_not_drop_every_other_cards_cached_state(self):
        hub, _ = load()
        cid, _card = hub.new_card("job", "Cache test")
        hub._STATE["some_other_card"] = (time.time(), {"v": 1}); hub._STATE["inbox"] = (time.time(), {"v": 1}); hub._STATE[cid] = (time.time(), {"v": 1})
        hub.upd(cid, progress={"pct": 5})
        self.assertIn("some_other_card", hub._STATE, "1.1.0 cleared the whole cache on every save")
        self.assertNotIn(cid, hub._STATE); self.assertNotIn("inbox", hub._STATE, "cards that summarise others are refreshed")
        hub._STATE.pop("some_other_card", None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
