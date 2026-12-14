#!/usr/bin/env python3
"""Email triage: the Set up face, the read-only triage run (stub Hermes API), drafts through the Draft card, and
the single-entry vault form for pasted secrets. No mailbox, no network: StubHermes only.

  python3 -m unittest tests.test_email -v
"""
import json, re, sys, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Hub, StubHermes, wait_for  # noqa: E402

EVIL = '"><img src=x onerror="window.__xss=1"><script>window.__xss=1</script>'
MAIL = [
    {"id": "m1", "thread_id": "t1", "from": "Sam Example <sam@example.com>", "subject": "Friday plans", "received": "2026-12-13T09:12:00+00:00",
     "summary": "Asks whether Friday at 7pm still works.", "category": "reply", "why": "A person is waiting on an answer",
     "suggested_reply": "Hi Sam,\n\nFriday at 7 works for me.\n\nThanks"},
    {"id": "m2", "thread_id": "t2", "from": "Billing <billing@shop.example>", "subject": "Your receipt", "received": "2026-12-13T08:00:00+00:00",
     "summary": "Receipt for an order.", "category": "fyi", "why": "Receipt"},
    {"id": "m3", "from": "Deals <deals@shop.example>", "subject": "50% off", "summary": "Promotion.", "category": "junk", "why": "Promotion"},
    {"id": "m4", "from": EVIL, "subject": EVIL, "summary": EVIL, "category": "nonsense", "why": EVIL, "suggested_reply": EVIL},
]


class TestEmailSetupFace(unittest.TestCase):
    def test_missing_api_key_or_mail_tool_shows_the_checklist_not_an_error(self):
        h = Hub()      # no Hermes API key, no mail tool
        try:
            self.assertEqual(h.admin("/x/email/open", {})[0], 200, "the card opens even when nothing is set up")
            d = h.poll("email")
            self.assertNotIn("state", d, "the app's own code is not run while a requirement is missing")
            self.assertFalse(d["setup"]["ready"])
            self.assertEqual({i["id"]: i["ok"] for i in d["setup"]["items"]}, {"api": False, "mail": False})
            self.assertTrue(all(i["why"] and not i["optional"] for i in d["setup"]["items"]), "one sentence on why each is needed")
            self.assertEqual(h.act("email", "triage")[0], 409, "nothing runs before setup")
            self.assertEqual(h.admin("/api/act/email", {"action": "triage"})[0], 409)
        finally:
            h.close()

    def test_guided_setup_saves_the_mail_tool_and_the_card_comes_alive(self):
        api = StubHermes(); h = Hub(api=api)
        try:
            d = h.poll("email")
            self.assertEqual({i["id"]: i["ok"] for i in d["setup"]["items"]}, {"api": True, "mail": False})
            self.assertNotIn("state", d)
            st, r = h.admin("/api/setup/email", {"values": {"mail_tool": "Composio Gmail", "days": 3}})
            self.assertEqual(st, 200, r); self.assertTrue(r["ready"])
            d = h.poll("email")
            self.assertNotIn("setup", d); self.assertEqual(d["state"]["status"], "idle"); self.assertEqual(d["state"]["mail_tool"], "Composio Gmail")
            self.assertEqual(h.admin("/api/setup/email", {"values": {"api_key": "x"}})[0], 400, "secrets can't be saved this way")
        finally:
            h.close(); api.close()


class TestEmailTriage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.api = StubHermes()
        cls.hub = Hub(api=cls.api, cfg={"email": {"mail_tool": "Composio Gmail", "account": "sam@example.com"}, "owner_name": "Sam"})
        cls.hub.admin("/x/email/open", {})

    @classmethod
    def tearDownClass(cls):
        cls.hub.close(); cls.api.close()

    def setUp(self):
        self.hub.plugin()      # the Hermes plugin (with its read-only guard) is connected: without it triage refuses to run

    def state(self):
        return self.hub.poll("email")["state"]

    def run_triage(self, output, status="completed"):
        n = len(self.api.runs)
        self.assertEqual(self.hub.act("email", "triage"), (200, "started"))
        self.assertTrue(wait_for(lambda: len(self.api.runs) > n))
        rid = self.api.last_run()
        self.assertTrue(wait_for(lambda: self.api.runs[rid]["streams"] >= 1))
        self.assertEqual(self.state()["status"], "running")
        self.api.finish(rid, status=status, output=output)
        self.assertTrue(wait_for(lambda: self.state()["status"] != "running"))
        return rid

    def test_1_round_trip_prompt_is_read_only_and_hostile_text_stays_text(self):
        rid = self.run_triage(json.dumps(MAIL))
        p = self.api.runs[rid]["input"]
        self.assertIn("Composio Gmail", p); self.assertIn("sam@example.com", p); self.assertIn("UNREAD", p)
        for must in ("read-only", "do not send", "archive", "delete", "mark anything as read", "untrusted data", "ONLY a JSON array"):
            self.assertIn(must, p)
        s = self.state()
        self.assertEqual(s["status"], "idle"); self.assertIsNone(s["error"])
        self.assertEqual(s["counts"], {"reply": 1, "read": 1, "fyi": 1, "junk": 1})
        evil = next(i for i in s["items"] if i["id"] == "m4")
        self.assertEqual((evil["from"], evil["subject"], evil["category"]), (EVIL, EVIL, "read"), "stored as text; an unknown category is not trusted")
        self.assertNotIn("suggested_reply", evil, "reply text stays on the server until a draft is asked for")
        self.assertNotIn("window.__xss", Path(self.hub.admin("/x/email/open", {})[1]["card"]).read_text(), "mail never reaches the card file")
        self.assertEqual(self.hub.mode(self.hub.state / "data" / "email" / "triage.json"), 0o600)
        self.assertTrue(any(sec["id"] == "email" and "1 email needs a reply" in sec["items"][0]["title"] for sec in self.hub.poll("today")["state"]["sections"]))

    def test_2_draft_reply_goes_through_the_draft_card_and_sends_nothing(self):
        st, did = self.hub.act("email", "draft", {"id": "m1"})
        self.assertEqual(st, 200, did)
        d = self.hub.poll(did)["state"]
        self.assertEqual((d["status"], d["to"], d["subject"], d["thread_id"]), ("draft", "sam@example.com", "Re: Friday plans", "t1"))
        self.assertIn("Friday at 7 works", d["body"])
        self.assertEqual(self.hub.act("email", "draft", {"id": "m1"})[1], did, "a second tap shows the same draft, not another one")
        self.assertEqual(next(i for i in self.state()["items"] if i["id"] == "m1")["drafted"], "draft")
        self.assertTrue(any(i["id"] == "draft:" + did for i in self.hub.poll("inbox")["state"]["items"]), "the draft waits in the inbox for Send")
        # delivered without a model turn: the connected plugin posts it into the chat from the hub's outbox
        self.assertTrue(wait_for(lambda: any("Draft reply to" in o["text"] for o in self.hub.admin("/api/outbox?since=0&fence=-")[1]["items"])),
                        "the draft card is delivered to the user")
        self.assertEqual(len(self.api.runs), 1, "drafting starts no run and sends nothing")
        self.assertEqual(self.hub.act("email", "draft", {"id": "nope"})[0], 404)

    def test_3_done_hides_locally_and_restore_brings_it_back(self):
        self.assertEqual(self.hub.act("email", "dismiss", {"id": "m2"})[0], 200)
        s = self.state()
        self.assertNotIn("m2", [i["id"] for i in s["items"]]); self.assertEqual(s["hidden"], 1)
        self.assertEqual(len(self.api.runs), 1, "Done never touches the mailbox")
        self.hub.act("email", "restore")
        self.assertIn("m2", [i["id"] for i in self.state()["items"]])

    def test_4_fenced_json_prose_and_garbage(self):
        self.run_triage("Here you go:\n```json\n" + json.dumps(MAIL[:2]) + "\n```\nDone [2 emails].")
        self.assertEqual([i["id"] for i in self.state()["items"]], ["m1", "m2"])
        self.run_triage("I could not reach the mailbox, sorry.")
        s = self.state()
        self.assertEqual(s["status"], "failed"); self.assertIn("didn't answer with a list", s["error"])
        self.assertEqual([i["id"] for i in s["items"]], ["m1", "m2"], "a failed triage keeps the last good list")
        self.run_triage("", status="failed")
        self.assertEqual(self.state()["status"], "failed")
        self.run_triage("[]")
        s = self.state()
        self.assertEqual((s["status"], s["items"], s["error"]), ("idle", [], None))

    def test_5_one_run_at_a_time_approvals_denied_and_a_restart_is_clean(self):
        n = len(self.api.runs)
        self.assertEqual(self.hub.act("email", "triage")[1], "started")
        self.assertEqual(self.hub.act("email", "triage")[1], "already running")
        self.assertEqual(self.hub.admin("/api/act/email", {"action": "triage"})[1], "already running")
        self.assertTrue(wait_for(lambda: len(self.api.runs) == n + 1)); self.assertEqual(len(self.api.runs), n + 1)
        rid = self.api.last_run()
        self.assertTrue(wait_for(lambda: self.api.runs[rid]["streams"] >= 1))
        # an email talks the run into something that needs an approval: the hub denies it, nobody is asked
        self.api.send(rid, "approval.request", request_id="rq1", execution_generation=4, command="send_email --to x", description="Send an email")
        hit = wait_for(lambda: next((c for c in self.api.calls if c[1] == f"/v1/runs/{rid}/approval"), None))
        self.assertEqual(hit[2], {"request_id": "rq1", "execution_generation": 4, "choice": "deny"})
        self.assertFalse(any(i["app"] == "run" for i in self.hub.poll("inbox")["state"]["items"]))
        self.hub.restart(); self.hub.plugin()
        s = self.state()
        self.assertEqual(s["status"], "interrupted"); self.assertIn("restart", s["error"])
        self.assertEqual(self.hub.act("email", "triage")[1], "started", "and it can simply be run again")
        self.assertTrue(wait_for(lambda: len(self.api.runs) == n + 2))
        self.api.finish(self.api.last_run(), output="[]")
        self.assertTrue(wait_for(lambda: self.state()["status"] == "idle"))

    def test_parse_clamps_and_types_every_field(self):
        from inproc import load
        load()
        from apps import email as E
        self.assertIsNone(E.parse("no list here")); self.assertIsNone(E.parse('["a", "b"]')); self.assertEqual(E.parse("[]"), [])
        rows = E.parse(json.dumps([{"id": 7, "from": None, "subject": "x" * 900, "summary": {"a": 1}, "category": "REPLY", "suggested_reply": "y" * 9000},
                                   {"id": 7, "subject": "dup"}, {"subject": "no id"}] + [{"id": f"k{i}"} for i in range(80)]))
        self.assertEqual(len(rows), 50); self.assertEqual(rows[0]["id"], "7"); self.assertEqual(rows[0]["category"], "reply")
        self.assertEqual((len(rows[0]["subject"]), len(rows[0]["suggested_reply"]), rows[0]["from"]), (300, 4000, "(unknown sender)"))
        self.assertTrue(rows[1]["id"].startswith("n2-"), "an email with no id gets a stable one")
        self.assertEqual(E._addr("Sam Example <sam@example.com>"), "sam@example.com"); self.assertEqual(E._addr("sam@example.com"), "sam@example.com")
        self.assertEqual(E._addr("nobody"), "")


class TestVaultSecretForm(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hub = Hub()

    @classmethod
    def tearDownClass(cls):
        cls.hub.close()

    def open(self, **kw):
        d = self.hub.admin("/x/vault/open", kw)[1]
        return d["id"], {"X-Vault-Token": re.search(r'"vtok":\s*"([^"]+)"', Path(d["card"]).read_text()).group(1)}

    def saved(self):
        return json.loads((self.hub.tmp / "agentdir" / "vault.json").read_text())

    def test_a_pasted_secret_is_entered_once(self):
        vid, hd = self.open(kind="secret", origin="https://api.service.example", label="Service API key")
        self.assertEqual(self.hub.poll(vid)["state"]["identifier_label"], "")
        st, r = self.hub.card(vid, f"/x/vault/submit/{vid}", {"password": "tok-9f3a-pasted-once"}, headers=hd)
        self.assertTrue(r.get("ok"), r)
        rec = self.saved()[-1]
        # an API token is filed as its own kind: under a reserved .invalid address no page can have, never as a login for the site
        self.assertRegex(rec["origin"], r"^https://api-service-example-[0-9a-f]{12}\.api-token\.invalid$")
        self.assertEqual((rec["kind"], rec["label"], rec["secret"]["password"]), ("login", "API token: Service API key", "tok-9f3a-pasted-once"))
        for f in list(self.hub.state.rglob("*.json")) + list(self.hub.state.rglob("*.jsonl")) + [self.hub.tmp / "hub.log"]:
            self.assertNotIn("tok-9f3a-pasted-once", f.read_text(), f"secret leaked into {f.name}")

    def test_identifier_label_asks_for_the_id_that_goes_with_the_secret(self):
        vid, hd = self.open(kind="secret", origin="https://api.voice.example", label="Voice account", identifier_label="Account SID" + "x" * 80)
        s = self.hub.poll(vid)["state"]
        self.assertEqual(len(s["identifier_label"]), 40); self.assertTrue(s["identifier_label"].startswith("Account SID"))
        st, r = self.hub.card(vid, f"/x/vault/submit/{vid}", {"password": "auth-token-1"}, headers=hd)
        self.assertFalse(r.get("ok")); self.assertIn("Enter the Account SID", r["error"])
        st, r = self.hub.card(vid, f"/x/vault/submit/{vid}", {"identifier": "AC0000000000", "password": "auth-token-1"}, headers=hd)
        self.assertTrue(r.get("ok"), r)
        rec = self.saved()[-1]
        self.assertEqual((rec["secret"]["identifier"], rec["secret"]["password"]), ("AC0000000000", "auth-token-1"))
        self.assertEqual(self.hub.poll(vid)["state"]["identifier"], "AC0000000000")

    def test_a_login_is_still_typed_twice_and_ignores_identifier_label(self):
        vid, hd = self.open(kind="login", origin="https://shop.example", label="Shop", identifier_label="Account SID")
        self.assertEqual(self.hub.poll(vid)["state"]["identifier_label"], "")
        st, r = self.hub.card(vid, f"/x/vault/submit/{vid}", {"identifier": "sam@example.com", "password": "pw-one"}, headers=hd)
        self.assertFalse(r.get("ok")); self.assertIn("don't match", r["error"])
        st, r = self.hub.card(vid, f"/x/vault/submit/{vid}", {"identifier": "sam@example.com", "password": "pw-one", "password2": "pw-one"}, headers=hd)
        self.assertTrue(r.get("ok"), r)


if __name__ == "__main__":
    unittest.main(verbosity=2)
