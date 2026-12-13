"""Vault card: one-shot, tailnet-only form inside the chat that saves a login / API token / payment card
into the Hermes vault, so the secret never passes through the chat transcript.

Flow: agent opens one (POST /x/vault/open, admin) -> fresh card (cid vault_<hex>) carrying its own scoped
card token plus a single-use form token, TTL 30 min -> the user types in the card -> POST
/x/vault/submit/<cid> (card token + X-Vault-Token) -> vault_io.py via STDIN, run with the Hermes agent's own
python -> card shows "Saved", form token burned, card file rewritten without it.
If this Hermes install has no vault module, the save fails cleanly and the card says so.
Secrets are never logged, never written to events/meta, never in argv.
"""
import asyncio, json, os, secrets, sys, time
from aiohttp import web
import hub

KINDS = ["vault"]
ICON = "🔒"
CARD_HTTP = ("submit/",)
TTL = 1800
PY = hub.CFG.get("hermes_python") or sys.executable
VAULT_IO = str(hub.H / "vault_io.py")
AGENT_DIR = hub.CFG.get("hermes_agent_dir") or ""
_LOCK = asyncio.Lock()
SETTINGS = []   # nothing about a vault form is adjustable from the card; it still gets the shared defaults


def _expired(m):
    return m.get("phase") == "waiting" and time.time() > m.get("expires", 0)


def _burn(cid, phase, **kw):
    m = hub.upd(cid, phase=phase, token=None, ended=time.time(), **kw)
    hub.write_card(cid, "vault.html")      # rewritten without the form token: nothing reusable stays on disk
    return m


async def vault_io(cmd, payload=None, timeout=30):
    """Run vault_io.py under Hermes' python. Returns its JSON; any failure -> {"ok": False, "error"}."""
    try:
        p = await asyncio.create_subprocess_exec(PY, VAULT_IO, cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.DEVNULL,
                                                 env={**os.environ, "HERMES_AGENT_DIR": str(hub.xpath(AGENT_DIR)) if AGENT_DIR else ""})
        out, _ = await asyncio.wait_for(p.communicate(json.dumps(payload or {}).encode()), timeout)
        r = json.loads(out.decode().strip().splitlines()[-1])
        return r if isinstance(r, dict) else {"ok": False, "error": "The vault didn't answer."}
    except Exception:
        return {"ok": False, "error": "The vault didn't accept it. Nothing was saved."}


async def state(cid, m):
    if _expired(m):
        m = _burn(cid, "expired")
    return {"v": m.get("v"), "phase": m.get("phase"), "kind": m.get("vkind"), "origin": m.get("origin"),
            "label": m.get("label"), "handle": m.get("handle"), "saved_label": m.get("saved_label"),
            "identifier": m.get("identifier"), "expires": m.get("expires"), "error": m.get("verror")}


async def act(cid, action, body):
    if action == "cancel":
        if hub.meta(cid).get("phase") == "waiting":
            _burn(cid, "cancelled")
        return "cancelled"
    raise web.HTTPBadRequest(text="unknown action")


async def _open(req):
    b = await req.json() if req.can_read_body else {}
    kind = b.get("kind") or "login"
    if kind not in ("login", "secret", "payment"):
        raise web.HTTPBadRequest(text="kind must be login|secret|payment")
    origin = str(b.get("origin") or "").strip()[:300]
    if kind != "payment" and not origin.startswith(("https://", "http://")):
        raise web.HTTPBadRequest(text="origin (https://...) required for login/secret")
    cid = f"vault_{secrets.token_hex(6)}"
    tok = secrets.token_urlsafe(24)
    hub.save_meta(cid, {"id": cid, "kind": "vault", "title": "Save to vault", "phase": "waiting", "created": time.time(),
                        "template": "vault.html", "expires": time.time() + TTL, "token": tok, "vkind": kind, "origin": origin,
                        "label": str(b.get("label") or origin or "Card")[:80]})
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
    if kind in ("login", "secret"):
        if not f.get("password") or f.get("password") != f.get("password2"):
            return web.json_response({"ok": False, "error": "The two entries don't match."})
        payload = {"kind": kind, "origin": m["origin"], "label": m["label"],
                   "identifier": str(f.get("identifier") or "").strip()[:200], "password": f["password"]}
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
