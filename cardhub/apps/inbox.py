"""NEEDS-YOU INBOX: one swipeable stack of everything waiting on the user, across every card.

Core never reads another app's files. Items come from hub.collect_waiting(): every loaded app's own
`waiting()` hook, generic job cards with an open approval or question, Hermes approvals routed here by
the plugin's approval transport, and (observe-only) prompts open in other Hermes chats.

Each item carries the OWNER card's action name + payload, plus that owner card's scoped token. The inbox
card POSTs straight to /k/<owner_cid>/act/<action> with it, exactly as the owner card's own buttons do.
So the inbox can press only the buttons of cards that are waiting right now, and nothing else.

'low_risk' must be true only for actions that don't send/buy/deploy/ban/delete or touch the vault: only
those may be batched by "Allow all", which is off until the user turns it on in the card's settings.
"""
import json, zlib
import hub

KINDS = ["inbox"]
TIER = "core"
TITLE = "Needs you"
BLURB = "Everything waiting on your OK, from every card, in one stack."
CID = "inbox"
ICON = "✋"
SETTINGS = [
    {"id": "allow_all", "label": "Offer “Allow all” for low-risk items", "type": "toggle", "default": False, "group": "Inbox"},
    {"id": "order", "label": "Order", "type": "select", "default": "newest", "group": "Inbox",
     "options": [["newest", "Newest first"], ["oldest", "Oldest first"]]},
    {"id": "show_risk", "label": "Show risk badges", "type": "toggle", "default": True, "group": "Inbox"},
]


async def state(cid, m):
    items = await hub.collect_waiting()
    v = zlib.crc32(json.dumps([[it.get(k) for k in ("id", "title", "why", "updated")] + [len(it.get("actions") or [])]
                               for it in items], sort_keys=True, default=str).encode())
    for it in items:      # after hashing: the token is constant per card and never part of the version
        it["tok"] = hub.card_token(it["owner_cid"])
    return {"v": v, "items": items, "n": len(items)}


async def act(cid, action, body):
    # Inbox never performs owner actions itself; the card POSTs straight to the owner's own endpoint.
    if action == "noop":
        return "ok"
    return None


async def http(req, tail):
    from aiohttp import web
    if tail == "open" and req.method == "POST":
        return web.json_response(hub.singleton(CID, "Needs you", "inbox.html"))
    raise web.HTTPNotFound()


async def startup():
    hub.singleton(CID, "Needs you", "inbox.html")
