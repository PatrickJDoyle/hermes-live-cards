"""Universal draft card: any email/reply Hermes drafts becomes one editable, approval-gated card.
Nothing is sent until the user taps Send; Discard drops it.

One card per draft (not a singleton board): created via POST /x/draft/new (admin), driven by `card.py draft`
or the plugin's card_draft tool. State lives entirely in the card's own meta; pruned after 14 days idle.

meta fields: to, cc, subject, body, thread_id, attachments([{name, path}]),
  status (draft|sending|approved|sent|discarded), message_id, note.

Who actually sends (config "draft"):
  - default ("agent" mode): tapping Send is the approval. The card goes to status "approved" and the waiting
    agent gets the final edited fields INCLUDING the attachment paths, sends it with whatever mail tool it has,
    then reports back (mark_sent / mark_failed: admin-only actions, a card can't claim its own delivery).
  - "send_command": any command that reads {to, cc, subject, body, thread_id, attachments} as JSON on stdin and
    prints {"ok": true, "message_id": "..."} or {"ok": false, "error": "..."}. The hub runs it on Send.
"""
import asyncio
import json
import os
import shlex
from aiohttp import web
import hub

KINDS = ["draft"]
TIER = "recommended"
TITLE = "Draft"
BLURB = "Every email or reply as an editable draft. Send is the approval."
OPEN = False
ICON = "✉️"
ADMIN_ACTIONS = ("mark_sent", "mark_failed")
TAP_ONLY = ("send",)       # Send is the approval: only a tap in this draft's own card, never the agent, a script or the inbox
PUBLIC = ("to", "cc", "subject", "body", "thread_id", "status", "message_id", "note")
SEND_CMD = (hub.CFG.get("draft") or {}).get("send_command")
SETTINGS = [
    {"id": "confirm_send", "label": "Ask twice before sending", "type": "toggle", "default": False, "group": "Drafts"},
    {"id": "show_cc", "label": "Show the Cc field", "type": "toggle", "default": True, "group": "Drafts"},
    {"id": "editor", "label": "Message box", "type": "select", "default": "normal", "options": [["normal", "Normal"], ["tall", "Tall"]], "group": "Drafts"},
    {"id": "signature", "label": "Signature added to new drafts", "type": "text", "default": "", "max_len": 200, "placeholder": "e.g. Thanks, Sam", "group": "Drafts"},
]


async def _send_with_command(fields):
    args = SEND_CMD if isinstance(SEND_CMD, list) else shlex.split(str(SEND_CMD))
    args = [str(hub.xpath(a)) if a.startswith(("~", "$")) else a for a in args]
    p = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(p.communicate(json.dumps(fields).encode()), 120)
    except asyncio.TimeoutError:
        p.kill(); return {"ok": False, "error": "send command timed out; check your Sent folder before retrying"}
    try:
        r = json.loads(out.decode().strip().splitlines()[-1])
    except Exception:
        return {"ok": False, "error": (err or out).decode(errors="ignore")[-200:] or f"send command exited {p.returncode}"}
    return r if isinstance(r, dict) else {"ok": False, "error": "send command printed no JSON object"}


def _fields(m):
    return {"to": m.get("to") or "", "cc": m.get("cc") or "", "subject": m.get("subject") or "", "body": m.get("body") or "",
            "thread_id": m.get("thread_id"), "attachments": [a.get("path") or a.get("name") for a in (m.get("attachments") or [])]}


async def state(cid, m):
    return {"v": m.get("v"), **{k: m.get(k) for k in PUBLIC},
            "attachments": [{"name": a.get("name")} for a in (m.get("attachments") or [])]}   # names only, never paths


async def act(cid, action, body):
    m = hub.meta(cid)
    if not m:
        raise web.HTTPNotFound(text="no such draft")

    if action == "save":
        if m.get("status") != "draft":
            raise web.HTTPConflict(text="not editable")
        kw = {k: str(body[k])[:8000 if k == "body" else 500] for k in ("to", "cc", "subject", "body") if body.get(k) is not None}
        if any(m.get(k) != v for k, v in kw.items()):
            hub.upd(cid, **kw)
        return "ok"

    if action == "discard":
        if m.get("status") != "draft":
            raise web.HTTPConflict(text="already " + str(m.get("status", "")))
        hub.upd(cid, status="discarded", note="Discarded", phase="done")
        hub.emit(cid, "reject", "Discarded")
        return "discarded"

    if action == "send":
        if m.get("status") != "draft":
            raise web.HTTPConflict(text="already " + str(m.get("status", "")))
        g = lambda k: str(body.get(k) if body.get(k) is not None else (m.get(k) or ""))
        to, cc, subject, text = g("to")[:500], g("cc")[:500], g("subject")[:500], g("body")[:8000].strip()
        if not text:
            return "empty draft"
        if body.get("dry_run"):
            hub.upd(cid, to=to, cc=cc, subject=subject, body=text, status="sent", note="DRY RUN: nothing actually sent", message_id=None, phase="done")
            return "dry_run ok"
        if not m.get("thread_id") and not to:
            hub.upd(cid, note="No recipient: add a To address.")
            return "no recipient"
        m = hub.upd(cid, to=to, cc=cc, subject=subject, body=text, status="sending")
        fields = _fields(m)
        if not SEND_CMD:
            # agent mode: the tap is the approval; the waiting agent sends it and reports back
            hub.upd(cid, status="approved", note="Approved. Hermes is sending it.")
            hub.emit(cid, "approve", "Send approved", payload=fields)
            return "approved"
        r = await _send_with_command(fields)
        if not r.get("ok"):
            err = str(r.get("error") or "send failed")
            hub.upd(cid, status="draft", note=f"Send failed: {err[:200]}")
            return f"error: {err}"
        mid = r.get("message_id")
        hub.upd(cid, status="sent", note="Sent ✓", message_id=mid, phase="done")
        hub.spawn(hub.push(f"Draft: email to {to or 'the thread'} sent.", kind="draft", cid=cid, marker="Draft:"))
        return f"sent {mid or ''}".strip()

    if action == "mark_sent":      # agent mode (admin only): the agent reports the result of an approved send
        if m.get("status") != "approved":
            raise web.HTTPConflict(text="not approved")
        hub.upd(cid, status="sent", note="Sent ✓", message_id=str(body.get("message_id") or "")[:200] or None, phase="done")
        return "ok"
    if action == "mark_failed":
        if m.get("status") != "approved":
            raise web.HTTPConflict(text="not approved")
        hub.upd(cid, status="draft", note=f"Send failed: {str(body.get('error') or 'unknown error')[:200]}")
        return "ok"
    return None


def waiting():
    """Drafts still waiting for Send show up in the Needs-you inbox, with the text you would be sending."""
    out = []
    for m in hub.all_metas():
        if m.get("kind") != "draft" or m.get("status") != "draft":
            continue
        who = m.get("to") or "the thread"
        out.append({"id": "draft:" + m["id"], "app": "draft", "app_label": "Draft", "owner_cid": m["id"],
                    "title": f"{m.get('subject') or 'Email'} → {who}"[:140], "why": (m.get("body") or "")[:600],
                    "updated": m.get("created", 0), "low_risk": False,
                    "actions": [{"label": "Discard", "action": "discard", "payload": {}, "style": "ghost"},
                                {"label": "Send", "action": "send", "payload": {}, "style": "green"}]})
    return out


async def h_new(req):
    """POST /x/draft/new {to,cc,subject,body,thread_id,attachments} -> {id, card}. Admin only."""
    u = await req.json()
    body = str(u.get("body") or "")[:8000]
    sig = str(hub.settings_for("draft").get("signature") or "").strip()
    if sig and sig not in body:
        body = body.rstrip() + "\n\n" + sig
    atts = []
    for a in (u.get("attachments") or [])[:20]:
        p = str(a.get("path") if isinstance(a, dict) else a)[:500]
        atts.append({"name": os.path.basename(p) or p, "path": p})
    cid, card = hub.new_card(
        "draft", "Reply" if u.get("thread_id") else "New email", template="draft.html",
        to=str(u.get("to") or "")[:500], cc=str(u.get("cc") or "")[:500],
        subject=str(u.get("subject") or "")[:500], body=body,
        thread_id=u.get("thread_id") or None, attachments=atts, status="draft", message_id=None, note=None)
    return web.json_response({"id": cid, "card": card})


async def http(req, tail):
    if tail == "new" and req.method == "POST":
        return await h_new(req)
    raise web.HTTPNotFound()


async def startup():
    # Only at a real service start (never on a hot reload, which could hit a send that is in flight):
    # a restart mid-send leaves status "sending" with no proof either way. Surface it, don't resend.
    if not hub.BOOT:
        return
    for m in hub.all_metas():
        if m.get("kind") == "draft" and m.get("status") == "sending":
            hub.upd(m["id"], status="draft", note="Interrupted mid-send by a service restart. Check your Sent folder before retrying.")
