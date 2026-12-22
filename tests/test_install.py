#!/usr/bin/env python3
"""The companion's setup.sh / uninstall.sh against stand-ins: a temp HOME and HERMES_HOME with the plugin "installed
from the catalog" (copied into <HERMES_HOME>/plugins/live-cards, as `hermes plugins install` would), stub `hermes` launchers in every shape
Hermes ships (Python console script, `#!/bin/sh` wrapper, wrapper of a wrapper, wrapper that execs Python itself),
and stub `systemctl` / `journalctl` / `sudo` first on PATH. No real Hermes, systemd unit or port 8663 is touched:
the unit goes to a temp dir (CARDHUB_UNIT_DIR) and the port is a free one picked here.

INSTALL_REPO=/path/to/another/checkout runs the same tests against that copy of the scripts."""
import json, os, signal, socket, stat, subprocess, sys, tempfile, textwrap, unittest
from pathlib import Path

REPO = Path(os.environ.get("INSTALL_REPO") or Path(__file__).resolve().parent.parent)

STUB_HERMES = '''#!{py}
"""Stub hermes: logs every call. Like the real one, `plugins enable` never grants a capability without a terminal.
`plugins list --json` lists live-cards when its folder is there, as <stub-plugin> says (status TAB source)."""
import json, os, sys
home = os.environ.get("HERMES_HOME", ".")
with open(os.path.join(home, "stub-hermes.log"), "a") as f:
    f.write(" ".join(sys.argv[1:]) + " [HERMES_HOME=%s]\\n" % home)
if sys.argv[1:3] == ["plugins", "list"]:
    rows = []
    if os.path.isdir(os.path.join(home, "plugins", "live-cards")):
        try:
            status, source = open(os.path.join(home, "stub-plugin")).read().strip().split("\\t")
        except OSError:
            status, source = "enabled", "catalog:community@0123abcd"
        rows.append(dict(name="live-cards", status=status, version="1.3.0", description="", source=source, removed=None))
    print(json.dumps(rows))
elif sys.argv[1:3] == ["plugins", "capabilities"]:
    granted = os.path.exists(os.path.join(home, "stub-granted"))
    print("live-cards (user)\\n  conversation.cards: %s" % ("granted" if granted else "not granted"))
elif sys.argv[1:3] == ["plugins", "enable"]:
    print("Non-interactive session: capabilities NOT granted (fail closed).")
elif sys.argv[1:2] == ["send"]:
    print("Sent to push")
'''

# The shape of the real launcher on a source install: /bin/sh execs Python with the program inline, over many lines.
INLINE_LAUNCHER = '''#!/bin/sh
exec {py} -I -c 'import os, re, sys
sys.path.insert(0, "/nowhere")
print("stub")
' "$@"
'''

STUB_SYSTEMCTL = '''#!{py}
"""Stub systemctl. `restart` fails the way systemd does when it can't build the sandbox (if the unit asks for one and
STUB_SANDBOX_FAILS=1), otherwise starts the unit's ExecStart and records its pid. Everything else succeeds quietly."""
import os, subprocess, sys
state, args = os.environ["STUB_STATE"], [a for a in sys.argv[1:] if not a.startswith("-")]
with open(os.path.join(state, "systemctl.log"), "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
if args[:1] == ["is-active"]:
    sys.exit(3)
if args[:1] == ["show"]:
    print("Result=exit-code\\nExecMainCode=1\\nExecMainStatus=226")
if args[:1] == ["restart"]:
    unit = open(os.path.join(os.environ["CARDHUB_UNIT_DIR"], args[1] + ".service")).read()
    if "PrivateTmp=true" in unit and os.environ.get("STUB_SANDBOX_FAILS") == "1":
        with open(os.path.join(state, "journal.log"), "a") as f:
            f.write("systemd[1]: %s.service: Failed to set up mount namespacing: Permission denied\\n" % args[1])
            f.write("systemd[1]: %s.service: Failed at step NAMESPACE spawning /usr/bin/python3: Permission denied\\n" % args[1])
            f.write("systemd[1]: %s.service: Main process exited, code=exited, status=226/NAMESPACE\\n" % args[1])
        sys.exit(1)
    env = dict(os.environ)
    for line in unit.splitlines():
        if line.startswith("Environment=") and not line.startswith("Environment=HOME="):   # HOME stays the temp one
            k, _, v = line[len("Environment="):].partition("=")
            env[k] = v
        if line.startswith("ExecStart="):
            cmd = line[len("ExecStart="):].split()
    p = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    open(os.path.join(state, "hub.pid"), "w").write(str(p.pid))
'''

STUB_JOURNALCTL = '''#!/bin/sh
cat "$STUB_STATE/journal.log" 2>/dev/null
exit 0
'''

# Runs the command it is given, after noting who it was asked to run it as.
STUB_SUDO = '''#!/bin/sh
echo "$*" >> "$STUB_STATE/sudo.log"
while [ $# -gt 0 ]; do case "$1" in -u) shift 2 ;; -*) shift ;; *) break ;; esac; done
exec "$@"
'''


def write_exec(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Box:
    """One throwaway machine: HOME, HERMES_HOME, a fake Hermes checkout with a console-script `hermes`, stub tools."""

    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cardhub-install-", dir=os.environ.get("TMPDIR")))
        self.home = self.tmp / "home"
        self.hh = self.home / ".hermes"
        self.hh.mkdir(parents=True)
        self.agent = self.tmp / "opt" / "hermes-agent"
        (self.agent / "agent").mkdir(parents=True)
        (self.agent / "agent" / "__init__.py").write_text("")
        (self.agent / "agent" / "vault_store.py").write_text("# stand-in\n")
        self.console = write_exec(self.agent / "venv" / "bin" / "hermes", STUB_HERMES.format(py=sys.executable))
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.units = self.tmp / "units"
        self.units.mkdir()
        self.bin = self.tmp / "stubbin"
        write_exec(self.bin / "systemctl", STUB_SYSTEMCTL.format(py=sys.executable))
        write_exec(self.bin / "journalctl", STUB_JOURNALCTL)
        write_exec(self.bin / "sudo", STUB_SUDO)
        self.dir = self.hh / "cardhub"
        self.plugin = self.hh / "plugins" / "live-cards"       # what `hermes plugins install live-cards` puts there
        self.plugin.parent.mkdir(parents=True)
        subprocess.run(["cp", "-R", str(REPO / "plugin"), str(self.plugin)], check=True)
        subprocess.run(["find", str(self.plugin), "-name", "__pycache__", "-prune", "-exec", "rm", "-rf", "{}", "+"])

    def env(self, **extra):
        # nothing from the caller's Hermes or cardhub (other test modules export CARDHUB_CONFIG and HERMES_HOME)
        e = {k: v for k, v in os.environ.items()
             if not k.startswith(("HERMES_", "CARDHUB_", "API_SERVER_", "BROWSER_")) and k != "PYTHON"}
        e.update(HOME=str(self.home), PATH=str(self.bin) + os.pathsep + e.get("PATH", ""), STUB_STATE=str(self.state),
                 CARDHUB_UNIT_DIR=str(self.units), CARDHUB_WAIT="4")
        e.update(extra)
        return e

    def install(self, *args, hermes=None, **env):
        cmd = ["bash", str(self.plugin / "companion" / "setup.sh"), "--no-tailscale", "--hermes-home", str(self.hh),
               "--hermes-bin", str(hermes or self.console), *args]
        return subprocess.run(cmd, capture_output=True, text=True, env=self.env(**env), stdin=subprocess.DEVNULL, timeout=180)

    def config(self):
        return json.loads((self.dir / "config.json").read_text())

    def hermes_log(self):
        p = self.hh / "stub-hermes.log"
        return p.read_text() if p.exists() else ""

    def close(self):
        pid = self.state / "hub.pid"
        if pid.exists():                       # only ever the process this test started, by pid
            try:
                os.killpg(int(pid.read_text()), signal.SIGTERM)
            except (OSError, ValueError):
                pass
        subprocess.run(["rm", "-rf", str(self.tmp)])


class BoxCase(unittest.TestCase):
    def setUp(self):
        self.box = Box()
        self.addCleanup(self.box.close)


class TestFindHermes(BoxCase):
    """Review item 10: the Hermes interpreter and agent dir are found whatever shape the `hermes` launcher has."""

    def launchers(self):
        b = self.box
        sh = write_exec(b.tmp / "usr" / "bin" / "hermes", '#!/bin/sh\nexec %s "$@"\n' % b.console)
        twice = write_exec(b.tmp / "usr" / "bin" / "hermes2", '#!/bin/sh\n# a comment first\nexec "%s" "$@"\n' % sh)
        link = b.tmp / "usr" / "bin" / "hermes-link"
        link.symlink_to(twice)
        inline = write_exec(b.agent / ".hermes" / "bin" / "hermes", INLINE_LAUNCHER.format(py=sys.executable))
        outer = write_exec(b.tmp / "usr" / "bin" / "hermes3", '#!/bin/sh\nexec %s "$@"\n' % inline)
        return {"python console script": b.console, "sh wrapper that execs the console script": sh,
                "symlink to a wrapper of a wrapper": link, "sh wrapper that execs python -c itself": inline,
                "sh wrapper of the python -c launcher (this machine's shape)": outer}

    def test_check_reports_python_and_agent_dir_for_every_launcher_shape(self):
        for name, launcher in self.launchers().items():
            with self.subTest(name):
                r = self.box.install("--check", "--service", "none", hermes=launcher)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn("hermes python : %s\n" % sys.executable, r.stdout)
                self.assertIn("agent dir     : %s\n" % self.box.agent, r.stdout)
                self.assertNotIn("No Hermes vault module found", r.stderr)
        self.assertFalse(self.box.dir.exists(), "--check must not install anything")

    def test_install_through_a_sh_wrapper_writes_python_and_agent_dir_to_config(self):
        sh = self.launchers()["sh wrapper that execs the console script"]
        r = self.box.install("--service", "none", "--port", str(free_port()), hermes=sh)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        cfg = self.box.config()
        self.assertEqual(cfg["hermes_python"], sys.executable)
        self.assertEqual(cfg["hermes_agent_dir"], str(self.box.agent))
        self.assertEqual(cfg["hermes_bin"], str(sh))

    def test_a_launcher_with_no_python_behind_it_says_so(self):
        odd = write_exec(self.box.tmp / "usr" / "bin" / "hermes-odd", "#!/bin/sh\necho not hermes\n")
        r = self.box.install("--check", "--service", "none", hermes=odd)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("hermes python : not found", r.stdout)
        self.assertIn("Couldn't work out which Python Hermes runs on", r.stderr)


class TestSandbox(BoxCase):
    """The systemd sandbox is opt-in (--sandbox); when asked for, it is never dropped silently."""

    def test_hardened_start_failure_stops_the_install_and_keeps_the_hardened_unit(self):
        r = self.box.install("--service", "system", "--sandbox", "--port", str(free_port()), STUB_SANDBOX_FAILS="1")
        out = r.stdout + r.stderr
        self.assertNotEqual(r.returncode, 0, out)
        self.assertIn("Failed at step NAMESPACE", out)                   # the reason, from the journal
        self.assertIn("The hardened service did not start", out)
        self.assertIn("--no-sandbox", out)                                # the only way to go without it is to type it
        self.assertNotIn("card service (", out.split("did not start", 1)[-1])
        unit = (self.box.units / "hermes-cardhub.service").read_text()
        self.assertIn("ProtectSystem=full", unit)                         # not rewritten without the sandbox
        self.assertIn("PrivateTmp=true", unit)
        log = (self.box.state / "systemctl.log").read_text()
        self.assertEqual(log.count("restart hermes-cardhub"), 1, log)     # no second, unhardened start
        self.assertIn("disable --now hermes-cardhub", log)                # and not left restart-looping
        self.assertFalse((self.box.state / "hub.pid").exists())

    def test_default_is_no_sandbox_so_every_card_works_and_is_reported(self):
        r = self.box.install("--service", "system", "--port", str(free_port()), STUB_SANDBOX_FAILS="1",
                             CARDHUB_WAIT="15")
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        unit = (self.box.units / "hermes-cardhub.service").read_text()
        self.assertNotIn("ProtectSystem", unit)
        self.assertNotIn("NoNewPrivileges", unit)           # sudo (health fixes) and hermes update must work
        self.assertIn("User=", unit)
        self.assertIn("without systemd's sandbox", out)
        self.assertIn("systemd sandbox OFF (--no-sandbox)", out)
        self.assertEqual(json.loads((self.box.dir / "install.json").read_text())["sandbox"], "OFF (--no-sandbox)")

    def test_hardened_start_that_works_reports_the_sandbox_on(self):
        r = self.box.install("--service", "system", "--sandbox", "--port", str(free_port()), CARDHUB_WAIT="15")
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("ProtectSystem=full", (self.box.units / "hermes-cardhub.service").read_text())
        self.assertIn("systemd sandbox on", out)

    def test_help_documents_the_opt_out(self):
        r = subprocess.run(["bash", str(REPO / "plugin" / "companion" / "setup.sh"), "--help"], capture_output=True, text=True)
        self.assertIn("--sandbox", r.stdout)
        self.assertIn("Off by default", r.stdout)


class TestPush(BoxCase):
    """Review item 13: say whether phone push is there, and how to get it; never silently."""

    def connector(self, config_yaml):
        d = self.box.hh / "plugins" / "hermes-mobile-app-connector"
        d.mkdir(parents=True)
        (d / "plugin.yaml").write_text('name: hermes-mobile-app-connector\nversion: "2.0.2"\n')
        (self.box.hh / "config.yaml").write_text(textwrap.dedent(config_yaml))

    def check(self):
        r = self.box.install("--check", "--service", "none")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lines = [l for l in r.stdout.splitlines() if l.strip().startswith("push")]
        self.assertEqual(len(lines), 1, r.stdout)
        return lines[0].strip()

    def test_no_connector(self):
        line = self.check()
        self.assertTrue(line.startswith("push unavailable: the official hermes-mobile-app-connector plugin isn't in"), line)
        self.assertIn("hermes update", line)

    def test_connector_enabled_block_list(self):
        self.connector("""\
            model: {default: stub}
            plugins:
              enabled:
              - hermes-mobile-app-connector
              - something-else
              disabled: []
            """)
        self.assertTrue(self.check().startswith("push: available via push (hermes-mobile-app-connector 2.0.2"))

    def test_connector_enabled_flow_list(self):
        self.connector("plugins:\n  enabled: [other, 'hermes-mobile-app-connector']\n")
        self.assertTrue(self.check().startswith("push: available via push"))

    def test_connector_disabled_wins_over_enabled(self):
        self.connector("plugins:\n  enabled:\n    - hermes-mobile-app-connector\n  disabled:\n    - hermes-mobile-app-connector\n")
        line = self.check()
        self.assertTrue(line.startswith("push unavailable: the hermes-mobile-app-connector plugin is installed but disabled"), line)
        self.assertIn("hermes plugins enable hermes-mobile-app-connector", line)

    def test_connector_on_disk_but_not_enabled(self):
        self.connector("plugins:\n  enabled:\n    - other\n")
        self.assertTrue(self.check().startswith("push unavailable: the hermes-mobile-app-connector plugin is installed but not enabled"))

    def test_install_writes_push_target_only_when_detected_and_keeps_yours(self):
        port = str(free_port())
        r = self.box.install("--service", "none", "--port", port)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("push unavailable:", r.stdout + r.stderr)
        self.assertIn("  push unavailable:", r.stdout)                    # and again in the summary
        self.assertNotIn("push_target", self.box.config())
        self.connector("plugins:\n  enabled:\n  - hermes-mobile-app-connector\n")
        r = self.box.install("--service", "none", "--port", port)
        self.assertIn("  push: available via push", r.stdout)
        self.assertEqual(self.box.config()["push_target"], ["push"])
        cfg = self.box.config()
        cfg["push_target"] = ["telegram", "push"]
        (self.box.dir / "config.json").write_text(json.dumps(cfg))
        r = self.box.install("--service", "none", "--port", port)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.box.config()["push_target"], ["telegram", "push"])
        self.assertIn("push: using push_target from", r.stdout)
        self.assertIn("telegram, push", r.stdout)


class TestPluginIsHermesBusiness(BoxCase):
    """1.3.0 (catalog review): the plugin is installed and enabled by Hermes from the catalog. The companion setup only
    checks it is there, never copies, enables or writes into it, and is the same release as the plugin it came with."""

    def tree(self):
        return sorted((str(p.relative_to(self.box.plugin)), p.stat().st_mtime_ns) for p in self.box.plugin.rglob("*") if "__pycache__" not in p.parts)

    def test_catalog_plugin_enabled_not_granted_never_enables_it(self):
        before = self.tree()
        r = self.box.install("--service", "none", "--port", str(free_port()))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.tree(), before, "nothing in the installed plugin's folder is written")
        self.assertFalse((self.box.plugin / "cardhub.json").exists())
        log = self.box.hermes_log()
        self.assertIn("plugins list --json", log)
        self.assertNotIn("plugins enable", log); self.assertNotIn("plugins install", log)
        self.assertIn("Plugin: live-cards from the plugin catalog (catalog:community@0123abcd), enabled", r.stdout)
        self.assertIn("cards cap : not granted (optional, below)", r.stdout)
        self.assertIn("HERMES_HOME=%s %s plugins enable live-cards" % (self.box.hh, self.box.console), r.stdout.split("Optional: let cards", 1)[1])
        info = json.loads((self.box.dir / "install.json").read_text())
        self.assertEqual((info["release"], info["plugin_dir"]), ("1.3.1", str(self.box.plugin.resolve())))
        self.assertNotIn("skill_dir", info)
        self.assertTrue((self.box.dir / "hub.py").exists()); self.assertFalse((self.box.dir / "setup.sh").exists())
        self.assertIn('VERSION = "1.3.1"', (self.box.dir / "hub.py").read_text(), "the service is the plugin's own release")

    def test_already_granted_asks_for_nothing(self):
        (self.box.hh / "stub-granted").write_text("")
        r = self.box.install("--service", "none", "--port", str(free_port()))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("cards cap : granted", r.stdout)
        self.assertNotIn("plugins enable live-cards", r.stdout)

    def test_installed_but_not_enabled_names_the_command_and_does_not_run_it(self):
        (self.box.hh / "stub-plugin").write_text("not enabled\tcatalog:community@0123abcd")
        r = self.box.install("--service", "none", "--port", str(free_port()))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("installed but not enabled", r.stdout)
        self.assertNotIn("plugins enable", self.box.hermes_log())

    def test_no_plugin_stops_before_anything_is_installed(self):
        setup = self.box.tmp / "copy"
        subprocess.run(["cp", "-R", str(self.box.plugin), str(setup)], check=True)
        subprocess.run(["rm", "-rf", str(self.box.plugin)], check=True)
        r = subprocess.run(["bash", str(setup / "companion" / "setup.sh"), "--no-tailscale", "--hermes-home", str(self.box.hh),
                            "--hermes-bin", str(self.box.console), "--service", "none"], capture_output=True, text=True,
                           env=self.box.env(), stdin=subprocess.DEVNULL, timeout=120)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("plugins install live-cards", r.stderr)
        self.assertFalse(self.box.dir.exists())

    def test_a_plugin_copied_in_by_the_old_installer_is_refused_with_the_upgrade_steps(self):
        (self.box.hh / "stub-plugin").write_text("enabled\tuser")
        (self.box.plugin / "cardhub.json").write_text('{"config": "x"}')
        r = self.box.install("--service", "none", "--port", str(free_port()))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("older install.sh", r.stderr)
        self.assertIn("plugins remove live-cards", r.stderr); self.assertIn("plugins install live-cards", r.stderr)
        self.assertFalse(self.box.dir.exists())

    def test_a_non_catalog_plugin_needs_the_explicit_flag(self):
        (self.box.hh / "stub-plugin").write_text("enabled\tgit")
        r = self.box.install("--service", "none", "--port", str(free_port()))
        self.assertNotEqual(r.returncode, 0); self.assertIn("--any-plugin-source", r.stderr)
        r = self.box.install("--service", "none", "--port", str(free_port()), "--any-plugin-source")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_upgrade_from_1_2_drops_the_copied_api_key_and_the_old_skill_copy(self):
        port = str(free_port())
        self.assertEqual(self.box.install("--service", "none", "--port", port).returncode, 0)
        cfg = self.box.config(); keys = (cfg["admin_key"], cfg["card_secret"])
        cfg["api_key"] = "copied-from-hermes-env-by-1.2"; (self.box.dir / "config.json").write_text(json.dumps(cfg))
        old_skill = self.box.hh / "skills" / "live-cards"
        old_skill.mkdir(parents=True); (old_skill / "SKILL.md").write_text("---\nname: live-cards\n---\n")
        info = json.loads((self.box.dir / "install.json").read_text()); info["skill_dir"] = str(old_skill)
        (self.box.dir / "install.json").write_text(json.dumps(info))
        (self.box.hh / ".env").write_text("API_SERVER_KEY=must-never-be-read\n")
        r = self.box.install("--service", "none", "--port", port)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        cfg = self.box.config()
        self.assertNotIn("api_key", cfg); self.assertNotIn("must-never-be-read", json.dumps(cfg))
        self.assertEqual((cfg["admin_key"], cfg["card_secret"]), keys, "your keys and cards are kept")
        self.assertFalse(old_skill.exists(), "the unpinned skill copy is gone; the skill comes with the plugin")
        self.assertIn("Removed the copy of Hermes' API server key", r.stdout)

    def test_upgrade_turns_the_email_lock_on_once_and_then_keeps_the_owners_choice(self):
        port = str(free_port())
        self.assertEqual(self.box.install("--service", "none", "--port", port).returncode, 0)
        cfg = self.box.config()
        self.assertIs(cfg["email"]["read_only"], True, "a new install is locked")
        cfg.pop("config_rev"); cfg["email"] = {"read_only": False, "read_tools": ["mail_list"]}      # what 1.3.0 wrote for everybody
        (self.box.dir / "config.json").write_text(json.dumps(cfg))
        r = self.box.install("--service", "none", "--port", port)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.box.config()["email"], {"read_tools": ["mail_list"]}); self.assertIn("read-only by default", r.stdout + r.stderr)
        cfg = self.box.config(); cfg["email"]["read_only"] = False; (self.box.dir / "config.json").write_text(json.dumps(cfg))
        self.assertEqual(self.box.install("--service", "none", "--port", port).returncode, 0)
        self.assertIs(self.box.config()["email"]["read_only"], False, "turned off by the owner after that: kept")

    def test_the_root_install_sh_only_explains(self):
        r = subprocess.run(["bash", str(REPO / "install.sh")], capture_output=True, text=True, env=self.box.env(), timeout=30)
        self.assertEqual(r.returncode, 1)
        self.assertIn("hermes plugins install live-cards", r.stderr); self.assertIn("companion/setup.sh", r.stderr)
        self.assertFalse(self.box.dir.exists()); self.assertEqual(self.box.hermes_log(), "")

    def test_install_prompt_installs_from_the_catalog(self):
        text = (REPO / "INSTALL_PROMPT.md").read_text()
        self.assertIn("hermes plugins install live-cards", text)
        self.assertIn("companion/setup.sh", text)
        self.assertNotIn("git clone", text); self.assertNotIn("./install.sh", text)


class TestUninstall(BoxCase):
    """uninstall.sh removes the card service only: the plugin is Hermes' to remove."""

    def installed(self):
        r = self.box.install("--service", "none", "--port", str(free_port()))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def uninstall(self, **env):
        return subprocess.run(["bash", str(self.box.dir / "uninstall.sh")], capture_output=True, text=True,
                              env=self.box.env(**env), stdin=subprocess.DEVNULL, timeout=120)

    def test_removes_the_service_and_never_touches_the_plugin(self):
        self.installed()
        log0 = self.box.hermes_log()
        r = self.uninstall()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.box.dir.exists())
        self.assertTrue((self.box.plugin / "plugin.yaml").exists(), "the plugin stays")
        self.assertEqual(self.box.hermes_log(), log0, "no hermes command at all")
        self.assertIn("plugins remove live-cards", r.stdout)

    def test_keep_data_keeps_config_and_cards(self):
        self.installed()
        r = subprocess.run(["bash", str(self.box.dir / "uninstall.sh"), "--keep-data"], capture_output=True, text=True,
                           env=self.box.env(), stdin=subprocess.DEVNULL, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((self.box.dir / "config.json").exists()); self.assertFalse((self.box.dir / "hub.py").exists())


if __name__ == "__main__":
    unittest.main()
