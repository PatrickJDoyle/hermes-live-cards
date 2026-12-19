"""Vault card: one-shot, tailnet-only form inside the chat that saves a website login or a payment card into the
Hermes vault, so the secret never passes through the chat transcript. Write-only: nothing here reads a secret back.

Flow: agent opens one (POST /x/vault/open, admin) -> fresh card (cid vault_<hex>) carrying its own scoped
card token plus a single-use form token, TTL 30 min -> the user types in the card -> POST
/x/vault/submit/<cid> (card token + X-Vault-Token) -> vault_io.py via STDIN, run with the Hermes agent's own
python -> card shows "Saved", form token burned, card file rewritten without it.
If this Hermes install has no vault module, the save fails cleanly and the card says so.
Kinds: login (username + password, typed twice), payment (a card). API tokens and private links that a card needs
are not saved here: they are the live-cards plugin's own Hermes settings (hermes plugins config live-cards), which the
plugin reads with get_secret and hands to this service.
Saving goes through Hermes' own vault module (agent.vault_store.VaultStore.add_item), run with Hermes' python. That
class is not on Hermes' public plugin API list yet; there is no public "save to vault" route for a plugin.
Secrets are never logged, never written to events/meta, never in argv.
"""
import asyncio, json, secrets, time
from aiohttp import web
import hub

KINDS = ["vault"]
ICON = "🔒"
CARD_HTTP = ("submit/",)
TTL = 1800
TIER = "core"
TITLE = "Vault"
BLURB = "Type a password or payment card into a one-shot form. It never passes through the chat."
OPEN = False
_LOCK = asyncio.Lock()
SETTINGS = []   # nothing about a vault form is adjustable from the card; it still gets the shared defaults


def _expired(m):
    return m.get("phase") == "waiting" and time.time() > m.get("expires", 0)


def _burn(cid, phase, **kw):
    m = hub.upd(cid, phase=phase, token=None, ended=time.time(), **kw)
    hub.write_card(cid, "vault.html")      # rewritten without the form token: nothing reusable stays on disk
    return m


vault_io = hub.vault_io      # the one runner of vault_io.py lives in the hub (save and the metadata list only)


async def state(cid, m):
    if _expired(m):
        m = _burn(cid, "expired")
    return {"v": m.get("v"), "phase": m.get("phase"), "kind": m.get("vkind"), "origin": m.get("origin"),
            "label": m.get("label"), "handle": m.get("handle"), "saved_label": m.get("saved_label"),
            "identifier": m.get("identifier"), "expires": m.get("expires"), "error": m.get("verror"),
            "identifier_label": m.get("id_label") or ""}


async def act(cid, action, body):
    if action == "cancel":
        if hub.meta(cid).get("phase") == "waiting":
            _burn(cid, "cancelled")
        return "cancelled"
    raise web.HTTPBadRequest(text="unknown action")


async def _open(req):
    b = await req.json() if req.can_read_body else {}
    kind = b.get("kind") or "login"
    if kind == "secret":
        raise web.HTTPBadRequest(text="API tokens and private links aren't saved in a vault card any more: the user enters them in "
                                      "Hermes' plugin settings (hermes plugins config live-cards). See card_setup status.")
    if kind not in ("login", "payment"):
        raise web.HTTPBadRequest(text="kind must be login|payment")
    origin = str(b.get("origin") or "").strip()[:300]
    if kind != "payment" and not origin.startswith(("https://", "http://")):
        raise web.HTTPBadRequest(text="origin (https://...) required for a login")
    cid = f"vault_{secrets.token_hex(6)}"
    tok = secrets.token_urlsafe(24)
    hub.save_meta(cid, {"id": cid, "kind": "vault", "title": "Save to vault", "phase": "waiting", "created": time.time(),
                        "template": "vault.html", "expires": time.time() + TTL, "token": tok, "vkind": kind, "origin": origin,
                        "label": str(b.get("label") or origin or "Card")[:80], "id_label": ""})
    path = hub.write_card(cid, "vault.html", extra={"vtok": tok})
    hub.upd(cid, card=path)
    return web.json_response({"id": cid, "card": path, "expires_in": TTL})


async def _submit(req, cid):
    if req.get("cid") != cid and not req.get("admin"):      # a vault card can only submit its own form
        raise web.HTTPForbidden(text="forbidden")
    m = hub.meta(cid)
    if not m or m.get("kind") != "vault":
        raise web.HTTPNotFound()
    if _expired(m):
        m = _burn(cid, "expired")
    if m.get("phase") != "waiting" or not m.get("token"):
        return web.json_response({"ok": False, "error": "This form is closed. Ask Hermes for a fresh one."}, status=410)
    if not secrets.compare_digest(req.headers.get("X-Vault-Token", "").encode(), m["token"].encode()):
        return web.json_response({"ok": False, "error": "Bad form token."}, status=403)
    raw = await req.content.read(8192)
    try:
        f = json.loads(raw or b"{}")
    except ValueError:
        return web.json_response({"ok": False, "error": "Bad request."}, status=400)
    kind = m["vkind"]
    if kind == "secret":        # a form opened by an older version: tokens are Hermes plugin settings now
        return web.json_response({"ok": False, "error": "Tokens aren't saved here any more. Ask Hermes how to set it up."}, status=410)
    if kind == "login":
        # a login is typed, so it is typed twice
        if not f.get("password") or not isinstance(f["password"], str):
            return web.json_response({"ok": False, "error": "Nothing was entered."})
        if f.get("password") != f.get("password2"):
            return web.json_response({"ok": False, "error": "The two entries don't match."})
        ident = str(f.get("identifier") or "").strip()[:200]
        payload = {"kind": "login", "origin": hub.norm_origin(m["origin"]), "label": m["label"], "identifier": ident, "password": f["password"]}
        if not payload["origin"]:
            return web.json_response({"ok": False, "error": "That site address isn't valid."})
    else:
        payload = {"kind": "payment", "label": str(f.get("nick") or "Card")[:40], **{k: str(f.get(k, ""))[:40] for k in ("name", "num", "mm", "yy", "cvc", "pc")}}
    async with _LOCK:
        m = hub.meta(cid)
        if m.get("phase") != "waiting":
            return web.json_response({"ok": False, "error": "Already used."}, status=410)
        try:
            r = await vault_io("save", payload)
        finally:
            payload = f = raw = None  # drop references to the secret
        if not r.get("ok") or not r.get("handle"):
            hub.upd(cid, verror=r.get("error"))
            return web.json_response({"ok": False, "error": r.get("error") or "Not saved."})
        _burn(cid, "saved", handle=r["handle"], saved_label=r.get("label"), identifier=r.get("identifier"), verror=None)
        hub.emit(cid, "action", "Saved to vault", action="saved")
        hub.log("vault saved", cid, r["handle"])
        hub.vault_changed()      # cards waiting on this secret see it on their next poll
    return web.json_response({"ok": True, "label": r.get("label"), "identifier": r.get("identifier")})


def waiting():
    """Plugin hook: open vault forms show up in the Needs-you inbox (Cancel only; the secret is never typed there)."""
    out = []
    for m in hub.all_metas():
        if m.get("kind") != "vault" or m.get("phase") != "waiting" or _expired(m):
            continue
        out.append({"id": "vault:" + m["id"], "app": "vault", "app_label": "Vault", "owner_cid": m["id"],
                    "title": m.get("label") or m.get("origin") or "Save to vault",
                    "why": "Waiting for you to type the secret in its own card. Never filled from here.",
                    "updated": m.get("created", 0), "low_risk": False,
                    "actions": [{"label": "Cancel", "action": "cancel", "payload": {}, "style": "ghost"}]})
    return out


async def http(req, tail):
    if tail == "open" and req.method == "POST":
        return await _open(req)
    if tail.startswith("submit/") and req.method == "POST":
        return await _submit(req, tail.split("/", 1)[1])
    raise web.HTTPNotFound()


async def startup():
    for m in hub.all_metas():
        if m.get("kind") == "vault" and _expired(m):
            try:
                _burn(m["id"], "expired")
            except Exception:
                pass
