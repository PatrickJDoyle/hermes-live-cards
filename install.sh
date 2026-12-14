#!/usr/bin/env bash
# Hermes Live Cards installer. Idempotent: re-run it to upgrade; your config, keys and cards are kept.
#
#   ./install.sh                      # typical
#   ./install.sh --enable-takeover    # also turn on browser takeover (see the risk note below)
#   ./install.sh --check              # look only: what Hermes, which Python, is phone push there; changes nothing
#   ./install.sh --help
#
# What it does: checks Python 3.9+ and aiohttp, finds Hermes and HERMES_HOME, copies cardhub/ to
# <HERMES_HOME>/cardhub, writes config.json (fresh per-install admin key + card secret, mode 0600), installs a
# hardened systemd service that runs as the user who owns HERMES_HOME (not root, unless Hermes itself is root's),
# publishes it on your tailnet with `tailscale serve` on a free HTTPS port, and installs the live-cards Hermes
# plugin (native tools, no curl) and skill.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
DIR=""; PORT=""; TS_PORT=""; SERVICE=""; NAME="hermes-cardhub"; HERMES_BIN="${HERMES_BIN:-}"; RUN_AS=""
TAKEOVER=""; NO_TS=0; PUBLIC_URL=""; ROTATE=0; SKILL_DIR=""; NO_SKILL=0; NO_PLUGIN=0; PYTHON="${PYTHON:-python3}"
NO_SANDBOX=1; CHECK=0

say()  { printf '\033[1m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33m!!\033[0m  %s\n' "$*" >&2; }
die()  { printf '\033[31mxx\033[0m  %s\n' "$*" >&2; exit 1; }

usage() { cat <<USAGE
Usage: install.sh [options]
  --hermes-home DIR    Hermes home (default: \$HERMES_HOME or ~/.hermes)
  --hermes-bin PATH    hermes binary (default: found on PATH / usual places)
  --dir DIR            install dir (default: <hermes-home>/cardhub)
  --port N             local port on 127.0.0.1 (default: kept, else first free from 8663)
  --ts-port N          tailnet HTTPS port (default: kept, else first free from 9446)
  --service MODE       system | user | none (default: system if root, else user)
  --run-as USER        with --service system: the user the service runs as
                       (default: whoever owns the Hermes home; never root unless that is root)
  --name NAME          systemd unit name (default: hermes-cardhub)
  --sandbox            with --service system: run the service inside systemd's sandbox (PrivateTmp,
                       ProtectSystem, RestrictSUIDSGID, ...). Off by default because it stops the Server health
                       fix buttons (sudo) and the Hermes update card (/usr is read-only) from working.
  --no-sandbox         the default; kept so older install commands still work.
  --check              look only: print the Hermes, Python, agent dir and phone-push findings, change nothing
  --enable-takeover    opt in to browser takeover (off by default)
  --disable-takeover   turn takeover back off
  --rotate-keys        generate a new admin key and card secret (every card already in a chat stops working)
  --skill-dir DIR      where to install the skill (default: <hermes-home>/skills/live-cards)
  --no-skill           don't install the skill
  --no-plugin          don't install the Hermes plugin (the agent then uses card.py from the skill)
  --public-url URL     no Tailscale: cards reach this service at URL, an https:// address you already run
                       (a reverse proxy, a Cloudflare Tunnel, ...) that forwards to http://127.0.0.1:<port>.
                       Every card carries its own key and the admin routes stay loopback-only, so this is safe
                       to put on the internet. Remembered on re-runs.
  --no-tailscale       TEST ONLY: skip Tailscale; cards point at http://127.0.0.1:<port>
USAGE
}

while [ $# -gt 0 ]; do
  case "$1" in
    --hermes-home) HERMES_HOME="$2"; shift ;;
    --hermes-bin) HERMES_BIN="$2"; shift ;;
    --dir) DIR="$2"; shift ;;
    --port) PORT="$2"; shift ;;
    --ts-port) TS_PORT="$2"; shift ;;
    --service) SERVICE="$2"; shift ;;
    --run-as) RUN_AS="$2"; shift ;;
    --name) NAME="$2"; shift ;;
    --no-sandbox) NO_SANDBOX=1 ;;
    --sandbox) NO_SANDBOX=0 ;;
    --check) CHECK=1 ;;
    --enable-takeover) TAKEOVER=on ;;
    --disable-takeover) TAKEOVER=off ;;
    --rotate-keys|--rotate-key) ROTATE=1 ;;
    --skill-dir) SKILL_DIR="$2"; shift ;;
    --no-skill) NO_SKILL=1 ;;
    --no-plugin) NO_PLUGIN=1 ;;
    --no-tailscale) NO_TS=1 ;;
    --public-url) PUBLIC_URL="$2"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage; die "unknown option: $1" ;;
  esac
  shift
done

HERMES_HOME="${HERMES_HOME/#\~/$HOME}"
DIR="${DIR:-$HERMES_HOME/cardhub}"
SKILL_DIR="${SKILL_DIR:-$HERMES_HOME/skills/live-cards}"
PLUGIN_DIR="$HERMES_HOME/plugins/live-cards"
if [ -z "$SERVICE" ]; then [ "$(id -u)" = 0 ] && SERVICE=system || SERVICE=user; fi
case "$SERVICE" in system|user|none) ;; *) die "--service must be system, user or none" ;; esac
[ -f "$REPO/cardhub/hub.py" ] || die "run install.sh from the hermes-live-cards repo (cardhub/hub.py not found next to it)"

# ---------------------------------------------------------------- 1. Python
say "Checking Python"
command -v "$PYTHON" >/dev/null || die "python3 not found. Install Python 3.9+ first (e.g. apt install python3)."
"$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' \
  || die "Python 3.9+ is required, found $("$PYTHON" -V 2>&1)."
PYTHON="$(command -v "$PYTHON")"

# ---------------------------------------------------------------- 2. Hermes
say "Looking for Hermes"
[ -d "$HERMES_HOME" ] || die "HERMES_HOME $HERMES_HOME doesn't exist. Install Hermes first, or pass --hermes-home."
if [ -z "$HERMES_BIN" ]; then
  for c in "$(command -v hermes 2>/dev/null || true)" "$HOME/.local/bin/hermes" /usr/local/bin/hermes \
           "$HERMES_HOME/hermes-agent/venv/bin/hermes" "$HERMES_HOME/venv/bin/hermes"; do
    if [ -n "$c" ] && [ -x "$c" ]; then HERMES_BIN="$c"; break; fi
  done
fi
[ -n "$HERMES_BIN" ] && [ -x "$HERMES_BIN" ] || die "hermes binary not found. Pass --hermes-bin /path/to/hermes."
say "Hermes: $HERMES_BIN, HERMES_HOME=$HERMES_HOME"

# Who runs the service. It must be the user Hermes runs as: the app reads the 0600 card files through Hermes,
# and the hub reads Hermes' cron and vault. That user is whoever owns the Hermes home.
OWNER="$(stat -c %U "$HERMES_HOME" 2>/dev/null || id -un)"
if [ "$SERVICE" = system ]; then
  RUN_AS="${RUN_AS:-$OWNER}"
  id "$RUN_AS" >/dev/null 2>&1 || die "user '$RUN_AS' doesn't exist (--run-as)."
else
  [ -z "$RUN_AS" ] || [ "$RUN_AS" = "$(id -un)" ] || die "--run-as needs --service system (run install.sh as root)."
  RUN_AS="$(id -un)"
fi
RUN_HOME="$(getent passwd "$RUN_AS" | cut -d: -f6)"; RUN_HOME="${RUN_HOME:-$HOME}"
RUN_GROUP="$(id -gn "$RUN_AS")"
if [ "$RUN_AS" = root ]; then
  warn "The Hermes home is owned by root, so cardhub has to run as root too."
  warn "Running Hermes itself as a normal user is safer; cardhub follows automatically on the next ./install.sh."
else
  say "The service will run as '$RUN_AS' (owner of the Hermes home), not root"
fi
as_user() {   # run a command as the service user (for files it must own)
  if [ "$(id -un)" = "$RUN_AS" ]; then "$@"
  elif command -v runuser >/dev/null; then runuser -u "$RUN_AS" -- "$@"
  else su -s /bin/sh "$RUN_AS" -c "$(printf '%q ' "$@")"; fi
}

# The agent's own Python (for the vault card) and the folder that holds Hermes' `agent` package.
# `hermes` is a Python console script on some installs and a `#!/bin/sh` wrapper that execs the real launcher (or
# Python itself) on others, so follow symlinks and `exec` lines until a Python interpreter turns up. Nothing is run.
HERMES_PY=""; AGENT_DIR=""
{ read -r HERMES_PY || true; read -r AGENT_DIR || true; } < <("$PYTHON" - "$HERMES_BIN" <<'PYEOF'
import os, re, shlex, shutil, sys

IS_PY = re.compile(r"^(python|pypy)[\d.]*$")


def locate(tok, here):
    tok = os.path.expandvars(os.path.expanduser(tok))
    if "/" not in tok:
        return shutil.which(tok) or ""
    return tok if os.path.isabs(tok) else os.path.join(here, tok)


def command_of(words, here):
    """The program in `[env] [VAR=x] [-opts] prog args...`, as a path ('' when there is none)."""
    words = list(words)
    while words:
        w = words.pop(0)
        if os.path.basename(w) == "env" or w.startswith("-") or re.match(r"^[A-Za-z_]\w*=", w):
            continue
        return locate(w, here)
    return ""


py, path, chain = "", sys.argv[1], []
for _ in range(8):
    path = os.path.realpath(path)
    if path in chain:
        break
    chain.append(path)
    here = os.path.dirname(path)
    try:
        with open(path, "rb") as f:
            lines = f.read(65536).decode("utf-8", "replace").splitlines()
    except OSError:
        break
    if not lines or not lines[0].startswith("#!"):
        break                                   # a compiled launcher: nothing to read
    prog = command_of(lines[0][2:].split(), here)
    if IS_PY.match(os.path.basename(prog)):
        py = prog                               # a Python console script
        break
    nxt = ""
    for line in lines[1:]:                      # a shell wrapper: where does it `exec` to?
        m = re.match(r"\s*exec\s+(.+)", line)
        if not m:
            continue
        rest = m.group(1).replace('$(dirname "$0")', here).replace("$(dirname $0)", here).replace("${0%/*}", here)
        try:
            words = shlex.split(rest, comments=True)
        except ValueError:                      # a quote left open: `exec python -c '...` over many lines
            words = rest.split()
        nxt = command_of([w.strip("\"'") for w in words], here)
        break
    if not nxt:
        break
    if IS_PY.match(os.path.basename(nxt)):
        py = nxt                                # the wrapper execs Python directly
        break
    path = nxt

agent = ""
for start in chain:                             # the agent package sits above the launcher (…/hermes-agent/venv/bin/hermes)
    d = os.path.dirname(start)
    for _ in range(6):
        if os.path.isfile(os.path.join(d, "agent", "vault_store.py")):
            agent = d
            break
        d = os.path.dirname(d)
    if agent:
        break
print(py)
print(agent)
PYEOF
) || true
if [ -n "$HERMES_PY" ] && [ ! -x "$HERMES_PY" ]; then HERMES_PY=""; fi
if [ -n "$HERMES_PY" ] && [ -z "$AGENT_DIR" ]; then   # installed as a package: ask that Python where it is
  AGENT_DIR="$("$HERMES_PY" -c 'import agent.vault_store as v, os; print(os.path.dirname(os.path.dirname(os.path.abspath(v.__file__))))' 2>/dev/null || true)"
fi
if [ -n "$HERMES_PY" ]; then say "Hermes runs on $HERMES_PY"
else warn "Couldn't work out which Python Hermes runs on from $HERMES_BIN (not a Python script, and no 'exec' line to follow)."; fi
[ -n "$HERMES_PY" ] && [ -n "$AGENT_DIR" ] && say "Hermes vault module found in $AGENT_DIR (vault card can save)" \
  || warn "No Hermes vault module found: the vault card will open but can't save. Everything else works."

# API server (background-run job cards, routines over HTTP). Optional.
API_KEY=""; API_PORT=8642
if [ -f "$HERMES_HOME/.env" ]; then
  API_KEY="$(sed -n 's/^API_SERVER_KEY=//p' "$HERMES_HOME/.env" | tail -n1 | tr -d '"'"'" || true)"
  p="$(sed -n 's/^API_SERVER_PORT=//p' "$HERMES_HOME/.env" | tail -n1 | tr -d '"'"'" || true)"; [ -n "$p" ] && API_PORT="$p"
fi
[ -n "$API_KEY" ] || warn "No API_SERVER_KEY in $HERMES_HOME/.env: background-run job cards stay off, and Routines uses the hermes CLI, until you enable Hermes' API server."

# Phone push. `hermes send -t push` only exists when the official hermes-mobile-app-connector plugin (installed by
# default from Hermes 0.23.6) is in this Hermes home and enabled; it registers the send-only `push` platform.
# Read from disk only: the plugin folder, and plugins.enabled / plugins.disabled in config.yaml.
PUSH_OK=0; PUSH_LINE=""
PUSH_STATE=""; PUSH_WHAT=""
IFS=$'\t' read -r PUSH_STATE PUSH_WHAT < <("$PYTHON" - "$HERMES_HOME" "$DIR/config.json" <<'PYEOF'
import json, os, re, sys
home, cfg_path = sys.argv[1], sys.argv[2]


def name_lists(path):
    """plugins.enabled / plugins.disabled from config.yaml -> (enabled, disabled), or None if unreadable."""
    try:
        text = open(path, encoding="utf-8").read()
    except OSError:
        return None
    try:
        import yaml
        plugins = (yaml.safe_load(text) or {}).get("plugins") or {}
        return tuple(set(map(str, plugins.get(k) or [])) for k in ("enabled", "disabled"))
    except Exception:
        pass
    found, inside, key = {"enabled": set(), "disabled": set()}, False, None    # no PyYAML: read just those two lists
    for raw in text.splitlines():
        line = raw.split(" #")[0].rstrip()
        if not line.strip():
            continue
        if not line[0].isspace():
            inside, key = line.strip() == "plugins:", None
            continue
        if not inside:
            continue
        m = re.match(r"\s+(\w+):\s*(.*)$", line)
        if m:
            key = m.group(1) if m.group(1) in found else None
            if key and m.group(2).startswith("["):
                found[key].update(x.strip().strip("\"'") for x in m.group(2).strip("[]").split(",") if x.strip())
            continue
        m = re.match(r"\s*-\s+(.+)$", line)
        if m and key:
            found[key].add(m.group(1).strip().strip("\"'"))
    return found["enabled"], found["disabled"]


try:
    custom = json.load(open(cfg_path)).get("push_target")
except Exception:
    custom = None
if custom and custom not in ("push", ["push"]):
    print("custom\t" + (custom if isinstance(custom, str) else ", ".join(map(str, custom))))
    sys.exit(0)
for name in ("hermes-mobile-app-connector", "hermes-mobile-push"):
    manifest = os.path.join(home, "plugins", name, "plugin.yaml")
    if not os.path.isfile(manifest):
        continue
    m = re.search(r"^version:\s*[\"']?([^\"'\s#]+)", open(manifest, encoding="utf-8", errors="replace").read(), re.M)
    what = name + (" " + m.group(1) if m else "")
    lists = name_lists(os.path.join(home, "config.yaml"))
    if lists is None:
        print("unknown\t" + what)
    elif name in lists[1]:
        print("disabled\t" + name)
    elif name in lists[0]:
        print("ok\t" + what)
    else:
        print("notenabled\t" + name)
    sys.exit(0)
print("missing\thermes-mobile-app-connector")
PYEOF
) || true
case "${PUSH_STATE:-}" in
  ok) PUSH_OK=1; PUSH_LINE="push: available via push ($PUSH_WHAT is installed and enabled; pair your phone in the Hermes app's settings if you haven't)" ;;
  custom) PUSH_LINE="push: using push_target from $DIR/config.json: $PUSH_WHAT (yours, kept as is; not checked)" ;;
  unknown) PUSH_LINE="push unavailable: $PUSH_WHAT is installed, but $HERMES_HOME/config.yaml couldn't be read to see whether it is enabled. Check with: hermes plugins list" ;;
  disabled) PUSH_LINE="push unavailable: the $PUSH_WHAT plugin is installed but disabled. Turn it on with: hermes plugins enable $PUSH_WHAT   (then restart Hermes and re-run ./install.sh)" ;;
  notenabled) PUSH_LINE="push unavailable: the $PUSH_WHAT plugin is installed but not enabled. Turn it on with: hermes plugins enable $PUSH_WHAT   (then restart Hermes and re-run ./install.sh)" ;;
  *) PUSH_LINE="push unavailable: the official hermes-mobile-app-connector plugin isn't in $HERMES_HOME/plugins (Hermes 0.23.6+ installs it by default). Cards still work; your phone just isn't notified. Get it with: hermes update   (then re-run ./install.sh)" ;;
esac
if [ "$PUSH_OK" = 1 ] || [ "${PUSH_STATE:-}" = custom ]; then say "$PUSH_LINE"; else warn "$PUSH_LINE"; fi

# ---------------------------------------------------------------- 3. Tailscale (or your own URL)
DNS=""
_PREV_JSON="${DIR:-$HERMES_HOME/cardhub}/install.json"
if [ -z "$PUBLIC_URL" ] && [ "$NO_TS" = 0 ] && [ -f "$_PREV_JSON" ]; then
  PUBLIC_URL="$("$PYTHON" -c 'import json,sys;print(json.load(open(sys.argv[1])).get("public_url") or "")' "$_PREV_JSON" 2>/dev/null || true)"
fi
if [ -n "$PUBLIC_URL" ]; then
  PUBLIC_URL="${PUBLIC_URL%/}"
  case "$PUBLIC_URL" in https://*) ;; *) die "--public-url must start with https:// (phones and the apps refuse plain http)." ;; esac
  NO_TS=1
  say "No Tailscale: cards will reach this service at $PUBLIC_URL (point that address at http://127.0.0.1:<port>)."
elif [ "$NO_TS" = 1 ]; then
  warn "--no-tailscale: TEST MODE. Cards will only work on this machine (http://127.0.0.1)."
else
  command -v tailscale >/dev/null || die "Tailscale is required: cards reach this box only over your private tailnet.
     Install it (https://tailscale.com/download), run 'tailscale up', enable HTTPS certificates in the admin console, then re-run."
  ts_json="$(tailscale status --json 2>/dev/null)" || die "'tailscale status' failed. Is tailscaled running and are you logged in ('tailscale up')?"
  read -r TS_STATE DNS < <(printf '%s' "$ts_json" | "$PYTHON" -c 'import json,sys;d=json.load(sys.stdin);print(d.get("BackendState",""),(d.get("Self") or {}).get("DNSName","").rstrip("."))') || true
  [ "$TS_STATE" = Running ] || die "Tailscale isn't connected (state: ${TS_STATE:-unknown}). Run 'tailscale up' and re-run."
  [ -n "$DNS" ] || die "This machine has no MagicDNS name. Enable MagicDNS + HTTPS in the Tailscale admin console."
fi

if [ "$CHECK" = 1 ]; then
  cat <<CHECKED

Check only: nothing was installed or changed.
  hermes        : $HERMES_BIN
  hermes python : ${HERMES_PY:-not found}
  agent dir     : ${AGENT_DIR:-not found}
  hermes home   : $HERMES_HOME (owner $OWNER)
  service       : $SERVICE, would run as $RUN_AS
  $PUSH_LINE
CHECKED
  exit 0
fi

# ---------------------------------------------------------------- 3b. aiohttp (only after every preflight check passed)
mkdir -p "$DIR"; chmod 700 "$DIR"
if ! "$PYTHON" -c 'import aiohttp' 2>/dev/null; then
  say "aiohttp missing, trying to install it"
  if [ "$(id -u)" = 0 ] && command -v apt-get >/dev/null; then
    DEBIAN_FRONTEND=noninteractive apt-get install -y -q python3-aiohttp >/dev/null 2>&1 \
      || { apt-get update -q >/dev/null 2>&1 && DEBIAN_FRONTEND=noninteractive apt-get install -y -q python3-aiohttp >/dev/null 2>&1; } || true
  fi
  if ! "$PYTHON" -c 'import aiohttp' 2>/dev/null; then
    # private venv next to the install, so system Python stays untouched (PEP 668 safe)
    if "$PYTHON" -m venv "$DIR/.venv" >/dev/null 2>&1 && "$DIR/.venv/bin/pip" install -q aiohttp >/dev/null 2>&1; then
      PYTHON="$DIR/.venv/bin/python"
    else
      die "aiohttp is required. Install it with 'sudo apt install python3-aiohttp' (or 'pip install aiohttp'), then re-run."
    fi
  fi
fi
say "Python: $PYTHON ($("$PYTHON" -c 'import sys,aiohttp;print("%d.%d"%sys.version_info[:2],"aiohttp",aiohttp.__version__)'))"

# ---------------------------------------------------------------- 4. Ports (keep the previous ones on re-run)
PREV_PORT=""; PREV_TS=""
if [ -f "$DIR/install.json" ]; then
  read -r PREV_PORT PREV_TS < <("$PYTHON" -c 'import json,sys;d=json.load(open(sys.argv[1]));print(d.get("port") or "-",d.get("ts_port") or "-")' "$DIR/install.json") || true
  [ "$PREV_PORT" = "-" ] && PREV_PORT=""; [ "$PREV_TS" = "-" ] && PREV_TS=""
fi
port_free() { "$PYTHON" -c 'import socket,sys;s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
try: s.bind(("127.0.0.1",int(sys.argv[1])))
except OSError: sys.exit(1)' "$1"; }
unit_active() {
  case "$SERVICE" in
    system) systemctl is-active --quiet "$NAME" 2>/dev/null ;;
    user) systemctl --user is-active --quiet "$NAME" 2>/dev/null ;;
    *) return 1 ;;
  esac
}
if [ -z "$PORT" ]; then
  if [ -n "$PREV_PORT" ] && { port_free "$PREV_PORT" || unit_active; }; then PORT="$PREV_PORT"
  else PORT=8663; while ! port_free "$PORT"; do PORT=$((PORT+1)); done; fi
fi

if [ "$NO_TS" = 0 ] && [ -z "$TS_PORT" ]; then
  used="$(tailscale serve status --json 2>/dev/null | "$PYTHON" -c 'import json,sys
try: d=json.load(sys.stdin)
except Exception: d={}
ps=set(map(str,(d.get("TCP") or {}).keys()))
for k in (d.get("Web") or {}): ps.add(k.rsplit(":",1)[-1])
print(" ".join(sorted(ps)))' || true)"
  if [ -n "$PREV_TS" ]; then TS_PORT="$PREV_TS"
  else TS_PORT=9446; while [[ " $used " == *" $TS_PORT "* ]]; do TS_PORT=$((TS_PORT+1)); done; fi
fi
if [ -n "$PUBLIC_URL" ]; then BASE="$PUBLIC_URL"; elif [ "$NO_TS" = 1 ]; then BASE="http://127.0.0.1:$PORT"; else BASE="https://$DNS:$TS_PORT"; fi
say "Local port $PORT, card base $BASE"

# ---------------------------------------------------------------- 5. Code
say "Installing cardhub to $DIR"
if [ "$(cd "$REPO/cardhub" && pwd -P)" != "$(cd "$DIR" && pwd -P)" ]; then
  rm -rf "$DIR/apps" "$DIR/templates" "$DIR/voice"   # code only; config.json, cards/, out/, data/ stay
  rm -f "$DIR/vault_save.py" "$DIR/draft_card.py" "$DIR/vault_card.py" "$DIR/today_card.py"   # replaced by card.py / vault_io.py
  (cd "$REPO/cardhub" && tar --exclude=config.json --exclude=cards --exclude=out --exclude=data \
       --exclude=__pycache__ --exclude='*.pyc' -cf - .) | (cd "$DIR" && tar --no-same-owner -xf -)
fi
cp "$REPO/uninstall.sh" "$DIR/uninstall.sh"; chmod +x "$DIR/uninstall.sh"

# ---------------------------------------------------------------- 6. Config (merge; keeps your edits and keys)
say "Writing $DIR/config.json"
umask 077
CFG_OUT="$(I_ROTATE="$ROTATE" I_BASE="$BASE" I_PORT="$PORT" I_HH="$HERMES_HOME" I_BIN="$HERMES_BIN" I_PY="$HERMES_PY" \
  I_AGENT="$AGENT_DIR" I_API="http://127.0.0.1:$API_PORT" I_KEY="$API_KEY" I_TAKEOVER="$TAKEOVER" I_PUSH="$PUSH_OK" \
  "$PYTHON" - "$DIR/config.json" "$REPO/cardhub/config.example.json" <<'PYEOF'
import json, os, secrets, sys
E = os.environ
path, example = sys.argv[1], sys.argv[2]
cfg = json.load(open(path)) if os.path.exists(path) else {k: v for k, v in json.load(open(example)).items() if not k.startswith("_")}
legacy = bool(cfg.pop("widget_key", None))      # the old single key was written into every card: retire it
cfg.pop("open_reads", None)
fresh = legacy or E["I_ROTATE"] == "1" or len(str(cfg.get("admin_key") or "")) < 32 or str(cfg.get("admin_key", "")).startswith("GENERATED")
if fresh:
    cfg["admin_key"] = secrets.token_urlsafe(32)      # local scripts + the Hermes plugin only; never in any card
    cfg["card_secret"] = secrets.token_urlsafe(32)    # HMAC secret behind each card's own scoped token
cfg.update({"base": E["I_BASE"], "port": int(E["I_PORT"]), "bind": "127.0.0.1", "hermes_home": E["I_HH"],
            "hermes_bin": E["I_BIN"], "hermes_python": E["I_PY"], "hermes_agent_dir": E["I_AGENT"], "api_url": E["I_API"]})
if E["I_KEY"] and not cfg.get("api_key"):
    cfg["api_key"] = E["I_KEY"]
if E["I_PUSH"] == "1" and not cfg.get("push_target"):
    cfg["push_target"] = ["push"]                     # `hermes send -t` targets, tried in order; yours is never replaced
apps = cfg.setdefault("apps", {})
if E["I_TAKEOVER"] == "on":
    apps["takeover"] = True
elif E["I_TAKEOVER"] == "off":
    apps["takeover"] = False
else:
    apps.setdefault("takeover", False)
tmp = path + ".tmp"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump(cfg, f, indent=2)
os.replace(tmp, path)
print("new-keys" if fresh else "kept-keys", "legacy-key-retired" if legacy else "", "takeover-on" if apps.get("takeover") else "takeover-off")
PYEOF
)"
umask 022
say "Config: ${CFG_OUT}"
case "$CFG_OUT" in *legacy-key-retired*)
  warn "Upgraded from the old single-key install: cards already in your chats stop working. Ask Hermes to show them again." ;;
esac
case "$CFG_OUT" in *takeover-on*)
  warn "Browser takeover is ON: anyone who can open a takeover card in your chats can see and drive your agent's logged-in browser." ;;
esac
# everything under the install dir belongs to the service user and nobody else can read it
mkdir -p "$DIR/cards" "$DIR/out" "$DIR/data"
[ "$(id -u)" = 0 ] && chown -R "$RUN_AS:$RUN_GROUP" "$DIR"
chmod 700 "$DIR" "$DIR/cards" "$DIR/out" "$DIR/data"; chmod 600 "$DIR/config.json"
find "$DIR/out" -type f -name '*.html' -exec chmod 600 {} + 2>/dev/null || true

# ---------------------------------------------------------------- 7. systemd service
HERMES_BIN_DIR="$(dirname "$HERMES_BIN")"
UNIT_BODY="[Unit]
Description=Hermes live cards (cardhub)
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=$PYTHON $DIR/hub.py
WorkingDirectory=$DIR
Environment=HERMES_HOME=$HERMES_HOME
Environment=HOME=$RUN_HOME
Environment=PATH=$HERMES_BIN_DIR:/usr/local/bin:/usr/bin:/bin
Environment=PYTHONDONTWRITEBYTECODE=1
Restart=on-failure
RestartSec=3
MemoryMax=1G
UMask=0077"
# A system service also switches user and gets systemd's sandbox. (It still needs the Hermes home and the hermes
# CLI, so it is not locked out of the user's files; it is kept away from the rest of the system.)
SYS_USER="User=$RUN_AS
Group=$RUN_GROUP"
SYS_SANDBOX="PrivateTmp=true
ProtectSystem=full
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
RestrictRealtime=true
LockPersonality=true"
wait_up() {   # wait_up <seconds>
  for _ in $(seq 1 $(( $1 * 2 ))); do
    if "$PYTHON" -c 'import sys,urllib.request;urllib.request.urlopen("http://127.0.0.1:%s/health"%sys.argv[1],timeout=2)' "$PORT" 2>/dev/null; then return 0; fi
    sleep 0.5
  done
  return 1
}
SANDBOX=""
case "$SERVICE" in
  system)
    command -v systemctl >/dev/null || die "systemd not found. Re-run with --service none and start '$PYTHON $DIR/hub.py' yourself."
    UNIT="${CARDHUB_UNIT_DIR:-/etc/systemd/system}/$NAME.service"
    systemctl stop "$NAME" >/dev/null 2>&1 || true
    if [ "$NO_SANDBOX" = 1 ]; then
      say "Service runs as '$RUN_AS' without systemd's sandbox (add --sandbox to lock it down; the update and fix cards then stop working)."
      printf '%s\n%s\n\n[Install]\nWantedBy=multi-user.target\n' "$UNIT_BODY" "$SYS_USER" > "$UNIT"
      SANDBOX="OFF (--no-sandbox)"
    else
      printf '%s\n%s\n%s\n\n[Install]\nWantedBy=multi-user.target\n' "$UNIT_BODY" "$SYS_USER" "$SYS_SANDBOX" > "$UNIT"
      SANDBOX="on"
    fi
    systemctl daemon-reload
    systemctl enable "$NAME" >/dev/null 2>&1
    systemctl reset-failed "$NAME" >/dev/null 2>&1 || true
    systemctl restart "$NAME" || true    # a failed start is reported below, with the reason; never retried unhardened
    ;;
  user)
    command -v systemctl >/dev/null || die "systemd not found. Re-run with --service none and start '$PYTHON $DIR/hub.py' yourself."
    UNIT="$HOME/.config/systemd/user/$NAME.service"
    mkdir -p "$(dirname "$UNIT")"
    printf '%s\n\n[Install]\nWantedBy=default.target\n' "$UNIT_BODY" > "$UNIT"
    systemctl --user daemon-reload
    systemctl --user enable "$NAME" >/dev/null 2>&1
    systemctl --user restart "$NAME"
    loginctl enable-linger "$(id -un)" >/dev/null 2>&1 \
      || warn "Couldn't enable lingering: the service stops when you log out. Fix: sudo loginctl enable-linger $(id -un)"
    ;;
  none) UNIT=""; warn "--service none: start it yourself (as $RUN_AS) with: HERMES_HOME=$HERMES_HOME $PYTHON $DIR/hub.py" ;;
esac

if [ "$SERVICE" != none ]; then
  say "Waiting for the service"
  if ! wait_up "${CARDHUB_WAIT:-15}"; then
    if [ "$SERVICE" = system ]; then
      LOG="$(journalctl -u "$NAME" -n 30 --no-pager 2>&1 || true)"
      WHY="$(systemctl show "$NAME" -p Result -p ExecMainCode -p ExecMainStatus 2>/dev/null | tr '\n' ' ' || true)"
    else
      LOG="$(journalctl --user -u "$NAME" -n 30 --no-pager 2>&1 || true)"; WHY=""
    fi
    printf '%s\n' "$LOG" >&2
    if [ "$SANDBOX" = on ]; then
      # Never fall back to an unhardened unit by ourselves: stop here, say why, and let the owner decide.
      systemctl disable --now "$NAME" >/dev/null 2>&1 || true
      STEP="$(printf '%s\n' "$LOG" | grep -oE "$NAME\.service: Failed (at step|to) .*" | tail -n1 | sed "s/^$NAME\.service: //" || true)"
      CODE="$(printf '%s\n' "$LOG" | grep -oE 'status=[0-9]+/[A-Z_]+' | tail -n1 || true)"
      warn "The hardened service did not start. systemd says: ${STEP:-nothing specific; read the log above}${CODE:+ ($CODE)}"
      case "$STEP $CODE" in *NAMESPACE*|*CAP_SYS_ADMIN*|*"mount namespac"*)
        warn "That is the sandbox itself (PrivateTmp, ProtectSystem, ProtectKernel*, ProtectControlGroups): this machine won't"
        warn "let systemd build the namespaces those need (unprivileged container, some VPS types)." ;;
      esac
      die "the service didn't come up on 127.0.0.1:$PORT with systemd's sandbox on (log above). Nothing was downgraded and the
     service is stopped and disabled. If the log shows the sandbox is what failed and you accept running without it, re-run:
       ./install.sh --no-sandbox   (plus the options you used this time)
     (the service then still runs as '$RUN_AS', without PrivateTmp/ProtectSystem/...)."
    fi
    die "the service didn't come up on 127.0.0.1:$PORT (log above${WHY:+; $WHY})."
  fi
  say "Service $NAME is up${SANDBOX:+ (systemd sandbox: $SANDBOX)}: $("$PYTHON" -c 'import sys,urllib.request;print(urllib.request.urlopen("http://127.0.0.1:%s/health"%sys.argv[1]).read().decode())' "$PORT")"
fi

# ---------------------------------------------------------------- 7b. Per card: ready, or what it still needs
# Asked of the running service itself (the same checks the cards use), so this is never a guess.
CARD_STATUS=""
if [ "$SERVICE" != none ]; then
  CARD_STATUS="$("$PYTHON" - "$DIR/config.json" <<'PYEOF' || true
import json, sys, urllib.request
cfg = json.load(open(sys.argv[1]))
req = urllib.request.Request("http://127.0.0.1:%s/api/cards" % cfg["port"], headers={"X-Admin-Key": cfg["admin_key"]})
try:
    cards = json.load(urllib.request.urlopen(req, timeout=20))["cards"]
except Exception as e:
    print("  (couldn't ask the service which cards are ready: %s)" % type(e).__name__); sys.exit(0)
for c in cards:
    if c.get("hidden"):      # e.g. Calls before it is set up: one quiet line, never a "needs setup" entry
        print("  %-12s %-17s %s" % (c["tier"], c["title"][:17], "hidden until set up (%s)" % (c.get("line") or "Set up in the Cards card")))
        continue
    missing = [r for r in c["requires"] if not r["ok"] and not r["optional"]]
    optional = [r for r in c["requires"] if not r["ok"] and r["optional"]]
    state = "ready" if not missing else "needs setup"
    if not c["enabled"]:
        state = "off (switch it on in the Cards card)" + ("" if not missing else "; will need setup")
    print("  %-12s %-17s %s" % (c["tier"], c["title"][:17], state))
    for r in missing:
        print("  %-12s %-17s   - %s: %s" % ("", "", r["label"], r["why"] or "required"))
    for r in optional:
        print("  %-12s %-17s   - optional, %s: %s" % ("", "", r["label"], r["why"] or "adds a section"))
PYEOF
)"
  say "Cards"
  printf '%s\n' "$CARD_STATUS"
fi

# ---------------------------------------------------------------- 8. tailscale serve
if [ "$NO_TS" = 0 ]; then
  say "Publishing on your tailnet: $BASE"
  if ! tailscale serve --bg --https="$TS_PORT" "http://127.0.0.1:$PORT" >/dev/null 2>&1; then
    die "'tailscale serve' failed. Check HTTPS certificates are enabled for your tailnet, and that you may run
     'tailscale serve' (as root, or: sudo tailscale set --operator=\$USER). Then run:
       tailscale serve --bg --https=$TS_PORT http://127.0.0.1:$PORT"
  fi
fi

# ---------------------------------------------------------------- 9. Hermes plugin + skill
own() { [ "$(id -u)" = 0 ] && chown -R "$RUN_AS:$RUN_GROUP" "$1" || true; }
PLUGIN_STATE="not installed"; CARDS_CAP="plugin not installed"; GRANT_CMD=""
if [ "$NO_PLUGIN" = 0 ]; then
  say "Installing the live-cards Hermes plugin to $PLUGIN_DIR"
  mkdir -p "$HERMES_HOME/plugins"; rm -rf "$PLUGIN_DIR"; mkdir -p "$PLUGIN_DIR"
  cp "$REPO/plugin/plugin.yaml" "$REPO/plugin/__init__.py" "$PLUGIN_DIR/"
  printf '{"config": "%s"}\n' "$DIR/config.json" > "$PLUGIN_DIR/cardhub.json"
  own "$HERMES_HOME/plugins"
  # Plugins are opt-in in Hermes. `plugins enable` switches the plugin on from anywhere, but it grants the declared
  # "conversation.cards" capability only at its own y/N prompt on a terminal: without one it fails closed, and Hermes
  # has no flag, config command or env var that grants it for you. So: ask now if we have a terminal, else say how.
  hermes_as_owner() { as_user env HERMES_HOME="$HERMES_HOME" HOME="$RUN_HOME" "$@"; }
  if [ -t 0 ] && [ -t 1 ]; then
    say "Enabling the plugin. Hermes will ask whether live-cards may post cards into your chats: answer y."
    hermes_as_owner timeout --foreground 300 "$HERMES_BIN" plugins enable live-cards && ENABLED=1 || ENABLED=0
  else
    hermes_as_owner timeout 60 "$HERMES_BIN" plugins enable live-cards </dev/null >/dev/null 2>&1 && ENABLED=1 || ENABLED=0
  fi
  # the one command the owner can paste, as short as this install allows
  GRANT_CMD="plugins enable live-cards"
  if [ "$(command -v hermes 2>/dev/null || true)" = "$HERMES_BIN" ]; then GRANT_CMD="hermes $GRANT_CMD"; else GRANT_CMD="$HERMES_BIN $GRANT_CMD"; fi
  if [ "$(id -un)" = "$RUN_AS" ]; then
    [ "$HERMES_HOME" = "$RUN_HOME/.hermes" ] || GRANT_CMD="HERMES_HOME=$HERMES_HOME $GRANT_CMD"
  elif command -v sudo >/dev/null; then   # -H: Hermes finds its home through HOME
    [ "$HERMES_HOME" = "$RUN_HOME/.hermes" ] || GRANT_CMD="HERMES_HOME=$HERMES_HOME $GRANT_CMD"
    GRANT_CMD="sudo -u $RUN_AS -H $GRANT_CMD"
  else
    GRANT_CMD="runuser -u $RUN_AS -- env HOME=$RUN_HOME HERMES_HOME=$HERMES_HOME $GRANT_CMD"
  fi
  if [ "$ENABLED" = 1 ]; then
    PLUGIN_STATE="installed and enabled (restart Hermes to load it)"
    if hermes_as_owner timeout 60 "$HERMES_BIN" plugins capabilities live-cards </dev/null 2>/dev/null | grep -q 'conversation\.cards: granted'; then
      CARDS_CAP="granted"
    else
      CARDS_CAP="not granted yet (one command, below)"
    fi
  else
    PLUGIN_STATE="installed, NOT enabled (one command, below)"
    CARDS_CAP="not granted yet (one command, below)"
    warn "Couldn't enable the plugin automatically. Run: $GRANT_CMD   (then restart Hermes)"
  fi
fi
if [ "$NO_SKILL" = 0 ]; then
  say "Installing the live-cards skill to $SKILL_DIR"
  rm -rf "$SKILL_DIR"; mkdir -p "$SKILL_DIR"
  cp -R "$REPO/skill/." "$SKILL_DIR/"
  find "$SKILL_DIR" -type f -name '*.md' -exec sed -i "s#{{CARDHUB}}#$DIR#g; s#{{PORT}}#$PORT#g" {} +
  own "$SKILL_DIR"
fi

# ---------------------------------------------------------------- 10. Record what we did (for uninstall + re-runs)
I_NAME="$NAME" I_SERVICE="$SERVICE" I_UNIT="${UNIT:-}" I_PORT="$PORT" I_TS="$TS_PORT" I_NOTS="$NO_TS" I_USER="$RUN_AS" \
I_SKILL="$([ "$NO_SKILL" = 1 ] || echo "$SKILL_DIR")" I_PLUGIN="$([ "$NO_PLUGIN" = 1 ] || echo "$PLUGIN_DIR")" \
I_DIR="$DIR" I_HH="$HERMES_HOME" I_PYTHON="$PYTHON" I_BIN="$HERMES_BIN" I_SANDBOX="$SANDBOX" I_RUNHOME="$RUN_HOME" I_PUBLIC="$PUBLIC_URL" \
"$PYTHON" - "$DIR/install.json" <<'PYEOF'
import json, os, sys, time
E = os.environ
json.dump({"name": E["I_NAME"], "service": E["I_SERVICE"], "unit": E["I_UNIT"], "port": int(E["I_PORT"]),
           "ts_port": int(E["I_TS"]) if E["I_TS"] else None, "tailscale": E["I_NOTS"] == "0", "run_as": E["I_USER"],
           "run_home": E["I_RUNHOME"], "sandbox": E["I_SANDBOX"], "public_url": E.get("I_PUBLIC") or None,
           "skill_dir": E["I_SKILL"], "plugin_dir": E["I_PLUGIN"], "dir": E["I_DIR"], "hermes_home": E["I_HH"],
           "hermes_bin": E["I_BIN"], "python": E["I_PYTHON"], "installed": time.strftime("%Y-%m-%dT%H:%M:%S")},
          open(sys.argv[1], "w"), indent=2)
PYEOF
own "$DIR/install.json"

cat <<DONE

Hermes Live Cards is installed.
  service   : $NAME ($SERVICE, runs as $RUN_AS${SANDBOX:+, systemd sandbox $SANDBOX})   local http://127.0.0.1:$PORT
  cards via : $BASE
  code+data : $DIR   (config.json holds your keys; mode 0600, never share it)
  plugin    : $PLUGIN_STATE
  cards cap : $CARDS_CAP
  $PUSH_LINE
  skill     : $([ "$NO_SKILL" = 0 ] && echo "$SKILL_DIR" || echo "not installed")
  takeover  : $(case "$CFG_OUT" in *takeover-on*) echo ON;; *) echo "off (enable: ./install.sh --enable-takeover)";; esac)

Cards that say "needs setup" above show a checklist when you open them: tap "Set this up with Hermes" and your
agent walks you through it in the chat (secrets go into a vault card, never the chat). Extras are off until you
switch them on: ask Hermes to "show the cards card".

Optional, in Hermes' own config (your call, never switched on for you):
  security.approval.transport: live-cards     every Hermes approval becomes a card + phone push you can tap

Prove it: post the line this prints into a Hermes chat (iOS or desktop app):
  $PYTHON $DIR/card.py new --title "Live cards are working"
Uninstall: $DIR/uninstall.sh
DONE
case "$CARDS_CAP" in "not granted"*)
  cat <<ONESTEP

One step left. Run this one command in a terminal on this machine (as $RUN_AS, the user Hermes runs as) and answer y:
  $GRANT_CMD
Why: Hermes only grants a plugin's "conversation.cards" capability at its own y/N prompt on a terminal, and that
capability is what lets a card arrive in your chat without a model turn. Then restart Hermes.
ONESTEP
  ;;
esac
