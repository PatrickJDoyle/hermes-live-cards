#!/usr/bin/env python3
"""Server health card. `systemctl`, `ssh` and `ssh-keyscan` are stub scripts in a temp dir: no real service is touched
and no real host is contacted. The stub ssh checks the host's key against the known_hosts file it is given, the way
OpenSSH does: with StrictHostKeyChecking=yes an unknown or different key is refused."""
import base64, hashlib, json, os, shutil, subprocess, sys, tempfile, time, unittest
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
if a[0] == "-G":
    print("user x\\nhostname " + a[-1].split("@")[-1] + "\\nport 22"); sys.exit(0)
host, cmd = a[-2], a[-1]
opt = dict(o.split("=", 1) for o in a if "=" in o and not o.startswith("-"))
name = opt.get("HostKeyAlias", host.split("@")[-1])
try:
    mine = open(os.path.join(d, "hostkey-" + name)).read().split()
except OSError:
    mine = None
if mine and opt.get("StrictHostKeyChecking") != "accept-new":       # accept-new would wave any first key through
    known = [ln.split()[1:] for ln in open(opt["UserKnownHostsFile"]).read().splitlines() if ln.split()[:1] == [name]]
    if known and mine not in known:
        print("@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @\\nHost key verification failed."); sys.exit(255)
    if not known:
        print("No ED25519 host key is known for " + name + " and you have requested strict checking.\\nHost key verification failed."); sys.exit(255)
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
KEYSCAN = '''#!{py}
import os, sys
d = os.path.dirname(os.path.abspath(__file__)); a = sys.argv[1:]
open(os.path.join(d, "calls.log"), "a").write("ssh-keyscan " + " ".join(a) + "\\n")
try:
    key = open(os.path.join(d, "hostkey-" + a[-1])).read().strip()
except OSError:
    sys.exit(1)
print("# " + a[-1] + ":22 SSH-2.0-OpenSSH_9.6\\n" + a[-1] + " " + key + "\\n@cert-authority * " + key + "\\n" + a[-1] + " ssh-rsa bm90IGEga2V5")
'''


def hostkey(seed):
    """A made-up but well-formed ed25519 public key line, and the fingerprint `ssh-keygen -lf` would print for it."""
    blob = (11).to_bytes(4, "big") + b"ssh-ed25519" + (32).to_bytes(4, "big") + hashlib.sha256(seed.encode()).digest()
    return "ssh-ed25519 " + base64.b64encode(blob).decode(), "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


class TestHealth(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bin = Path(tempfile.mkdtemp(prefix="cardhub-health-"))
        for name, src in (("systemctl", SYSTEMCTL), ("ssh", SSH), ("ssh-keyscan", KEYSCAN)):
            (cls.bin / name).write_text(src.format(py=sys.executable)); (cls.bin / name).chmod(0o755)
        (cls.bin / "failed.txt").write_text("nginx.service loaded failed failed A web server\n")      # already red at startup
        cls.hub = Hub(apps={"health": True}, cfg={"health": {"ssh_bin": str(cls.bin / "ssh"), "keyscan_bin": str(cls.bin / "ssh-keyscan"), "systemctl_bin": str(cls.bin / "systemctl"),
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

    def serve_key(self, name, seed):
        line, fp = hostkey(seed)
        (self.bin / f"hostkey-{name}").write_text(line + "\n")
        return line, fp

    def host(self, hid, want=None):
        """The card's row for one host, once `want(row)` holds."""
        def get():
            h = next((x for x in self.state().get("hosts", []) if x["id"] == hid), None)
            return h if h and (want is None or want(h)) else None
        return wait_for(get) or self.fail(f"{hid}: never got there: {self.state().get('hosts')}")

    @property
    def known_hosts(self):
        return self.hub.state / "data" / "health" / "known_hosts"

    def pins(self):
        return {ln.split()[0]: ln.split(None, 1)[1] for ln in self.known_hosts.read_text().splitlines()}

    def logins(self):
        """Real ssh connections (`ssh -G` only reads the local config: it contacts nobody)."""
        return [c for c in self.calls("ssh ") if not c.startswith("ssh -G ")]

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
        self.assertTrue(any(i["app"] == "health" and not i["low_risk"] for i in self.hub.poll("inbox")["state"]["items"]))
        self.assertEqual(self.hub.admin("/k/health/act/approve", {"id": p["id"]})[0], 403, "the admin key alone can't approve")
        self.assertEqual(self.hub.admin("/api/act/health", {"action": "fix", "fix": "restart", "arg": "nginx.service"})[0], 403, "the agent can't even stage a fix")
        self.assertEqual(self.hub.admin("/k/health/act/fix", {"fix": "restart", "arg": "nginx.service"})[0], 403, "nor can the admin key: staging is a tap too")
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

    def test_3_ssh_hosts_are_pinned_and_trusted_only_by_a_tap(self):
        for bad in ("-oProxyCommand=evil", "ops@box.example; id", "ops@", "a b", "ops@-box.example", "-l@box.example", "ops@box.example:22", "box.example\tx",
                    "$(id)@box.example", "ops@box.example -oProxyCommand=x", "a@b@c", "ops@box`id`"):
            self.assertEqual(self.hub.act("health", "add_host", {"host": bad})[0], 400, bad)
            self.assertEqual(self.hub.admin("/api/setup/health", {"values": {"hosts": [bad]}})[0], 400, bad)
        self.assertEqual(self.calls("ssh"), [], "a refused name reaches neither ssh nor ssh-keyscan")
        k1, fp1 = self.serve_key("box.example", "first key")
        self.serve_key("down.example", "down key")
        # 1. adding only proposes: the key is fetched and shown, nothing is pinned, nobody logs in
        st, msg = self.hub.act("health", "add_host", {"host": "ops@box.example"})
        self.assertEqual(st, 200); self.assertTrue(msg.startswith("proposed"), msg)
        self.assertEqual(self.hub.admin("/api/act/health", {"action": "add_host", "host": "ops@down.example"})[0], 200, "the agent may propose a host")
        box = self.host("ops@box.example", lambda h: h.get("fps"))
        self.assertEqual((box["state"], box["ok"], box["fps"], box["was"]), ("pending", False, [{"type": "ssh-ed25519", "fp": fp1}], []),
                         "only the one well-formed key line: the @cert-authority and the malformed line are dropped")
        self.host("ops@down.example", lambda h: h.get("fps"))
        s = self.sweep()
        self.assertEqual((s["confirm"], s["red"], s["warn"]), (2, 0, sum(1 for x in [s["local"]] if x["level"] == "warn")), "a waiting host is not a failure")
        self.assertEqual(self.logins(), [], "an unconfirmed host is never contacted over ssh, sweep after sweep")
        self.assertTrue(any(c.endswith("-- box.example") for c in self.calls("ssh-keyscan ")))
        self.assertEqual(self.known_hosts.read_text(), ""); self.assertEqual(self.hub.mode(self.known_hosts), 0o600)
        self.assertNotIn("setup", self.hub.poll("health"), "the hint goes once a host exists")
        self.assertFalse(any("unreachable" in c for c in self.hub.hermes_calls()))
        # 2. it waits in the inbox with the fingerprint and a Trust action; only a tap in the card can take it
        item = next(i for i in self.hub.poll("inbox")["state"]["items"] if i["title"] == "Trust the SSH host key of ops@box.example?")
        self.assertIn(fp1, item["why"]); self.assertFalse(item["low_risk"])
        i, a = next((i, a) for i, a in enumerate(item["actions"]) if a["action"] == "trust_host")
        self.assertTrue(a["tap"], "the inbox shows it but sends the user to the card for the tap")
        self.assertEqual(self.hub.act("inbox", "press", {"item": item["id"], "i": i, "action": "trust_host"})[0], 403, "the inbox can't trust a host either")
        trust = {"payload": {"host": "ops@box.example", "id": box["tid"]}}
        self.assertEqual(self.hub.admin("/k/health/act/trust_host", trust["payload"])[0], 403, "the admin key can't trust a host")
        self.assertEqual(self.hub.admin("/api/act/health", {"action": "trust_host", **trust["payload"]})[0], 403, "nor can the agent")
        self.assertEqual(self.hub.act("health", "trust_host", {"host": "ops@box.example", "id": "0" * 16})[0], 409, "a tap pins only the fingerprint it was shown")
        self.assertEqual(self.hub.act("health", "trust_host", {"host": "ops@box.example"})[0], 409)
        self.assertEqual(self.hub.act("health", "fix", {"machine": "ops@box.example", "fix": "aptclean"})[0], 400, "no fix on a host that isn't trusted")
        self.assertEqual((self.known_hosts.read_text(), self.logins()), ("", []))
        # 3. the tap pins exactly that key in the hub's own known_hosts, and every ssh call is strict and uses only that file
        self.assertEqual(self.hub.act("health", "trust_host", trust["payload"]), (200, "trusted"))
        box = self.host("ops@box.example", lambda h: h["ok"])
        self.assertEqual(self.known_hosts.read_text(), f"box.example {k1}\n"); self.assertEqual(self.hub.mode(self.known_hosts), 0o600)
        first = self.logins()[0]
        for opt in ("-o BatchMode=yes", "-o StrictHostKeyChecking=yes", f"-o UserKnownHostsFile={self.known_hosts}", "-o GlobalKnownHostsFile=/dev/null",
                    "-o HostKeyAlias=box.example", "-- ops@box.example df -P"):
            self.assertIn(opt, first)
        self.assertNotIn("accept-new", "\n".join(self.calls("ssh ")))
        self.assertEqual(([(x["mount"], x["pct"], x["level"]) for x in box["disks"]], box["mem"]["pct"], box["failed"], box["level"]),
                         ([("/", 95, "red"), ("/data", 10, "ok")], 25, ["api.service"], "red"))
        self.assertEqual({f["fix"] for f in box["fixes"]}, {"restart", "journal", "aptclean"})
        self.assertFalse(any("down.example" in c for c in self.logins()), "trusting one host says nothing about another")
        down = self.host("ops@down.example")
        self.assertEqual(self.hub.act("health", "trust_host", {"host": down["id"], "id": down["tid"]})[0], 200)
        down = self.host("ops@down.example", lambda h: not h.get("state"))
        self.assertFalse(down["ok"]); self.assertIn("timed out", down["error"]); self.assertEqual(down["level"], "red")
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
        self.assertTrue(any(c.endswith("-- ops@box.example sudo -n systemctl restart api.service") and "StrictHostKeyChecking=yes" in c for c in self.calls("ssh ")))
        # 4. the host's key changes: a clear failure, the old pin stays, nothing is accepted without another tap
        k2, fp2 = self.serve_key("box.example", "another machine answers now")
        self.sweep()
        box = self.host("ops@box.example", lambda h: h.get("state") == "changed")
        self.assertEqual((box["ok"], box["level"], box["fps"], box["was"]), (False, "red", [{"type": "ssh-ed25519", "fp": fp2}], [fp1]))
        self.assertIn("Host key changed", box["error"])
        self.assertTrue(wait_for(lambda: any("ops@box.example: the SSH host key changed" in c for c in self.hub.hermes_calls())))
        self.sweep(); self.sweep()
        self.assertEqual(self.pins()["box.example"], k1, "the changed key is never accepted by itself")
        self.assertEqual(self.host("ops@box.example")["state"], "changed")
        self.assertTrue(any("key of ops@box.example changed" in i["title"] for i in self.hub.poll("inbox")["state"]["items"]))
        again = {"host": "ops@box.example", "id": box["tid"]}
        self.assertEqual(self.hub.admin("/k/health/act/trust_host", again)[0], 403)
        self.assertEqual(self.hub.act("health", "trust_host", trust["payload"])[0], 409, "the earlier tap doesn't cover the new key")
        self.assertEqual(self.hub.act("health", "trust_host", again)[0], 200)
        self.host("ops@box.example", lambda h: h["ok"])
        self.assertEqual(self.pins()["box.example"], k2)
        # 5. removing a host removes its pinned keys; coming back with a different key says so and waits again
        self.assertEqual(self.hub.act("health", "remove_host", {"host": "ops@box.example"})[0], 200)
        self.assertEqual(list(self.pins()), ["down.example"])
        self.assertEqual([h["id"] for h in self.sweep()["hosts"]], ["ops@down.example"])
        self.assertEqual(json.loads((self.hub.state / "data" / "setup.json").read_text())["health"]["hosts"], ["ops@down.example"])
        _, fp3 = self.serve_key("box.example", "third key")
        n = len(self.logins())
        self.hub.admin("/api/act/health", {"action": "add_host", "host": "ops@box.example"})
        box = self.host("ops@box.example", lambda h: h.get("fps"))
        self.assertEqual((box["state"], box["fps"][0]["fp"], box["was"]), ("pending", fp3, [fp2]), "the card says this isn't the key it had before")
        self.assertFalse(any("box.example" in c for c in self.logins()[n:]))
        # taken out through guided setup instead of the card: the pin goes all the same
        self.hub.act("health", "trust_host", {"host": "ops@box.example", "id": box["tid"]})
        self.host("ops@box.example", lambda h: h["ok"])
        self.assertIn("box.example", self.pins())
        self.assertEqual(self.hub.admin("/api/setup/health", {"values": {"hosts": ["ops@down.example"]}})[0], 200)
        self.sweep()
        self.assertEqual(list(self.pins()), ["down.example"])
        self.assertEqual(self.hub.act("health", "remove_host", {"host": "ops@down.example"})[0], 200)
        self.assertEqual(self.known_hosts.read_text(), "")

    def test_4_no_systemd_is_not_an_error(self):
        h = Hub(apps={"health": True}, cfg={"health": {"systemctl_bin": "/nonexistent/systemctl", "sudo": False, "interval": 3600}})
        try:
            h.admin("/x/health/open", {})
            s = wait_for(lambda: (h.poll("health").get("state") or {}) if (h.poll("health").get("state") or {}).get("loaded") else None)
            self.assertFalse(s["local"]["systemd"]); self.assertEqual(s["local"]["failed"], []); self.assertTrue(s["local"]["ok"])
        finally:
            h.close()

    def test_5_nothing_that_reaches_a_machine_is_open_to_the_agent(self):
        from inproc import load
        load()
        from apps import health
        self.assertEqual(set(health.TAP_ONLY), {"approve", "fix", "trust_host"})
        self.assertFalse(set(health.TAP_ONLY) & set(health.AGENT_ACTIONS))
        self.assertEqual(set(health.AGENT_ACTIONS), {"refresh", "add_host", "remove_host"}, "the agent can look, propose a host and take one out")
        before = self.calls("restart") + self.calls("ssh")
        for action in health.TAP_ONLY:
            body = {"fix": "restart", "arg": "nginx.service", "machine": "local", "host": "ops@box.example", "id": "x"}
            self.assertEqual(self.hub.admin(f"/k/health/act/{action}", body)[0], 403, f"admin key: {action}")
            self.assertEqual(self.hub.admin("/api/act/health", {"action": action, **body})[0], 403, f"agent route: {action}")
            self.assertEqual(self.hub.anon(f"/k/health/act/{action}", body)[0], 403, f"no token: {action}")
        self.assertIsNone(self.state()["pending"]); self.assertEqual(self.calls("restart") + self.calls("ssh"), before)

    def test_6_keys_and_fingerprints(self):
        from inproc import load
        load()
        from apps import health
        line, fp = hostkey("unit")
        t, b64 = line.split()
        self.assertEqual(health._fp(b64), fp)
        out = f"# box.example:22 SSH-2.0-x\nbox.example {line}\nbox.example {line}\n@revoked * {line}\n@cert-authority * {line}\nbox.example ssh-rsa {b64}\n" \
              f"box.example {t} not-base64!\nbox.example {t}\n-oProxyCommand=x {t} {b64} extra\n"
        self.assertEqual(health._parse_keys(out), [[t, b64]], "one plain key line; markers, a type that isn't the blob's, junk and duplicates are dropped")
        self.assertEqual(health._name("Ops@Box.Example"), "box.example")
        self.assertNotEqual(health._tid([[t, b64]]), health._tid([[t, hostkey("other")[0].split()[1]]]))
        argv = health._ssh("ops@box.example", "true")
        self.assertEqual(argv[-3:], ["--", "ops@box.example", "true"]); self.assertNotIn("StrictHostKeyChecking=accept-new", argv)
        if shutil.which("ssh-keygen"):       # the fingerprint on the card is the one the user's own ssh-keygen prints
            d = Path(tempfile.mkdtemp(prefix="cardhub-key-"))
            try:
                subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "test", "-f", str(d / "k")], check=True, stdin=subprocess.DEVNULL)
                pub = (d / "k.pub").read_text().split()
                shown = subprocess.run(["ssh-keygen", "-lf", str(d / "k.pub")], capture_output=True, text=True, check=True).stdout.split()[1]
                self.assertEqual(health._parse_keys(f"h {pub[0]} {pub[1]}\n"), [pub[:2]]); self.assertEqual(health._fp(pub[1]), shown)
            finally:
                shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
