#!/usr/bin/env python3
"""Service tests. Each class starts its own throwaway cardhub (random port, temp dirs, stub Hermes).

  python3 -m unittest discover -s tests -v        (needs aiohttp; nothing else)
"""
import json, os, re, sys, time, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import ADMIN, REPO, Hub, StubHermes, http, token, wait_for  # noqa: E402

JOB = {"id": "job1", "name": "Morning brief", "schedule": {"kind": "cron", "expr": "0 7 * * *"}, "enabled": True,
       "state": "scheduled", "last_status": "ok", "last_run_at": "2026-12-13T07:00:00+00:00", "next_run_at": "2030-01-01T07:00:00+00:00"}


class Base(unittest.TestCase):
    API = None
    HUBKW = {}

    @classmethod
    def setUpClass(cls):
        cls.api = StubHermes(**cls.API) if cls.API is not None else None
        cls.hub = Hub(api=cls.api, **cls.HUBKW)

    @classmethod
    def tearDownClass(cls):
        cls.hub.close()
        if cls.api:
            cls.api.close()

    def new_job(self, title="Test job"):
        st, d = self.hub.admin("/api/new", {"title": title})
        self.assertEqual(st, 200, d)
        return d["id"], d["card"]


class TestAuth(Base):
    HUBKW = {"apps": {"takeover": True}}

    def test_health_and_options_are_open(self):
        self.assertEqual(self.hub.anon("/health")[0], 200)
        st, _, h = self.hub.anon("/k/today", method="OPTIONS", raw=True)
        self.assertEqual(st, 204)
        self.assertNotIn("X-Admin-Key", h.get("Access-Control-Allow-Headers", ""))   # the admin key is never a browser header

    def test_every_other_route_refuses_without_credentials(self):
        cid, _ = self.new_job()
        routes = [("GET", "/k/today"), ("GET", f"/k/{cid}"), ("POST", f"/k/{cid}/act/stop"), ("POST", "/api/run"), ("POST", "/api/new"),
                  ("POST", f"/api/emit/{cid}"), ("GET", f"/api/wait/{cid}"), ("GET", "/api/outbox"), ("POST", "/api/outbox/fail"),
                  ("POST", "/api/prompt"), ("POST", "/api/notice"), ("POST", "/admin/reload"), ("GET", "/x/library/file?id=x"),
                  ("POST", "/x/today/open"), ("POST", "/x/draft/new"), ("POST", "/x/vault/open"), ("POST", "/x/takeover/open"),
                  ("GET", "/x/takeover/frame"), ("GET", "/nope"), ("POST", "/_/anything/k/today")]
        for method, path in routes:
            st, _ = self.hub.anon(path, {} if method == "POST" else None, method=method)
            self.assertEqual(st, 403, f"{method} {path} answered {st} without credentials")

    def test_wrong_and_foreign_tokens_are_refused(self):
        a, _ = self.new_job("A"); b, _ = self.new_job("B")
        self.assertEqual(self.hub.card(a, f"/k/{a}")[0], 200)
        self.assertEqual(self.hub.card(a, f"/k/{a}", tok="x" * 32)[0], 403)
        self.assertEqual(self.hub.card(a, f"/k/{a}", tok="é" * 32)[0], 403)            # non-ASCII must not crash the compare
        self.assertEqual(self.hub.card(b, f"/k/{a}", tok=token(b))[0], 403, "card B's token must not read card A")
        self.assertEqual(self.hub.card(b, f"/k/{a}/act/stop", {}, tok=token(b))[0], 403)

    def test_card_token_cannot_reach_admin_surfaces(self):
        cid, _ = self.new_job()
        for path, body in (("/api/run", {"prompt": "rm -rf", "title": "x"}), ("/api/new", {"title": "x"}), ("/admin/reload", {}),
                           ("/x/today/open", {}), ("/x/vault/open", {"kind": "payment"}), ("/x/draft/new", {"body": "x"}),
                           ("/x/takeover/open", {}), (f"/api/emit/{cid}", {"type": "log"})):
            self.assertEqual(self.hub.card(cid, path, body)[0], 403, path)
        self.assertEqual(self.hub.card(cid, "/x/library/file?id=abc")[0], 403, "a job card may not read library files")
        self.assertEqual(self.hub.card("today", "/x/library/file?id=abc")[0], 403)

    def test_admin_key_is_loopback_only_and_not_usable_through_the_proxy(self):
        self.assertEqual(self.hub.admin("/k/today")[0], 200)
        for h in ({"X-Forwarded-For": "100.64.0.9"}, {"Tailscale-User-Login": "someone@example.com"}):
            self.assertEqual(self.hub.admin("/k/today", headers=h)[0], 403, f"admin key accepted with {h}")
            self.assertEqual(self.hub.admin("/admin/reload", {}, headers=h)[0], 403)
        self.assertEqual(self.hub.anon("/k/today", headers={"X-Admin-Key": "wrong"})[0], 403)
        self.assertEqual(self.hub.admin("/admin/reload", {})[0], 200)

    def test_admin_only_card_actions(self):
        st, d = self.hub.admin("/x/draft/new", {"to": "a@example.com", "subject": "s", "body": "b"})
        did = d["id"]
        self.assertEqual(self.hub.act(did, "send")[1], "approved")
        self.assertEqual(self.hub.act(did, "mark_sent", {"message_id": "forged"})[0], 403, "a card must not report its own delivery")
        self.assertEqual(self.hub.admin(f"/k/{did}/act/mark_sent", {"message_id": "m1"})[0], 200)

    def test_unknown_card_read_creates_nothing(self):
        before = set(os.listdir(self.hub.state / "cards"))
        self.assertEqual(self.hub.card("ghost_card", "/k/ghost_card")[0], 404)
        self.assertEqual(self.hub.admin("/k/ghost_card2")[0], 404)
        self.assertEqual(set(os.listdir(self.hub.state / "cards")), before)

    def test_source_uses_constant_time_compare(self):
        src = (REPO / "plugin" / "companion" / "hub.py").read_text()
        self.assertIn("secrets.compare_digest", src)
        self.assertNotRegex(src, r"!=\s*(ADMIN_KEY|KEY)\b|==\s*(ADMIN_KEY|KEY)\b")


class TestFilesAndCards(Base):
    def test_files_are_private_and_hold_only_a_scoped_token(self):
        cid, card = self.new_job("Private")
        self.assertEqual(self.hub.mode(card), 0o600)
        self.assertEqual(self.hub.mode(self.hub.state / "cards" / cid / "meta.json"), 0o600)
        self.hub.admin(f"/api/emit/{cid}", {"type": "log", "text": "x"})
        self.assertEqual(self.hub.mode(self.hub.state / "cards" / cid / "events.jsonl"), 0o600)
        html = Path(card).read_text()
        self.assertNotIn(ADMIN, html); self.assertNotIn(self.hub.cfg["card_secret"], html)
        self.assertIn(token(cid), html)
        for f in (self.hub.state / "out").iterdir():
            self.assertNotIn(ADMIN, f.read_text(), f.name)
            self.assertEqual(self.hub.mode(f), 0o600, f.name)

    def test_card_has_csp_and_no_leftover_placeholders(self):
        _, card = self.new_job()
        html = Path(card).read_text()
        m = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)"', html)
        self.assertTrue(m, "no CSP meta tag")
        self.assertIn("default-src 'none'", m.group(1)); self.assertIn(f"connect-src {self.hub.url}", m.group(1))
        self.assertNotRegex(html, r"__BASE__|__ID__|__KEY__|<!--GLASS")

    def test_title_cannot_break_out_of_the_boot_script(self):
        st, d = self.hub.admin("/api/new", {"title": "</script><script>window.__xss=1</script>"})
        html = Path(d["card"]).read_text()
        self.assertNotIn("</script><script>window.__xss", html)

    def test_templates_have_no_inline_handlers_and_esc_covers_quotes(self):
        for f in list((REPO / "plugin" / "companion" / "templates").glob("*.html")) + list((REPO / "examples").rglob("*.html")):
            self.assertNotRegex(f.read_text(), r"\son[a-z]+\s*=", f"{f.name} has an inline event handler")
        js = (REPO / "plugin" / "companion" / "templates" / "_glass.js").read_text()
        self.assertIn("\"'\":'&#39;'", js)
        self.assertNotIn("window.setInterval=", js); self.assertNotIn("window.fetch=", js)   # no monkey-patching left

    def test_poll_delta_and_wait_wakes_immediately(self):
        cid, _ = self.new_job()
        d = self.hub.poll(cid)
        self.assertIn("cfg", d)
        d2 = self.hub.poll(cid, f"?since={d['n']}&cv={d['cv']}")
        self.assertNotIn("cfg", d2); self.assertEqual(d2["events"], [])
        import threading
        t0 = time.time(); got = {}
        th = threading.Thread(target=lambda: got.update(r=self.hub.admin(f"/api/wait/{cid}?since=0&timeout=20")[1])); th.start()
        time.sleep(0.4); self.hub.act(cid, "steer", {"text": "go left"}); th.join(10)
        self.assertLess(time.time() - t0, 3, "long-poll should wake on the tap, not on a timer")
        self.assertEqual(got["r"]["events"][0]["kind"], "steer")


class TestSettingsAndPush(Base):
    def test_schema_core_plus_app_specific(self):
        for kind, own in (("today", {"temp_unit", "forecast_hours"}), ("routines", {"default_tab", "history_dots"}),
                          ("inbox", {"allow_all", "order"}), ("library", {"sort", "page_size"})):
            self.hub.admin(f"/x/{kind}/open", {})
            ids = {f["id"] for f in self.hub.poll(kind)["cfg"]["schema"]}
            self.assertTrue(own <= ids, f"{kind}: {own - ids} missing")
            self.assertTrue({"density", "accent", "push", "push_time", "mute", "refresh"} <= ids, kind)
        st, d = self.hub.admin("/x/draft/new", {"subject": "s", "body": "b", "to": "a@example.com"})
        ids = {f["id"] for f in self.hub.poll(d["id"])["cfg"]["schema"]}
        self.assertTrue({"confirm_send", "signature"} <= ids)
        self.assertNotIn("push_time", ids, "a daily push only makes sense for one-per-install cards")
        self.assertIn("hidden_sections", {f["id"] for f in self.hub.poll("today")["cfg"]["schema"]})

    def test_save_per_kind_then_just_this_card(self):
        a, _ = self.new_job("A"); b, _ = self.new_job("B")
        st, r = self.hub.act(a, "settings", {"values": {"density": "compact", "max_steps": 30}, "scope": "kind"})
        self.assertEqual(st, 200); self.assertEqual(r["values"]["density"], "compact")
        self.assertEqual(self.hub.poll(b)["cfg"]["values"]["max_steps"], 30, "other cards of the kind follow")
        self.hub.act(b, "settings", {"values": {"density": "comfortable"}, "scope": "card"})
        self.assertEqual(self.hub.poll(b)["cfg"]["values"]["density"], "comfortable")
        self.assertEqual(self.hub.poll(b)["cfg"]["own"], ["density"])
        self.assertEqual(self.hub.poll(a)["cfg"]["values"]["density"], "compact")
        # an already-open copy learns about it on its next poll: cfg only comes back when the version moved
        cv = self.hub.poll(a)["cv"]
        self.assertNotIn("cfg", self.hub.poll(a, f"?cv={cv}"))
        self.hub.act(b, "settings", {"values": {"accent": "#ff453a"}, "scope": "kind"})
        self.assertEqual(self.hub.poll(a, f"?cv={cv}")["cfg"]["values"]["accent"], "#ff453a")
        self.hub.act(a, "settings", {"values": {}, "scope": "kind", "reset": True})

    def test_values_are_validated_and_security_settings_are_unreachable(self):
        cid, _ = self.new_job()
        st, r = self.hub.act(cid, "settings", {"values": {"density": "<script>", "accent": "javascript:1", "max_steps": 10 ** 9, "refresh": "warp",
                                                          "takeover": True, "admin_key": "x", "apps": {"takeover": True}, "push_time": "25:99"}})
        v = r["values"]
        self.assertEqual(v["density"], "comfortable"); self.assertEqual(v["accent"], "auto"); self.assertEqual(v["max_steps"], 60)
        self.assertEqual(v["refresh"], "normal")
        for bad in ("takeover", "admin_key", "apps"):
            self.assertNotIn(bad, v)
        saved = json.loads((self.hub.state / "data" / "settings.json").read_text())
        self.assertNotIn("takeover", json.dumps(saved)); self.assertNotIn("admin_key", json.dumps(saved))
        self.assertFalse(json.loads(self.hub.cfg_path.read_text())["apps"].get("takeover"))
        self.assertEqual(self.hub.mode(self.hub.state / "data" / "settings.json"), 0o600)
        self.hub.act(cid, "settings", {"values": {}, "reset": True})

    def test_an_app_cannot_declare_a_security_setting(self):
        from inproc import load
        H, _ = load()
        out = H._norm_schema([{"id": "takeover_enabled", "label": "x", "type": "toggle"}, {"id": "admin_key", "label": "x", "type": "text"},
                              {"id": "fine", "label": "ok", "type": "toggle"}], "test")
        self.assertEqual([f["id"] for f in out], ["fine"])

    def _pushes(self):
        return [c for c in self.hub.hermes_calls() if c.startswith("send -t push")]

    def test_hub_enforces_push_policy_and_mute(self):
        cid, _ = self.hub.admin("/api/new", {"title": "Pushy", "origin": "other"})[1].values()
        n0 = len(self._pushes())
        self.hub.admin(f"/api/emit/{cid}", {"type": "log", "text": "hi", "push": "info push"})
        self.assertTrue(wait_for(lambda: len(self._pushes()) == n0 + 1), "default policy 'always' should push")
        self.hub.act(cid, "settings", {"values": {"push": "failures"}, "scope": "card"})
        self.hub.admin(f"/api/emit/{cid}", {"type": "log", "text": "hi", "push": "info held"})
        self.hub.admin(f"/api/emit/{cid}", {"type": "approval", "text": "ok?", "push": "approval goes"})
        self.assertTrue(wait_for(lambda: len(self._pushes()) == n0 + 2))
        self.assertIn("approval goes", self._pushes()[-1]); self.assertNotIn("info held", " ".join(self._pushes()))
        self.hub.act(cid, "settings", {"values": {"push": "never"}, "scope": "card"})
        self.hub.admin(f"/api/emit/{cid}", {"type": "error", "text": "boom", "push": "never means never"})
        self.hub.act(cid, "settings", {"values": {"push": "always", "mute": "1h"}, "scope": "card"})
        v = self.hub.poll(cid)["cfg"]["values"]
        self.assertGreater(v["mute_until"], time.time() + 3000)
        self.hub.admin(f"/api/emit/{cid}", {"type": "log", "text": "x", "push": "muted"})
        time.sleep(1.2)
        self.assertEqual(len(self._pushes()), n0 + 2, self._pushes())
        self.assertIn("push held by settings", self.hub.logtext())
        self.hub.act(cid, "settings", {"values": {"mute": "off"}, "scope": "card"})
        self.hub.admin(f"/api/emit/{cid}", {"type": "log", "text": "x", "push": "unmuted"})
        self.assertTrue(wait_for(lambda: len(self._pushes()) == n0 + 3))

    def test_info_cards_go_to_the_plugin_outbox_when_it_is_connected(self):
        import threading
        seen = {}
        th = threading.Thread(target=lambda: seen.update(r=self.hub.admin("/api/outbox?since=0&fence=0", timeout=40)[1])); th.start()
        time.sleep(0.5)
        cid = self.hub.admin("/api/new", {"title": "Outboxed", "origin": "other"})[1]["id"]
        n0 = len(self._pushes())
        self.hub.admin(f"/api/emit/{cid}", {"type": "log", "text": "x", "push": "to the plugin"})
        th.join(10)
        self.assertEqual(seen["r"]["items"][-1]["text"], "to the plugin")
        self.assertEqual(len(self._pushes()), n0, "no phone push while the plugin takes the card")
        self.hub.admin("/api/outbox/fail", {"i": seen["r"]["items"][-1]["i"]})     # the plugin couldn't post it -> fall back
        self.assertTrue(wait_for(lambda: len(self._pushes()) == n0 + 1))


class TestFoldAway(Base):
    """The hub counts the user's messages since a card was posted, from Hermes' state.db (read-only, incremental)."""
    HUBKW = {"cfg": {"fold_interval": 0.3}}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        import sqlite3
        cls.db = sqlite3.connect(cls.hub.home / "state.db")
        cls.db.executescript("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT);"
                             "CREATE INDEX idx_messages_session_id ON messages(session_id, id);")
        for i in range(3000):      # old history the tracker must never read
            cls.db.execute("insert into messages(session_id, role, content) values('old', 'user', ?)", (f"old {i}",))
        cls.db.commit()
        time.sleep(1.0)            # first scan happens now and starts near the end

    def say(self, session, role, text):
        self.db.execute("insert into messages(session_id, role, content) values(?,?,?)", (session, role, text)); self.db.commit()

    def fold(self, cid):
        d = self.hub.poll(cid)
        return d["retired"], d["msgs_after"]

    def test_counts_user_messages_after_the_card_and_retires_it(self):
        cid, card = self.new_job("Fold me")
        other, other_card = self.new_job("Other chat")
        self.assertEqual(self.fold(cid), (False, None), "never posted in a chat: no count, only the governor applies")
        self.say("s1", "user", "do the thing")
        self.say("s1", "assistant", f'On it.\n\n::preview{{file="{card}"}}')
        self.say("s2", "assistant", f'::preview{{file="{other_card}"}}')
        self.assertTrue(wait_for(lambda: self.fold(cid) == (False, 0)), self.fold(cid))
        for i in range(4):
            self.say("s1", "user", f"next {i}"); self.say("s1", "assistant", "ok"); self.say("s1", "tool", "x")
        self.say("s9", "user", "a different chat does not count")
        self.assertTrue(wait_for(lambda: self.fold(cid) == (False, 4)), self.fold(cid))
        self.say("s1", "user", "fifth")
        self.assertTrue(wait_for(lambda: self.fold(cid) == (True, 5)), "default: fold after 5 of your messages")
        self.assertEqual(self.fold(other), (False, 0))
        # the setting: 10, never, 3
        self.assertIn("fold_after", {f["id"] for f in self.hub.poll(cid)["cfg"]["schema"]})
        self.hub.act(cid, "settings", {"values": {"fold_after": "10"}, "scope": "card"}); self.assertEqual(self.fold(cid), (False, 5))
        self.hub.act(cid, "settings", {"values": {"fold_after": "never"}, "scope": "card"}); self.assertEqual(self.fold(cid), (False, 5))
        self.hub.act(cid, "settings", {"values": {"fold_after": "3"}, "scope": "card"}); self.assertEqual(self.fold(cid), (True, 5))
        # posted again later: the count restarts from the latest post
        self.say("s1", "assistant", f'Here it is again ::preview{{file="{card}"}}')
        self.assertTrue(wait_for(lambda: self.fold(cid) == (False, 0)))
        # a finished card folds after one message, whatever the setting
        self.hub.act(cid, "settings", {"values": {"fold_after": "never"}, "scope": "card"})
        self.hub.admin(f"/api/emit/{cid}", {"type": "result", "summary": "done"})
        self.say("s1", "user", "thanks")
        self.assertTrue(wait_for(lambda: self.fold(cid) == (True, 1)), self.fold(cid))
        # incremental: the cursor is persisted, starts near the end, and survives a restart
        st = json.loads((self.hub.state / "data" / "fold.json").read_text())
        self.assertGreater(st["last_id"], 3000); self.assertEqual(st["cards"][cid]["n"], 1)
        self.hub.restart()
        self.assertEqual(self.fold(cid), (True, 1))
        self.say("s2", "user", "one"); self.assertTrue(wait_for(lambda: self.fold(other) == (False, 1)))

    def test_first_scan_starts_near_the_end_and_db_is_opened_read_only(self):
        src = (REPO / "plugin" / "companion" / "hub.py").read_text()
        self.assertIn('mode=ro', src[src.index("def _fold_scan"):src.index("def _fold_load")])
        self.assertIn("where id > ?", src[src.index("def _fold_scan"):src.index("def _fold_load")], "only rows after the cursor are read")


class TestRunsAuthority(Base):
    """Stock Hermes (approvals.mode: smart) under session authority: exact bodies or a 400."""
    API = {"authority": True}

    def start_run(self):
        st, d = self.hub.admin("/api/run", {"prompt": "do the thing", "title": "Run test", "origin": "other"})
        self.assertEqual(st, 200, d)
        rid = d["run_id"]
        wait_for(lambda: self.api.runs[rid]["streams"] > 0)
        return d["id"], rid

    def test_approval_and_clarify_use_the_real_protocol(self):
        cid, rid = self.start_run()
        self.assertTrue(self.api.runs[rid]["idem"], "POST /v1/runs should carry an Idempotency-Key")
        self.api.send(rid, "tool.started", tool="terminal", preview="ls", tool_call_id="c1")
        self.api.send(rid, "approval.request", prompt_id="p-77", execution_generation=4, command="rm -rf build", description="delete build dir",
                      choices=["once", "session", "always", "deny"])
        d = wait_for(lambda: (lambda x: x if x.get("approval") else None)(self.hub.poll(cid)))
        self.assertEqual(d["approval"]["choices"], ["once", "session", "always", "deny"])
        self.assertNotIn("request_id", d["approval"], "protocol ids stay server-side")
        self.assertEqual(self.hub.act(cid, "approval", {"choice": "hack"})[0], 400)
        st, t = self.hub.act(cid, "approval", {"choice": "session"})
        self.assertEqual(st, 200, t)
        body = [c for c in self.api.calls if c[1].endswith("/approval")][-1][2]
        self.assertEqual(body, {"request_id": "p-77", "execution_generation": 4, "choice": "session"})
        self.assertIsNone(self.hub.poll(cid)["approval"])
        # clarify: a real question, answered through POST /clarify, not a steer
        self.api.send(rid, "clarify.request", prompt_id="q-9", execution_generation=4, question="Which env?", choices=["staging", "prod"])
        d = wait_for(lambda: (lambda x: x if x.get("question") else None)(self.hub.poll(cid)))
        self.assertEqual(d["question"]["options"], ["staging", "prod"])
        self.hub.act(cid, "answer", {"text": "staging"})
        body = [c for c in self.api.calls if c[1].endswith("/clarify")][-1][2]
        self.assertEqual(body, {"request_id": "q-9", "execution_generation": 4, "answer": "staging"})
        self.assertFalse([c for c in self.api.calls if c[1].endswith("/steer")], "an answered clarify must not also steer")
        # settled events from another surface clear the card
        self.api.send(rid, "approval.request", prompt_id="p-78", execution_generation=4, description="second")
        wait_for(lambda: self.hub.poll(cid).get("approval"))
        self.api.send(rid, "approval.settled", prompt_id="p-78")
        self.assertTrue(wait_for(lambda: self.hub.poll(cid).get("approval") is None))
        self.api.send(rid, "clarify.request", prompt_id="q-10", execution_generation=4, question="Sure?")
        wait_for(lambda: self.hub.poll(cid).get("question"))
        self.api.send(rid, "clarify.settled", prompt_id="q-10")
        self.assertTrue(wait_for(lambda: self.hub.poll(cid).get("question") is None))
        self.api.finish(rid, output="all done")
        self.assertTrue(wait_for(lambda: self.hub.poll(cid)["phase"] == "done"))

    def test_a_300kb_event_line_does_not_break_the_stream(self):
        cid, rid = self.start_run()
        big = "x" * 300_000
        self.api.send(rid, "tool.completed", tool_call_id="c1", preview=big)
        self.api.finish(rid, output="END-" + big)
        d = wait_for(lambda: (lambda x: x if x["phase"] == "done" else None)(self.hub.poll(cid)), timeout=15)
        self.assertTrue(d, self.hub.logtext()[-800:])
        self.assertTrue(d["result"]["summary"].endswith("x"))
        self.assertNotIn("Chunk too big", self.hub.logtext())

    def test_a_dropped_stream_is_reattached(self):
        cid, rid = self.start_run()
        self.api.send(rid, "tool.started", tool="t", preview="first", tool_call_id="a")
        wait_for(lambda: self.hub.poll(cid)["n"] >= 2)
        self.api.drop_stream(rid)
        self.assertTrue(wait_for(lambda: self.api.runs[rid]["streams"] >= 2, timeout=15), "hub should re-subscribe")
        self.api.send(rid, "tool.started", tool="t", preview="first", tool_call_id="a")       # replay must not duplicate
        self.api.finish(rid)
        d = wait_for(lambda: (lambda x: x if x["phase"] == "done" else None)(self.hub.poll(cid)))
        self.assertEqual(len([e for e in d["events"] if e["kind"] == "step"]), 1)

    def test_restart_reconciles_orphaned_runs(self):
        live, rid_live = self.start_run()
        gone, rid_gone = self.start_run()
        finished, rid_fin = self.start_run()
        self.hub.stop()
        self.api.runs[rid_fin].update(status="completed", output="finished while we were down")
        del self.api.runs[rid_gone]
        n = self.api.runs[rid_live]["streams"]
        self.hub.start()
        self.assertTrue(wait_for(lambda: self.hub.poll(finished)["phase"] == "done"))
        self.assertEqual(self.hub.poll(finished)["result"]["summary"], "finished while we were down")
        self.assertTrue(wait_for(lambda: self.hub.poll(gone)["phase"] == "interrupted"))
        self.assertTrue(wait_for(lambda: self.api.runs[rid_live]["streams"] > n), "the live run should be re-attached")
        self.assertEqual(self.hub.poll(live)["phase"], "running")
        self.api.finish(rid_live)
        self.assertTrue(wait_for(lambda: self.hub.poll(live)["phase"] == "done"))

    def test_run_card_appears_in_inbox_and_the_inbox_never_gets_its_token(self):
        cid, rid = self.start_run()
        self.api.send(rid, "approval.request", prompt_id="p-1", execution_generation=1, description="send it?", choices=["once", "deny"])
        wait_for(lambda: self.hub.poll(cid).get("approval"))
        self.hub.admin("/x/inbox/open", {})
        st, raw, _ = self.hub.card("inbox", "/k/inbox?post=" + self.hub.post("inbox"), raw=True)
        self.assertNotIn(token(cid).encode(), raw, "the inbox state must never carry another card's token")
        it = next(i for i in json.loads(raw)["state"]["items"] if i["id"] == "generic:" + cid)
        self.assertNotIn("tok", it); self.assertNotIn("owner_cid", it)
        self.assertEqual(self.hub.card("inbox", f"/k/{cid}/act/approval", {"choice": "once"}, tok=token("inbox"))[0], 403)
        self.assertEqual(self.hub.admin(f"/k/{cid}/act/approval", {"choice": "once"})[0], 403, "the admin key alone can't approve a job")
        self.assertEqual(self.hub.act(cid, "approval", {"choice": "once"})[0], 200, "a tap in the job card itself")
        self.api.finish(rid)


class TestRunsLegacy(Base):
    """The older bridge: approval.request carries request_id, the answer is {choice, request_id}, no /clarify."""
    API = {"authority": False}

    def test_legacy_approval_body_and_steer_fallback_for_questions(self):
        st, d = self.hub.admin("/api/run", {"prompt": "x", "title": "Legacy"})
        cid, rid = d["id"], d["run_id"]
        wait_for(lambda: self.api.runs[rid]["streams"] > 0)
        self.api.send(rid, "approval.request", request_id="r-1", command="deploy", choices=["once", "deny"])
        wait_for(lambda: self.hub.poll(cid).get("approval"))
        self.assertEqual(self.hub.act(cid, "approval", {"choice": "once"})[0], 200)
        self.assertEqual([c for c in self.api.calls if c[1].endswith("/approval")][-1][2], {"choice": "once", "request_id": "r-1"})
        self.hub.admin(f"/api/emit/{cid}", {"type": "question", "text": "Which?", "options": ["a", "b"]})
        self.hub.act(cid, "answer", {"text": "a"})
        self.assertTrue(wait_for(lambda: [c for c in self.api.calls if c[1].endswith("/steer")]))
        self.api.finish(rid)


class TestRoutines(Base):
    API = {"authority": True, "jobs": [dict(JOB), {**JOB, "id": "job2", "name": "Payroll export", "schedule": {"kind": "cron", "expr": "0 * * * *"}}]}
    HUBKW = {"cfg": {"protected_jobs": ["payroll"]}}

    def test_list_and_actions_go_through_the_http_api(self):
        self.hub.admin("/x/routines/open", {})
        s = self.hub.poll("routines")["state"]
        self.assertEqual(s["source"], "Hermes API"); self.assertEqual(s["total"], 2)
        self.assertEqual(self.hub.act("routines", "pause", {"id": "job1"})[1], "Paused.")
        self.assertIn(("POST", "/api/jobs/job1/pause", None), self.api.calls)
        self.assertEqual(self.hub.act("routines", "run", {"id": "job1"})[1], "Started.")
        self.assertIn(("POST", "/api/jobs/job1/run", None), self.api.calls)
        self.assertFalse([c for c in self.hub.hermes_calls() if c.startswith("cron")], "the CLI must not be used when the API works")
        self.assertEqual(self.hub.act("routines", "run", {"id": "job2"})[0], 403, "protected jobs are read-only")
        self.assertTrue(wait_for(lambda: next(j for j in self.hub.poll("routines")["state"]["jobs"] if j["id"] == "job1")["paused"]))


class TestRoutinesCli(Base):
    HUBKW = {"jobs": [dict(JOB), {**JOB, "id": "h", "name": "Hourly", "schedule": {"kind": "cron", "expr": "0 * * * *"}},
                      {**JOB, "id": "r", "name": "Range", "schedule": {"kind": "cron", "expr": "0 9-17 * * *"}},
                      {**JOB, "id": "w", "name": "Weekdays", "schedule": {"kind": "cron", "expr": "40 15,16 * * 1-5"}},
                      {**JOB, "id": "odd", "name": "Odd", "schedule": {"kind": "cron", "expr": "*/7 3 L * ?"}},
                      {**JOB, "id": "bad", "name": "Broken", "schedule": {"kind": "cron", "expr": "not a cron"}, "last_status": "error",
                       "last_error": "exit code 127", "next_run_at": "garbage"}]}

    def test_cron_expressions_that_used_to_crash(self):
        self.hub.admin("/x/routines/open", {})
        st, d = self.hub.card("routines", "/k/routines")
        self.assertEqual(st, 200)
        by = {j["id"]: j for j in d["state"]["jobs"]}
        self.assertEqual(by["h"]["schedule"], "every hour at :00")
        self.assertEqual(by["r"]["schedule"], "hourly 09:00–17:00")
        self.assertEqual(by["w"]["schedule"], "weekdays at 15:40, 16:40")
        self.assertEqual(by["job1"]["schedule"], "daily at 07:00")
        self.assertEqual(by["odd"]["schedule"], "*/7 3 L * ?")           # unusual: shown raw, never a crash
        self.assertEqual(by["bad"]["schedule"], "not a cron"); self.assertFalse(by["bad"]["ok"]); self.assertIsNone(by["bad"]["next_run"])
        self.assertEqual(d["state"]["source"], "jobs.json")

    def test_cli_fallback_without_an_api_key(self):
        self.hub.admin("/x/routines/open", {})
        self.assertEqual(self.hub.act("routines", "pause", {"id": "job1"})[1], "Paused.")
        self.assertTrue(wait_for(lambda: "cron pause job1" in self.hub.hermes_calls()))

    def test_timestamps_honour_their_offset_across_dst(self):
        from inproc import load
        load()
        from apps import routines as R
        # the same instant written with a summer and a winter offset, and in UTC
        self.assertEqual(R.parse_ts("2026-07-01T09:00:00+01:00"), R.parse_ts("2026-07-01T08:00:00+00:00"))
        self.assertEqual(R.parse_ts("2026-07-01T08:00:00Z"), 1782892800.0)
        self.assertEqual(R.parse_ts("2026-12-01T09:00:00+00:00") - R.parse_ts("2026-12-01T09:00:00+01:00"), 3600)
        now = R.parse_ts("2026-07-01T08:00:00+00:00")
        self.assertEqual(R.rel_time("2026-07-01T11:00:00+01:00", now=now), "in 2h")       # the old code said 3h in summer
        self.assertEqual(R.rel_time("2026-07-01T07:00:00+01:00", past=True, now=now), "2h ago")
        self.assertIsNone(R.rel_time("garbage"))
        for expr in ("0 * * * *", "0 9-17 * * *", "5 4 * * sun", "0 0 1,15 * *", "@daily", "", "* * * * *", "0 0 31 2 *"):
            self.assertIsInstance(R.cron_to_words(expr), str)


class TestDraftVaultInbox(Base):
    def test_draft_flow_with_attachments_and_inbox(self):
        st, d = self.hub.admin("/x/draft/new", {"to": "a@example.com", "subject": "Hi", "body": "Hello", "attachments": ["/tmp/report.pdf"]})
        did = d["id"]
        s = self.hub.poll(did)["state"]
        self.assertEqual(s["attachments"], [{"name": "report.pdf"}], "the card sees names, never paths")
        self.hub.admin("/x/inbox/open", {})
        self.assertTrue(any(i["id"] == "draft:" + did for i in self.hub.poll("inbox")["state"]["items"]), "drafts awaiting Send are in the inbox")
        self.assertEqual(self.hub.act(did, "save", {"body": "Edited"})[0], 200)
        self.assertEqual(self.hub.act(did, "send", {})[1], "approved")
        ev = self.hub.admin(f"/api/wait/{did}?since=0&timeout=1")[1]["events"]
        self.assertEqual(ev[-1]["payload"]["attachments"], ["/tmp/report.pdf"], "the agent gets the attachment paths to send")
        self.assertEqual(ev[-1]["payload"]["body"], "Edited")
        self.assertEqual(self.hub.act(did, "send", {})[0], 409)
        self.assertFalse(any(i["id"] == "draft:" + did for i in self.hub.poll("inbox")["state"]["items"]))

    def test_vault_save_list_and_single_use(self):
        st, d = self.hub.admin("/x/vault/open", {"kind": "login", "origin": "https://example.com", "label": "Example"})
        vid, card = d["id"], d["card"]
        self.assertEqual(self.hub.mode(card), 0o600)
        vtok = re.search(r'"vtok":\s*"([^"]+)"', Path(card).read_text()).group(1)
        hd = {"X-Vault-Token": vtok}
        other = self.hub.admin("/x/vault/open", {"kind": "login", "origin": "https://other.example", "label": "Other"})[1]["id"]
        self.assertEqual(self.hub.card(other, f"/x/vault/submit/{vid}", {"identifier": "me", "password": "pw", "password2": "pw"}, headers=hd)[0], 403,
                         "another vault card must not submit this form")
        self.assertEqual(self.hub.card(vid, f"/x/vault/submit/{vid}", {"identifier": "me", "password": "pw", "password2": "pw"}, headers={"X-Vault-Token": "nope"})[0], 403)
        st, r = self.hub.card(vid, f"/x/vault/submit/{vid}", {"identifier": "me@example.com", "password": "s3cret-pw", "password2": "s3cret-pw"}, headers=hd)
        self.assertTrue(r.get("ok"), r)
        self.assertEqual(self.hub.poll(vid)["state"]["phase"], "saved")
        self.assertNotIn(vtok, Path(card).read_text(), "the form token is burned from the card file")
        self.assertEqual(self.hub.card(vid, f"/x/vault/submit/{vid}", {"identifier": "x", "password": "y", "password2": "y"}, headers=hd)[0], 410)
        for f in list(self.hub.state.rglob("*.json")) + list(self.hub.state.rglob("*.jsonl")) + [self.hub.tmp / "hub.log"]:
            self.assertNotIn("s3cret-pw", f.read_text(), f"secret leaked into {f.name}")

    def test_plugin_app_dir_hooks(self):
        h = Hub(cfg={"app_dirs": [str(REPO / "examples" / "hello")]})
        try:
            self.assertIn("hello", h.anon("/health")[1]["apps"])
            h.act("hello", "ask")
            self.assertTrue(any(i["app"] == "hello" for i in h.poll("inbox")["state"]["items"]))
            self.assertTrue(any(s["id"] == "hello" for s in h.poll("today")["state"]["sections"]))
            h.act("hello", "settings", {"values": {"name": "Sam", "shout": True}})
            self.assertEqual(h.poll("hello")["state"]["greeting"], "Hello, SAM!")
        finally:
            h.close()

    def test_one_broken_app_does_not_stop_the_hub(self):
        import tempfile
        d = Path(tempfile.mkdtemp()); (d / "apps").mkdir(); (d / "templates").mkdir()
        (d / "apps" / "broken.py").write_text("import a_module_that_does_not_exist\nKINDS=['broken']\n")
        h = Hub(cfg={"app_dirs": [str(d)]})
        try:
            st, hl = h.anon("/health")
            self.assertEqual(st, 200); self.assertIn("today", hl["apps"]); self.assertEqual(hl["failed"], ["broken"])
        finally:
            h.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
