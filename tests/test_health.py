#!/usr/bin/env python3
"""Server health card. `systemctl` and `ssh` are stub scripts in a temp dir: no real service is touched and no
real host is contacted."""
import json, shutil, sys, tempfile, time, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Hub, wait_for  # noqa: E402

SYSTEMCTL = '''#!{py}
import os, sys
d = os.path.dirname(os.path.abspath(__file__)); a = sys.argv[1:]
open(os.path.join(d, "calls.log"), "a").write("systemctl " + " ".join(a) + "\\n")
failed = os.path.join(d, "failed.txt")
if a[:1] == ["--failed"]:
    print(open(failed).read(), end="")
elif a[:1] == ["is-active"]:
    bad = open(failed).read()
    for u in a[1:]:
        print("failed" if u in bad else "active")
elif a[:1] == ["restart"]:
    keep = [ln for ln in open(failed).read().splitlines() if not ln.startswith(a[1])]
    open(failed, "w").write("\\n".join(keep) + ("\\n" if keep else ""))
    print("restarted " + a[1])
'''
SSH = '''#!{py}
import os, sys
d = os.path.dirname(os.path.abspath(__file__)); a = sys.argv[1:]
open(os.path.join(d, "calls.log"), "a").write("ssh " + " ".join(a) + "\\n")
host, cmd = a[-2], a[-1]
if "down" in host:
    print("ssh: connect to host down.example port 22: Connection timed out"); sys.exit(255)
if cmd.startswith("df "):
    print("""Filesystem 1024-blocks Used Available Capacity Mounted on
/dev/sda1 100000000 95000000 5000000 95% /
/dev/sdb1 200000000 20000000 180000000 10% /data
@@MEM
MemTotal:        8000000 kB
MemAvailable:    6000000 kB
@@LOAD
0.50 0.40 0.30 1/100 123
4
@@FAILED
api.service loaded failed failed The API
@@END""")
else:
    print("ok: " + cmd)
'''


class TestHealth(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bin = Path(tempfile.mkdtemp(prefix="cardhub-health-"))
        for name, src in (("systemctl", SYSTEMCTL), ("ssh", SSH)):
            (cls.bin / name).write_text(src.format(py=sys.executable)); (cls.bin / name).chmod(0o755)
        (cls.bin / "failed.txt").write_text("nginx.service loaded failed failed A web server\n")      # already red at startup
        cls.hub = Hub(apps={"health": True}, cfg={"health": {"ssh_bin": str(cls.bin / "ssh"), "systemctl_bin": str(cls.bin / "systemctl"),
                                                             "sudo": False, "interval": 3600}})
        cls.hub.admin("/x/health/open", {})

    @classmethod
    def tearDownClass(cls):
        cls.hub.close(); shutil.rmtree(cls.bin, ignore_errors=True)

    def state(self):
        return self.hub.poll("health").get("state") or {}

    def calls(self, word=""):
        p = self.bin / "calls.log"
        return [c for c in (p.read_text().splitlines() if p.exists() else []) if word in c]

    def sweep(self):
        self.assertEqual(self.hub.act("health", "refresh")[0], 200)
        return self.state()

    def test_1_this_machine_works_with_nothing_set_up(self):
        d = wait_for(lambda: self.hub.poll("health") if (self.hub.poll("health").get("state") or {}).get("loaded") else None)
        s = d["state"]
        self.assertTrue(d["setup"]["ready"], "nothing is required: the local machine always works")
        self.assertEqual([(i["id"], i["ok"], i["optional"], i["section"]) for i in d["setup"]["items"]], [("hosts", False, True, "hosts")])
        loc = s["local"]
        self.assertTrue(loc["ok"]); self.assertGreater(len(loc["disks"]), 0); self.assertIn("pct", loc["mem"]); self.assertEqual(s["hosts"], [])
        self.assertTrue(all(0 <= x["pct"] <= 100 and x["level"] in ("ok", "warn", "red") for x in loc["disks"]))
        self.assertEqual(loc["failed"], ["nginx.service"]); self.assertEqual(loc["level"], "red")
        self.assertIn({"fix": "restart", "arg": "nginx.service", "label": "Restart nginx.service"}, loc["fixes"])
        self.assertFalse(any("nginx" in c for c in self.hub.hermes_calls()), "what is already red at startup never pushes")
        # watched services come from guided setup, pattern-checked
        self.assertEqual(self.hub.admin("/api/setup/health", {"values": {"services": ["nginx.service; reboot"]}})[0], 400)
        self.assertEqual(self.hub.admin("/api/setup/health", {"values": {"services": ["nginx.service", "cron.service"]}})[0], 200)
        self.assertEqual(self.sweep()["local"]["services"], [{"unit": "nginx.service", "state": "failed"}, {"unit": "cron.service", "state": "active"}])

    def test_2_a_fix_runs_only_after_a_tap_and_only_from_the_fixed_set(self):
        for bad in ({"fix": "restart", "arg": "x; rm -rf /"}, {"fix": "restart", "arg": "-rf"}, {"fix": "shell", "arg": "id"}, {"fix": "restart", "arg": "a.service", "machine": "nobody@else"}):
            self.assertEqual(self.hub.act("health", "fix", bad)[0], 400, bad)
        self.assertEqual(self.hub.act("health", "fix", {"machine": "local", "fix": "restart", "arg": "nginx.service"}), (200, "staged"))
        p = self.state()["pending"]
        self.assertEqual(p["command"], f"{self.bin / 'systemctl'} restart nginx.service", "the approval shows the exact command")
        self.assertIn("this machine", p["title"])
        self.assertEqual(self.calls("restart"), [], "staging runs nothing")
        self.assertTrue(any(i["owner_cid"] == "health" and not i["low_risk"] for i in self.hub.poll("inbox")["state"]["items"]))
        self.assertEqual(self.hub.admin("/k/health/act/approve", {"id": p["id"]})[0], 403, "the admin key alone can't approve")
        self.assertEqual(self.hub.admin("/api/act/health", {"action": "fix", "fix": "restart", "arg": "nginx.service"})[0], 403, "the agent can't even stage a fix")
        self.assertEqual(self.hub.act("health", "approve", {"id": p["id"], "dry_run": True}), (200, "dry_run ok"))
        self.assertEqual(self.calls("restart"), []); self.assertIn("DRY RUN", self.state()["last"]["text"])
        self.hub.act("health", "fix", {"fix": "restart", "arg": "nginx.service"})
        self.assertEqual(self.hub.act("health", "cancel")[1], "cancelled")
        self.assertEqual(self.calls("restart"), [])
        self.hub.act("health", "fix", {"fix": "restart", "arg": "nginx.service"})
        self.assertEqual(self.hub.act("health", "approve", {"id": self.state()["pending"]["id"]}), (200, "done"))
        self.assertEqual(self.calls("restart"), ["systemctl restart nginx.service"])
        s = wait_for(lambda: self.state() if self.state()["local"]["failed"] == [] else None)
        self.assertTrue(s["last"]["ok"]); self.assertIn("restarted nginx.service", s["last"]["text"]); self.assertIsNone(s["pending"])
        self.assertEqual(self.hub.act("health", "approve", {})[0], 409)

    def test_3_ssh_hosts_one_fixed_read_only_command_each(self):
        for bad in ("-oProxyCommand=evil", "ops@box.example; id", "ops@", "a b"):
            self.assertEqual(self.hub.act("health", "add_host", {"host": bad})[0], 400, bad)
            self.assertEqual(self.hub.admin("/api/setup/health", {"values": {"hosts": [bad]}})[0], 400, bad)
        self.assertEqual(self.calls("ssh "), [])
        self.assertEqual(self.hub.act("health", "add_host", {"host": "ops@box.example"})[0], 200)
        self.assertEqual(self.hub.admin("/api/act/health", {"action": "add_host", "host": "ops@down.example"})[0], 200, "the agent may add a host")
        s = wait_for(lambda: self.state() if len(self.state().get("hosts", [])) == 2 else None)
        self.assertNotIn("setup", self.hub.poll("health"), "the hint goes once a host exists")
        box, down = s["hosts"]
        self.assertEqual(([(x["mount"], x["pct"], x["level"]) for x in box["disks"]], box["mem"]["pct"], box["failed"], box["level"]),
                         ([("/", 95, "red"), ("/data", 10, "ok")], 25, ["api.service"], "red"))
        self.assertEqual({f["fix"] for f in box["fixes"]}, {"restart", "journal", "aptclean"})
        self.assertFalse(down["ok"]); self.assertIn("timed out", down["error"]); self.assertEqual(down["level"], "red")
        first = self.calls("ssh ")[0]
        self.assertIn("-o BatchMode=yes", first); self.assertIn("ops@box.example df -P", first)
        # red things that are new since startup push once; an unreachable host needs two misses in a row
        self.assertTrue(wait_for(lambda: any("disk / is 95% full" in c for c in self.hub.hermes_calls())))
        self.sweep()
        self.assertTrue(wait_for(lambda: any("ops@down.example is unreachable" in c for c in self.hub.hermes_calls())))
        n = len(self.hub.hermes_calls()); self.sweep(); time.sleep(0.4)
        self.assertEqual(len(self.hub.hermes_calls()), n, "nothing is pushed twice")
        self.assertTrue(any(x["id"] == "health" for x in self.hub.poll("today")["state"]["sections"]))
        # a remote fix is the same fixed command over ssh, after the same approval
        self.hub.act("health", "fix", {"machine": "ops@box.example", "fix": "restart", "arg": "api.service"})
        p = self.state()["pending"]
        self.assertEqual(p["command"], "ssh ops@box.example sudo -n systemctl restart api.service")
        self.assertFalse(any("restart api" in c for c in self.calls("ssh ")))
        self.assertEqual(self.hub.act("health", "approve", {"id": p["id"]})[1], "done")
        self.assertTrue(self.calls("ssh ")[-1].endswith("ops@box.example sudo -n systemctl restart api.service") or
                        any(c.endswith("ops@box.example sudo -n systemctl restart api.service") for c in self.calls("ssh ")))
        self.assertEqual(self.hub.act("health", "remove_host", {"host": "ops@down.example"})[0], 200)
        self.assertEqual([h["id"] for h in self.sweep()["hosts"]], ["ops@box.example"])
        saved = json.loads((self.hub.state / "data" / "setup.json").read_text())["health"]["hosts"]
        self.assertEqual(saved, ["ops@box.example"])

    def test_4_no_systemd_is_not_an_error(self):
        h = Hub(apps={"health": True}, cfg={"health": {"systemctl_bin": "/nonexistent/systemctl", "sudo": False, "interval": 3600}})
        try:
            h.admin("/x/health/open", {})
            s = wait_for(lambda: (h.poll("health").get("state") or {}) if (h.poll("health").get("state") or {}).get("loaded") else None)
            self.assertFalse(s["local"]["systemd"]); self.assertEqual(s["local"]["failed"], []); self.assertTrue(s["local"]["ok"])
        finally:
            h.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
