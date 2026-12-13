#!/usr/bin/env bash
# Clean-machine test: install, check, re-install, uninstall inside a throwaway Ubuntu container with systemd.
# Uses fake HERMES_HOMEs and a stub `hermes`; skips Tailscale with --no-tailscale. Removes the container at the end.
#   tests/clean_machine_test.sh            (needs docker; never touches the host's Hermes)
# Two installs are exercised: Hermes owned by root (service must be root, sandboxed) and Hermes owned by a normal
# user (service must run as that user, not root).
set -uo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
IMG=hermes-live-cards-test:latest
C=hlc-clean-test-$$
cleanup() { docker rm -f "$C" >/dev/null 2>&1 || true; }
trap cleanup EXIT
step() { printf '\n\033[1;36m######## %s\033[0m\n' "$*"; }
in_c() { docker exec "$C" bash -lc "$*"; }
JOBS='{"jobs":[{"id":"job1","name":"Morning brief","schedule":{"kind":"cron","expr":"0 7 * * *"},"enabled":true,"state":"scheduled","last_status":"ok","last_run_at":"2026-12-13T07:00:00+00:00","next_run_at":"2030-01-01T07:00:00+00:00"},{"id":"job2","name":"Hourly check","schedule":{"kind":"cron","expr":"0 9-17 * * 1-5"},"enabled":true,"state":"scheduled","last_status":"ok"}]}'

step "build image"
docker build -q -t "$IMG" "$REPO/tests/docker" || exit 1
step "start container (systemd as PID 1)"
docker run -d --name "$C" --cgroupns=host -v /sys/fs/cgroup:/sys/fs/cgroup:rw --tmpfs /run --tmpfs /run/lock --tmpfs /tmp "$IMG" >/dev/null || exit 1
for _ in $(seq 1 30); do in_c 'systemctl is-system-running 2>/dev/null' | grep -qE 'running|degraded' && break; sleep 1; done
in_c 'echo "systemd: $(systemctl is-system-running)"; . /etc/os-release; echo "$PRETTY_NAME, $(python3 -V), node $(node -v)"; python3 -c "import aiohttp" 2>&1 | tail -1'

step "copy repo + fake Hermes (HERMES_HOME=/root/.hermes, stub hermes binary, two cron jobs)"
tar -C "$REPO" --exclude=.git --exclude='__pycache__' --exclude=node_modules --exclude=cardhub/config.json --exclude=cardhub/cards --exclude=cardhub/out --exclude=cardhub/data -cf - . \
  | docker exec -i "$C" bash -c 'mkdir -p /opt/hermes-live-cards && tar -C /opt/hermes-live-cards -xf -'
docker cp "$REPO/tests/docker/stub-hermes" "$C:/usr/local/bin/hermes"
in_c "chmod +x /usr/local/bin/hermes && mkdir -p /root/.hermes/cron /root/.hermes/cache/scratch /root/.hermes/skills &&
  echo '# demo report' > /root/.hermes/cache/scratch/report.md && printf 'name,price\nA,1\n' > /root/.hermes/cache/scratch/prices.csv &&
  echo '$JOBS' > /root/.hermes/cron/jobs.json && ls -la /root/.hermes"

step "install WITHOUT --no-tailscale must refuse (no Tailscale here)"
in_c 'cd /opt/hermes-live-cards && ./install.sh; echo "exit code: $?"'

step "A. root-owned Hermes: install.sh --no-tailscale"
in_c 'cd /opt/hermes-live-cards && ./install.sh --no-tailscale; echo "exit code: $?"'
in_c 'systemctl status hermes-cardhub --no-pager | head -4; systemctl show hermes-cardhub -p User -p NoNewPrivileges -p ProtectSystem -p PrivateTmp;
  ls -la /root/.hermes/cardhub | head -20; ls /root/.hermes/plugins/live-cards /root/.hermes/skills/live-cards;
  grep -c "{{" /root/.hermes/skills/live-cards/SKILL.md; grep "plugins" /root/.hermes/stub-hermes.log'

step "A. install.sh printed, per card, ready or needs setup + the reason"
in_c 'cd /opt/hermes-live-cards && ./install.sh --no-tailscale > /var/tmp/cards.txt 2>&1; grep -E "^  (core|recommended|extra) " /var/tmp/cards.txt;
  grep -q "core *Calls *needs setup" /var/tmp/cards.txt && grep -q "Twilio" /var/tmp/cards.txt && echo "PASS Calls: needs setup, with the reason" || echo "FAIL Calls line";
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
print("PASS" if r.get("success") and r["preview"].startswith("::preview{file=\"/root/.hermes/cardhub/out/routines.html") else "FAIL", "plugin tool show_card ->", r)
j = json.loads(c.tools["card_job"]({"action": "new", "title": "Live cards are working"}))
print("PASS" if j.get("success") else "FAIL", "plugin tool card_job new ->", j.get("id"))
print("PASS" if sorted(c.tools) == ["card_call","card_do","card_draft","card_job","card_run","card_setup","card_takeover","card_vault","card_wait","show_card"] and "live-cards" in c.transports else "FAIL", "10 tools, approval transport and", len(c.hooks), "hooks registered")
s = json.loads(c.tools["card_setup"]({"action": "list"}))
print("PASS" if s.get("success") and len(s["cards"]) >= 15 and not any("takeover" in json.dumps(x).lower() for x in s["cards"]) else "FAIL", "plugin tool card_setup list ->", len(s.get("cards", [])), "cards")
k = json.loads(c.tools["card_call"]({"action": "new", "to": "+15550100", "name": "Install test", "brief": "never placed"}))
w = json.loads(c.tools["card_call"]({"action": "wait", "id": k.get("id", ""), "timeout": 5}))
print("PASS" if k.get("success") and w.get("status") == "SETUP_NEEDED" else "FAIL", "plugin tool card_call on a machine with no Twilio ->", w.get("status"), "(a Set up card, not an error)")
PY'

step "A. unit tests inside the clean machine"
# TMPDIR: this container mounts /tmp noexec, and the tests run a stub `hermes` script from their temp dir
in_c 'cd /opt/hermes-live-cards && TMPDIR=/var/tmp PYTHONDONTWRITEBYTECODE=1 python3 -W ignore -m unittest discover -s tests 2>&1 | grep "^FAIL:\|^ERROR:\|^Ran \|^OK\|^FAILED\|skipped"'

step "A. demo card, as INSTALL_PROMPT asks the user's Hermes to post"
in_c 'python3 /root/.hermes/cardhub/card.py new --title "Live cards are working"'

step "A. re-run install.sh (idempotent: keys and port kept) + example app dir + takeover opt-in"
in_c 'K1=$(python3 -c "import json;c=json.load(open(\"/root/.hermes/cardhub/config.json\"));print(c[\"admin_key\"]+c[\"card_secret\"])");
  python3 - <<PY
import json; p="/root/.hermes/cardhub/config.json"; c=json.load(open(p)); c["app_dirs"]=["/opt/hermes-live-cards/examples/hello"]; json.dump(c,open(p,"w"),indent=2)
PY
  cd /opt/hermes-live-cards && ./install.sh --no-tailscale --enable-takeover | tail -16;
  K2=$(python3 -c "import json;c=json.load(open(\"/root/.hermes/cardhub/config.json\"));print(c[\"admin_key\"]+c[\"card_secret\"])");
  [ "$K1" = "$K2" ] && echo "PASS keys kept across re-install" || echo "FAIL keys changed";
  python3 -c "import json;c=json.load(open(\"/root/.hermes/cardhub/config.json\"));print(\"config:\",{k:c[k] for k in (\"port\",\"base\",\"apps\",\"app_dirs\")})";
  stat -c "config.json mode %a owner %U" /root/.hermes/cardhub/config.json'
in_c 'cd /opt/hermes-live-cards && python3 tests/check_cards.py --dir /root/.hermes/cardhub --expect-plugin hello --expect-user root | tail -14'

step "A. upgrade from the old single-key config: the shared key is retired"
in_c 'python3 - <<PY
import json; p="/root/.hermes/cardhub/config.json"; c=json.load(open(p)); c.pop("admin_key"); c.pop("card_secret"); c["widget_key"]="old-shared-key-that-was-in-every-card"; c["open_reads"]=True; json.dump(c,open(p,"w"),indent=2)
PY
  cd /opt/hermes-live-cards && ./install.sh --no-tailscale 2>&1 | grep -i "config:\|legacy\|Upgraded";
  python3 -c "import json;c=json.load(open(\"/root/.hermes/cardhub/config.json\"));print(\"PASS legacy key removed, new keys generated\" if \"widget_key\" not in c and \"open_reads\" not in c and len(c[\"admin_key\"])>=32 else \"FAIL\")"'

step "A. uninstall.sh"
in_c '/root/.hermes/cardhub/uninstall.sh; echo "exit code: $?";
  systemctl status hermes-cardhub --no-pager 2>&1 | head -2;
  ls /root/.hermes /root/.hermes/plugins; test -e /root/.hermes/cardhub && echo "FAIL cardhub dir still there" || echo "PASS cardhub dir removed";
  test -e /root/.hermes/skills/live-cards && echo "FAIL skill still there" || echo "PASS skill removed";
  test -e /root/.hermes/plugins/live-cards && echo "FAIL plugin still there" || echo "PASS plugin removed";
  test -e /etc/systemd/system/hermes-cardhub.service && echo "FAIL unit still there" || echo "PASS unit removed";
  python3 -c "import urllib.request;urllib.request.urlopen(\"http://127.0.0.1:8663/health\",timeout=2)" 2>/dev/null && echo "FAIL still listening" || echo "PASS nothing listening on 8663"'

step "B. Hermes owned by a normal user: the service must not run as root"
in_c "useradd -m hermes && mkdir -p /home/hermes/.hermes/cron /home/hermes/.hermes/cache/scratch && echo '$JOBS' > /home/hermes/.hermes/cron/jobs.json &&
  echo '# report' > /home/hermes/.hermes/cache/scratch/report.md && chown -R hermes:hermes /home/hermes/.hermes"
in_c 'cd /opt/hermes-live-cards && ./install.sh --no-tailscale --hermes-home /home/hermes/.hermes | grep -v "^$"; echo "exit code: $?"'
in_c 'systemctl show hermes-cardhub -p User -p Group; PID=$(systemctl show hermes-cardhub -p MainPID --value);
  U=$(ps -o user= -p "$PID" | tr -d " "); [ "$U" = hermes ] && echo "PASS hub process runs as $U (pid $PID), not root" || echo "FAIL hub process runs as $U";
  stat -c "%n: %U %a" /home/hermes/.hermes/cardhub /home/hermes/.hermes/cardhub/config.json /home/hermes/.hermes/cardhub/out /home/hermes/.hermes/plugins/live-cards;
  journalctl -u hermes-cardhub --no-pager | grep "up on" | tail -1'
in_c 'cd /opt/hermes-live-cards && runuser -u hermes -- python3 tests/check_cards.py --dir /home/hermes/.hermes/cardhub --expect-user hermes | tail -12'
in_c 'runuser -u hermes -- python3 /home/hermes/.hermes/cardhub/card.py open routines; F=$(ls /home/hermes/.hermes/cardhub/out/routines.html);
  stat -c "card file %n: owner %U mode %a" "$F"; runuser -u nobody -- cat "$F" >/dev/null 2>&1 && echo "FAIL another user can read the card file" || echo "PASS another local user cannot read the card file";
  runuser -u nobody -- cat /home/hermes/.hermes/cardhub/config.json >/dev/null 2>&1 && echo "FAIL another user can read config.json" || echo "PASS another local user cannot read config.json"'
in_c '/home/hermes/.hermes/cardhub/uninstall.sh | tail -2; test -e /home/hermes/.hermes/cardhub && echo "FAIL dir still there" || echo "PASS user install removed"'

step "remove container"
cleanup; docker ps -a --filter name="$C" --format '{{.Names}}' | grep -q . && echo "container still present" || echo "container $C removed"
