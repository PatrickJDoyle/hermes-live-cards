#!/usr/bin/env python3
"""cardhub: one service behind every live card in Hermes chats.

Core: card store (cards/<id>/{meta.json,events.jsonl}, cached in memory), delta polling, scoped auth,
the /v1/runs bridge (job cards with steps, Stop, steer, approval, clarify), per-card settings, push
policy, and the app loader. Apps (apps/*.py, plus extra `app_dirs` from config) add a card kind each.

Every app has a tier (core: always on; recommended: on at install; extra: off until switched on in the
Cards card) and may declare REQUIRES: what it needs before it can work. A card whose requirements are
missing gets a "Set up" face from the shared runtime instead of an error.

Auth (every route except GET /health and OPTIONS):
  card token  X-Card-Token = HMAC(card_secret, card id). Baked into that one card's HTML. It only
              opens /k/<that id>, /k/<that id>/act/* and the /x/<app>/ paths the owning app lists in
              CARD_HTTP. It can never start runs, create cards, reload apps or read another card.
  admin key   X-Admin-Key, for local scripts and the Hermes plugin only. Never written into HTML, and
              refused on any request that arrived through a proxy (tailscale serve), so it is
              loopback-only in practice.

Listens on 127.0.0.1:<port> only; phones reach it over the tailnet via `tailscale serve`.
"""
import asyncio, base64, hashlib, hmac, importlib, importlib.util, inspect, json, os, pkgutil, re, secrets, shutil
import sqlite3, sys, time, uuid
from pathlib import Path
from aiohttp import web, ClientSession, ClientTimeout

VERSION = "1.1.0"
H = Path(__file__).resolve().parent
CFG_PATH = Path(os.environ.get("CARDHUB_CONFIG") or (H / "config.json"))
CFG = json.load(open(CFG_PATH))


def xpath(p):
    """Expand ~ and $VARS in a config path."""
    return Path(os.path.expandvars(os.path.expanduser(str(p))))


HERMES_HOME = xpath(os.environ.get("HERMES_HOME") or CFG.get("hermes_home") or "~/.hermes")
STORE = xpath(os.environ.get("CARDHUB_STATE") or CFG.get("state_dir") or H)
CARDS = STORE / "cards"; OUT = STORE / "out"; TPL = H / "templates"; DATA = STORE / "data"
for d in (CARDS, OUT, DATA):
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
BASE = CFG["base"].rstrip("/")
ADMIN_KEY = CFG.get("admin_key") or ""      # a pre-1.0 "widget_key" is NOT accepted: it was written into every old card
SECRET = str(CFG.get("card_secret") or "").encode()
if len(ADMIN_KEY) < 16 or len(SECRET) < 16:
    raise SystemExit("cardhub: config.json needs admin_key and card_secret (16+ characters each). Re-run install.sh: it generates both.")
API = (CFG.get("api_url") or "http://127.0.0.1:8642").rstrip("/")
API_KEY = CFG.get("api_key") or os.environ.get("API_SERVER_KEY", "")
OWNER = CFG.get("owner_name") or "The user"
HERMES = CFG.get("hermes_bin") or shutil.which("hermes") or "hermes"
AUTH = {"Authorization": f"Bearer {API_KEY}"}
STATE_DB = HERMES_HOME / "state.db"
SERVER_ONLY = {"takeover"}      # switched only in config.json on the server ("apps": {"takeover": true}); never in the Cards card
TIER_ON = {"core": True, "recommended": True, "extra": False}    # what a tier does until the user says otherwise
BOOT = True                     # True until the first startup() pass has run (apps: don't "recover" on a hot reload)
TERMINAL = ("done", "completed", "failed", "cancelled", "interrupted", "expired")
_HTTP = None                    # the one shared ClientSession (see http())


def app_tier(mod):
    """core | recommended | extra. An app that doesn't say (your own, from app_dirs) counts as recommended: on."""
    t = getattr(mod, "TIER", "recommended")
    return t if t in TIER_ON else "recommended"


def app_enabled(name, mod=None):
    """Is this app on? Server-only apps: config.json alone. Core: on (config can still pin one off).
    Everything else: the Cards card's toggle, else config "apps", else the tier's default."""
    cfg = CFG.get("apps") or {}
    if name in SERVER_ONLY:
        return bool(cfg.get(name, False))
    tier = app_tier(mod) if mod is not None else "recommended"
    if tier != "core" and name in _TOGGLES:
        return bool(_TOGGLES[name])
    return bool(cfg.get(name, TIER_ON[tier]))


def conf(app):
    """An app's own options: config.json "<app>": {...}, overlaid by what guided setup saved (data/setup.json)."""
    base = CFG.get(app)
    return {**(base if isinstance(base, dict) else {}), **(_SETUP.get(app) or {})}


def data_dir(app):
    """Per-app private state directory (data/<app>/). Apps never write anywhere else."""
    d = DATA / app; d.mkdir(mode=0o700, parents=True, exist_ok=True); return d


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def http():
    """The shared outbound ClientSession. Created lazily inside the running loop, closed on shutdown."""
    global _HTTP
    if _HTTP is None or _HTTP.closed:
        _HTTP = ClientSession(timeout=ClientTimeout(total=30))
    return _HTTP


async def off_loop(fn, *a):
    """Run blocking work (file scans, SQLite, big reads) in the default thread pool."""
    return await asyncio.get_running_loop().run_in_executor(None, fn, *a)


_TASKS = set()        # strong refs, so background tasks are never garbage-collected mid-flight
_APP_TASKS = {}       # app name -> tasks it spawned (cancelled before a hot reload re-runs startup)


def spawn(coro, app=None):
    t = asyncio.get_running_loop().create_task(coro)
    _TASKS.add(t)
    if app:
        _APP_TASKS.setdefault(app, set()).add(t)

    def _done(t):
        _TASKS.discard(t)
        if app:
            _APP_TASKS.get(app, set()).discard(t)
        if not t.cancelled() and t.exception():
            log("task error", repr(t.exception()))
    t.add_done_callback(_done)
    return t


def write_private(path, text):
    """Atomic write, mode 0600 from the first byte (never a moment where the file is world-readable)."""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------- small stores: card toggles and guided-setup values ----------------
APPS_FILE = DATA / "apps.json"       # {app: bool}: toggles from the Cards card
SETUP_FILE = DATA / "setup.json"     # {app: {id: value}}: non-secret values saved by guided setup
_TOGGLES = {}
_SETUP = {}


def _load_json(path, into):
    try:
        d = json.load(open(path))
        if isinstance(d, dict):
            into.clear(); into.update(d)
    except Exception:
        pass


# ---------------- auth ----------------
ID_RE = re.compile(r"[A-Za-z0-9_\-]{2,80}")


def card_token(cid):
    """Scoped token for one card: HMAC-SHA256(card_secret, "card:<id>"), 32 url-safe chars."""
    return base64.urlsafe_b64encode(hmac.new(SECRET, b"card:" + cid.encode(), hashlib.sha256).digest())[:32].decode()


def _eq(a, b):
    # surrogateescape: a header with stray bytes must compare unequal, not raise
    return secrets.compare_digest(str(a).encode("utf-8", "surrogateescape"), str(b).encode("utf-8", "surrogateescape"))


def _proxied(req):
    """tailscale serve (and any reverse proxy) adds these; a direct loopback caller has none of them."""
    hd = req.headers
    return any(k in hd for k in ("X-Forwarded-For", "X-Forwarded-Host", "Tailscale-User-Login", "Tailscale-User-Name", "Forwarded"))


def is_admin(req):
    k = req.headers.get("X-Admin-Key", "")
    if not k or not _eq(k, ADMIN_KEY):
        return False
    peer = req.remote or ""
    return not _proxied(req) and (peer in ("127.0.0.1", "::1", "") or peer.startswith("127."))


def card_authed(req, cid):
    t = req.headers.get("X-Card-Token", "")
    return bool(t) and bool(cid) and ID_RE.fullmatch(cid) is not None and _eq(t, card_token(cid))


# ---------------- card store (memory-cached; disk is the durable copy) ----------------
_META = {}      # cid -> dict
_EVENTS = {}    # cid -> list
_WAITERS = {}   # cid -> set of futures waiting for the next event/meta change


def _check(cid):
    if not cid or not ID_RE.fullmatch(cid):
        raise web.HTTPBadRequest(text="bad id")


def cdir(cid):
    _check(cid)
    d = CARDS / cid; d.mkdir(mode=0o700, exist_ok=True); return d


def meta(cid):
    """A copy of the card's meta ({} if it doesn't exist). Reading an unknown id never creates anything."""
    _check(cid)
    if cid not in _META:
        p = CARDS / cid / "meta.json"
        if not p.exists():
            return {}
        try:
            _META[cid] = json.load(open(p))
        except Exception as e:
            log("unreadable meta", cid, repr(e)); return {}
    return dict(_META[cid])


def save_meta(cid, m):
    m["v"] = m.get("v", 0) + 1; m["updated"] = time.time()
    write_private(cdir(cid) / "meta.json", json.dumps(m, indent=1))
    _META[cid] = dict(m); _STATE.clear(); _wake(cid)      # other cards (inbox, today) summarise this one


def upd(cid, **kw):
    m = meta(cid); m.update(kw); save_meta(cid, m); return m


def events(cid):
    _check(cid)
    if cid not in _EVENTS:
        p = CARDS / cid / "events.jsonl"
        ev = []
        if p.exists():
            for line in open(p):
                try:
                    ev.append(json.loads(line))
                except ValueError:
                    pass
        _EVENTS[cid] = ev
    return _EVENTS[cid]


def emit(cid, kind, text="", **extra):
    rec = {"t": time.time(), "kind": kind, "text": text, **extra}
    ev = events(cid)
    p = cdir(cid) / "events.jsonl"
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(json.dumps(rec) + "\n")
    ev.append(rec); _wake(cid)
    return rec


def _wake(cid):
    for f in _WAITERS.pop(cid, ()):
        if not f.done():
            f.set_result(None)


async def wait_change(cid, timeout):
    """Sleep until the card gets a new event or meta change (or the timeout). No polling, no file reads."""
    f = asyncio.get_running_loop().create_future()
    _WAITERS.setdefault(cid, set()).add(f)
    try:
        await asyncio.wait_for(f, timeout)
    except asyncio.TimeoutError:
        pass
    finally:
        _WAITERS.get(cid, set()).discard(f)


def all_metas():
    """Every card's meta, from the cache (filled once at startup by load_store())."""
    return [dict(m) for m in _META.values()]


def load_store():
    """Blocking: read every card's meta once. Called off-loop at startup."""
    for d in CARDS.iterdir() if CARDS.exists() else []:
        p = d / "meta.json"
        if d.is_dir() and p.exists() and ID_RE.fullmatch(d.name):
            try:
                _META[d.name] = json.load(open(p))
            except Exception:
                pass


TPL_DIRS = [TPL]   # plus <app_dir>/templates for each configured app dir (see load_apps)
ICONS = {"job": "⚙️", "run": "⚙️", "prompt": "✋"}      # cards with no owning app; apps declare their own ICON


def find_template(template):
    for d in TPL_DIRS:
        if (d / template).exists():
            return d / template
    raise FileNotFoundError(f"template {template} not found in {[str(d) for d in TPL_DIRS]}")


def _origin(url):
    m = re.match(r"(https?://[^/]+)", url)
    return m.group(1) if m else url


def csp():
    """Cards may only talk to this hub. Inline script/style is needed: the page is one file and the host app
    injects its own inline bridge script into it."""
    return ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; "
            f"media-src blob:; connect-src {_origin(BASE)}; frame-src blob: about:; object-src blob:; "
            "base-uri 'none'; form-action 'none'")


def _js(o):
    """JSON safe to inline in a <script> (no way to close the tag or start a comment)."""
    return json.dumps(o).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def write_card(cid, template, out_name=None, extra=None):
    """Render a card file (0600). The only credential in it is this card's own scoped token."""
    m = meta(cid)
    html = find_template(template).read_text()
    kind = m.get("kind") or template.rsplit(".", 1)[0]
    mod = APPS.get(kind)
    mod = mod or off_kind(kind)
    boot = {"base": BASE, "id": cid, "tok": card_token(cid), "kind": kind, "title": m.get("title") or kind.title(),
            "icon": getattr(mod, "ICON", None) or ICONS.get(kind, "◻️"), **(extra or {})}
    head = f'<meta http-equiv="Content-Security-Policy" content="{csp()}">'
    if "<!--GLASS-->" in html:      # shared design layer (templates/_glass.css)
        html = html.replace("<!--GLASS-->", head + "<style>" + (TPL / "_glass.css").read_text() + "</style>", 1)
    else:
        html = html.replace("<head>", "<head>" + head, 1)
    if "<!--GLASSJS-->" in html:    # shared runtime: auth'd fetch, governor, header + settings face
        html = html.replace("<!--GLASSJS-->", "<script>window.__CARD__=" + _js(boot) + ";</script><script>"
                            + (TPL / "_glass.js").read_text() + "</script>", 1)
    # legacy placeholders, for third-party templates: __KEY__ is the scoped card token, never the admin key
    html = html.replace("__BASE__", BASE).replace("__ID__", cid).replace("__KEY__", boot["tok"])
    out = OUT / (out_name or f"{cid}.html")
    write_private(out, html)
    return str(out)


def new_card(kind, title, template="job.html", cid=None, **kw):
    cid = cid or f"{kind}_{uuid.uuid4().hex[:10]}"
    m = {"id": cid, "kind": kind, "title": title, "phase": "running", "created": time.time(), "template": template, **kw}
    save_meta(cid, m)
    m = upd(cid, card=write_card(cid, template))
    return cid, m["card"]


def singleton(kind, title, template):
    """Open (creating once) a keep-forever card whose id is its kind. Returns {"id", "card"}."""
    if not meta(kind):
        new_card(kind, title, template=template, cid=kind, keep=True)
    path = write_card(kind, template)
    if meta(kind).get("card") != path:
        upd(kind, card=path, keep=True)
    return {"id": kind, "card": path}


# ---------------- settings (declared per app, stored per kind with optional per-card override) ----------------
SETTINGS_FILE = DATA / "settings.json"
_SET = {"v": 1, "kinds": {}, "cards": {}}
SWATCHES = ["auto", "#0a84ff", "#30d158", "#ff9f0a", "#ff453a", "#bf5af2", "#5e5ce6", "#64d2ff", "#ff375f"]
MUTE_CHOICES = {"off": 0, "1h": 3600, "8h": 8 * 3600, "24h": 86400, "1w": 7 * 86400}
# Things that must never be changeable from a card, whatever an app declares.
FORBIDDEN_SETTING = re.compile(r"key|token|secret|admin|takeover|password|bind|base|open_reads|api_|app_dirs|hermes_", re.I)
CORE_SETTINGS = [
    {"id": "density", "label": "Density", "type": "select", "group": "Visuals", "default": "comfortable",
     "options": [["comfortable", "Comfortable"], ["compact", "Compact"]]},
    {"id": "accent", "label": "Accent colour", "type": "color", "group": "Visuals", "default": "auto", "options": SWATCHES},
    {"id": "hidden_sections", "label": "Sections", "type": "sections", "group": "Visuals", "default": []},
    {"id": "push", "label": "Push notifications", "type": "select", "group": "Deliverables", "default": "always",
     "options": [["never", "Never"], ["failures", "Failures & approvals"], ["always", "Always"]]},
    {"id": "push_time", "label": "Send me this card daily at", "type": "time", "group": "Deliverables", "default": ""},
    {"id": "mute", "label": "Mute pushes", "type": "select", "group": "Deliverables", "default": "off",
     "options": [["off", "Off"], ["1h", "1 hour"], ["8h", "8 hours"], ["24h", "24 hours"], ["1w", "1 week"]]},
    {"id": "refresh", "label": "Refresh", "type": "select", "group": "Live", "default": "normal",
     "options": [["saver", "Battery saver"], ["normal", "Normal"], ["fast", "Fast"]]},
    {"id": "fold_after", "label": "Fold away after", "type": "select", "group": "Live", "default": "5",
     "options": [["3", "3"], ["5", "5"], ["10", "10"], ["never", "Never"]],
     "hint": "of your messages since this card. Tap a folded card to open it again."},
]
GENERIC_SETTINGS = [   # job / run / prompt cards (no owning app)
    {"id": "max_steps", "label": "Steps shown", "type": "number", "group": "Job", "default": 14, "min": 5, "max": 60, "step": 1},
    {"id": "show_system", "label": "Show system lines", "type": "toggle", "group": "Job", "default": True},
]


def _load_settings():
    try:
        d = json.load(open(SETTINGS_FILE))
        _SET.update({"v": int(d.get("v", 1)), "kinds": d.get("kinds") or {}, "cards": d.get("cards") or {}})
    except Exception:
        pass


def _norm_schema(items, where=""):
    out = []
    for s in items or []:
        if not isinstance(s, dict) or not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", str(s.get("id", ""))):
            log("setting skipped (bad id):", where, s); continue
        if FORBIDDEN_SETTING.search(s["id"]):
            log("setting refused (security settings stay server-side):", where, s["id"]); continue
        if s.get("type") not in ("toggle", "select", "time", "number", "text", "color", "sections"):
            log("setting skipped (bad type):", where, s["id"]); continue
        f = {"id": s["id"], "label": str(s.get("label") or s["id"])[:60], "type": s["type"],
             "group": str(s.get("group") or "This card")[:30], "default": s.get("default")}
        if s["type"] in ("select", "color", "sections"):
            f["options"] = [[str(o[0]), str(o[1])] if isinstance(o, (list, tuple)) else [str(o), str(o)] for o in (s.get("options") or [])]
        for k in ("min", "max", "step", "max_len", "placeholder", "hint"):
            if s.get(k) is not None:
                f[k] = s[k]
        out.append(f)
    return out


def settings_schema(kind, cid=None):
    """Core defaults + the owning app's SETTINGS (or the generic job ones)."""
    mod = APPS.get(kind)
    single = cid is None or cid == kind
    core = []
    for s in CORE_SETTINGS:
        if s["id"] == "hidden_sections":
            secs = getattr(mod, "SECTIONS", None)
            if not secs:
                continue
            s = {**s, "options": secs}
        if s["id"] == "push_time" and not single:
            continue       # a daily push only makes sense for the one-per-install cards
        core.append(s)
    own = getattr(mod, "SETTINGS", None) if mod else GENERIC_SETTINGS
    return _norm_schema(own, kind) + _norm_schema(core, "core")


def _coerce(f, v):
    t = f["type"]
    if t == "toggle":
        return bool(v)
    if t == "select":
        v = str(v)
        return v if v in [o[0] for o in f.get("options", [])] else f.get("default")
    if t == "color":
        v = str(v).lower()
        return v if v == "auto" or re.fullmatch(r"#[0-9a-f]{6}", v) else "auto"
    if t == "time":
        v = str(v)
        return v if v == "" or re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v) else ""
    if t == "number":
        try:
            n = float(v)
        except (TypeError, ValueError):
            return f.get("default")
        n = max(float(f.get("min", -1e9)), min(float(f.get("max", 1e9)), n))
        return int(n) if float(n).is_integer() else n
    if t == "text":
        return str(v)[: int(f.get("max_len", 200))]
    if t == "sections":
        ok = {o[0] for o in f.get("options", [])}
        return [str(x) for x in (v if isinstance(v, list) else []) if str(x) in ok]
    return f.get("default")


def settings_for(kind, cid=None):
    """Effective values: schema defaults < per-kind < this card's own override."""
    vals = {f["id"]: f.get("default") for f in settings_schema(kind, cid)}
    for layer in (_SET["kinds"].get(kind) or {}, (_SET["cards"].get(cid) or {}) if cid else {}):
        for k, v in layer.items():
            if k in vals or k == "mute_until":
                vals[k] = v
    mu = float(vals.get("mute_until") or 0)
    if mu <= time.time():
        vals["mute_until"] = 0; vals["mute"] = "off"
    return vals


def settings_bundle(cid, m):
    kind = m.get("kind")
    return {"v": _SET["v"], "schema": settings_schema(kind, cid), "values": settings_for(kind, cid),
            "own": sorted((_SET["cards"].get(cid) or {}).keys()), "single": cid == kind}


def settings_save(cid, m, body):
    """POST /k/<cid>/act/settings {values:{id:value}, scope:"kind"|"card", reset?:true}. Validated against the schema;
    unknown ids (so anything security-related) are dropped."""
    kind = m.get("kind")
    schema = {f["id"]: f for f in settings_schema(kind, cid)}
    scope = "card" if body.get("scope") == "card" else "kind"
    store = _SET["cards"].setdefault(cid, {}) if scope == "card" else _SET["kinds"].setdefault(kind, {})
    if body.get("reset"):
        store.clear()
    for k, v in (body.get("values") or {}).items():
        if k not in schema:
            continue
        v = _coerce(schema[k], v)
        store[k] = v
        if k == "mute":
            store["mute_until"] = time.time() + MUTE_CHOICES[v] if MUTE_CHOICES.get(v) else 0
    if scope == "card" and not store:
        _SET["cards"].pop(cid, None)
    _SET["v"] += 1
    write_private(SETTINGS_FILE, json.dumps(_SET, indent=1))
    _STATE.clear()
    for c in list(_WAITERS):
        _wake(c)
    return settings_bundle(cid, m)


# ---------------- delivery: push policy, phone pushes, no-turn cards via the plugin ----------------
OUTBOX = []            # cards for the Hermes plugin to post with ctx.post_card (no model turn, no push session)
_OUT_SEQ = 0
PLUGIN_SEEN = 0.0      # last time the plugin polled /api/outbox
FENCE = {"browser": False}   # True while the user holds the agent's browser (plugin blocks browser tools)
NOTICES = {}           # prompts waiting in other Hermes chats that we can show but not answer


def push_allowed(kind, cid=None, level="info"):
    """Deliverable settings, enforced here for every push the hub sends. level: info | failure | action."""
    if CFG.get("push") is False:
        return False
    s = settings_for(kind, cid) if kind else {}
    if float(s.get("mute_until") or 0) > time.time():
        return False
    mode = s.get("push", "always")
    if mode == "never":
        return False
    if mode == "failures" and level == "info":
        return False
    return True


async def push(text, card=None, *, kind=None, cid=None, level="info", marker=None):
    """Tell the user something outside a turn. Never await this inside a request handler: spawn() it.

    failure / action -> a real phone push (`hermes send -t push`), because the user has to notice.
    info             -> the Hermes plugin posts the card straight into the chat with ctx.post_card (no model
                        turn, no throwaway push session); falls back to a push if the plugin isn't connected.
    """
    if kind is None and cid:
        kind = meta(cid).get("kind")
    if not push_allowed(kind, cid, level):
        log("push held by settings:", kind or "-", level, text[:60]); return False
    if level == "info" and card and time.time() - PLUGIN_SEEN < 40:
        global _OUT_SEQ
        _OUT_SEQ += 1
        OUTBOX.append({"i": _OUT_SEQ, "text": text[:1900], "card": card, "cid": cid, "kind": kind, "marker": marker, "t": time.time()})
        del OUTBOX[:-50]
        _wake("__outbox__"); return True
    return await phone_push(text, card, marker)


async def phone_push(text, card=None, marker=None):
    body = text + (f"\n\n::preview{{file=\"{card}\"}}" if card else "")
    try:
        p = await asyncio.create_subprocess_exec(HERMES, "send", "-t", "push", body, cwd=str(Path.home()),
                                                 stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.STDOUT)
        out, _ = await asyncio.wait_for(p.communicate(), 90)
        ok = b"Sent to push" in out
        log("push", "ok" if ok else out[-200:])
        if marker:
            spawn(cleanup_push_sessions(marker))
        return ok
    except Exception as e:
        log("push error", repr(e)); return False


def set_fence(name, on):
    if FENCE.get(name) != bool(on):
        FENCE[name] = bool(on); _wake("__outbox__")


async def scheduled_pushes():
    """Daily "send me this card at HH:MM" for the one-per-install cards. Honours push policy and mute."""
    sent = {}
    while True:
        await asyncio.sleep(20)
        try:
            now = time.localtime()
            hm, day = time.strftime("%H:%M", now), time.strftime("%Y-%m-%d", now)
            for m in all_metas():
                cid, kind = m.get("id"), m.get("kind")
                if cid != kind or not m.get("keep"):
                    continue
                s = settings_for(kind, cid)
                if not s.get("push_time") or s["push_time"] != hm or sent.get(cid) == day:
                    continue
                sent[cid] = day
                if s.get("push") != "never":      # a card you asked for daily is not a "failure": only Never/mute stop it
                    tpl = m.get("template") or f"{kind}.html"
                    spawn(push(f"{m.get('title') or kind.title()}: your daily card", write_card(cid, tpl), kind=kind, cid=cid,
                               level="action", marker=f"{m.get('title') or kind.title()}: your daily card"))
        except Exception as e:
            log("scheduled push error", repr(e))


# ---------------- fold away: cards the chat has moved on from stop costing anything ----------------
# A card is one-and-done: a few messages later nobody scrolls back to it. Every 15s we read Hermes' state.db
# (read-only, only the rows added since last time) and count the user's messages after each card was posted.
# The card's poll then says "retired", and the card folds to its header and makes zero requests.
FOLD_FILE = DATA / "fold.json"
FOLD = {"last_id": None, "cards": {}}      # cards: cid -> {"s": session id, "m": message id of the post, "n": user messages since}
FOLD_EVERY = float(CFG.get("fold_interval") or 15)
FINISHED = {"done", "ended", "completed", "saved", "cancelled", "sent", "discarded", "gaveup", "failed", "stopped", "expired"}
_CARD_REF = re.compile(re.escape(str(OUT)) + r"/([A-Za-z0-9_\-]{2,80})\.html")


def _fold_scan():
    """Blocking (worker thread). Incremental: reads only messages with id > last_id, never the whole table."""
    if not STATE_DB.exists():
        return False
    db = sqlite3.connect(f"file:{STATE_DB}?mode=ro", uri=True, timeout=2)
    try:
        if FOLD["last_id"] is None:      # first run: start near the end
            top = db.execute("select max(id) from messages").fetchone()[0] or 0
            FOLD["last_id"] = max(0, int(top) - 400)
        changed = False
        while True:
            rows = db.execute("select id, session_id, role, content from messages where id > ? order by id limit 2000", (FOLD["last_id"],)).fetchall()
            for mid, sid, role, content in rows:
                FOLD["last_id"] = mid
                if role == "assistant" and isinstance(content, str) and str(OUT) in content:
                    for cid in set(_CARD_REF.findall(content)):
                        FOLD["cards"][cid] = {"s": sid, "m": mid, "n": 0}; changed = True     # the latest post wins
                elif role == "user":
                    for c in FOLD["cards"].values():
                        if c["s"] == sid and c["m"] < mid:
                            c["n"] += 1; changed = True
            if len(rows) < 2000:
                break
        return changed or bool(rows)
    finally:
        db.close()


def _fold_load():
    try:
        d = json.load(open(FOLD_FILE))
        FOLD.update(last_id=d.get("last_id"), cards=d.get("cards") or {})
    except Exception:
        pass


async def fold_loop():
    _fold_load()
    while True:
        try:
            if await off_loop(_fold_scan):
                for cid in [c for c in FOLD["cards"] if c not in _META]:
                    FOLD["cards"].pop(cid, None)        # pruned cards
                write_private(FOLD_FILE, json.dumps(FOLD))
        except Exception as e:
            log("fold scan error", repr(e))
        await asyncio.sleep(FOLD_EVERY)


def fold_state(cid, m, st=None):
    """(retired, msgs_after). A card never posted in a tracked chat has no count: only the battery governor applies."""
    c = FOLD["cards"].get(cid)
    if not c:
        return False, None
    n = int(c["n"])
    marks = {str(x).lower() for x in (m.get("phase"), m.get("status"), (st or {}).get("phase"), (st or {}).get("status")) if x}
    if marks & FINISHED:
        return n >= 1, n
    after = settings_for(m.get("kind"), cid).get("fold_after", "5")
    return (after != "never" and n >= int(after)), n


# ---------------- session cleanup ----------------
async def delete_sessions(ids):
    for i in ids:
        try:
            async with http().delete(f"{API}/api/sessions/{i}", headers=AUTH):
                pass
        except Exception:
            pass


def _state_db_rows(sql, args):
    """Read Hermes' state.db strictly read-only (blocking: call via off_loop). Missing db or schema drift -> []."""
    if not STATE_DB.exists():
        return []
    try:
        db = sqlite3.connect(f"file:{STATE_DB}?mode=ro", uri=True, timeout=2)
        try:
            return [r[0] for r in db.execute(sql, args)]
        finally:
            db.close()
    except Exception as e:
        log("state.db read failed", repr(e)); return []


async def cleanup_run_sessions(run_id, delay=20):
    """A run's session id == run_id. Also removes subagent children of it."""
    try:
        await asyncio.sleep(delay)
        kids = await off_loop(_state_db_rows, "select id from sessions where parent_session_id=?", (run_id,))
        await delete_sessions(kids + [run_id])
        log("cleanup run", run_id, "children", len(kids))
    except Exception as e:
        log("cleanup run error", repr(e))


async def cleanup_push_sessions(marker, keep_last=1):
    """Delete push_delivery sessions whose text contains marker, keeping the newest keep_last."""
    try:
        await asyncio.sleep(30)
        ids = await off_loop(_state_db_rows,
                             "select distinct s.id from sessions s join messages m on m.session_id=s.id "
                             "where s.source='push' and m.content like ? order by s.started_at", (f"%{marker}%",))
        if len(ids) > keep_last:
            await delete_sessions(ids[:-keep_last] if keep_last else ids)
    except Exception as e:
        log("cleanup push error", repr(e))


# ---------------- /v1/runs bridge ----------------
RUN_END = ("completed", "failed", "cancelled", "interrupted")


async def api_call(method, path, body=None, headers=None, timeout=30):
    async with http().request(method, API + path, json=body, headers={**AUTH, **(headers or {})},
                              timeout=ClientTimeout(total=timeout)) as r:
        try:
            d = await r.json(content_type=None)
        except Exception:
            d = {"text": (await r.text())[:300]}
        return r.status, d if isinstance(d, dict) else {"data": d}


async def api_post(path, body):
    return await api_call("POST", path, body)


async def start_run(prompt, on_event, on_done, idem=None):
    """Start a Hermes run; stream its events to on_event(ev) and call on_done(status, output). Returns run_id."""
    st, r = await api_call("POST", "/v1/runs", {"input": prompt}, headers={"Idempotency-Key": idem or uuid.uuid4().hex})
    if st >= 300 or not r.get("run_id"):
        raise RuntimeError(f"run start failed {st}: {str(r)[:200]}")
    rid = r["run_id"]
    spawn(follow_run(rid, on_event, on_done))
    return rid


async def _sse(rid):
    """Yield the run's events. Lines are split from raw chunks, so one huge line (a 300 KB run.completed
    payload) can't trip aiohttp's 64 KB readline limit."""
    async with http().get(f"{API}/v1/runs/{rid}/events", headers=AUTH,
                          timeout=ClientTimeout(total=None, sock_connect=15, sock_read=None)) as r:
        if r.status >= 300:
            raise RuntimeError(f"events {r.status}")
        buf = bytearray()
        async for chunk in r.content.iter_any():
            buf += chunk
            while True:
                i = buf.find(b"\n")
                if i < 0:
                    break
                line = bytes(buf[:i]).decode(errors="ignore").strip(); del buf[:i + 1]
                if line.startswith("data:"):
                    try:
                        ev = json.loads(line[5:].strip())
                    except ValueError:
                        continue
                    if isinstance(ev, dict):
                        yield ev


async def follow_run(rid, on_event, on_done):
    """Consume a run until it really ends. A dropped stream is re-attached (the run keeps going server-side)."""
    status, out, tries = None, "", 0
    try:
        while status is None and tries < 40:
            tries += 1
            try:
                async for ev in _sse(rid):
                    name = ev.get("event", "")
                    if name == "message.delta":
                        out += ev.get("delta", "")
                    try:
                        await on_event(ev)
                    except Exception as e:
                        log("on_event error", repr(e))
                    if name.startswith("run.") and name[4:] in RUN_END:
                        status = name[4:]; out = ev.get("output") or out
                        break
            except Exception as e:
                log("run stream dropped", rid, repr(e))
            if status is None:      # stream ended without a terminal event: ask what really happened
                try:
                    st, d = await api_call("GET", f"/v1/runs/{rid}")
                except Exception:
                    st, d = 0, {}
                if st == 404:
                    status = "interrupted"
                elif d.get("status") in RUN_END:
                    status = d["status"]; out = d.get("output") or out
                else:
                    await asyncio.sleep(min(15, 1.5 * tries))
    finally:
        try:
            await on_done(status or "failed", out)
        finally:
            spawn(cleanup_run_sessions(rid))


def run_event_to_card(cid):
    """Default mapping of run events onto a card's event log (used by job cards and apps)."""
    seen = {e.get("call") for e in events(cid) if e.get("kind") == "step" and e.get("call")}

    async def on_event(ev):
        n = ev.get("event")
        call = ev.get("tool_call_id")
        if n == "tool.started":
            if call and call in seen:      # replayed after a re-attach
                return
            seen.add(call)
            emit(cid, "step", ev.get("preview") or ev.get("tool") or "", tool=ev.get("tool"), state="run", call=call)
        elif n in ("tool.completed", "tool.failed"):
            emit(cid, "step_done", "", call=call, state="fail" if ev.get("error") or n == "tool.failed" else "ok")
        elif n == "subagent.start":
            emit(cid, "log", "Sub-agent: " + str(ev.get("goal") or "started")[:160])
        elif n == "message.interim" and ev.get("text"):
            emit(cid, "log", str(ev["text"])[:400])
        elif n == "approval.request":
            # Stock Hermes (approvals.mode: smart) asks here. The id is `request_id` on the legacy bridge and
            # `prompt_id` (+ execution_generation) under session authority; both must be echoed back exactly.
            appr = {k: ev.get(k) for k in ("command", "description", "pattern_key", "choices", "tool", "preview", "timeout_s") if ev.get(k) is not None}
            appr["request_id"] = ev.get("request_id") or ev.get("prompt_id")
            appr["execution_generation"] = ev.get("execution_generation")
            upd(cid, approval=appr, approval_at=time.time())
            emit(cid, "approval_req", ev.get("description") or ev.get("command") or "Hermes needs your OK")
            m = meta(cid)
            spawn(push(f"✋ {m.get('title')}: needs your OK", m.get("card"), cid=cid, level="action", marker=f"{m.get('title')}: needs your OK"))
        elif n in ("approval.responded", "approval.settled"):
            a = meta(cid).get("approval") or {}
            rid = ev.get("request_id") or ev.get("prompt_id")
            if a and (not rid or not a.get("request_id") or rid == a.get("request_id")):
                upd(cid, approval=None)
        elif n == "clarify.request":
            q = {"text": ev.get("question") or "Hermes has a question", "options": ev.get("choices") or [],
                 "request_id": ev.get("prompt_id") or ev.get("request_id"), "execution_generation": ev.get("execution_generation"),
                 "multi_select": bool(ev.get("multi_select"))}
            upd(cid, question=q, approval_at=time.time())
            emit(cid, "ask", q["text"], options=q["options"])
            m = meta(cid)
            spawn(push(f"❓ {m.get('title')}: has a question", m.get("card"), cid=cid, level="action", marker=f"{m.get('title')}: has a question"))
        elif n == "clarify.settled":
            q = meta(cid).get("question") or {}
            rid = ev.get("prompt_id") or ev.get("request_id")
            if q and (not rid or not q.get("request_id") or rid == q.get("request_id")):
                upd(cid, question=None)
        elif n == "run.steered":
            emit(cid, "system", "Steer delivered.")
    return on_event


async def run_control(rid, what, body=None):
    return await api_post(f"/v1/runs/{rid}/{what}", body or {})


async def respond_prompt(rid, what, prompt, field, value):
    """Answer a run's approval/clarify with the body the server actually accepts.

    Session authority validates the body as exactly {request_id, execution_generation, choice|answer}; the
    legacy bridge wants {choice, request_id?}. Try the exact one when we were given a generation, then the legacy.
    """
    rq, gen = prompt.get("request_id"), prompt.get("execution_generation")
    bodies = []
    if rq and isinstance(gen, int):
        bodies.append({"request_id": rq, "execution_generation": gen, field: value})
    if what == "approval":
        bodies.append({"choice": value, **({"request_id": rq} if rq else {})})
    st, r = 0, {}
    for b in bodies:
        st, r = await run_control(rid, what, b)
        if st < 300 or st == 409:
            break
    return st, r


# ---------------- generic job cards ----------------
async def job_done(cid, status, out):
    m = meta(cid)
    if not m or m.get("phase") in TERMINAL:
        return
    res = m.get("result") or {}
    if not res.get("summary"):
        res["summary"] = (out or "").strip()[-4000:]
    upd(cid, phase={"completed": "done"}.get(status, status), ended=time.time(), result=res, approval=None, question=None)
    emit(cid, "system", {"completed": "Finished.", "cancelled": "Stopped.", "interrupted": "Interrupted: the run ended without a result."}.get(status, f"Run {status}."))
    if m.get("origin") != "app":
        ok = status == "completed"
        spawn(push(f"{'✅' if ok else '⚠️'} {m.get('title')}: {status}", m.get("card"), cid=cid,
                   level="info" if ok else "failure", marker=f"{m.get('title')}: {status}"))


async def reconcile_runs():
    """After a restart, run cards still marked live either get re-attached to their run or are closed honestly."""
    if not API_KEY:
        return
    for m in all_metas():
        cid, rid = m.get("id"), m.get("run_id")
        if m.get("kind") != "run" or not rid or m.get("phase") in TERMINAL:
            continue

        async def done(st, out, cid=cid):
            await job_done(cid, st, out)
        try:
            st, d = await api_call("GET", f"/v1/runs/{rid}", timeout=8)
        except Exception as e:
            log("reconcile: api unreachable for", cid, repr(e)); st, d = 0, {}
        if st == 200 and d.get("status") in RUN_END:
            await done(d["status"], d.get("output") or "")
        elif st == 200:
            emit(cid, "system", "Card service restarted; re-attached to the run.")
            spawn(follow_run(rid, run_event_to_card(cid), done))
        else:
            upd(cid, phase="interrupted", ended=time.time(), approval=None, question=None,
                error="The card service restarted and this run can't be found any more.")
            emit(cid, "system", "Interrupted by a restart.")
        log("reconciled", cid, st, d.get("status"))


async def run_job(prompt, title, origin="app"):
    """Start a Hermes background run that drives its own job card. Returns (cid, card path, run id); raises if the
    run can't start (the card is then marked failed). Apps use this after an approval ("buy it", "fix it")."""
    cid, card = new_card("run", str(title)[:200], origin=origin, prompt=str(prompt)[:4000])
    emit(cid, "system", "Starting…")

    async def done(st, out): await job_done(cid, st, out)
    try:
        rid = await start_run(prompt, run_event_to_card(cid), done, idem=cid)
    except Exception as e:
        upd(cid, phase="failed", ended=time.time(), error=f"Couldn't start the run: {e}"[:300])
        raise
    upd(cid, run_id=rid, started=time.time())
    return cid, card, rid


async def h_api_run(req):
    """POST /api/run {prompt, title, origin} -> job card driven by a Hermes run. Admin only."""
    b = await req.json()
    if not API_KEY:
        return web.Response(status=503, text="Job cards need the Hermes API server: set api_key (API_SERVER_KEY) in cardhub config.json")
    try:
        cid, card, rid = await run_job(str(b["prompt"]), b.get("title") or "Hermes job", origin=b.get("origin", "app"))
    except Exception as e:
        return web.Response(status=502, text=f"run start failed: {e}"[:300])
    return web.json_response({"id": cid, "card": card, "run_id": rid})


async def h_api_new(req):
    """POST /api/new {title, kind?, origin?} -> job card a script publishes to (card.py). Admin only."""
    b = await req.json()
    kind = b.get("kind") or "job"
    if kind in APPS or not re.fullmatch(r"[a-z][a-z0-9_]{1,30}", kind):
        raise web.HTTPBadRequest(text="kind must be a plain job kind, not an app's")
    cid, card = new_card(kind, str(b.get("title") or "Job")[:200], origin=b.get("origin", "app"),
                         subtitle=str(b.get("subtitle", ""))[:300], actions=b.get("actions") or [])
    upd(cid, started=time.time())
    return web.json_response({"id": cid, "card": card})


async def h_api_emit(req):
    """POST /api/emit/<id> {type, ...}: progress|step|step_done|log|question|approval|result|error|phase|actions."""
    cid = req.match_info["cid"]; b = await req.json(); t = b.pop("type", "log")
    m = meta(cid)
    if not m:
        raise web.HTTPNotFound()
    level = "info"
    if t == "progress":
        upd(cid, progress={"pct": b.get("pct"), "label": b.get("label", "")})
    elif t == "result":
        upd(cid, result=b, phase="done", ended=time.time(), approval=None, question=None)
    elif t == "error":
        upd(cid, phase="failed", ended=time.time(), error=b.get("text", "")); emit(cid, "error", b.get("text", "")); level = "failure"
    elif t == "approval":
        upd(cid, approval=b, phase="approval", approval_at=time.time()); emit(cid, "approval_req", b.get("text", "Needs your OK")); level = "action"
    elif t == "question":
        upd(cid, question=b, approval_at=time.time()); emit(cid, "ask", b.get("text", ""), options=b.get("options") or []); level = "action"
    elif t == "phase":
        upd(cid, phase=b.get("phase"))
    elif t == "actions":
        upd(cid, actions=b.get("actions") or [])
    else:
        emit(cid, t, b.pop("text", ""), **{k: v for k, v in b.items() if k != "push"})
    if b.get("push") and m.get("origin") != "app":
        spawn(push(str(b["push"]), m.get("card"), cid=cid, level=level, marker=str(b["push"])[:40]))
    return web.Response(text="ok")


TAPS = ("action", "answer", "approve", "reject", "steer", "stop")


async def h_api_wait(req):
    """GET /api/wait/<id>?since=n&timeout=25: long-poll for the user's taps. Wakes the moment one arrives."""
    cid = req.match_info["cid"]; since = int(req.query.get("since", 0))
    if not meta(cid):
        raise web.HTTPNotFound()
    end = time.time() + max(1.0, min(55.0, float(req.query.get("timeout", 25))))
    while True:
        ev = events(cid)
        new = [dict(e, i=i) for i, e in enumerate(ev) if i >= since and e["kind"] in TAPS]
        left = end - time.time()
        if new or left <= 0:
            return web.json_response({"events": new, "n": len(ev), "phase": meta(cid).get("phase")})
        await wait_change(cid, left)


async def act_generic(cid, action, b):
    m = meta(cid); rid = m.get("run_id")
    if action == "stop":
        if rid and m.get("phase") == "running":
            st, r = await run_control(rid, "stop")
            upd(cid, phase="stopping"); emit(cid, "stop", "You stopped it.")
            return f"stop {st}"
        emit(cid, "stop", "You stopped it."); upd(cid, phase="stopping"); return "stop requested"
    if action == "steer":
        t = (b.get("text") or "").strip()[:800]
        if not t:
            return "empty"
        emit(cid, "steer", t)
        if rid:
            st, r = await run_control(rid, "steer", {"text": t, "message": t, "input": t})
            if st >= 300:
                emit(cid, "system", f"Steer not accepted ({st}).")
        return "sent"
    if action == "approval":
        appr = m.get("approval") or {}
        choice = str(b.get("choice") or "deny")
        allowed = appr.get("choices") or ["approve", "reject", "once", "session", "always", "deny"]
        if choice not in allowed:
            raise web.HTTPBadRequest(text="not one of the offered choices")
        yes = choice not in ("deny", "reject")
        if rid:
            st, r = await respond_prompt(rid, "approval", appr, "choice", choice)
            if st >= 300 and st != 409:     # not delivered: keep the request on the card and say so
                raise web.HTTPBadGateway(text=f"Hermes didn't accept that ({st}). Try again.")
            emit(cid, "approve" if yes else "reject", f"You chose: {choice}", choice=choice)
            upd(cid, approval=None)
            return f"approval {st}"
        emit(cid, "approve" if yes else "reject", b.get("text") or choice, payload=b.get("payload"), choice=choice)
        upd(cid, approval=None, phase="running")
        return "ok"
    if action == "answer":
        t = (b.get("text") or "").strip()[:800]
        if not t:
            return "empty"
        q = m.get("question") or {}
        emit(cid, "answer", t); upd(cid, question=None)
        if rid:
            st = 0
            if q.get("request_id"):      # the real protocol: POST /v1/runs/{id}/clarify
                st, _ = await respond_prompt(rid, "clarify", q, "answer", t)
            if not q.get("request_id") or st >= 300:   # card-level question, or an older Hermes: steer it in
                await run_control(rid, "steer", {"text": f"{OWNER} answered: {t}", "message": f"{OWNER} answered: {t}"})
        return "sent"
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,40}", action):
        raise web.HTTPBadRequest(text="bad action")
    emit(cid, "action", str(b.get("label") or action)[:200], action=action, payload=b.get("payload"))
    return "ok"


# ---------------- apps ----------------
APPS = {}     # kind -> module with state(cid, m) and act(cid, action, body) coroutines (enabled apps only)
MODS = {}     # app name -> module, enabled apps only (for /x/<name>/... routing, hooks and hot reload)
CATALOG = {}  # app name -> module, every app that can be listed in the Cards card, enabled or not
FAILED = {}   # app name -> why it didn't load (shown to admins in /health)
TIER_ORDER = {"core": 0, "recommended": 1, "extra": 2}
JOB_ENTRY = {"name": "job", "title": "Job card", "icon": "⚙️", "tier": "core", "enabled": True, "locked": True, "open": False,
             "blurb": "Live progress for long tasks, with Stop, steer and approvals."}


def app_dirs():
    """Core apps first, then each configured extra dir (layout: <dir>/apps/*.py + <dir>/templates/*.html)."""
    dirs = [H]
    for d in CFG.get("app_dirs") or []:
        d = xpath(d)
        if (d / "apps").is_dir():
            dirs.append(d)
        else:
            log("app_dir skipped (no apps/ folder):", d)
    return dirs


def _import_app(base, name):
    if base == H:
        modname = f"apps.{name}"
        return importlib.reload(sys.modules[modname]) if modname in sys.modules else importlib.import_module(modname)
    modname = f"cardhub_ext_{re.sub(r'[^A-Za-z0-9_]', '_', name)}"
    spec = importlib.util.spec_from_file_location(modname, base / "apps" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec); sys.modules[modname] = mod; spec.loader.exec_module(mod)
    return mod


def _unregister(name):
    mod = MODS.pop(name, None)
    for kind in [k for k, m in APPS.items() if m is mod or getattr(m, "__cardhub_name__", None) == name]:
        APPS.pop(kind, None)


def load_apps(only=None):
    """Import (or re-import) apps. One broken app never stops the others, or the hub.

    Every app is imported so the Cards card can list it and check what it needs, but only enabled apps are
    registered (kinds, routes, hooks, startup). So an app's top-level code must have no side effects: do the
    work in startup(). A server-only app that is off (takeover) is not even imported."""
    sys.modules.setdefault("hub", sys.modules[__name__])
    if str(H) not in sys.path:
        sys.path.insert(0, str(H))
    loaded = []
    for base in app_dirs():
        if base != H and base / "templates" not in TPL_DIRS:
            TPL_DIRS.append(base / "templates")
        for mi in pkgutil.iter_modules([str(base / "apps")]):
            if mi.name.startswith("_") or (only and mi.name != only):
                continue
            if mi.name in SERVER_ONLY and not app_enabled(mi.name):
                log("app disabled by config:", mi.name)
                continue
            if mi.name in CATALOG and getattr(CATALOG[mi.name], "__cardhub_base__", H) != base:
                log("app name clash, keeping the first:", mi.name, "skipping", base)
                continue
            try:
                mod = _import_app(base, mi.name)
            except Exception as e:
                log("app failed to load:", mi.name, repr(e)); FAILED[mi.name] = repr(e)[:200]
                if only:
                    raise
                continue
            FAILED.pop(mi.name, None)
            mod.__cardhub_base__ = base; mod.__cardhub_name__ = mi.name
            CATALOG[mi.name] = mod
            _unregister(mi.name)
            if not app_enabled(mi.name, mod):
                log("app off:", mi.name, f"({app_tier(mod)})")
                continue
            MODS[mi.name] = mod
            for kind in getattr(mod, "KINDS", []):
                APPS[kind] = mod
            loaded.append(mi.name)
            log("app loaded", mi.name, getattr(mod, "KINDS", []))
    _REQ.clear()
    return loaded


def off_kind(kind):
    """The (switched-off) app that owns this card kind, if any."""
    for name, mod in CATALOG.items():
        if name not in MODS and kind in getattr(mod, "KINDS", ()):
            return mod
    return None


def app_title(mod):
    return str(getattr(mod, "TITLE", None) or getattr(mod, "__cardhub_name__", "Card").replace("_", " ").title())


async def set_app(name, on):
    """Switch a card app on or off from the Cards card: hot, no restart. Core cards are locked on; server-only
    apps (takeover) are refused here whoever asks."""
    mod = CATALOG.get(name)
    if name in SERVER_ONLY or mod is None:
        raise web.HTTPForbidden(text="That card can only be switched on the server.")
    if app_tier(mod) == "core":
        raise web.HTTPForbidden(text="Core cards are always on.")
    on = bool(on)
    was = _TOGGLES.get(name)
    _TOGGLES[name] = on
    if on and name not in MODS:
        try:
            load_apps(only=name)
            if name not in MODS:
                raise RuntimeError("it did not load")
            if hasattr(MODS[name], "startup"):
                await MODS[name].startup()
        except Exception as e:
            log("enable failed", name, repr(e))
            _unregister(name)
            _TOGGLES.pop(name, None) if was is None else _TOGGLES.__setitem__(name, was)
            raise web.HTTPInternalServerError(text=f"Couldn't switch {app_title(mod)} on. Check the cardhub log.")
    elif not on and name in MODS:
        await _stop_app(name)
        _unregister(name)
    write_private(APPS_FILE, json.dumps(_TOGGLES, indent=1))
    log("app", name, "switched", "on" if on else "off")
    changed()


def changed():
    """Something every card may show differently changed (a toggle, a requirement): drop caches, wake pollers."""
    _STATE.clear(); _REQ.clear()
    for c in list(_WAITERS):
        _wake(c)


# ---------------- requirements: what a card needs before it can work ----------------
# REQUIRES = [{"id", "label", "check", "how", "why"?, "optional"?, "section"?, "verify"?}]
#   check     cheap, local, called on polls: () -> bool | (bool, detail), sync or async. Never a network call.
#   why       one sentence shown on the card's Set up face.     how: how to get it (the setup guide, card_setup).
#   optional  the card works without it; with "section" the shared runtime swaps that data-sec block for a hint.
#   verify    optional async () -> (bool, detail): a real round-trip, run only when asked (card_setup check).
_REQ = {}     # app -> (ts, [status])
REQ_TTL = 3.0


async def requirements(name):
    mod = CATALOG.get(name)
    if mod is None or not getattr(mod, "REQUIRES", None):
        return []
    hit = _REQ.get(name)
    if hit and time.time() - hit[0] < REQ_TTL:
        return hit[1]
    out = []
    for r in mod.REQUIRES:
        ok, detail = False, ""
        try:
            v = r["check"]()
            if inspect.isawaitable(v):
                v = await v
            ok, detail = (bool(v[0]), str(v[1] or "")) if isinstance(v, tuple) else (bool(v), "")
        except Exception as e:
            log("requirement check error", name, r.get("id"), repr(e)); detail = "check failed"
        out.append({"id": str(r["id"]), "label": str(r.get("label") or r["id"])[:60], "why": str(r.get("why") or "")[:200],
                    "how": str(r.get("how") or "")[:600], "ok": ok, "optional": bool(r.get("optional")),
                    "section": r.get("section"), "detail": detail[:200]})
    _REQ[name] = (time.time(), out)
    return out


def setup_bundle(name, reqs):
    """What the card needs to draw its Set up face (or per-section hints). None when nothing is missing."""
    if all(r["ok"] for r in reqs):
        return None
    return {"app": name, "title": app_title(CATALOG[name]), "ready": all(r["ok"] or r["optional"] for r in reqs),
            "items": [{k: r[k] for k in ("id", "label", "why", "ok", "optional", "section")} for r in reqs]}


async def catalog():
    """Every listable card: tier, blurb, on/off, what it needs. Server-only apps are never listed."""
    out = [{**JOB_ENTRY, "ready": True, "requires": [
        {"id": "api", "label": "Hermes API server key", "ok": bool(API_KEY), "optional": True, "section": None,
         "why": "Lets Hermes hand a whole task to a background run that drives its own card."}]}]
    for name, mod in CATALOG.items():
        if name in SERVER_ONLY:
            continue
        reqs = await requirements(name)
        tier = app_tier(mod)
        out.append({"name": name, "title": app_title(mod), "icon": getattr(mod, "ICON", "◻️"), "tier": tier,
                    "blurb": str(getattr(mod, "BLURB", ""))[:160], "enabled": name in MODS, "locked": tier == "core",
                    "open": bool(getattr(mod, "OPEN", hasattr(mod, "CID"))), "ready": all(r["ok"] or r["optional"] for r in reqs),
                    "requires": [{k: r[k] for k in ("id", "label", "why", "ok", "optional", "section")} for r in reqs]})
    out.sort(key=lambda c: (TIER_ORDER[c["tier"]], c["title"].lower()))
    return out


# Guided setup may save plain values an app declares in SETUP = [{"id", "label", "hint"?, "type"?, "pattern"?}].
# Never secrets (those go through a vault card) and never anything the hub would execute.
FORBIDDEN_SETUP = re.compile(r"key|token|secret|password|passwd|command|cmd|script|exec", re.I)


def setup_save(name, values):
    mod = CATALOG.get(name)
    fields = {f["id"]: f for f in (getattr(mod, "SETUP", None) or []) if isinstance(f, dict) and f.get("id")}
    if mod is None or not fields:
        raise web.HTTPNotFound(text="that card has nothing to set up this way")
    store = dict(_SETUP.get(name) or {})
    for k, v in (values or {}).items():
        f = fields.get(k)
        if f is None or FORBIDDEN_SETUP.search(k):
            raise web.HTTPBadRequest(text=f"'{k}' can't be set here. Secrets go through a vault card; commands and URLs of "
                                          f"services stay in config.json. Settable: {', '.join(sorted(fields)) or 'nothing'}")
        if v in (None, "", []):
            store.pop(k, None); continue
        t = f.get("type") or "text"
        if t == "list":
            v = [str(x).strip()[:300] for x in (v if isinstance(v, list) else str(v).split(",")) if str(x).strip()][:50]
            bad = [x for x in v if f.get("pattern") and not re.fullmatch(f["pattern"], x)]
        elif t == "number":
            try:
                v = float(v); v = int(v) if v.is_integer() else v
            except (TypeError, ValueError):
                raise web.HTTPBadRequest(text=f"'{k}' must be a number")
            bad = []
        else:
            v = str(v).strip()[:500]
            bad = [v] if f.get("pattern") and not re.fullmatch(f["pattern"], v) else []
        if bad:
            raise web.HTTPBadRequest(text=f"'{k}' doesn't look right: {str(bad[0])[:60]!r}. {f.get('hint') or ''}".strip())
        store[k] = v
    _SETUP[name] = store
    write_private(SETUP_FILE, json.dumps(_SETUP, indent=1))
    changed()
    return store


# ---------------- secrets: only ever from the Hermes vault (or config.json "secrets"), never from a card or chat ----------------
PY = CFG.get("hermes_python") or sys.executable
VAULT_IO = str(H / "vault_io.py")
_VLIST = {"ts": 0.0, "items": []}


async def vault_io(cmd, payload=None, timeout=30):
    """Run vault_io.py under Hermes' python. Returns its JSON; any failure -> {"ok": False, "error"}."""
    agent_dir = CFG.get("hermes_agent_dir") or ""
    try:
        p = await asyncio.create_subprocess_exec(PY, VAULT_IO, cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.DEVNULL,
                                                 env={**os.environ, "HERMES_AGENT_DIR": str(xpath(agent_dir)) if agent_dir else ""})
        out, _ = await asyncio.wait_for(p.communicate(json.dumps(payload or {}).encode()), timeout)
        r = json.loads(out.decode().strip().splitlines()[-1])
        return r if isinstance(r, dict) else {"ok": False, "error": "The vault didn't answer."}
    except Exception:
        return {"ok": False, "error": "The vault didn't accept it. Nothing was saved."}


def _site(url):
    m = re.match(r"(https?://[^/?#]+)", str(url or "").strip().lower())
    return m.group(1) if m else ""


def _cfg_secret(origin):
    for k, v in (CFG.get("secrets") or {}).items():
        if _site(k) == _site(origin) and isinstance(v, dict) and v.get("password"):
            return {"identifier": str(v.get("identifier") or ""), "password": str(v["password"])}
    return None


async def vault_logins():
    """Metadata of the vault's logins (never a secret), cached 15s."""
    if time.time() - _VLIST["ts"] > 15:
        r = await vault_io("list", timeout=15)
        _VLIST.update(ts=time.time(), items=[i for i in (r.get("items") or []) if i.get("kind") == "login"] if r.get("ok") else [])
    return _VLIST["items"]


def vault_changed():
    _VLIST["ts"] = 0.0
    changed()


async def has_secret(origin):
    """Is a login/token saved for this site? Cheap enough for a requirement check."""
    if not _site(origin):
        return False
    if _cfg_secret(origin):
        return True
    return any(_site(o) == _site(origin) for i in await vault_logins() for o in (i.get("origins") or [i.get("origin")]))


async def get_secret(origin):
    """{"identifier", "password"} for this site, or None. Resolved at the moment of use: never cached, logged,
    written to a card, or returned over HTTP."""
    hit = _cfg_secret(origin)
    if hit:
        return hit
    for i in await vault_logins():
        if any(_site(o) == _site(origin) for o in (i.get("origins") or [i.get("origin")])):
            r = await vault_io("resolve", {"id": i["id"]})
            if r.get("ok") and r.get("password"):
                return {"identifier": str(r.get("identifier") or ""), "password": str(r["password"])}
    return None


async def _call_hook(mod, hook):
    fn = getattr(mod, hook, None)
    if not fn:
        return []
    try:
        r = fn()
        if inspect.isawaitable(r):
            r = await r
        return list(r or [])
    except Exception as e:
        log(f"{hook} hook error", getattr(mod, "__name__", "?"), repr(e))
        return []


CHOICE_LABEL = {"deny": "Deny", "once": "Allow once", "session": "Allow for this job", "always": "Always allow",
                "approve": "Approve", "reject": "Reject"}


def _generic_waiting():
    """Cards with no owning app (job/run/prompt cards) that have an open approval or question. Memory only."""
    out = []
    for m in all_metas():
        cid = m.get("id")
        if not cid or m.get("kind") in APPS or m.get("phase") in TERMINAL:
            continue
        ap, q = m.get("approval"), m.get("question")
        base = {"id": "generic:" + cid, "app": "run", "app_label": m.get("title") or "Hermes job", "owner_cid": cid,
                "updated": m.get("approval_at") or m.get("created", 0), "low_risk": False}
        if ap:
            choices = ap.get("choices") or ["approve", "reject"]
            out.append({**base, "title": m.get("title") or "Hermes job needs an approval",
                        "why": ap.get("description") or ap.get("command") or ap.get("text") or "Needs your OK",
                        "actions": [{"label": CHOICE_LABEL.get(c, c), "action": "approval", "payload": {"choice": c},
                                     "style": "red" if c in ("deny", "reject") else "green"} for c in choices]})
        elif q:
            out.append({**base, "title": m.get("title") or "Hermes job has a question", "why": q.get("text", ""),
                        "actions": [{"label": o, "action": "answer", "payload": {"text": o}, "style": "ghost"} for o in (q.get("options") or [])[:4]]})
    return out


async def collect_waiting():
    """Everything waiting on the user, from every app's waiting() hook plus generic job cards.

    Item shape: {id, app, app_label, owner_cid, title, why, updated, low_risk,
                 actions: [{label, action, payload, style, low_risk?}], say?}
    Actions are POSTed by the inbox card to /k/<owner_cid>/act/<action>, i.e. the owner app's own handler.
    `updated` must be a stable timestamp (when the thing started waiting), never "now".
    """
    items = []
    for name, mod in list(MODS.items()):
        for it in await _call_hook(mod, "waiting"):
            if isinstance(it, dict) and it.get("id") and it.get("owner_cid"):
                it.setdefault("app", name); it.setdefault("app_label", name.title()); it.setdefault("actions", [])
                it.setdefault("low_risk", False); it.setdefault("updated", 0)
                items.append(it)
    try:
        items += _generic_waiting()
    except Exception as e:
        log("generic waiting error", repr(e))
    for nid, n in list(NOTICES.items()):       # prompts open in other Hermes chats: visible here, answered there
        if time.time() - n.get("t", 0) > 3600:
            NOTICES.pop(nid, None); continue
        items.append({"id": "notice:" + nid, "app": "hermes", "app_label": "Hermes chat", "owner_cid": "inbox",
                      "title": n.get("title") or "Hermes is waiting for you in a chat", "why": n.get("why") or "",
                      "updated": n.get("t", 0), "low_risk": False, "actions": []})
    items.sort(key=lambda x: -(x.get("updated") or 0))
    return items


async def collect_today_sections():
    """Extra Today sections from every app's today_sections() hook.

    Section shape: {id, title, icon?, order?, note?, items: [{title, sub?, time?, color?, say?}]}
    """
    secs = []
    for name, mod in list(MODS.items()):
        for sec in await _call_hook(mod, "today_sections"):
            if isinstance(sec, dict) and sec.get("title"):
                sec.setdefault("id", name); sec.setdefault("items", [])
                secs.append(sec)
    secs.sort(key=lambda x: (x.get("order", 50), x.get("title", "")))
    return secs


async def h_x(req):
    """/x/<app>/<tail>: per-app HTTP. App implements async http(req, tail). req["cid"] is set for card callers."""
    mod = MODS.get(req.match_info["app"])
    if not mod or not hasattr(mod, "http"):
        raise web.HTTPNotFound(text="no such app")
    return await mod.http(req, req.match_info["tail"])


async def h_reload(req):
    """POST /admin/reload {app?, startup?, config?}: hot-reload app modules. Admin key only.
    config=true first re-reads config.json (app options only: keys, ports, paths and takeover need a restart)."""
    b = await req.json() if req.can_read_body else {}
    b = b or {}
    try:
        if b.get("config"):
            fresh = json.load(open(CFG_PATH))
            pinned = {k: CFG[k] for k in PINNED_CFG if k in CFG}
            locked = {k: bool((CFG.get("apps") or {}).get(k)) for k in SERVER_ONLY}
            CFG.clear(); CFG.update(fresh); CFG.update(pinned)
            CFG["apps"] = {**(CFG.get("apps") or {}), **locked}
        if b.get("startup"):
            for n in ([b["app"]] if b.get("app") else list(MODS)):
                await _stop_app(n)
        names = load_apps(only=b.get("app"))
    except Exception as e:
        return web.Response(status=500, text=f"reload failed: {e!r}")
    _STATE.clear()
    for n in names:
        if b.get("startup") and hasattr(MODS[n], "startup"):
            spawn(MODS[n].startup(), app=n)
    return web.json_response({"reloaded": names})


PINNED_CFG = ("admin_key", "card_secret", "base", "port", "bind", "state_dir", "hermes_home", "hermes_bin", "hermes_python",
              "hermes_agent_dir", "api_url", "api_key", "app_dirs", "secrets")


async def h_cards(req):
    """GET /api/cards: every card with tier, on/off and what it still needs (plus `how` for the agent).
    POST /api/cards {app, on}: the same switch as the Cards card (never takeover, never a core card)."""
    if req.method == "POST":
        b = await req.json()
        await set_app(str(b.get("app") or ""), b.get("on"))
    cards = await catalog()
    for c in cards:
        hows = {r["id"]: r["how"] for r in await requirements(c["name"])}
        for r in c["requires"]:
            r["how"] = hows.get(r["id"], "")
        mod = CATALOG.get(c["name"])
        c["settable"] = [{k: f.get(k) for k in ("id", "label", "hint", "type") if f.get(k)} for f in (getattr(mod, "SETUP", None) or [])]
        c["agent_actions"] = list(getattr(mod, "AGENT_ACTIONS", ()))
    return web.json_response({"cards": cards})


async def h_setup(req):
    """POST /api/setup/<app> {values?, verify?}: save guided-setup values (non-secret, declared by the app), then
    report what is still missing. verify=true also runs each requirement's real round-trip check."""
    name = req.match_info["app"]
    if name not in CATALOG or name in SERVER_ONLY:
        raise web.HTTPNotFound(text="no such card")
    b = await req.json() if req.can_read_body else {}
    b = b if isinstance(b, dict) else {}
    saved = setup_save(name, b["values"]) if b.get("values") else None
    _REQ.pop(name, None)
    reqs = [dict(r) for r in await requirements(name)]
    if b.get("verify"):
        by = {r["id"]: r for r in getattr(CATALOG[name], "REQUIRES", [])}
        for r in reqs:
            fn = by.get(r["id"], {}).get("verify")
            if not fn or not r["ok"]:
                continue
            try:
                ok, detail = await asyncio.wait_for(fn(), 25)
            except Exception as e:
                ok, detail = False, f"couldn't check ({type(e).__name__})"
            r["verified"], r["detail"] = bool(ok), str(detail or "")[:300]
    out = {"app": name, "enabled": name in MODS, "ready": all(r["ok"] or r["optional"] for r in reqs), "requires": reqs}
    if saved is not None:
        out["saved"] = sorted(saved)
    return web.json_response(out)


async def h_app_act(req):
    """POST /api/act/<app> {action, ...}: the few harmless things an app lets the agent do on its one-per-install
    card (AGENT_ACTIONS: add a watch, add a host). Approvals are never among them."""
    mod = MODS.get(req.match_info["app"])
    b = await req.json()
    action = str(b.pop("action", ""))
    if not mod or action not in getattr(mod, "AGENT_ACTIONS", ()):
        raise web.HTTPForbidden(text="not something the agent can do on that card")
    cid = getattr(mod, "CID", None)
    if not cid or not meta(cid):
        raise web.HTTPNotFound(text="open the card first")
    _STATE.pop(cid, None)
    return web.Response(text=str(await mod.act(cid, action, b) or "ok"))


async def h_hook(req):
    """POST /hook/<app>/<tail>: a callback from an outside service (only reachable if the owner chose to publish
    it). No card token or admin key applies: the app's hook() must authenticate the call itself."""
    mod = MODS.get(req.match_info["app"])
    if not mod or not hasattr(mod, "hook"):
        raise web.HTTPNotFound()
    return await mod.hook(req, req.match_info["tail"])


async def _stop_app(name):
    """Cancel an app's background tasks (and call its shutdown()) so a reload can't leave duplicates running."""
    mod = MODS.get(name)
    if mod and hasattr(mod, "shutdown"):
        try:
            r = mod.shutdown()
            if inspect.isawaitable(r):
                await r
        except Exception as e:
            log("shutdown error", name, repr(e))
    for t in list(_APP_TASKS.get(name, ())):
        t.cancel()


# ---------------- plugin bridge (admin only) ----------------
async def h_outbox(req):
    """GET /api/outbox?since=n: the Hermes plugin long-polls this for cards to post (ctx.post_card) and for the
    browser fence. Returns as soon as either changes."""
    global PLUGIN_SEEN
    PLUGIN_SEEN = time.time()
    since = int(req.query.get("since", 0))
    fence = req.query.get("fence", "")
    end = time.time() + 25
    while True:
        items = [o for o in OUTBOX if o["i"] > since]
        cur = "1" if FENCE["browser"] else "0"
        left = end - time.time()
        if items or cur != fence or left <= 0:
            PLUGIN_SEEN = time.time()
            return web.json_response({"items": items, "seq": _OUT_SEQ, "fence": {"browser": FENCE["browser"]}})
        await wait_change("__outbox__", left)


async def h_outbox_fail(req):
    """POST /api/outbox/fail {i}: the plugin couldn't post that card (no chat bound, capability not granted):
    fall back to a real push."""
    b = await req.json()
    for o in OUTBOX:
        if o["i"] == b.get("i") and not o.get("failed"):
            o["failed"] = True
            spawn(phone_push(o["text"], o["card"], o.get("marker")))
    return web.Response(text="ok")


async def h_prompt(req):
    """POST /api/prompt {title, description, command, choices, timeout}: a Hermes approval routed here by the
    plugin's approval transport. Becomes a card + inbox item; the plugin waits on /api/wait/<id>."""
    b = await req.json()
    choices = [c for c in (b.get("choices") or ["once", "deny"]) if c in ("once", "session", "always", "deny")] or ["once", "deny"]
    cid, card = new_card("prompt", str(b.get("title") or "Hermes needs your OK")[:120], origin="hermes",
                         subtitle="Approval from a Hermes session", phase="approval", approval_at=time.time(),
                         approval={"description": str(b.get("description") or "")[:1500], "command": str(b.get("command") or "")[:1500],
                                   "choices": choices}, expires=time.time() + float(b.get("timeout") or 300))
    emit(cid, "approval_req", str(b.get("description") or b.get("command") or "Hermes needs your OK")[:300])
    spawn(push("✋ Hermes needs your OK", card, cid=cid, level="action", marker="Hermes needs your OK"))
    return web.json_response({"id": cid, "card": card})


async def h_notice(req):
    """POST /api/notice {id, title, why} | {id, settled:true}: a prompt open in some Hermes chat (observe-only)."""
    b = await req.json()
    nid = re.sub(r"[^A-Za-z0-9_\-]", "", str(b.get("id") or ""))[:80]
    if not nid:
        raise web.HTTPBadRequest(text="id required")
    if b.get("settled"):
        NOTICES.pop(nid, None)
    elif b.get("session_id") and any(m.get("run_id") == b["session_id"] for m in all_metas()):
        pass      # one of our own background runs: its job card already shows this prompt, with buttons
    else:
        NOTICES[nid] = {"t": time.time(), "title": str(b.get("title") or "")[:140], "why": str(b.get("why") or "")[:300]}
    _STATE.pop("inbox", None); _STATE.pop("today", None)
    return web.Response(text="ok")


# ---------------- HTTP ----------------
CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "Content-Type, X-Card-Token, X-Card-Id, X-Vault-Token",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS", "Access-Control-Max-Age": "600",
        "Access-Control-Expose-Headers": "X-Frame", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def authorize(req):
    """Default deny. Returns nothing; raises 403. Sets req["admin"] / req["cid"]."""
    if is_admin(req):
        req["admin"] = True
        cid = req.match_info.get("cid")
        if cid and card_authed(req, cid):
            req["cid"] = cid
        return
    info = req.match_info
    cid = info.get("cid")
    name = getattr(info.route, "name", None) if hasattr(info, "route") else None
    if name in ("card", "act") and card_authed(req, cid):
        req["cid"] = cid; return
    if name == "hook":
        return
    if name == "x":
        mod = MODS.get(info.get("app"))
        xcid = req.headers.get("X-Card-Id", "")
        tail = info.get("tail", "")
        if (mod and card_authed(req, xcid) and meta(xcid).get("kind") in getattr(mod, "KINDS", [])
                and any(tail == p or (p.endswith("/") and tail.startswith(p)) for p in getattr(mod, "CARD_HTTP", ()))):
            req["cid"] = xcid; return
    raise web.HTTPForbidden(text="forbidden")


@web.middleware
async def gate(req, handler):
    try:
        if req.method == "OPTIONS":
            resp = web.Response(status=204)
        else:
            if not (req.method == "GET" and req.path == "/health"):
                authorize(req)
            resp = await handler(req)
    except web.HTTPException as e:   # error responses need CORS headers too, or the card only sees "failed to fetch"
        resp = e
    resp.headers.update(CORS)
    if isinstance(resp, web.HTTPException):
        raise resp
    return resp


PUBLIC = ("id", "kind", "title", "subtitle", "phase", "created", "started", "ended", "progress", "approval", "question",
          "result", "error", "actions", "v", "origin")
_STATE = {}    # cid -> (ts, state): thirty old copies of one card polling together cost one state() call per second


async def card_state(cid, m):
    mod = APPS.get(m.get("kind"))
    if not mod or not hasattr(mod, "state"):
        return None
    hit = _STATE.get(cid)
    if hit and time.time() - hit[0] < 1.0:
        return hit[1]
    st = await mod.state(cid, m)
    _STATE[cid] = (time.time(), st)
    return st


async def h_get(req):
    """GET /k/<cid>?since=n&sv=<state v>&cv=<settings v>: one poll. State and settings come only when changed."""
    cid = req.match_info["cid"]; m = meta(cid)
    if not m:
        raise web.HTTPNotFound()
    try:
        since = max(0, int(req.query.get("since", 0)))
    except ValueError:
        since = 0
    ev = events(cid)
    out = {**{k: m.get(k) for k in PUBLIC}, "events": ev[since:], "n": len(ev), "now": time.time()}
    for k in ("approval", "question"):        # the protocol ids stay server-side
        if isinstance(out.get(k), dict):
            out[k] = {a: b for a, b in out[k].items() if a not in ("request_id", "execution_generation")}
    mod = APPS.get(m.get("kind"))
    setup = None
    if mod is None:
        gone = off_kind(m.get("kind"))
        if gone is not None:
            out["off"] = {"app": gone.__cardhub_name__, "title": app_title(gone)}
    elif getattr(mod, "REQUIRES", None):
        setup = setup_bundle(mod.__cardhub_name__, await requirements(mod.__cardhub_name__))
        if setup:
            out["setup"] = setup
    # a card that still needs setup never runs its app code: it shows the checklist instead of failing
    st = None if (setup and not setup["ready"]) else await card_state(cid, m)
    if st is not None:
        sv = f"{st.get('v')}.{_SET['v']}"
        if sv != req.query.get("sv"):
            out["state"] = st
        out["sv"] = sv
    out["retired"], out["msgs_after"] = fold_state(cid, m, st)
    if str(_SET["v"]) != req.query.get("cv"):
        out["cfg"] = settings_bundle(cid, m)
    out["cv"] = _SET["v"]
    return web.json_response(out)


async def h_act(req):
    cid = req.match_info["cid"]; action = req.match_info["action"]; m = meta(cid)
    if not m:
        raise web.HTTPNotFound()
    try:
        b = await req.json() if req.can_read_body else {}
    except ValueError:
        raise web.HTTPBadRequest(text="bad json")
    b = b if isinstance(b, dict) else {}
    mod = APPS.get(m.get("kind"))
    if action in getattr(mod, "ADMIN_ACTIONS", ()) and not req.get("admin"):
        raise web.HTTPForbidden(text="forbidden")
    if action in getattr(mod, "TAP_ONLY", ()) and req.get("cid") != cid:
        # approvals that reach the outside world (dial, buy, deploy, fix) need the card's own token: a tap
        raise web.HTTPForbidden(text="Only a tap in the card can do that.")
    if mod is None and off_kind(m.get("kind")) is not None:
        raise web.HTTPConflict(text="This card is switched off. Turn it on in the Cards card.")
    _STATE.pop(cid, None)
    try:
        if action == "settings":
            return web.json_response(settings_save(cid, m, b))
        if mod and hasattr(mod, "act"):
            res = await mod.act(cid, action, b)
            if res is not None:
                return web.Response(text=str(res))
        return web.Response(text=await act_generic(cid, action, b))
    except web.HTTPException:
        raise
    except Exception as e:
        log("act error", cid, action, repr(e))
        return web.Response(status=500, text="That didn't work. Check the cardhub log.")
    finally:
        _STATE.pop(cid, None)


async def h_health(req):
    out = {"ok": True, "version": VERSION, "apps": sorted(APPS)}
    if is_admin(req):
        out.update(failed=FAILED, plugin_connected=time.time() - PLUGIN_SEEN < 40, cards=len(_META), api=bool(API_KEY))
    elif FAILED:
        out["failed"] = sorted(FAILED)
    return web.json_response(out)


def _prune_once():
    cut = time.time() - 14 * 86400
    gone = []
    for d in CARDS.iterdir():
        if not d.is_dir():
            continue
        mp = d / "meta.json"
        try:
            if not mp.exists():      # leftovers with no meta: remove once they are a day old
                if d.stat().st_mtime < time.time() - 86400:
                    shutil.rmtree(d, ignore_errors=True)
                continue
            m = json.load(open(mp))
            if m.get("keep") or m.get("updated", time.time()) > cut:
                continue
            shutil.rmtree(d, ignore_errors=True); (OUT / f"{d.name}.html").unlink(missing_ok=True)
            gone.append(d.name)
        except Exception:
            pass
    return gone


async def prune():
    while True:
        for cid in await off_loop(_prune_once):
            _META.pop(cid, None); _EVENTS.pop(cid, None); _SET["cards"].pop(cid, None)
        await asyncio.sleep(6 * 3600)


async def h_options(req):
    return web.Response(status=204)


def build_app():
    app = web.Application(middlewares=[gate], client_max_size=2 * 1024 * 1024)
    app.add_routes([
        web.get("/k/{cid}", h_get, name="card"), web.post("/k/{cid}/act/{action}", h_act, name="act"),
        web.post("/api/run", h_api_run), web.post("/api/new", h_api_new),
        web.post("/api/emit/{cid}", h_api_emit), web.get("/api/wait/{cid}", h_api_wait),
        web.get("/api/outbox", h_outbox), web.post("/api/outbox/fail", h_outbox_fail),
        web.post("/api/prompt", h_prompt), web.post("/api/notice", h_notice),
        web.get("/health", h_health), web.post("/admin/reload", h_reload),
        web.get("/api/cards", h_cards), web.post("/api/cards", h_cards), web.post("/api/setup/{app}", h_setup),
        web.post("/api/act/{app}", h_app_act),
    ])
    app.router.add_resource("/hook/{app}/{tail:.*}", name="hook").add_route("POST", h_hook)
    x = app.router.add_resource("/x/{app}/{tail:.*}", name="x")
    x.add_route("GET", h_x); x.add_route("POST", h_x)
    app.router.add_route("OPTIONS", "/{tail:.*}", h_options)

    async def _close(app):
        for name in list(MODS):
            await _stop_app(name)
        if _HTTP and not _HTTP.closed:
            await _HTTP.close()
    app.on_cleanup.append(_close)
    return app


async def start():
    """Bring the hub up. Returns the AppRunner (tests call this; main() then waits forever)."""
    global BOOT
    await off_loop(load_store)
    _load_settings(); _load_json(APPS_FILE, _TOGGLES); _load_json(SETUP_FILE, _SETUP)
    load_apps()
    r = web.AppRunner(build_app(), access_log=None); await r.setup()
    await web.TCPSite(r, CFG.get("bind") or "127.0.0.1", CFG["port"]).start()
    spawn(prune()); spawn(scheduled_pushes()); spawn(fold_loop())
    for name, mod in list(MODS.items()):
        if hasattr(mod, "startup"):
            try:
                await mod.startup()
            except Exception as e:
                log("startup error", name, repr(e))
    BOOT = False
    spawn(reconcile_runs())
    log("cardhub", VERSION, "up on", CFG["port"], "as uid", os.getuid())
    return r


async def main():
    await start()
    await asyncio.Event().wait()


if __name__ == "__main__":
    sys.modules["hub"] = sys.modules[__name__]
    asyncio.run(main())
