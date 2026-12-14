#!/usr/bin/env python3
"""Hermes update card, against a stand-in: a temp git checkout with a local bare remote plays "Hermes", and a stub
`hermes` binary plays `hermes update` (it fast-forwards that checkout). No real Hermes is touched."""
import os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Hub, wait_for  # noqa: E402

HERMES = '''#!{py}
"""Stub hermes: logs every call; `update` fast-forwards the stand-in checkout; `send` reports success."""
import os, subprocess, sys
with open(os.path.join(os.environ.get("HERMES_HOME", "."), "stub-hermes.log"), "a") as f:
    f.write(" ".join(sys.argv[1:])[:300].replace("\\n", " ") + "\\n")
if sys.argv[1:2] == ["send"]:
    print("Sent to push")
elif sys.argv[1:2] == ["--version"]:
    print("Hermes Agent 9.9.9 (stub)")
elif sys.argv[1:2] == ["update"]:
    print("Fetching the latest version...", flush=True)
    r = subprocess.run(["git", "-C", {repo!r}, "pull", "--ff-only", "-q"], capture_output=True, text=True)
    print(r.stdout + r.stderr + "Update complete.")
    sys.exit(r.returncode)
'''
GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com", "GIT_COMMITTER_NAME": "Test",
           "GIT_COMMITTER_EMAIL": "test@example.com", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


def git(cwd, *args):
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=GIT_ENV)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


@unittest.skipUnless(shutil.which("git"), "needs git")
class TestUpdate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="cardhub-update-"))
        cls.remote, cls.seed, cls.repo = cls.tmp / "remote.git", cls.tmp / "seed", cls.tmp / "hermes-agent"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(cls.remote)], check=True, env=GIT_ENV)
        subprocess.run(["git", "clone", "-q", str(cls.remote), str(cls.seed)], check=True, env=GIT_ENV, capture_output=True)
        git(cls.seed, "checkout", "-q", "-b", "main")
        (cls.seed / "agent").mkdir(); (cls.seed / "agent" / "__init__.py").write_text("VERSION = 1\n")
        git(cls.seed, "add", "-A"); git(cls.seed, "commit", "-q", "-m", "First release"); git(cls.seed, "push", "-q", "-u", "origin", "main")
        subprocess.run(["git", "clone", "-q", str(cls.remote), str(cls.repo)], check=True, env=GIT_ENV, capture_output=True)
        cls.first = git(cls.repo, "rev-parse", "HEAD")
        cls.stub = cls.tmp / "hermes"
        cls.stub.write_text(HERMES.format(py=sys.executable, repo=str(cls.repo))); cls.stub.chmod(0o755)
        cls.hub = Hub(apps={"update": True}, cfg={"hermes_agent_dir": str(cls.repo), "hermes_bin": str(cls.stub)})
        cls.hub.admin("/x/update/open", {})

    @classmethod
    def tearDownClass(cls):
        cls.hub.close(); shutil.rmtree(cls.tmp, ignore_errors=True)

    def state(self):
        return self.hub.poll("update").get("state") or {}

    def release(self, n, subject):
        (self.seed / "agent" / "__init__.py").write_text(f"VERSION = {n}\n")
        git(self.seed, "commit", "-q", "-am", subject); git(self.seed, "push", "-q")
        return git(self.seed, "rev-parse", "HEAD")

    def ran(self):
        return [c for c in self.hub.hermes_calls() if c == "update"]

    def test_0_set_up_face_when_hermes_is_not_a_git_checkout(self):
        h = Hub(apps={"update": True})      # the harness's default agent dir is a plain folder
        try:
            h.admin("/x/update/open", {})
            d = h.poll("update")
            self.assertNotIn("state", d); self.assertFalse(d["setup"]["ready"])
            self.assertEqual([(i["id"], i["ok"], i["optional"]) for i in d["setup"]["items"]], [("checkout", False, False)])
            self.assertTrue(d["setup"]["items"][0]["why"])
            self.assertEqual(h.act("update", "check")[0], 200)      # harmless: there is nothing to check
        finally:
            h.close()

    def test_1_check_finds_what_is_waiting(self):
        s = wait_for(lambda: self.state() if self.state().get("loaded") else None)
        self.assertNotIn("setup", self.hub.poll("update"))
        self.assertEqual((s["head"], s["behind"], s["incoming"], s["dirty"], s["can_rollback"]), (self.first[:7], 0, [], False, False))
        self.assertEqual(self.hub.act("update", "update")[0], 409, "nothing to update to")
        self.release(2, "Faster startup"); self.release(3, "Fix the cron parser")
        self.assertEqual(self.hub.admin("/api/act/update", {"action": "check"})[0], 200, "checking is something the agent may do")
        s = self.state()
        self.assertEqual((s["behind"], [c["subject"] for c in s["incoming"]]), (2, ["Fix the cron parser", "Faster startup"]))
        self.assertIn("9.9.9", s["version"])
        self.assertTrue(wait_for(lambda: any("A Hermes update is waiting (2 changes)" in c for c in self.hub.hermes_calls())))
        self.hub.act("update", "check")
        self.assertEqual(len([c for c in self.hub.hermes_calls() if "update is waiting" in c]), 1, "told once per upstream commit")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.first, "checking never changes the checkout")

    def test_2_update_runs_only_after_a_tap_then_rollback_returns(self):
        self.assertEqual(self.hub.act("update", "update"), (200, "staged"))
        p = self.state()["pending"]
        self.assertEqual(p["command"], f"{self.stub} update", "the approval shows exactly what will run")
        self.assertIn(f"Roll back returns the checkout to {self.first[:7]}", p["detail"], "with the rollback plan")
        self.assertIn("2 changes", p["title"])
        self.assertEqual(self.ran(), [], "staging runs nothing")
        self.assertTrue(any(i["id"].startswith("update:") and not i["low_risk"] for i in self.hub.poll("inbox")["state"]["items"]))
        self.assertEqual(self.hub.admin("/k/update/act/approve", {"id": p["id"]})[0], 403, "the admin key alone can't approve")
        self.assertEqual(self.hub.admin("/api/act/update", {"action": "update"})[0], 403, "the agent can't stage an update")
        self.assertEqual(self.hub.act("update", "approve", {"id": p["id"], "dry_run": True}), (200, "dry_run ok"))
        self.hub.act("update", "update"); self.assertEqual(self.hub.act("update", "cancel")[1], "cancelled")
        self.assertEqual(self.ran(), []); self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.first)
        # the real tap
        self.hub.act("update", "update")
        self.assertEqual(self.hub.act("update", "approve", {"id": self.state()["pending"]["id"]}), (200, "started"))
        s = wait_for(lambda: self.state() if self.state().get("last") and not self.state()["running"] else None, timeout=30)
        new = git(self.repo, "rev-parse", "HEAD")
        self.assertNotEqual(new, self.first); self.assertEqual(self.ran(), ["update"])
        self.assertTrue(s["last"]["ok"]); self.assertIn(f"{self.first[:7]} → {new[:7]}", s["last"]["text"]); self.assertIn("Restart Hermes", s["last"]["text"])
        self.assertEqual((s["behind"], s["head"], s["can_rollback"], s["prev"]), (0, new[:7], True, self.first[:7]))
        self.assertTrue(any("Update complete." in ln for ln in s["log"]), s["log"])
        self.assertTrue(wait_for(lambda: any("Hermes update: Updated" in c for c in self.hub.hermes_calls())))
        # roll back: same gate, returns to the recorded commit
        self.assertEqual(self.hub.act("update", "rollback"), (200, "staged"))
        p = self.state()["pending"]
        self.assertIn(f"reset --hard {self.first}", p["command"])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), new)
        self.assertEqual(self.hub.admin("/k/update/act/approve", {"id": p["id"]})[0], 403)
        self.hub.act("update", "approve", {"id": p["id"]})
        s = wait_for(lambda: self.state() if (self.state().get("last") or {}).get("kind") == "rollback" and not self.state()["running"] else None, timeout=30)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.first, "rollback restores the exact commit")
        self.assertTrue(s["last"]["ok"]); self.assertEqual((s["behind"], s["can_rollback"]), (2, False))
        self.assertEqual(self.hub.act("update", "rollback")[0], 409, "nothing earlier is recorded any more")

    def test_3_local_changes_block_update(self):
        f = self.repo / "agent" / "__init__.py"
        old = f.read_text(); f.write_text("VERSION = 'my local edit'\n")
        try:
            st, msg = self.hub.act("update", "update")
            self.assertEqual(st, 409); self.assertIn("local changes", msg)
            self.assertTrue(self.state()["dirty"]); self.assertIsNone(self.state()["pending"])
            self.assertEqual(f.read_text(), "VERSION = 'my local edit'\n", "nothing is overwritten")
        finally:
            f.write_text(old)


if __name__ == "__main__":
    unittest.main(verbosity=2)
