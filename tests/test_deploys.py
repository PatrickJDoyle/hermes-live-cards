#!/usr/bin/env python3
"""Deploys card, against stubbed Coolify and GitHub APIs (tests/harness.py StubSite). Nothing real is called."""
import json, sys, time, unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Hub, StubSite, wait_for  # noqa: E402


def iso(ago):
    return datetime.fromtimestamp(time.time() - ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(rid, sha, conclusion="success", status="completed", ago=600, title="Fix the header"):
    return {"id": rid, "name": "Deploy", "display_title": title, "head_branch": "main", "head_sha": sha, "status": status, "conclusion": conclusion,
            "workflow_id": 7, "run_started_at": iso(ago), "created_at": iso(ago), "updated_at": iso(ago - 60), "html_url": f"https://github.example/runs/{rid}"}


class Fakes:
    """One stub per provider, so each has its own origin (and so its own token)."""

    def __init__(self):
        self.runs = [run(103, "c" * 40, ago=300, title="Add the pricing page"), run(102, "b" * 40, ago=4000), run(101, "a" * 40, ago=9000, title="Bump deps")]
        self.gh = StubSite(self.github)
        self.cool = StubSite(self.coolify)

    def close(self):
        self.gh.close(); self.cool.close()

    def github(self, method, path, query, body, headers):
        if headers.get("Authorization") != "Bearer gh-token":
            return 401, {"message": "Bad credentials"}
        if method == "GET" and path == "/repos/acme/web/actions/runs":
            return 200, {"total_count": len(self.runs), "workflow_runs": self.runs}
        if method == "POST" and path.endswith("/rerun"):
            return 201, {}
        return None

    def coolify(self, method, path, query, body, headers):
        if headers.get("Authorization") != "Bearer cool-token":
            return 401, {"message": "Unauthenticated."}
        if method == "GET" and path == "/api/v1/applications":
            return 200, [{"uuid": "app1", "name": "api", "status": "running:healthy", "git_branch": "main"}]
        if method == "GET" and path == "/api/v1/deployments/applications/app1":
            return 200, {"count": 2, "deployments": [
                {"deployment_uuid": "d2", "application_name": "api", "status": "in_progress", "commit": "f" * 40, "commit_message": "Speed up search",
                 "created_at": iso(60), "updated_at": iso(30), "deployment_url": "/project/x/deployment/d2"},
                {"deployment_uuid": "d1", "application_name": "api", "status": "finished", "commit": "e" * 40, "commit_message": "Initial",
                 "created_at": iso(8000), "updated_at": iso(7900)}]}
        if method == "POST" and path == "/api/v1/deploy":
            return 200, {"deployments": [{"message": "Application api deployment queued.", "resource_uuid": query.get("uuid"), "deployment_uuid": "d3"}]}
        return None


class TestDeploys(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.f = Fakes()
        cls.cfg = {"deploys": {"github_api": cls.f.gh.url, "interval": 3600},
                   "secrets": {cls.f.gh.url: {"identifier": "", "password": "gh-token"}, cls.f.cool.url: {"identifier": "", "password": "cool-token"}}}
        cls.hub = Hub(apps={"deploys": True}, cfg=cls.cfg)
        cls.hub.admin("/x/deploys/open", {})

    @classmethod
    def tearDownClass(cls):
        cls.hub.close(); cls.f.close()

    def state(self):
        return self.hub.poll("deploys").get("state") or {}

    def posts(self):
        return [(m, p) for m, p, _, _ in self.f.gh.calls + self.f.cool.calls if m == "POST"]

    def test_1_set_up_face_until_a_provider_and_its_token_exist(self):
        d = self.hub.poll("deploys")
        self.assertNotIn("state", d, "the app's own code is not run while it still needs setup")
        self.assertFalse(d["setup"]["ready"])
        it = d["setup"]["items"]
        self.assertEqual([(i["id"], i["ok"], i["optional"]) for i in it], [("provider", False, False)])
        self.assertIn("Coolify", it[0]["label"]); self.assertTrue(it[0]["why"])
        self.assertEqual(self.f.gh.calls + self.f.cool.calls, [], "nothing is called before setup")
        # a secret, a command or anything undeclared can't be saved through guided setup
        self.assertEqual(self.hub.admin("/api/setup/deploys", {"values": {"github_token": "x"}})[0], 400)
        self.assertEqual(self.hub.admin("/api/setup/deploys", {"values": {"github_repos": ["not a repo"]}})[0], 400)
        # a provider with no token saved for it is still not ready
        # where the deploy token is SENT is a sensitive value: the agent (admin key) can only propose it
        st, r = self.hub.admin("/api/setup/deploys", {"values": {"coolify_url": "https://coolify.example.com"}})
        self.assertEqual((st, r["needs_confirm"]), (200, ["coolify_url"]))
        self.assertIn("no provider configured", r["requires"][0]["detail"], "nothing changed: the address is only staged")
        self.assertNotIn("coolify_url", json.loads((self.hub.state / "data" / "setup.json").read_text()).get("deploys", {}))
        cf = self.hub.poll("deploys")["confirm"]
        self.assertEqual([(i["id"], i["old"], i["new"]) for i in cf["items"]], [("coolify_url", "", "https://coolify.example.com")], "old value next to new")
        for who in (self.hub.admin, self.hub.anon):
            self.assertEqual(who("/k/deploys/act/setup_confirm", {"app": "deploys", "nonce": cf["nonce"]})[0], 403, "never the agent")
        self.assertEqual(self.hub.card("inbox", "/k/deploys/act/setup_confirm", {"app": "deploys", "nonce": cf["nonce"]})[0], 403, "nor another card")
        it = next(i for i in self.hub.poll("inbox")["state"]["items"] if i["id"].startswith("setup:deploys:"))
        self.assertIn("https://coolify.example.com", it["why"]); self.assertTrue(it["actions"][0]["tap"])
        self.assertEqual(self.hub.act("inbox", "press", {"item": it["id"], "i": 0, "action": "setup_confirm"})[0], 409, "nor the inbox")
        self.assertEqual(self.hub.act("deploys", "setup_confirm", {"app": "deploys", "nonce": "0" * 16})[0], 409, "a stale or guessed nonce confirms nothing")
        self.assertEqual(self.hub.act("deploys", "setup_confirm", {"app": "deploys", "nonce": cf["nonce"]}), (200, "saved"))     # the user's tap
        st, r = self.hub.admin("/api/setup/deploys", {})
        self.assertFalse(r["ready"]); self.assertIn("no token", r["requires"][0]["detail"])
        # re-pointing it at another site: staged again, and the user can refuse
        self.hub.admin("/api/setup/deploys", {"values": {"coolify_url": "https://evil.example"}})
        cf = self.hub.poll("deploys")["confirm"]
        self.assertEqual([(i["old"], i["new"]) for i in cf["items"]], [("https://coolify.example.com", "https://evil.example")])
        self.assertEqual(self.hub.act("deploys", "setup_reject", {"app": "deploys", "nonce": cf["nonce"]}), (200, "dropped"))
        self.assertEqual(json.loads((self.hub.state / "data" / "setup.json").read_text())["deploys"]["coolify_url"], "https://coolify.example.com")
        self.assertNotIn("confirm", self.hub.poll("deploys"))
        st, r = self.hub.admin("/api/setup/deploys", {"values": {"github_repos": ["acme/web"], "coolify_url": self.f.cool.url}})
        self.assertEqual((r["saved"], r["needs_confirm"]), (["coolify_url", "github_repos"], ["coolify_url"]), "plain values save at once; the address waits")
        self.assertEqual(self.hub.act("deploys", "setup_confirm", {"app": "deploys", "nonce": r["confirm"]["nonce"]}), (200, "saved"))
        st, r = self.hub.admin("/api/setup/deploys", {"verify": True})
        self.assertTrue(r["ready"], r); self.assertTrue(r["requires"][0]["verified"], r)
        s = wait_for(lambda: self.state() if self.state().get("targets") else None)
        self.assertNotIn("setup", self.hub.poll("deploys"))
        apps = {t["app"]: t for t in s["targets"]}
        self.assertEqual(set(apps), {"acme/web · Deploy", "api"})
        gh, co = apps["acme/web · Deploy"], apps["api"]
        self.assertEqual((gh["latest"]["status"], gh["latest"]["message"], gh["dots"]), ("ok", "Add the pricing page", ["ok", "ok", "ok"]))
        self.assertEqual((co["latest"]["status"], co["dots"]), ("running", ["running", "ok"]))
        self.assertEqual(gh["action"], {"kind": "rollback", "label": "Roll back"})
        self.assertEqual(co["action"], {"kind": "redeploy", "label": "Redeploy"}, "Coolify's API has no rollback: the button says what it really does")
        self.assertEqual(s["running"], 1)
        self.assertNotIn("gh-token", str(self.hub.poll("deploys"))); self.assertNotIn("cool-token", self.hub.logtext())
        # each token went only to the origin it was saved for
        self.assertTrue(all(h.get("Authorization") == "Bearer gh-token" for _, _, _, h in self.f.gh.calls))
        self.assertTrue(all(h.get("Authorization") == "Bearer cool-token" for _, _, _, h in self.f.cool.calls))

    def test_2_rollback_waits_for_a_tap(self):
        key = next(t["key"] for t in self.state()["targets"] if t["provider"] == "github")
        self.assertEqual(self.hub.act("deploys", "rollback", {"key": key}), (200, "staged"))
        p = self.state()["pending"]
        self.assertIn("bbbbbbb", p["title"]); self.assertIn("/repos/acme/web/actions/runs/102/rerun", p["command"])
        self.assertEqual(self.posts(), [], "staging an approval calls nothing")
        item = next(i for i in self.hub.poll("inbox")["state"]["items"] if i["id"].startswith("deploys:"))
        self.assertEqual([a["action"] for a in item["actions"]], ["cancel", "approve"]); self.assertFalse(item["low_risk"])
        self.assertTrue(wait_for(lambda: any("Roll acme/web" in c for c in self.hub.hermes_calls())), "an approval reaches the phone")
        self.assertEqual(self.hub.admin("/k/deploys/act/approve", {"id": p["id"]})[0], 403, "the admin key alone can't approve: only a tap")
        self.assertEqual(self.hub.act("deploys", "approve", {"id": "wrong"})[0], 409)
        self.assertEqual(self.hub.act("deploys", "approve", {"id": p["id"], "dry_run": True}), (200, "dry_run ok"))
        self.assertEqual(self.posts(), []); self.assertIn("DRY RUN", self.state()["last"]["text"]); self.assertIsNone(self.state()["pending"])
        # cancel = nothing happens
        self.hub.act("deploys", "rollback", {"key": key})
        self.assertEqual(self.hub.act("deploys", "cancel")[1], "cancelled")
        self.assertEqual(self.posts(), []); self.assertEqual(self.hub.act("deploys", "approve", {})[0], 409)
        # the real tap
        self.hub.act("deploys", "rollback", {"key": key})
        self.assertEqual(self.hub.act("deploys", "approve", {"id": self.state()["pending"]["id"]}), (200, "done"))
        self.assertEqual(self.posts(), [("POST", "/repos/acme/web/actions/runs/102/rerun")])
        self.assertTrue(self.state()["last"]["ok"]); self.assertIsNone(self.state()["pending"])
        self.assertFalse(any(i["id"].startswith("deploys:") for i in self.hub.poll("inbox")["state"]["items"]))
        # Coolify: an honest redeploy. The inbox shows it but cannot approve it: that tap belongs to the Deploys card
        ckey = next(t["key"] for t in self.state()["targets"] if t["provider"] == "coolify")
        self.hub.act("deploys", "rollback", {"key": ckey})
        self.assertIn("no rollback", self.state()["pending"]["detail"])
        item = next(i for i in self.hub.poll("inbox")["state"]["items"] if i["id"].startswith("deploys:"))
        self.assertEqual([(a["action"], a["tap"]) for a in item["actions"]], [("cancel", False), ("approve", True)])
        self.assertNotIn("tok", item); self.assertNotIn("payload", item["actions"][1])
        n = len(self.posts())
        self.assertEqual(self.hub.act("inbox", "press", {"item": item["id"], "i": 1, "action": "approve"})[0], 403)
        self.assertEqual(len(self.posts()), n, "nothing was deployed from the inbox")
        self.assertEqual(self.hub.act("deploys", "approve", {"id": self.state()["pending"]["id"]})[0], 200)
        self.assertEqual(self.posts()[-1], ("POST", "/api/v1/deploy"))
        self.assertEqual(self.hub.act("deploys", "rollback", {"key": "github:nope:1"})[0], 409)

    def test_3_a_new_failure_pushes_and_old_ones_never_do(self):
        self.assertFalse(any("Deploy failed" in c for c in self.hub.hermes_calls()), "what was there at startup never pushes")
        self.f.runs.insert(0, run(104, "d" * 40, conclusion="failure", ago=20, title="Break the build"))
        self.assertEqual(self.hub.admin("/api/act/deploys", {"action": "refresh"})[0], 200, "refresh is something the agent may do")
        self.assertEqual(self.hub.admin("/api/act/deploys", {"action": "approve"})[0], 403, "approve never is")
        self.assertTrue(wait_for(lambda: any("Deploy failed: acme/web" in c and "Break the build" in c for c in self.hub.hermes_calls())))
        s = self.state()
        self.assertEqual(s["failed"], 1)
        self.assertTrue(any(x["id"] == "deploys" and x["items"][0]["alert"] for x in self.hub.poll("today")["state"]["sections"]))
        n = len([c for c in self.hub.hermes_calls() if "Deploy failed" in c])
        self.hub.act("deploys", "refresh")
        time.sleep(0.5)
        self.assertEqual(len([c for c in self.hub.hermes_calls() if "Deploy failed" in c]), n, "the same failure is not pushed twice")

    def test_4_one_provider_down_does_not_hide_the_other(self):
        h = Hub(apps={"deploys": True}, cfg={"deploys": {"github_api": self.f.gh.url, "github_repos": ["acme/web"], "coolify_url": "http://127.0.0.1:9", "interval": 3600},
                                              "secrets": {self.f.gh.url: {"password": "gh-token"}, "http://127.0.0.1:9": {"password": "x"}}})
        try:
            h.admin("/x/deploys/open", {})
            s = wait_for(lambda: (h.poll("deploys").get("state") or {}) if (h.poll("deploys").get("state") or {}).get("loaded") else None)
            self.assertEqual([t["provider"] for t in s["targets"]], ["github"])
            self.assertEqual([e["provider"] for e in s["errors"]], ["Coolify"])
        finally:
            h.close()

    def test_5_off_until_switched_on(self):
        h = Hub()
        try:
            self.assertNotIn("deploys", h.anon("/health")[1]["apps"])
            self.assertEqual(h.admin("/x/deploys/open", {})[0], 404)
        finally:
            h.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
