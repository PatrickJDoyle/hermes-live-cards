#!/usr/bin/env bash
# Clean-machine test: install, check, re-install, uninstall inside a throwaway Ubuntu container with systemd.
# Uses fake HERMES_HOMEs and a stub `hermes`; skips Tailscale with --no-tailscale. Removes the container at the end.
#   tests/clean_machine_test.sh            (needs docker; never touches the host's Hermes)
# Two installs are exercised: Hermes owned by root (service must be root, sandboxed) and Hermes owned by a normal
# user (service must run as that user, not root). `hermes` is a `#!/bin/sh` wrapper that execs the real (stub)
# launcher, as on a source install. Also: a hardened service that can't start must stop the install (no silent
# downgrade; --no-sandbox is the typed opt-out), the "push:" line with and without the mobile connector plugin, the
# optional grant command for the owner, and uninstall leaving the plugin to Hermes. Since 1.3.0 the plugin is "installed
# from the catalog" by copying plugin/ to <HERMES_HOME>/plugins/live-cards (what `hermes plugins install` produces),
# and the companion is set up with that copy's companion/setup.sh.
set -uo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
IMG=hermes-live-cards-test:latest
C=hlc-clean-test-$$
C2=hlc-clean-test-$$-nosandbox
cleanup() { docker rm -f "$C" "$C2" >/dev/null 2>&1 || true; }
trap cleanup EXIT
step() { printf '\n\033[1;36m######## %s\033[0m\n' "$*"; }
in_c() { docker exec "$C" bash -lc "$*"; }
# start_machine NAME [docker run options]: a container with systemd as PID 1
start_machine() {
  local name="$1"; shift
  docker run -d --name "$name" "$@" --cgroupns=host -v /sys/fs/cgroup:/sys/fs/cgroup:rw --tmpfs /run --tmpfs /run/lock --tmpfs /tmp "$IMG" >/dev/null || return 1
  for _ in $(seq 1 30); do docker exec "$name" systemctl is-system-running 2>/dev/null | grep -qE 'running|degraded' && break; sleep 1; done
}
# copy_repo NAME: the repo to /opt/hermes-live-cards, and `hermes` = a #!/bin/sh wrapper that execs the stub launcher
copy_repo() {
  tar -C "$REPO" --exclude=.git --exclude='__pycache__' --exclude=node_modules --exclude=plugin/companion/config.json --exclude=plugin/companion/cards --exclude=plugin/companion/out --exclude=plugin/companion/data -cf - . \
    | docker exec -i "$1" bash -c 'mkdir -p /opt/hermes-live-cards /usr/local/lib/hermes-agent/venv/bin && tar -C /opt/hermes-live-cards -xf -'
  docker cp "$REPO/tests/docker/stub-hermes" "$1:/usr/local/lib/hermes-agent/venv/bin/hermes"
  docker cp "$REPO/tests/docker/hermes-wrapper" "$1:/usr/local/bin/hermes"
  docker exec "$1" chmod +x /usr/local/bin/hermes /usr/local/lib/hermes-agent/venv/bin/hermes
}
# install_plugin NAME HERMES_HOME OWNER: what `hermes plugins install live-cards` leaves on disk
install_plugin() { docker exec "$1" bash -c "mkdir -p $2/plugins && rm -rf $2/plugins/live-cards && cp -R /opt/hermes-live-cards/plugin $2/plugins/live-cards && chown -R $3 $2/plugins"; }
JOBS='{"jobs":[{"id":"job1","name":"Morning brief","schedule":{"kind":"cron","expr":"0 7 * * *"},"enabled":true,"state":"scheduled","last_status":"ok","last_run_at":"2026-12-13T07:00:00+00:00","next_run_at":"2030-01-01T07:00:00+00:00"},{"id":"job2","name":"Hourly check","schedule":{"kind":"cron","expr":"0 9-17 * * 1-5"},"enabled":true,"state":"scheduled","last_status":"ok"}]}'

step "build image"
docker build -q -t "$IMG" "$REPO/tests/docker" || exit 1
step "start container (systemd as PID 1)"
# SYS_ADMIN + no AppArmor profile: what systemd needs to build the service sandbox (mount namespaces) in a container.
# Without them the hardened unit cannot start at all; that machine is the last part of this test.
start_machine "$C" --cap-add SYS_ADMIN --security-opt apparmor=unconfined || exit 1
in_c 'echo "systemd: $(systemctl is-system-running)"; . /etc/os-release; echo "$PRETTY_NAME, $(python3 -V), node $(node -v)"; python3 -c "import aiohttp" 2>&1 | tail -1'

step "copy repo + fake Hermes (HERMES_HOME=/root/.hermes, stub hermes behind a #!/bin/sh wrapper, two cron jobs)"
copy_repo "$C"
install_plugin "$C" /root/.hermes root
in_c "head -3 /usr/local/bin/hermes && mkdir -p /root/.hermes/cron /root/.hermes/cache/scratch /root/.hermes/skills &&
  echo '# demo report' > /root/.hermes/cache/scratch/report.md && printf 'name,price\nA,1\n' > /root/.hermes/cache/scratch/prices.csv &&
  echo '$JOBS' > /root/.hermes/cron/jobs.json && ls -la /root/.hermes"

step "install WITHOUT --no-tailscale must refuse (no Tailscale here)"
in_c 'bash /root/.hermes/plugins/live-cards/companion/setup.sh; echo "exit code: $?"'

step "A. root-owned Hermes: setup.sh --no-tailscale"
in_c 'bash /root/.hermes/plugins/live-cards/companion/setup.sh --no-tailscale > /var/tmp/first.txt 2>&1; RC=$?; cat /var/tmp/first.txt; echo "exit code: $RC"'

step "A. found Python through the sh wrapper; sandbox on; push line; the one command left for the owner"
in_c 'python3 - <<PY
import json; c = json.load(open("/root/.hermes/cardhub/config.json")); i = json.load(open("/root/.hermes/cardhub/install.json"))
print("PASS" if c["hermes_bin"] == "/usr/local/bin/hermes" and c["hermes_python"] == "/usr/bin/python3" else "FAIL",
      "hermes is a #!/bin/sh wrapper; hermes_python ->", repr(c["hermes_python"]))
print("PASS" if i["sandbox"] == "on" else "FAIL", "install.json sandbox ->", i["sandbox"])
print("PASS" if "push_target" not in c else "FAIL", "no connector plugin: push_target not written")
PY
  grep -q "ProtectSystem=full" /etc/systemd/system/hermes-cardhub.service && grep -q "systemd sandbox on" /var/tmp/first.txt && echo "PASS hardened unit installed and reported" || echo "FAIL hardened unit";
  P=$(systemctl show hermes-cardhub -p MainPID --value); [ "$(readlink /proc/$P/ns/mnt)" != "$(readlink /proc/1/ns/mnt)" ] && echo "PASS the hub really runs in its own mount namespace (sandbox applied)" || echo "FAIL the hub shares PID 1 mount namespace";
  grep -q "starting the service without it" /var/tmp/first.txt && echo "FAIL the sandbox was dropped" || echo "PASS no downgrade message";
  [ "$(grep -c "push unavailable: the official hermes-mobile-app-connector plugin isn.t in /root/.hermes/plugins" /var/tmp/first.txt)" = 2 ] && echo "PASS push unavailable, with the reason and the fix (preflight + summary)" || echo "FAIL push line";
  grep -q "Optional: let cards arrive" /var/tmp/first.txt && echo "PASS the optional grant command is named for the owner" || echo "FAIL grant command";
  grep -q "^plugins enable" /root/.hermes/stub-hermes.log && echo "FAIL the setup enabled the plugin" || echo "PASS the setup never enabled the plugin (Hermes owns that)"'
in_c 'systemctl status hermes-cardhub --no-pager | head -4; systemctl show hermes-cardhub -p User -p NoNewPrivileges -p ProtectSystem -p PrivateTmp;
  ls -la /root/.hermes/cardhub | head -20; ls /root/.hermes/plugins/live-cards; test -e /root/.hermes/skills/live-cards && echo "FAIL a skill copy" || echo "PASS no skill copy (it comes with the plugin)";
  test -e /root/.hermes/plugins/live-cards/cardhub.json && echo "FAIL wrote into the plugin" || echo "PASS nothing written into the plugin"; grep "plugins" /root/.hermes/stub-hermes.log'

step "A. setup.sh printed, per card, ready or needs setup + the reason"
in_c 'bash /root/.hermes/plugins/live-cards/companion/setup.sh --no-tailscale > /var/tmp/cards.txt 2>&1; grep -E "^  (core|recommended|extra) " /var/tmp/cards.txt;
  grep -q "core *Calls *hidden until set up (Calls: phone calls on your behalf (needs Twilio + ElevenLabs))" /var/tmp/cards.txt && ! grep -q "core *Calls *needs setup" /var/tmp/cards.txt && echo "PASS Calls: hidden until set up, one quiet line, no needs-setup nag" || echo "FAIL Calls line";
  grep -qi "claude usage" /var/tmp/cards.txt && echo "FAIL the cut Claude usage card is still listed" || echo "PASS no Claude usage card";
  grep -q "core *Needs you *ready" /var/tmp/cards.txt && echo "PASS Needs you: ready" || echo "FAIL inbox line";
  grep -q "extra *Price watch *off" /var/tmp/cards.txt && echo "PASS extras are listed as off" || echo "FAIL extras line";
  grep -E "^  (core|recommended|extra) " /var/tmp/cards.txt | grep -qi takeover && echo "FAIL takeover is listed" || echo "PASS takeover is not listed"'

step "A. check every card"
in_c 'cd /opt/hermes-live-cards && python3 tests/check_cards.py --dir /root/.hermes/cardhub --expect-user root'

step "A. the plugin loads against this install (fake Hermes plugin context)"
in_c 'cd /opt/hermes-live-cards && python3 - <<PY
import importlib.util, json
spec = importlib.util.spec_from_file_location("lc", "/root/.hermes/plugins/live-cards/__init__.py"); P = importlib.util.module_from_spec(spec); spec.loader.exec_module(P)
class Ctx:
    tools = {}; hooks = {}; transports = {}
    def register_tool(self, name, toolset, schema, handler, **k): self.tools[name] = handler
    def register_hook(self, n, f, **k): self.hooks[n] = f
    def register_approval_transport(self, n, f): self.transports[n] = f
    def on_unload(self, f): pass
    def post_card(self, *a, **k): return {"ok": False, "error": "consent_required"}
c = Ctx(); P.register(c)
r = json.loads(c.tools["show_card"]({"card": "routines"}))
print("PASS" if r.get("success") and r["preview"].startswith("::preview{file=\"/root/.hermes/cardhub/out/routines.") else "FAIL", "plugin tool show_card ->", r)
j = json.loads(c.tools["card_job"]({"action": "new", "title": "Live cards are working"}))
print("PASS" if j.get("success") else "FAIL", "plugin tool card_job new ->", j.get("id"))
print("PASS" if sorted(c.tools) == ["card_call","card_do","card_draft","card_job","card_run","card_setup","card_takeover","card_vault","card_wait","show_card"] and "live-cards" in c.transports else "FAIL", "10 tools, approval transport and", len(c.hooks), "hooks registered")
s = json.loads(c.tools["card_setup"]({"action": "list"}))
print("PASS" if s.get("success") and len(s["cards"]) >= 14 and not any("takeover" in json.dumps(x).lower() for x in s["cards"]) else "FAIL", "plugin tool card_setup list ->", len(s.get("cards", [])), "cards")
k = json.loads(c.tools["card_call"]({"action": "new", "to": "+15550100", "name": "Install test", "brief": "never placed"}))
print("PASS" if not k.get("success") and k.get("setup_needed") and "preview" not in k else "FAIL", "plugin tool card_call on a machine with no Twilio ->", (k.get("error") or "")[:60], "(no card: Calls stays hidden until set up)")
ro = P.RO_PREFIX + "0" * 32
print("PASS" if c.hooks["pre_tool_call"](tool_name="mcp__gmail__send_message", args={}, session_id=ro)["action"] == "block" and c.hooks["pre_tool_call"](tool_name="mcp__gmail__search_threads", args={}, session_id=ro) is None else "FAIL", "read-only run guard: send is refused, search is allowed")
PY'

step "A. unit tests inside the clean machine"
# TMPDIR: this container mounts /tmp noexec, and the tests run a stub `hermes` script from their temp dir
in_c 'cd /opt/hermes-live-cards && TMPDIR=/var/tmp PYTHONDONTWRITEBYTECODE=1 python3 -W ignore -m unittest discover -s tests 2>&1 | grep "^FAIL:\|^ERROR:\|^Ran \|^OK\|^FAILED\|skipped"'

step "A. demo card, as INSTALL_PROMPT asks the user's Hermes to post"
in_c 'python3 /root/.hermes/cardhub/card.py new --title "Live cards are working"'

step "A. re-run setup.sh (idempotent: keys and port kept; sandbox back on) + example app dir + takeover opt-in"
in_c 'K1=$(python3 -c "import json;c=json.load(open(\"/root/.hermes/cardhub/config.json\"));print(c[\"admin_key\"]+c[\"card_secret\"])");
  python3 - <<PY
import json; p="/root/.hermes/cardhub/config.json"; c=json.load(open(p)); c["app_dirs"]=["/opt/hermes-live-cards/examples/hello"]; json.dump(c,open(p,"w"),indent=2)
PY
  bash /root/.hermes/plugins/live-cards/companion/setup.sh --no-tailscale --enable-takeover | tail -16;
  K2=$(python3 -c "import json;c=json.load(open(\"/root/.hermes/cardhub/config.json\"));print(c[\"admin_key\"]+c[\"card_secret\"])");
  [ "$K1" = "$K2" ] && echo "PASS keys kept across re-install" || echo "FAIL keys changed";
  python3 -c "import json;c=json.load(open(\"/root/.hermes/cardhub/config.json\"));print(\"config:\",{k:c[k] for k in (\"port\",\"base\",\"apps\",\"app_dirs\")})";
  stat -c "config.json mode %a owner %U" /root/.hermes/cardhub/config.json;
  grep -q "ProtectSystem=full" /etc/systemd/system/hermes-cardhub.service && echo "PASS a plain re-install is hardened again" || echo "FAIL sandbox not restored"'
in_c 'cd /opt/hermes-live-cards && python3 tests/check_cards.py --dir /root/.hermes/cardhub --expect-plugin hello --expect-user root | tail -14'

step "A. upgrade from the old single-key config: the shared key is retired"
in_c 'python3 - <<PY
import json; p="/root/.hermes/cardhub/config.json"; c=json.load(open(p)); c.pop("admin_key"); c.pop("card_secret"); c["widget_key"]="old-shared-key-that-was-in-every-card"; c["open_reads"]=True; json.dump(c,open(p,"w"),indent=2)
PY
  bash /root/.hermes/plugins/live-cards/companion/setup.sh --no-tailscale 2>&1 | grep -i "config:\|legacy\|Upgraded";
  python3 -c "import json;c=json.load(open(\"/root/.hermes/cardhub/config.json\"));print(\"PASS legacy key removed, new keys generated\" if \"widget_key\" not in c and \"open_reads\" not in c and len(c[\"admin_key\"])>=32 else \"FAIL\")"'

step "A. uninstall.sh"
in_c '/root/.hermes/cardhub/uninstall.sh; echo "exit code: $?";
  systemctl status hermes-cardhub --no-pager 2>&1 | head -2;
  ls /root/.hermes /root/.hermes/plugins; test -e /root/.hermes/cardhub && echo "FAIL cardhub dir still there" || echo "PASS cardhub dir removed";
  test -e /root/.hermes/plugins/live-cards/plugin.yaml && echo "PASS the plugin is left to Hermes (hermes plugins remove)" || echo "FAIL uninstall removed the plugin";
  grep -q "^plugins disable" /root/.hermes/stub-hermes.log && echo "FAIL uninstall disabled the plugin" || echo "PASS uninstall never touched the plugin";
  test -e /etc/systemd/system/hermes-cardhub.service && echo "FAIL unit still there" || echo "PASS unit removed";
  python3 -c "import urllib.request;urllib.request.urlopen(\"http://127.0.0.1:8663/health\",timeout=2)" 2>/dev/null && echo "FAIL still listening" || echo "PASS nothing listening on 8663"'

step "B. Hermes owned by a normal user (with the mobile connector plugin): the service must not run as root"
in_c "useradd -m hermes && mkdir -p /home/hermes/.hermes/cron /home/hermes/.hermes/cache/scratch /home/hermes/.hermes/plugins/hermes-mobile-app-connector && echo '$JOBS' > /home/hermes/.hermes/cron/jobs.json &&
  echo '# report' > /home/hermes/.hermes/cache/scratch/report.md &&
  printf 'name: hermes-mobile-app-connector\nversion: \"2.0.2\"\n' > /home/hermes/.hermes/plugins/hermes-mobile-app-connector/plugin.yaml &&
  printf 'plugins:\n  enabled:\n  - hermes-mobile-app-connector\n' > /home/hermes/.hermes/config.yaml && chown -R hermes:hermes /home/hermes/.hermes"
install_plugin "$C" /home/hermes/.hermes hermes:hermes
in_c 'bash /home/hermes/.hermes/plugins/live-cards/companion/setup.sh --no-tailscale --hermes-home /home/hermes/.hermes > /var/tmp/user.txt 2>&1; RC=$?; grep -v "^$" /var/tmp/user.txt; echo "exit code: $RC"'
in_c '[ "$(grep -c "push: available via push (hermes-mobile-app-connector 2.0.2" /var/tmp/user.txt)" = 2 ] && echo "PASS push: available via push (preflight + summary)" || echo "FAIL push line";
  python3 -c "import json;c=json.load(open(\"/home/hermes/.hermes/cardhub/config.json\"));print(\"PASS\" if c.get(\"push_target\")==[\"push\"] else \"FAIL\",\"config push_target ->\",c.get(\"push_target\"))";
  grep -q "^plugins list --json \[as hermes\]" /home/hermes/.hermes/stub-hermes.log && echo "PASS asked Hermes about the plugin as hermes, the owner" || echo "FAIL list user";
  grep -q "^plugins enable" /home/hermes/.hermes/stub-hermes.log && echo "FAIL the setup enabled the plugin" || echo "PASS the setup never enabled the plugin";
  python3 - <<PY
import json; p="/home/hermes/.hermes/cardhub/config.json"; c=json.load(open(p)); c["push_target"]=["telegram","push"]; json.dump(c,open(p,"w"),indent=2)
PY
  bash /home/hermes/.hermes/plugins/live-cards/companion/setup.sh --no-tailscale --hermes-home /home/hermes/.hermes 2>&1 | grep "push"; 
  python3 -c "import json;c=json.load(open(\"/home/hermes/.hermes/cardhub/config.json\"));print(\"PASS\" if c.get(\"push_target\")==[\"telegram\",\"push\"] else \"FAIL\",\"re-install kept my push_target ->\",c.get(\"push_target\"))"'
in_c 'systemctl show hermes-cardhub -p User -p Group; PID=$(systemctl show hermes-cardhub -p MainPID --value);
  U=$(ps -o user= -p "$PID" | tr -d " "); [ "$U" = hermes ] && echo "PASS hub process runs as $U (pid $PID), not root" || echo "FAIL hub process runs as $U";
  stat -c "%n: %U %a" /home/hermes/.hermes/cardhub /home/hermes/.hermes/cardhub/config.json /home/hermes/.hermes/cardhub/out /home/hermes/.hermes/plugins/live-cards;
  journalctl -u hermes-cardhub --no-pager | grep "up on" | tail -1'
in_c 'cd /opt/hermes-live-cards && runuser -u hermes -- python3 tests/check_cards.py --dir /home/hermes/.hermes/cardhub --expect-user hermes | tail -12'
in_c 'runuser -u hermes -- python3 /home/hermes/.hermes/cardhub/card.py open routines; F=$(ls -t /home/hermes/.hermes/cardhub/out/routines*.html | head -1);
  stat -c "card file %n: owner %U mode %a" "$F"; runuser -u nobody -- cat "$F" >/dev/null 2>&1 && echo "FAIL another user can read the card file" || echo "PASS another local user cannot read the card file";
  runuser -u nobody -- cat /home/hermes/.hermes/cardhub/config.json >/dev/null 2>&1 && echo "FAIL another user can read config.json" || echo "PASS another local user cannot read config.json"'
step "B. uninstall.sh, run by root: removes the service only"
in_c '/home/hermes/.hermes/cardhub/uninstall.sh 2>&1 | tail -4; test -e /home/hermes/.hermes/cardhub && echo "FAIL dir still there" || echo "PASS user install removed";
  test -e /home/hermes/.hermes/plugins/live-cards/plugin.yaml && echo "PASS the plugin is left to Hermes" || echo "FAIL the plugin was removed";
  grep -q "^plugins disable" /home/hermes/.hermes/stub-hermes.log && echo "FAIL uninstall disabled the plugin" || echo "PASS uninstall never touched the plugin"'

step "C. a machine that cannot run the sandbox (plain unprivileged container): setup.sh must stop, not downgrade"
docker rm -f "$C" >/dev/null 2>&1
start_machine "$C2" || exit 1
copy_repo "$C2"
install_plugin "$C2" /root/.hermes root
in_c2() { docker exec "$C2" bash -lc "$*"; }
in_c2 "mkdir -p /root/.hermes/cron && echo '$JOBS' > /root/.hermes/cron/jobs.json"
in_c2 'bash /root/.hermes/plugins/live-cards/companion/setup.sh --no-tailscale > /var/tmp/hard.txt 2>&1; RC=$?; grep -v "Scheduled restart\|Started hermes\|Failed with result" /var/tmp/hard.txt | tail -14; echo "exit code: $RC";
  [ "$RC" != 0 ] && echo "PASS setup.sh exited non-zero" || echo "FAIL setup.sh exited 0";
  grep -q "The hardened service did not start. systemd says: Failed " /var/tmp/hard.txt && echo "PASS it says why (the failing line from the journal)" || echo "FAIL no reason";
  grep -q "starting the service without it" /var/tmp/hard.txt && echo "FAIL it downgraded by itself" || echo "PASS no silent downgrade";
  grep -q -- "--no-sandbox" /var/tmp/hard.txt && echo "PASS it names the opt-out flag" || echo "FAIL no opt-out named";
  grep -q "ProtectSystem=full" /etc/systemd/system/hermes-cardhub.service && grep -q "PrivateTmp=true" /etc/systemd/system/hermes-cardhub.service && echo "PASS the unit on disk is still the hardened one" || echo "FAIL the unit was rewritten without the sandbox";
  grep -q "Hermes Live Cards is installed" /var/tmp/hard.txt && echo "FAIL it claimed success" || echo "PASS it did not claim success";
  systemctl is-active --quiet hermes-cardhub && echo "FAIL service is running" || echo "PASS service is stopped (is-enabled: $(systemctl is-enabled hermes-cardhub 2>&1))"'

step "C. --no-sandbox is the explicit opt-out (and --help says so)"
in_c2 'bash /root/.hermes/plugins/live-cards/companion/setup.sh --help | grep -A3 -- "--no-sandbox";
  bash /root/.hermes/plugins/live-cards/companion/setup.sh --no-tailscale --no-sandbox > /var/tmp/nosb.txt 2>&1; echo "exit code: $?"; grep -i "sandbox" /var/tmp/nosb.txt;
  grep -q "Protect\|PrivateTmp" /etc/systemd/system/hermes-cardhub.service && echo "FAIL sandbox lines still in the unit" || echo "PASS unit written without the sandbox, on request";
  grep -q "NoNewPrivileges=true" /etc/systemd/system/hermes-cardhub.service && grep -q "systemd sandbox OFF (--no-sandbox)" /var/tmp/nosb.txt && echo "PASS reported as OFF in the summary; NoNewPrivileges kept" || echo "FAIL not reported";
  python3 -c "import urllib.request;print(\"PASS hub answers:\", urllib.request.urlopen(\"http://127.0.0.1:8663/health\",timeout=3).read().decode()[:60])" 2>/dev/null || echo "FAIL hub not up";
  bash /root/.hermes/plugins/live-cards/companion/setup.sh --no-tailscale > /var/tmp/again.txt 2>&1; RC=$?; [ "$RC" != 0 ] && grep -q "The hardened service did not start" /var/tmp/again.txt && echo "PASS a later plain re-install does not remember the opt-out: it stops again (exit $RC)" || echo "FAIL the opt-out stuck"'

step "remove containers"
cleanup; docker ps -a --filter name="$C" --format '{{.Names}}' | grep -q . && echo "container still present" || echo "containers $C, $C2 removed"
