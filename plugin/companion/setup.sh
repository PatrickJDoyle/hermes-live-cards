#!/usr/bin/env bash
# Hermes Live Cards: set up the companion card service. Optional, separate from the plugin, and run by you.
#
# The live-cards Hermes plugin (tools, hooks, skill) is installed and enabled by Hermes itself, from the plugin catalog:
#     hermes plugins install live-cards
# This script comes inside that installed plugin, so the service it sets up is always the same reviewed release as
# the plugin. Run it from there, as the user Hermes runs as (or as root for a system service):
#     bash <HERMES_HOME>/plugins/live-cards/companion/setup.sh                    # typical
#     bash <HERMES_HOME>/plugins/live-cards/companion/setup.sh --check            # look only, change nothing
#     bash <HERMES_HOME>/plugins/live-cards/companion/setup.sh --enable-takeover  # opt in to browser takeover
# Idempotent: re-run it after `hermes plugins update live-cards` to bring the service to the same release.
#
# What it does, and nothing else:
#   - checks the live-cards plugin is installed (from the catalog) in this Hermes. It never installs, copies, enables
#     or edits the plugin, and never touches Hermes' config, .env or credentials.
#   - checks Python 3.9+ and the plugin's declared python_dependencies (aiohttp, yarl). If the Python it uses lacks
#     them: apt's python3-aiohttp when run as root on Debian/Ubuntu, else a private venv in the service folder with
#     exactly the version ranges plugin.yaml declares.
#   - copies the companion's code from this folder to <HERMES_HOME>/cardhub and writes its config.json there (a fresh
#     per-install admin key and card secret, mode 0600). Your existing config, keys and cards are kept.
#   - installs a systemd service, hermes-cardhub, on 127.0.0.1 (a free port from 8663), running as the user who owns
#     the Hermes home (not root unless Hermes itself is root's). --service none skips this.
#   - publishes that port on your tailnet with `tailscale serve` (HTTPS, a free port from 9446), unless you give your
#     own HTTPS address with --public-url.
#   - records what it did in <HERMES_HOME>/cardhub/install.json for re-runs and uninstall.sh.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"       # the companion folder inside the installed plugin
PLUGIN_HOME="$(dirname "$HERE")"
# Run from <HERMES_HOME>/plugins/live-cards/companion/, the Hermes home is the one this plugin is installed in.
if [ -z "${HERMES_HOME:-}" ] && [ "$(basename "$(dirname "$PLUGIN_HOME")")" = plugins ]; then
  HERMES_HOME="$(dirname "$(dirname "$PLUGIN_HOME")")"
fi
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
DIR=""; PORT=""; TS_PORT=""; SERVICE=""; NAME="hermes-cardhub"; HERMES_BIN="${HERMES_BIN:-}"; RUN_AS=""
TAKEOVER=""; NO_TS=0; PUBLIC_URL=""; ROTATE=0; PYTHON="${PYTHON:-python3}"
NO_SANDBOX=1; CHECK=0; ANY_PLUGIN=0

say()  { printf '\033[1m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33m!!\033[0m  %s\n' "$*" >&2; }
die()  { printf '\033[31mxx\033[0m  %s\n' "$*" >&2; exit 1; }

usage() { cat <<USAGE
Usage: setup.sh [options]   (the live-cards plugin's companion card service)
  --hermes-home DIR    Hermes home (default: \$HERMES_HOME, else the one this plugin is installed in, else ~/.hermes)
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
  --any-plugin-source  go on when the live-cards plugin in this Hermes was not installed from the plugin catalog
                       (a development checkout). Without it, a plugin copied in by an older install.sh stops the setup.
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
    --any-plugin-source) ANY_PLUGIN=1 ;;
    --no-skill|--no-plugin) warn "$1: nothing to do any more (the plugin and its skill come from the Hermes plugin catalog)" ;;
    --no-tailscale) NO_TS=1 ;;
    --public-url) PUBLIC_URL="$2"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage; die "unknown option: $1" ;;
  esac
  shift
done

HERMES_HOME="${HERMES_HOME/#\~/$HOME}"
DIR="${DIR:-$HERMES_HOME/cardhub}"
if [ -z "$SERVICE" ]; then [ "$(id -u)" = 0 ] && SERVICE=system || SERVICE=user; fi
case "$SERVICE" in system|user|none) ;; *) die "--service must be system, user or none" ;; esac
[ -f "$HERE/hub.py" ] && [ -f "$PLUGIN_HOME/plugin.yaml" ] \
  || die "run setup.sh from the installed live-cards plugin: <HERMES_HOME>/plugins/live-cards/companion/setup.sh"
RELEASE="$(sed -n 's/^version:[[:space:]]*["'"'"']*\([^"'"'"'[:space:]]*\).*/\1/p' "$PLUGIN_HOME/plugin.yaml" | head -n1)"
say "Hermes Live Cards card service, release ${RELEASE:-unknown} (from $PLUGIN_HOME)"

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
# the hub reads Hermes' cron state, and the vault card saves into Hermes' vault. That user is whoever owns the Hermes home.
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

# The live-cards plugin must already be in this Hermes, installed by Hermes from the plugin catalog. Asked of Hermes
# itself (`hermes plugins list --json`, as the Hermes owner). This script never installs, copies or enables it.
hermes_as_owner() { as_user env HERMES_HOME="$HERMES_HOME" HOME="$RUN_HOME" "$@"; }
PLUGIN_SOURCE=""; PLUGIN_STATUS=""
IFS=$'\t' read -r PLUGIN_STATUS PLUGIN_SOURCE < <(hermes_as_owner timeout 90 "$HERMES_BIN" plugins list --json </dev/null 2>/dev/null \
  | "$PYTHON" -c 'import json,sys
try:
    rows = json.load(sys.stdin)
except Exception:
    print("unknown\t"); sys.exit(0)
row = next((r for r in rows if isinstance(r, dict) and r.get("name") == "live-cards"), None)
print("missing\t" if row is None else "%s\t%s" % (row.get("status") or "", row.get("source") or ""))' 2>/dev/null) || true
PLUGIN_STATUS="${PLUGIN_STATUS:-unknown}"
HCMD="hermes"; [ "$(command -v hermes 2>/dev/null || true)" = "$HERMES_BIN" ] || HCMD="$HERMES_BIN"
[ "$HERMES_HOME" = "$RUN_HOME/.hermes" ] || HCMD="HERMES_HOME=$HERMES_HOME $HCMD"
[ "$(id -un)" = "$RUN_AS" ] || HCMD="sudo -u $RUN_AS -H $HCMD"
case "$PLUGIN_STATUS" in
  missing) die "the live-cards plugin isn't installed in this Hermes ($HERMES_HOME). Install it from the plugin catalog first:
       $HCMD plugins install live-cards
     then run this setup again from $HERMES_HOME/plugins/live-cards/companion/setup.sh" ;;
  unknown) warn "Couldn't ask Hermes which plugins it has (an older Hermes without 'plugins list --json'?). Going on; check with: $HCMD plugins list" ;;
esac
case "$PLUGIN_SOURCE" in
  catalog:*) say "Plugin: live-cards from the plugin catalog ($PLUGIN_SOURCE), $PLUGIN_STATUS" ;;
  *) if [ "$PLUGIN_STATUS" != unknown ] && [ -f "$HERMES_HOME/plugins/live-cards/cardhub.json" ]; then
       die "the live-cards plugin in this Hermes was copied in by an older install.sh, not installed from the catalog.
     Replace it with the catalog's reviewed release (your cards, keys and settings are kept), then run this again:
       $HCMD plugins remove live-cards
       $HCMD plugins install live-cards
       bash $HERMES_HOME/plugins/live-cards/companion/setup.sh"
     elif [ "$PLUGIN_STATUS" != unknown ]; then
       [ "$ANY_PLUGIN" = 1 ] || die "the live-cards plugin in this Hermes wasn't installed from the plugin catalog (source: ${PLUGIN_SOURCE:-unknown}).
     For the reviewed release: $HCMD plugins remove live-cards && $HCMD plugins install live-cards
     (For a development checkout, re-run with --any-plugin-source.)"
       warn "Plugin: live-cards from ${PLUGIN_SOURCE:-unknown}, not the catalog (--any-plugin-source)"
     fi ;;
esac
if [ "$PLUGIN_HOME" != "$(cd "$HERMES_HOME/plugins/live-cards" 2>/dev/null && pwd -P || echo none)" ]; then
  [ "$ANY_PLUGIN" = 1 ] || die "run the setup that came with the installed plugin, so the service and the plugin are the same release:
       bash $HERMES_HOME/plugins/live-cards/companion/setup.sh"
  warn "Running from $PLUGIN_HOME, not the installed plugin in $HERMES_HOME/plugins/live-cards (--any-plugin-source)"
fi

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
  plugin        : live-cards, $PLUGIN_STATUS${PLUGIN_SOURCE:+, $PLUGIN_SOURCE}
  release       : ${RELEASE:-unknown} (this setup and the service it would install)
  service       : $SERVICE, would run as $RUN_AS
  $PUSH_LINE
CHECKED
  exit 0
fi

# ---------------------------------------------------------------- 3b. Python dependencies (only after every preflight check passed)
# Exactly what plugin.yaml declares under python_dependencies (floor + upper bound), never an unpinned install.
mkdir -p "$DIR"; chmod 700 "$DIR"
mapfile -t DEPS < <(sed -n '/^python_dependencies:/,/^[^[:space:]-]/{s/^[[:space:]]*-[[:space:]]*["'"'"']\{0,1\}\([^"'"'"']*\)["'"'"']\{0,1\}[[:space:]]*$/\1/p}' "$PLUGIN_HOME/plugin.yaml")
[ "${#DEPS[@]}" -gt 0 ] || die "couldn't read python_dependencies from $PLUGIN_HOME/plugin.yaml"
deps_ok() {   # deps_ok PYTHON: does it import every declared requirement, at a version inside its range?
  "$1" - "${DEPS[@]}" <<'DEPEOF' 2>/dev/null
import re, sys
from importlib.metadata import version


def key(v):
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


for spec in sys.argv[1:]:
    name, rest = re.match(r"\s*([A-Za-z0-9_.-]+)\s*(.*)", spec).groups()
    __import__(name.replace("-", "_"))
    have = key(version(name))
    for op, want in re.findall(r"(>=|<=|==|<|>)\s*([0-9][0-9.]*)", rest):
        w = key(want)
        ok = {">=": have >= w, "<=": have <= w, "==": have[:len(w)] == w, "<": have < w, ">": have > w}[op]
        if not ok:
            sys.exit(1)
DEPEOF
}
if ! deps_ok "$PYTHON"; then
  say "$PYTHON lacks ${DEPS[*]}: installing them"
  if [ "$(id -u)" = 0 ] && command -v apt-get >/dev/null; then
    DEBIAN_FRONTEND=noninteractive apt-get install -y -q python3-aiohttp >/dev/null 2>&1 \
      || { apt-get update -q >/dev/null 2>&1 && DEBIAN_FRONTEND=noninteractive apt-get install -y -q python3-aiohttp >/dev/null 2>&1; } || true
  fi
  if ! deps_ok "$PYTHON"; then
    # private venv next to the install, so system Python stays untouched (PEP 668 safe); the declared ranges only
    if { [ -x "$DIR/.venv/bin/python" ] || "$PYTHON" -m venv "$DIR/.venv" >/dev/null 2>&1; } \
       && "$DIR/.venv/bin/python" -m pip install -q "${DEPS[@]}" >/dev/null 2>&1 && deps_ok "$DIR/.venv/bin/python"; then
      PYTHON="$DIR/.venv/bin/python"
    else
      die "the card service needs ${DEPS[*]}. Install them for $PYTHON (for example: apt install python3-aiohttp), then re-run."
    fi
  fi
fi
say "Python: $PYTHON ($("$PYTHON" -c 'import sys,aiohttp,yarl;print("%d.%d"%sys.version_info[:2],"aiohttp",aiohttp.__version__,"yarl",yarl.__version__)'))"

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
say "Installing the card service ($RELEASE) to $DIR"
if [ "$HERE" != "$(cd "$DIR" && pwd -P)" ]; then
  rm -rf "$DIR/apps" "$DIR/templates" "$DIR/voice"   # code only; config.json, cards/, out/, data/ stay
  rm -f "$DIR/vault_save.py" "$DIR/draft_card.py" "$DIR/vault_card.py" "$DIR/today_card.py"   # replaced by card.py / vault_io.py
  (cd "$HERE" && tar --exclude=config.json --exclude=cards --exclude=out --exclude=data --exclude=setup.sh \
       --exclude=__pycache__ --exclude='*.pyc' -cf - .) | (cd "$DIR" && tar --no-same-owner -xf -)
fi
chmod +x "$DIR/uninstall.sh"

# ---------------------------------------------------------------- 6. Config (merge; keeps your edits and keys)
say "Writing $DIR/config.json"
umask 077
CFG_OUT="$(I_ROTATE="$ROTATE" I_BASE="$BASE" I_PORT="$PORT" I_HH="$HERMES_HOME" I_BIN="$HERMES_BIN" I_PY="$HERMES_PY" \
  I_AGENT="$AGENT_DIR" I_TAKEOVER="$TAKEOVER" I_PUSH="$PUSH_OK" \
  "$PYTHON" - "$DIR/config.json" "$HERE/config.example.json" <<'PYEOF'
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
            "hermes_bin": E["I_BIN"], "hermes_python": E["I_PY"], "hermes_agent_dir": E["I_AGENT"]})
cfg.setdefault("api_url", "http://127.0.0.1:8642")    # Hermes' API server; the plugin's api_server_url setting overrides it
# Before 1.3 the installer copied Hermes' API_SERVER_KEY out of Hermes' .env into this file. The plugin now reads it
# inside Hermes and hands it over in memory, so that copy is removed. (Nothing else here came from Hermes' files.)
dropped = bool(cfg.pop("api_key", None))
if E["I_PUSH"] == "1" and not cfg.get("push_target"):
    cfg["push_target"] = ["push"]                     # `hermes send -t` targets, tried in order; yours is never replaced
# Up to 1.3.0 the example config wrote "read_only": false for email triage, so that value says nothing about what the
# owner wants. Drop it once, so the lock is on; a false written after this is the owner's own and is kept.
relocked = False
if int(cfg.get("config_rev") or 0) < 2:
    if isinstance(cfg.get("email"), dict) and cfg["email"].get("read_only") is False:
        del cfg["email"]["read_only"]; relocked = True
    cfg["config_rev"] = 2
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
print("new-keys" if fresh else "kept-keys", "legacy-key-retired" if legacy else "", "takeover-on" if apps.get("takeover") else "takeover-off",
      "api-key-copy-removed" if dropped else "", "email-lock-on" if relocked else "")
PYEOF
)"
umask 022
say "Config: ${CFG_OUT}"
case "$CFG_OUT" in *legacy-key-retired*)
  warn "Upgraded from the old single-key install: cards already in your chats stop working. Ask Hermes to show them again." ;;
esac
case "$CFG_OUT" in *api-key-copy-removed*)
  say "Removed the copy of Hermes' API server key an older installer put in $DIR/config.json: the plugin hands it over now." ;;
esac
case "$CFG_OUT" in *email-lock-on*)
  warn "Email triage is now read-only by default: list the tools that only read your mail in the plugin's read_only_tools setting (hermes plugins config live-cards). To turn the lock off, set \"email\": {\"read_only\": false} in $DIR/config.json." ;;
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

# ---------------------------------------------------------------- 9. The plugin: checked, never installed or enabled here
own() { [ "$(id -u)" = 0 ] && chown -R "$RUN_AS:$RUN_GROUP" "$1" || true; }
# The skill now ships inside the plugin (skill_view live-cards:live-cards). Remove the unpinned copy an older
# install.sh put in Hermes' skills folder, if install.json says we put it there.
OLD_SKILL=""
if [ -f "$DIR/install.json" ]; then
  OLD_SKILL="$("$PYTHON" -c 'import json,sys;print(json.load(open(sys.argv[1])).get("skill_dir") or "")' "$DIR/install.json" 2>/dev/null || true)"
fi
if [ -n "$OLD_SKILL" ] && [ -f "$OLD_SKILL/SKILL.md" ] && grep -q '^name: live-cards' "$OLD_SKILL/SKILL.md"; then
  say "Removing the old copy of the live-cards skill at $OLD_SKILL (it now comes with the plugin)"
  rm -rf "$OLD_SKILL"
fi
CARDS_CAP="unknown"
case "$PLUGIN_STATUS" in
  enabled) if hermes_as_owner timeout 60 "$HERMES_BIN" plugins capabilities live-cards </dev/null 2>/dev/null | grep -q 'conversation\.cards: granted'; then
             CARDS_CAP="granted"; else CARDS_CAP="not granted (optional, below)"; fi ;;
  unknown) ;;
  *) CARDS_CAP="plugin not enabled yet (below)" ;;
esac

# ---------------------------------------------------------------- 10. Record what we did (for uninstall + re-runs)
I_NAME="$NAME" I_SERVICE="$SERVICE" I_UNIT="${UNIT:-}" I_PORT="$PORT" I_TS="$TS_PORT" I_NOTS="$NO_TS" I_USER="$RUN_AS" \
I_PLUGIN="$PLUGIN_HOME" I_RELEASE="$RELEASE" \
I_DIR="$DIR" I_HH="$HERMES_HOME" I_PYTHON="$PYTHON" I_BIN="$HERMES_BIN" I_SANDBOX="$SANDBOX" I_RUNHOME="$RUN_HOME" I_PUBLIC="$PUBLIC_URL" \
"$PYTHON" - "$DIR/install.json" <<'PYEOF'
import json, os, sys, time
E = os.environ
json.dump({"name": E["I_NAME"], "service": E["I_SERVICE"], "unit": E["I_UNIT"], "port": int(E["I_PORT"]),
           "ts_port": int(E["I_TS"]) if E["I_TS"] else None, "tailscale": E["I_NOTS"] == "0", "run_as": E["I_USER"],
           "run_home": E["I_RUNHOME"], "sandbox": E["I_SANDBOX"], "public_url": E.get("I_PUBLIC") or None,
           "plugin_dir": E["I_PLUGIN"], "release": E["I_RELEASE"], "dir": E["I_DIR"], "hermes_home": E["I_HH"],
           "hermes_bin": E["I_BIN"], "python": E["I_PYTHON"], "installed": time.strftime("%Y-%m-%dT%H:%M:%S")},
          open(sys.argv[1], "w"), indent=2)
PYEOF
own "$DIR/install.json"

cat <<DONE

The Hermes Live Cards card service ($RELEASE) is set up.
  service   : $NAME ($SERVICE, runs as $RUN_AS${SANDBOX:+, systemd sandbox $SANDBOX})   local http://127.0.0.1:$PORT
  cards via : $BASE
  code+data : $DIR   (config.json holds the service's own keys; mode 0600, never share it)
  plugin    : live-cards ${PLUGIN_SOURCE:-}, $PLUGIN_STATUS (installed and updated by Hermes, not by this script)
  cards cap : $CARDS_CAP
  $PUSH_LINE
  skill     : comes with the plugin (live-cards:live-cards)
  takeover  : $(case "$CFG_OUT" in *takeover-on*) echo ON;; *) echo "off (enable: setup.sh --enable-takeover)";; esac)

Cards that say "needs setup" above show a checklist when you open them: tap "Set this up with Hermes" and your
agent walks you through it in the chat. Keys and tokens a card needs (Twilio, ElevenLabs, a calendar link, a
deploy token) you enter yourself in Hermes: $HCMD plugins config live-cards
Extras are off until you switch them on: ask Hermes to "show the cards card".

Optional, in Hermes' own config (your call, never switched on for you):
  security.approval.transport: live-cards     every Hermes approval becomes a card + phone push you can tap

Prove it: post the line this prints into a Hermes chat (iOS or desktop app):
  $PYTHON $DIR/card.py new --title "Live cards are working"
After 'hermes plugins update live-cards', run this setup again so the service matches the plugin.
Uninstall the service: $DIR/uninstall.sh   (the plugin: $HCMD plugins remove live-cards)
DONE
case "$PLUGIN_STATUS" in
  enabled|unknown) ;;
  *) cat <<ONESTEP

The live-cards plugin is installed but not enabled. Enabling it is yours to do, in a terminal on this machine:
  $HCMD plugins enable live-cards
Then restart Hermes.
ONESTEP
  ;;
esac
case "$CARDS_CAP" in "not granted"*)
  cat <<ONESTEP

Optional: let cards arrive in your chat on their own (without a model turn). Hermes grants a plugin's
"conversation.cards" capability only at its own y/N prompt in a terminal:
  $HCMD plugins enable live-cards
Answer y, then restart Hermes. Without it, cards sent between turns arrive as a phone push instead.
ONESTEP
  ;;
esac
