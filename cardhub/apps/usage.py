"""Claude usage: how much of your Claude plan's limits is used, and when each one resets.

Source: the Claude Code sign-in on this machine. The card reads the access token from
`~/.claude/.credentials.json` (`claudeAiOauth.accessToken`; `$CLAUDE_CONFIG_DIR` is respected, and config.json
"usage": {"credentials": "<path>"} overrides it) and asks `https://api.anthropic.com/api/oauth/usage` for the plan's
usage windows.

That endpoint is NOT a documented public API: it is what Claude Code's own usage screen reads, and it may change
or go away. So the answer is parsed defensively (any top-level object with a numeric `utilization` is a window:
five_hour, seven_day, seven_day_opus, ...; unknown ones are shown by name) and any failure is a plain "couldn't
read usage" state, never an invented number.

Read-only. The token is used for that one request and never reaches a card, a log, an event or a state file.
It is never refreshed or written: when the sign-in has expired (401) the card says to open Claude Code once.

Stale-while-revalidate: state() returns what it has and refreshes in the background at most every 5 minutes.
Card setting `alert_pct` (default 90): one push per window per reset when it is crossed.
"""
import json, os, time, zlib
from datetime import datetime
from pathlib import Path
from aiohttp import web, ClientTimeout
import hub

KINDS = ["usage"]
CID = "usage"
ICON = "📊"
TIER = "extra"
TITLE = "Claude usage"
BLURB = "How much of your Claude plan's limits you have used, and when they reset."
SETTINGS = [
    {"id": "alert_pct", "label": "Tell me when a limit passes (%)", "type": "number", "default": 90, "min": 50, "max": 100, "step": 5, "group": "Claude usage"},
    {"id": "show_reset", "label": "Show reset times", "type": "toggle", "default": True, "group": "Claude usage"},
]
API_URL = "https://api.anthropic.com"
TTL = 300
LABELS = {"five_hour": "Current session (5 hours)", "seven_day": "This week, all models", "seven_day_opus": "This week, Opus",
          "seven_day_sonnet": "This week, Sonnet", "seven_day_oauth_apps": "This week, connected apps", "extra_usage": "Extra usage"}
ORDER = list(LABELS)
_CRED = {"ts": 0.0, "data": {}}
CACHE = {"ts": 0.0, "asked": 0.0, "windows": [], "error": None, "busy": False}
_ALERTED = None      # set of "<window>@<resets_at>", persisted so a restart doesn't push again


def _cred_path():
    p = hub.conf("usage").get("credentials")
    if p:
        return hub.xpath(p)
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / ".credentials.json"


def _creds():
    """Blocking, cached 4s: {"token", "plan"} from the Claude Code credentials file ({} if unreadable)."""
    if time.time() - _CRED["ts"] > 4:
        out = {}
        try:
            o = (json.load(open(_cred_path())) or {}).get("claudeAiOauth") or {}
            if isinstance(o.get("accessToken"), str) and o["accessToken"]:
                out = {"token": o["accessToken"], "plan": str(o.get("subscriptionType") or "")[:30]}
        except Exception:
            pass
        _CRED.update(ts=time.time(), data=out)
    return _CRED["data"]


async def _signed_in():
    return bool((await hub.off_loop(_creds)).get("token"))


REQUIRES = [
    {"id": "signin", "label": "Claude Code signed in on this machine",
     "why": "The card reads your plan's usage with the Claude sign-in that Claude Code keeps on this machine.",
     "how": "On the Hermes machine, as the user cardhub runs as: install Claude Code, run `claude`, and sign in with the Claude "
            "account whose plan you want to see (the /login command). That writes ~/.claude/.credentials.json. Nothing is typed "
            "into chat. If the file lives elsewhere, set \"usage\": {\"credentials\": \"<path>\"} in cardhub's config.json.",
     "check": _signed_in},
]


def _ts(v):
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v) if v < 1e11 else v / 1000
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def parse_usage(d):
    """The usage answer -> [{id, label, pct, resets}] (known windows first). Anything unexpected is skipped."""
    out = []
    for k, v in (d.items() if isinstance(d, dict) else []):
        if not isinstance(v, dict):
            continue
        u = v.get("utilization")
        if isinstance(u, bool) or not isinstance(u, (int, float)):
            continue
        k = str(k)[:40]
        out.append({"id": k, "label": LABELS.get(k) or k.replace("_", " ").capitalize(), "pct": round(max(0.0, float(u)), 1),
                    "resets": _ts(v.get("resets_at")) if v.get("resets_at") is not None else None})
    out.sort(key=lambda w: (ORDER.index(w["id"]) if w["id"] in ORDER else len(ORDER), w["id"]))
    return out


def _alert_file():
    return hub.data_dir("usage") / "state.json"


def _load_alerted():
    try:
        return set(json.load(open(_alert_file())).get("alerted") or [])
    except Exception:
        return set()


async def _alerts(windows):
    global _ALERTED
    if _ALERTED is None:
        _ALERTED = await hub.off_loop(_load_alerted)
    limit = float(hub.settings_for("usage", CID).get("alert_pct") or 90)
    new = False
    for w in windows:
        key = f"{w['id']}@{int(w['resets'] or 0)}"
        if w["pct"] >= limit and key not in _ALERTED:
            _ALERTED.add(key); new = True
            text = f"📊 Claude usage: {w['label']} is at {w['pct']:.0f}%"
            hub.spawn(hub.push(text, hub.meta(CID).get("card"), kind="usage", cid=CID, level="failure", marker="Claude usage:"), app="usage")
    if new:
        keep = sorted(_ALERTED)[-60:]
        _ALERTED = set(keep)
        hub.write_private(_alert_file(), json.dumps({"alerted": keep}))


async def _refresh():
    c = CACHE
    try:
        tok = (await hub.off_loop(_creds)).get("token")
        if not tok:
            c.update(error="Claude Code isn't signed in on this machine."); return
        url = str(hub.conf("usage").get("api_url") or API_URL).rstrip("/") + "/api/oauth/usage"
        async with hub.http().get(url, headers={"Authorization": f"Bearer {tok}", "anthropic-beta": "oauth-2025-04-20", "Accept": "application/json"},
                                  timeout=ClientTimeout(total=15)) as r:
            status = r.status
            try:
                d = await r.json(content_type=None)
            except Exception:
                d = None
        tok = None
        if status in (401, 403):
            c.update(error="The Claude sign-in on this machine has expired. Open Claude Code there once, then refresh."); return
        if status >= 300 or not isinstance(d, dict):
            hub.log("usage: unexpected answer", status)
            c.update(error="Couldn't read usage from Claude just now."); return
        windows = parse_usage(d)
        if not windows:
            c.update(error="Claude answered, but with no usage figures this card understands."); return
        c.update(windows=windows, error=None, ts=time.time())
        await _alerts(windows)
    except Exception as e:
        hub.log("usage: refresh failed", type(e).__name__)
        c.update(error="Couldn't reach Claude to read usage.")
    finally:
        c.update(busy=False)
        hub._STATE.clear(); hub._wake(CID)


def _kick(force=False):
    c = CACHE
    gap = TTL if not force else float(hub.conf("usage").get("refresh_min", 30))
    if c["busy"] or time.time() - c["asked"] < gap:
        return False
    c.update(busy=True, asked=time.time())
    hub.spawn(_refresh(), app="usage")
    return True


async def state(cid, m):
    _kick()
    c = CACHE
    out = {"plan": (await hub.off_loop(_creds)).get("plan") or "", "windows": c["windows"], "fetched": c["ts"] or None,
           "error": c["error"], "loading": c["busy"] and not c["ts"] and not c["error"]}
    out["v"] = zlib.crc32(json.dumps(out, sort_keys=True, default=str).encode())
    return out


async def act(cid, action, body):
    if action == "refresh":
        return "refreshing" if _kick(force=True) else "just refreshed"
    return None


def today_sections():
    hot = [w for w in CACHE["windows"] if w["pct"] >= 75]
    if not hot or CACHE["error"]:
        return []
    return [{"id": "usage", "title": "Claude usage", "icon": ICON, "order": 70,
             "items": [{"title": w["label"], "sub": f"{w['pct']:.0f}% used", "alert": w["pct"] >= 90,
                        "color": "#ff453a" if w["pct"] >= 90 else "#ff9f0a", "say": "show the usage card"} for w in hot[:4]]}]


async def http(req, tail):
    if tail == "open" and req.method == "POST":
        return web.json_response(hub.singleton(CID, TITLE, "usage.html"))
    raise web.HTTPNotFound()


async def startup():
    hub.singleton(CID, TITLE, "usage.html")
