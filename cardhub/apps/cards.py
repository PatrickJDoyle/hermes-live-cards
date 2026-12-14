"""Cards: the card store. Every card this install can show, with its tier, what it does, what it still needs,
and a switch.

  core         always on (job card, needs-you inbox, vault, this card; calls, shown as one quiet line until set up)
  recommended  on at install; can be switched off here
  extra        off until switched on here

Switching is hot: the hub loads or unloads that one app, no restart. It is allowed from a card because every
outside-world action a card can take already has its own approval stage. The one exception is browser
takeover: it is switched only in config.json on the server, and is never listed here.
"""
import json, zlib
from aiohttp import web
import hub

KINDS = ["cards"]
CID = "cards"
ICON = "🧩"
TIER = "core"
TITLE = "Cards"
BLURB = "Switch cards on and off, and see what each one still needs."
SETTINGS = [
    {"id": "show_ready", "label": "Show cards that are ready", "type": "toggle", "default": True, "group": "Cards"},
]
SECTIONS = [["core", "Core"], ["recommended", "Recommended"], ["extra", "Extras"]]


async def state(cid, m):
    cards = await hub.catalog()
    v = zlib.crc32(json.dumps(cards, sort_keys=True, default=str).encode())
    shown = [c for c in cards if not c.get("hidden")]       # a hidden card (Calls before setup) is never counted as a to-do
    return {"v": v, "cards": cards, "on": sum(1 for c in shown if c["enabled"]), "total": len(shown),
            "todo": sum(1 for c in shown if c["enabled"] and not c["ready"])}


async def act(cid, action, body):
    if action == "toggle":
        await hub.set_app(str(body.get("app") or ""), bool(body.get("on")))
        return "ok"
    return None


async def http(req, tail):
    if tail == "open" and req.method == "POST":
        return web.json_response(hub.singleton(CID, TITLE, "store.html"))
    raise web.HTTPNotFound()


async def startup():
    hub.singleton(CID, TITLE, "store.html")
