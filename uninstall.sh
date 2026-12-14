#!/usr/bin/env bash
# Hermes Live Cards uninstaller: stops and removes the service, the tailscale serve port, the plugin, the skill
# and the install dir. Hermes itself and everything else under HERMES_HOME are left alone.
#
#   uninstall.sh               # remove everything cardhub installed
#   uninstall.sh --keep-data   # keep config.json (your keys), cards/, out/ and data/ for a later re-install
#   uninstall.sh --dir DIR     # install dir (default: the folder this script is in, else ~/.hermes/cardhub)
set -euo pipefail

say()  { printf '\033[1m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33m!!\033[0m  %s\n' "$*" >&2; }
die()  { printf '\033[31mxx\033[0m  %s\n' "$*" >&2; exit 1; }

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIR=""; KEEP=0
while [ $# -gt 0 ]; do
  case "$1" in
    --dir) DIR="$2"; shift ;;
    --keep-data) KEEP=1 ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    *) die "unknown option: $1" ;;
  esac
  shift
done
if [ -z "$DIR" ]; then
  if [ -f "$HERE/install.json" ]; then DIR="$HERE"; else DIR="${HERMES_HOME:-$HOME/.hermes}/cardhub"; fi
fi
[ -f "$DIR/install.json" ] || die "no install.json in $DIR: nothing to uninstall (or pass --dir)."

read_json() { python3 -c 'import json,sys;v=json.load(open(sys.argv[1])).get(sys.argv[2]);print("" if v is None else v)' "$DIR/install.json" "$1"; }
NAME="$(read_json name)"; SERVICE="$(read_json service)"; UNIT="$(read_json unit)"
TS_PORT="$(read_json ts_port)"; TS="$(read_json tailscale)"; SKILL_DIR="$(read_json skill_dir)"
PLUGIN_DIR="$(read_json plugin_dir)"; HBIN="$(read_json hermes_bin)"; HHOME="$(read_json hermes_home)"
RUN_AS="$(read_json run_as)"; RUN_AS="${RUN_AS:-$(id -un)}"
HHOME="${HHOME:-${HERMES_HOME:-$HOME/.hermes}}"
[ -n "$NAME" ] || die "install.json has no service name"

case "$SERVICE" in
  system)
    say "Stopping system service $NAME"
    systemctl disable --now "$NAME" >/dev/null 2>&1 || true
    [ -n "$UNIT" ] && rm -f "$UNIT"
    systemctl daemon-reload || true ;;
  user)
    say "Stopping user service $NAME"
    systemctl --user disable --now "$NAME" >/dev/null 2>&1 || true
    [ -n "$UNIT" ] && rm -f "$UNIT"
    systemctl --user daemon-reload || true ;;
  *) warn "service mode '$SERVICE': stop hub.py yourself if it is still running" ;;
esac

if [ "$TS" = True ] && [ -n "$TS_PORT" ]; then
  say "Removing tailscale serve on port $TS_PORT"
  if command -v tailscale >/dev/null; then
    tailscale serve --https="$TS_PORT" off >/dev/null 2>&1 || warn "couldn't remove it; run: tailscale serve --https=$TS_PORT off"
  fi
fi

if [ -n "$SKILL_DIR" ] && [ -f "$SKILL_DIR/SKILL.md" ]; then
  say "Removing skill $SKILL_DIR"
  rm -rf "$SKILL_DIR"
fi

if [ -n "$PLUGIN_DIR" ] && [ -f "$PLUGIN_DIR/plugin.yaml" ]; then
  say "Removing the Hermes plugin $PLUGIN_DIR"
  # Disable it in the Hermes that install.sh enabled it in: as that Hermes' owner, with their HOME and HERMES_HOME.
  # (Run as root via sudo, a bare `hermes plugins disable` would edit root's Hermes and leave the owner's enabled.)
  OWNER_HOME="$(getent passwd "$RUN_AS" 2>/dev/null | cut -d: -f6 || true)"; OWNER_HOME="${OWNER_HOME:-$HOME}"
  DISABLE=(env HERMES_HOME="$HHOME" HOME="$OWNER_HOME" timeout 60 "$HBIN" plugins disable live-cards)
  HOW="HERMES_HOME=$HHOME $HBIN plugins disable live-cards"
  if [ "$(id -un)" = "$RUN_AS" ]; then :
  elif [ "$(id -u)" = 0 ] && command -v runuser >/dev/null; then DISABLE=(runuser -u "$RUN_AS" -- "${DISABLE[@]}")
  elif command -v sudo >/dev/null; then DISABLE=(sudo -n -u "$RUN_AS" "${DISABLE[@]}")
  else DISABLE=(); fi
  [ "$(id -un)" = "$RUN_AS" ] || HOW="sudo -u $RUN_AS -H $HOW"
  if [ -z "$HBIN" ] || [ ! -x "$HBIN" ]; then
    warn "hermes binary '$HBIN' not found: live-cards is still listed as enabled in $RUN_AS's Hermes. To clear it: $HOW"
  elif [ "${#DISABLE[@]}" = 0 ] || ! "${DISABLE[@]}" </dev/null >/dev/null 2>&1; then
    warn "Couldn't disable the plugin as '$RUN_AS' (the user it was enabled for). To clear it, run: $HOW"
  else
    say "Disabled live-cards in $RUN_AS's Hermes ($HHOME)"
  fi
  rm -rf "$PLUGIN_DIR"
  warn "If you set 'security.approval.transport: live-cards' in Hermes' config, remove that line too."
fi

if [ "$KEEP" = 1 ]; then
  say "Removing code from $DIR (keeping config.json, cards/, out/, data/)"
  find "$DIR" -mindepth 1 -maxdepth 1 ! -name config.json ! -name cards ! -name out ! -name data -exec rm -rf {} +
else
  say "Removing $DIR"
  case "$DIR" in /|"$HOME"|"$HOME/"|*/.hermes|*/.hermes/) die "refusing to delete $DIR" ;; esac
  rm -rf "$DIR"
fi
say "Hermes Live Cards is uninstalled."
