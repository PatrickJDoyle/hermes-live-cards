"""NEEDS-YOU INBOX: one swipeable stack of everything waiting on the user, across every card.

Core never reads another app's files. Items come from hub.collect_waiting(): every loaded app's own
`waiting()` hook, generic job cards with an open approval or question, Hermes approvals routed here by
the plugin's approval transport, and (observe-only) prompts open in other Hermes chats.

The inbox card never holds another card's token. Its state carries labels only, and a tap goes to the hub as
"press item X, action N" (act `press`): the hub looks the item up again in what is waiting RIGHT NOW and runs that
one action with the payload the owner app declared, so the inbox can press nothing that is not pending, and can
never choose the payload. Anything that reaches the outside world (hub.needs_tap: dial, send, buy, deploy, approve,
confirm a setup change) is refused here whoever asks: the inbox offers "Open card" instead (act `show` puts the
owner card back in the chat) and the tap happens in that card.

'low_risk' must be true only for actions that don't send/buy/deploy/ban/delete or touch the vault: only
those may be batched by "Allow all", which is off until the user turns it on in the card's settings.
"""
import json, zlib
from aiohttp import web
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


def _public(it):
    """What the inbox card may see of an item: text and button labels. No token, no payload."""
    om = hub.meta(it["owner_cid"]) if it.get("owner_cid") != CID else {}
    acts = [{"label": str(a.get("label") or a.get("action"))[:60], "action": a.get("action"), "style": a.get("style") or "",
             "low_risk": bool(a.get("low_risk")), "tap": bool(om) and hub.needs_tap(om, a.get("action"), a.get("payload"))}
            for a in (it.get("actions") or [])]
    return {**{k: it.get(k) for k in ("id", "app", "app_label", "title", "why", "updated", "low_risk", "color", "say")},
            "actions": acts, "can_show": bool(om.get("card"))}


async def state(cid, m):
    items = [_public(it) for it in await hub.collect_waiting()]
    v = zlib.crc32(json.dumps(items, sort_keys=True, default=str).encode())
    return {"v": v, "items": items, "n": len(items)}


async def _pending(body):
    it = next((x for x in await hub.collect_waiting() if x["id"] == str(body.get("item") or "")), None)
    if it is None or it.get("owner_cid") == CID or not hub.meta(it["owner_cid"]):
        raise web.HTTPConflict(text="That is no longer waiting.")
    return it, hub.meta(it["owner_cid"])


async def act(cid, action, body):
    if action == "noop":
        return "ok"
    if action == "show":        # put the owner card back in the chat; the tap that matters happens there
        it, om = await _pending(body)
        if not om.get("card"):
            raise web.HTTPConflict(text="That card can't be shown.")
        card = hub.repost(om["id"]) if om.get("keep") else om["card"]
        hub.spawn(hub.push(str(it.get("title") or "Needs you")[:200], card, cid=om["id"], level="info", force=True))
        return "shown"
    if action == "press":
        it, om = await _pending(body)
        try:
            a = (it.get("actions") or [])[int(body.get("i"))]
        except (TypeError, ValueError, IndexError):
            raise web.HTTPConflict(text="That is no longer waiting.")
        name = str(a.get("action") or "")
        if name != str(body.get("action") or "") or name == "settings" or name in hub.SETUP_ACTS:
            raise web.HTTPConflict(text="That changed. Look again.")
        if name in getattr(hub.APPS.get(om.get("kind")), "ADMIN_ACTIONS", ()):
            raise web.HTTPForbidden(text="forbidden")
        payload = dict(a.get("payload") or {})
        if hub.needs_tap(om, name, payload):
            raise web.HTTPForbidden(text="Open that card and tap it there.")
        return await hub.press(om["id"], name, payload)
    return None


async def http(req, tail):
    if tail == "open" and req.method == "POST":
        return web.json_response(hub.singleton(CID, "Needs you", "inbox.html"))
    raise web.HTTPNotFound()


async def startup():
    hub.singleton(CID, "Needs you", "inbox.html")
