#!/usr/bin/env python3
"""Post-install check for a cardhub install. Stdlib only; uses `node` for a JS syntax check if it is on PATH.

  python3 tests/check_cards.py [--dir ~/.hermes/cardhub] [--expect-plugin hello] [--expect-user NAME]

Opens every card that is switched on through its entry point, checks each rendered card file (private, no admin
key, no leftover placeholders, CSP, scripts parse), then exercises the auth gate, a job-card approval through the
Needs-you inbox, the draft approval flow, card settings, the vault's no-vault fallback, the card store (tiers, a
switch on and off again, takeover never offered), and that every card that isn't set up shows its Set up checklist
instead of failing. It places no call and sends nothing.
It only talks to 127.0.0.1:<port> of the install it is pointed at. Run it as a user who can read that install.
"""
import argparse, base64, hashlib, hmac, json, os, pwd, re, shutil, stat, subprocess, sys, tempfile, urllib.error, urllib.request
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--dir", default=os.path.expanduser(os.environ.get("HERMES_HOME", "~/.hermes") + "/cardhub"))
ap.add_argument("--expect-plugin", default="")
ap.add_argument("--expect-user", default="")
a = ap.parse_args()
D = Path(a.dir)
CFG = json.load(open(D / "config.json"))
U = f"http://127.0.0.1:{CFG['port']}"
ADMIN = CFG["admin_key"]
FAIL = []


def ok(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAIL.append(msg)


def tok(cid):
    return base64.urlsafe_b64encode(hmac.new(CFG["card_secret"].encode(), b"card:" + cid.encode(), hashlib.sha256).digest())[:32].decode()


def call(path, body=None, auth="admin", cid=None, method=None, headers=None):
    h = {"Content-Type": "application/json", **(headers or {})}
    if auth == "admin":
        h["X-Admin-Key"] = ADMIN
    elif auth == "card":
        h.update({"X-Card-Token": tok(cid), "X-Card-Id": cid})
    r = urllib.request.Request(U + path, data=None if body is None else json.dumps(body).encode(), headers=h,
                               method=method or ("POST" if body is not None else "GET"))
    try:
        with urllib.request.urlopen(r, timeout=40) as resp:
            t, code = resp.read().decode(), resp.status
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()
    try:
        return code, json.loads(t)
    except ValueError:
        return code, t


PLACEHOLDERS = re.compile(r"__BASE__|__ID__|__KEY__|__TOK__|<!--GLASS-->|<!--GLASSJS-->")
SCRIPT = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.S | re.I)
mode = lambda p: stat.S_IMODE(os.stat(p).st_mode)


def check_card_file(name, cid, path):
    p = Path(path)
    ok(p.exists(), f"{name}: card file exists ({p.name})")
    if not p.exists():
        return
    html = p.read_text()
    ok(mode(p) == 0o600, f"{name}: card file is private (mode {mode(p):o})")
    ok(ADMIN not in html and CFG["card_secret"] not in html, f"{name}: no admin key or secret in the card")
    ok(tok(cid) in html, f"{name}: carries its own scoped token")
    left = sorted(set(PLACEHOLDERS.findall(html)))
    ok(not left, f"{name}: no unreplaced placeholders" + (f" (found {left})" if left else ""))
    ok(CFG["base"] in html and "Content-Security-Policy" in html, f"{name}: points at the configured base, with a CSP")
    ok(not re.search(r"\son[a-z]+\s*=\s*[\"']", html), f"{name}: no inline event handlers")
    scripts = SCRIPT.findall(html)
    if shutil.which("node"):
        bad = []
        for js in scripts:
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
                f.write(js)
            r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True)
            os.unlink(f.name)
            if r.returncode:
                bad.append(r.stderr.strip()[:200])
        ok(not bad, f"{name}: {len(scripts)} inline scripts pass node --check" + (f": {bad}" if bad else ""))


# ---- health, process owner, file modes
c, h = call("/health", auth=None)
ok(c == 200 and h.get("ok"), f"/health without credentials -> {c} {h}")
apps = set(h.get("apps", [])) if isinstance(h, dict) else set()
for core in ("inbox", "vault", "call", "cards"):
    ok(core in apps, f"core card loaded: {core}")
c, listing = call("/api/cards")
CARDS = {x["name"]: x for x in listing.get("cards", [])} if c == 200 and isinstance(listing, dict) else {}
ok(len(CARDS) >= 14, f"/api/cards lists every card ({len(CARDS)})")
for name, x in sorted(CARDS.items()):
    if x["tier"] != "extra":
        ok(x["enabled"] or x["tier"] == "recommended", f"{x['tier']} card on: {name}" + ("" if x["enabled"] else " (switched off by the user)"))
    missing = [r["label"] for r in x["requires"] if not r["ok"] and not r["optional"]]
    print(f"     {x['tier']:<12}{x['title']:<18}{'off' if not x['enabled'] else 'ready' if not missing else 'needs setup: ' + ', '.join(missing)}")
ok(not any("takeover" in n for n in CARDS), "takeover is never listed in the card store")
ok(not h.get("failed"), f"no app failed to load ({h.get('failed')})")
ok(("takeover" in apps) == bool((CFG.get("apps") or {}).get("takeover")), f"takeover loaded only if enabled (enabled={bool((CFG.get('apps') or {}).get('takeover'))})")
ok(mode(D / "config.json") == 0o600, f"config.json is mode {mode(D / 'config.json'):o}")
ok("widget_key" not in CFG and len(ADMIN) >= 32, "config has an admin key and no legacy shared key")
if a.expect_user:
    owner = pwd.getpwuid(os.stat(D / "config.json").st_uid).pw_name
    ok(owner == a.expect_user, f"install is owned by {owner} (want {a.expect_user})")

# ---- the gate
for path, body in (("/k/today", None), ("/api/new", {"title": "x"}), ("/admin/reload", {}), ("/x/today/open", {}), ("/x/library/file?id=x", None)):
    c, _ = call(path, body, auth=None)
    ok(c == 403, f"{'POST' if body is not None else 'GET'} {path} without credentials -> {c} (want 403)")
c, _ = call("/k/today", auth=None, headers={"X-Card-Token": "x" * 32})
ok(c == 403, f"wrong card token -> {c} (want 403)")
c, _ = call("/admin/reload", {}, headers={"X-Forwarded-For": "100.64.0.1"})
ok(c == 403, f"admin key arriving through a proxy -> {c} (want 403)")

# ---- open every card that is switched on
cards = {}
for app in sorted(n for n, x in CARDS.items() if x["enabled"] and x["open"]):
    c, d = call(f"/x/{app}/open", {})
    ok(c == 200 and isinstance(d, dict) and d.get("card"), f"open {app} -> {c}")
    if c == 200:
        cards[app] = (d.get("id", app), d["card"])
c, d = call("/x/vault/open", {"kind": "login", "origin": "https://example.com", "label": "Example"})
ok(c == 200, f"open vault -> {c}")
if c == 200:
    cards["vault"] = (d["id"], d["card"])
if CARDS.get("draft", {}).get("enabled"):
    c, d = call("/x/draft/new", {"to": "someone@example.com", "subject": "Test", "body": "Hello from the install test"})
    ok(c == 200, f"open draft -> {c}")
    if c == 200:
        cards["draft"] = (d["id"], d["card"])
c, d = call("/x/calls/new", {"to": "+15550100", "name": "Install test", "brief": "Install test: this call is never placed."})
if CARDS.get("calls", {}).get("ready"):
    ok(c == 200, f"open a call card -> {c} (nothing is dialled: Dial is a tap in the card)")
    if c == 200:
        cards["calls"] = (d["id"], d["card"])
else:       # Calls is hidden until it is set up: no card is made, and the store shows one quiet line
    ok(c == 409 and "setup_needed" in str(d), f"Calls is not set up: no call card is made -> {c} (want 409 with what is missing)")
    ok(CARDS.get("calls", {}).get("hidden") is True and "Twilio" in CARDS["calls"].get("line", ""), "the Cards card lists Calls as one quiet line, not as a card that needs setup")
c, d = call("/api/new", {"title": "Install test job"})
ok(c == 200, f"open job (api/new) -> {c}")
if c == 200:
    cards["job"] = (d["id"], d["card"])
if "takeover" in apps:
    c, d = call("/x/takeover/open", {"reason": "install test"})
    ok(c == 200 and d.get("card"), f"open takeover -> {c} ({d.get('error', 'connected') if isinstance(d, dict) else d})")
    if c == 200:
        cards["takeover"] = ("takeover", d["card"])

for name, (cid, path) in cards.items():
    check_card_file(name, cid, path)
    c, d = call(f"/k/{cid}", auth="card", cid=cid)          # exactly how the rendered card polls
    ok(c == 200 and isinstance(d, dict) and d.get("id") == cid, f"{name}: card poll with its own token -> {c}")
    ok(isinstance(d, dict) and {"density", "push", "refresh"} <= {f["id"] for f in (d.get("cfg") or {}).get("schema", [])}, f"{name}: settings schema delivered")
    su = d.get("setup") if isinstance(d, dict) else None
    if su and not su.get("ready"):      # not set up yet: a checklist, never an error and never half a card
        need = [i for i in su["items"] if not i["ok"] and not i["optional"]]
        ok("state" not in d and need and all(i["label"] and i["why"] for i in need),
           f"{name}: not set up -> Set up face ({', '.join(i['label'] for i in need)})")
    elif name != "job":
        ok(isinstance(d, dict) and isinstance(d.get("state"), dict), f"{name}: app state present")

# ---- one card's token opens nothing else
if "job" in cards:
    jid = cards["job"][0]
    c, _ = call("/k/today", auth="card", cid=jid)
    ok(c == 403, f"job card's token on /k/today -> {c} (want 403)")
    c, _ = call("/api/run", {"prompt": "x"}, auth="card", cid=jid)
    ok(c == 403, f"job card's token on /api/run -> {c} (want 403)")
    c, d = call(f"/k/{jid}/act/settings", {"values": {"density": "compact", "takeover": True}, "scope": "card"}, auth="card", cid=jid)
    ok(c == 200 and d["values"]["density"] == "compact" and "takeover" not in d["values"], "settings save through the card's own action; unknown ids dropped")

# ---- the card store: a switch works without a restart; takeover and core cards can't be switched; dialling needs a tap
if "cards" in cards and "update" in CARDS:
    was = CARDS["update"]["enabled"]
    try:
        c, t = call("/k/cards/act/toggle", {"app": "update", "on": not was}, auth="card", cid="cards")
        c2, h2 = call("/health", auth=None)
        ok(c == 200 and ("update" in h2.get("apps", [])) == (not was), f"Cards switch: update {'off' if was else 'on'} at once -> {c} {t}")
    finally:
        call("/k/cards/act/toggle", {"app": "update", "on": was}, auth="card", cid="cards")
    c2, h2 = call("/health", auth=None)
    ok(("update" in h2.get("apps", [])) == was, "Cards switch: and back again")
    for app in ("takeover", "inbox"):
        c, _ = call("/k/cards/act/toggle", {"app": app, "on": True}, auth="card", cid="cards")
        ok(c == 403, f"Cards switch refuses {app} -> {c} (want 403)")
    c, _ = call("/api/cards", {"app": "takeover", "on": True})
    ok(c == 403, f"the admin API refuses to switch takeover too -> {c} (want 403)")
if "calls" in cards:
    c, t = call(f"/k/{cards['calls'][0]}/act/dial", {})
    ok(c == 403, f"Dial with the admin key (no tap) -> {c} (want 403)")
    call(f"/k/{cards['calls'][0]}/act/cancel", {}, auth="card", cid=cards["calls"][0])

# ---- job card approval round-trip through the inbox
if "job" in cards:
    call(f"/api/emit/{jid}", {"type": "approval", "text": "Send the test email?", "payload": "draft text"})
    c, d = call("/k/inbox", auth="card", cid="inbox")
    items = (d.get("state") or {}).get("items", []) if isinstance(d, dict) else []
    mine = [i for i in items if i.get("id") == "generic:" + jid]
    ok(bool(mine), "inbox shows the job card's pending approval")
    c, d = call("/k/today", auth="card", cid="today")
    if "today" in cards:
        ok(any("Install test job" in w.get("label", "") for w in (d.get("state") or {}).get("waiting", [])), "Today 'Waiting on you' lists it")
    if mine:
        ok("tok" not in mine[0] and all("payload" not in a for a in mine[0]["actions"]), "the inbox item carries no token and no payload")
        i_ok = next(n for n, a in enumerate(mine[0]["actions"]) if a.get("tap"))
        c, t = call("/k/inbox/act/press", {"item": mine[0]["id"], "i": i_ok, "action": "approval"}, auth="card", cid="inbox")
        ok(c == 403, f"the inbox cannot approve for you -> {c} (want 403)")
        c, t = call(f"/k/{jid}/act/approval", {"choice": "approve"})
        ok(c == 403, f"nor can the admin key -> {c} (want 403)")
        c, t = call(f"/k/{jid}/act/approval", {"choice": "approve", "payload": "draft text"}, auth="card", cid=jid)
        ok(c == 200, f"approve with a tap in the job card itself -> {c} {t}")
        c, w = call(f"/api/wait/{jid}?since=0&timeout=2")
        ok(any(e["kind"] == "approve" for e in w.get("events", [])), "the waiting agent sees the approve event")
    call(f"/api/emit/{jid}", {"type": "result", "summary": "done"})

# ---- draft: Send is the approval (agent mode), then the agent reports back
if "draft" in cards:
    did = cards["draft"][0]
    c, t = call(f"/k/{did}/act/send", {"body": "Edited body"}, auth="card", cid=did)
    ok(c == 200 and t == "approved", f"draft Send -> {c} {t!r} (agent mode)")
    r = subprocess.run([sys.executable, str(D / "card.py"), "draft", "wait", did, "--timeout", "10"], capture_output=True, text=True)
    ok(r.stdout.startswith("APPROVED ") and "Edited body" in r.stdout, f"card.py draft wait -> {r.stdout.strip()[:120]}{r.stderr.strip()[:120]}")
    c, _ = call(f"/k/{did}/act/mark_sent", {"message_id": "forged"}, auth="card", cid=did)
    ok(c == 403, f"the card itself can't report delivery -> {c} (want 403)")
    subprocess.run([sys.executable, str(D / "card.py"), "draft", "done", did, "--message-id", "test-123"], capture_output=True, text=True)
    c, d = call(f"/k/{did}")
    ok((d.get("state") or {}).get("status") == "sent", f"card.py draft done -> status {(d.get('state') or {}).get('status')}")

# ---- vault: submit without a vault module fails cleanly, never 500
if "vault" in cards:
    vid = cards["vault"][0]
    m = re.search(r'"vtok":\s*"([^"]+)"', Path(cards["vault"][1]).read_text())
    c, body = call(f"/x/vault/submit/{vid}", {"identifier": "me", "password": "pw", "password2": "pw"}, auth="card", cid=vid,
                   headers={"X-Vault-Token": m.group(1) if m else ""})
    ok(isinstance(body, dict) and "ok" in body, f"vault submit answers cleanly: {c} {body}")

# ---- an extra app dir (plugin hooks)
if a.expect_plugin:
    ok(a.expect_plugin in apps, f"app '{a.expect_plugin}' loaded from app_dirs")
    c, d = call("/k/today")
    ok(a.expect_plugin in CARDS, "and it is listed in the card store")
    ok(any(s.get("id") == a.expect_plugin for s in (d.get("state") or {}).get("sections", [])), "its today_sections() shows on Today")

print()
print(f"{'ALL CHECKS PASSED' if not FAIL else str(len(FAIL)) + ' CHECK(S) FAILED'} ({len(cards)} cards opened)")
sys.exit(1 if FAIL else 0)
