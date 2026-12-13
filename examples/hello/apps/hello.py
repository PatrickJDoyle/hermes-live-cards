"""The smallest useful card app: one Python file + one template. Copy this folder, rename things, and list the
folder in cardhub's config.json under "app_dirs". It shows every part of the contract:

  KINDS / ICON     the card kind this module owns, and the icon in the shared header
  TITLE / BLURB / TIER  how the card is listed in the Cards card (and whether it starts switched on)
  SETTINGS         options that appear behind the card's cog, saved per kind (or "just this card")
  SECTIONS         parts of the card the user can hide from the cog
  state()          what the card shows; "v" must change when (and only when) the content changes
  act()            taps from the card's own buttons
  http()           /x/hello/open: how the agent opens the card (admin key only)
  waiting()        optional: items for the Needs-you inbox
  today_sections() optional: a section on the Today card
"""
import time
from aiohttp import web
import hub

KINDS = ["hello"]
ICON = "👋"
TITLE = "Hello"                                  # name in the Cards card
BLURB = "The example card: a counter and a greeting."
TIER = "recommended"                             # core | recommended | extra; recommended = on once its folder is in app_dirs
SECTIONS = [["counter", "Counter"], ["tips", "Tips"]]
SETTINGS = [
    {"id": "name", "label": "Who to greet", "type": "text", "default": "world", "max_len": 30, "group": "Hello"},
    {"id": "step", "label": "Count in steps of", "type": "number", "default": 1, "min": 1, "max": 10, "step": 1, "group": "Hello"},
    {"id": "shout", "label": "Shout", "type": "toggle", "default": False, "group": "Hello"},
]


async def state(cid, m):
    s = hub.settings_for("hello", cid)
    name = str(s.get("name") or "world")
    return {"v": f"{m.get('count', 0)}-{m.get('asked')}", "count": m.get("count", 0), "asked": bool(m.get("asked")),
            "greeting": f"Hello, {name.upper() if s.get('shout') else name}!"}


async def act(cid, action, body):
    m = hub.meta(cid)
    if action == "bump":
        hub.upd(cid, count=m.get("count", 0) + int(hub.settings_for("hello", cid).get("step") or 1))
        return "ok"
    if action == "ask":          # something now waits on the user: it shows in the inbox until they answer
        hub.upd(cid, asked=True, asked_at=time.time()); return "ok"
    if action == "ack":
        hub.upd(cid, asked=False); return "ok"
    return None                  # anything else falls through to the generic handler


def waiting():
    m = hub.meta("hello")
    if not m.get("asked"):
        return []
    return [{"id": "hello:ack", "app": "hello", "app_label": "Hello", "owner_cid": "hello",
             "title": "The hello card wants a wave back", "why": "Contributed through waiting()",
             "updated": m.get("asked_at", 0), "low_risk": True,
             "actions": [{"label": "Wave", "action": "ack", "payload": {}, "style": "green", "low_risk": True}]}]


async def today_sections():
    return [{"id": "hello", "title": "Hello", "icon": "👋", "order": 10,
             "items": [{"title": "Hello from a card app", "sub": "today_sections() works", "time": "now", "say": "show the hello card"}]}]


async def http(req, tail):
    if tail == "open" and req.method == "POST":
        return web.json_response(hub.singleton("hello", "Hello", "hello.html"))
    raise web.HTTPNotFound()


async def startup():
    hub.singleton("hello", "Hello", "hello.html")
