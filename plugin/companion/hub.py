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
  Telegram    /tg/<id> and /tg/<id>/say: Telegram's signed initData from an allowed user (tg.py), checked in
              the handler. The GET page is a loader with no card content and no key.

Listens on 127.0.0.1:<port> only; phones reach it over the tailnet via `tailscale serve`.
"""
import asyncio, atexit, base64, contextvars, hashlib, hmac, importlib, importlib.util, inspect, json, os, pkgutil, queue, random
import re, secrets, shutil, signal, sqlite3, sys, threading, time, uuid
from pathlib import Path
from aiohttp import web, ClientSession, ClientTimeout
from urllib.parse import urlparse
import tg

VERSION = "1.3.1"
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
# Hermes' API server key. Never read from Hermes' .env: the live-cards plugin reads it inside Hermes (get_secret) and
# hands it over at runtime (h_plugin_secrets, memory only). "api_key" in config.json is only for an owner who runs this
# service without the plugin and puts their key there by hand.
API_KEY = str(CFG.get("api_key") or "")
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
    d = DATA / app
    if app not in _DIRS:       # made once, by the writer thread when called on the loop (it runs before any queued write into it)
        _DIRS.add(app); _io(lambda: d.mkdir(mode=0o700, parents=True, exist_ok=True))
    return d


_DIRS = set()


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def http():
    """The shared outbound ClientSession. Created lazily inside the running loop, closed on shutdown."""
    global _HTTP
    if _HTTP is None or _HTTP.closed:
        _HTTP = ClientSession(timeout=ClientTimeout(total=30))
    return _HTTP


async def off_loop(fn, *a):
    """Run blocking work (file scans, SQLite, big reads) in the default thread pool. Queued writes land first,
    so a worker that reads a file back never sees it stale."""
    await flush()
    return await asyncio.get_running_loop().run_in_executor(None, fn, *a)


# ---------------- disk writes never run on the event loop ----------------
# Memory is the working copy (_META, _EVENTS, settings, toggles, setup); disk is the durable one. A write made
# on the loop is handed to ONE writer thread, so writes stay in order and no request waits on a slow disk.
# Every HTTP response waits for the queue to drain first (see gate), so "200" still means "it is on disk".
_WQ = queue.Queue()
_WRITER = []


def _on_loop():
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def _writer():
    while True:
        job = _WQ.get()
        try:
            job()
        except Exception as e:
            log("disk write failed", repr(e))
        finally:
            _WQ.task_done()


def _io(job):
    """Do a disk write: at once when called from a worker thread or before the loop runs, else on the writer thread."""
    if not _on_loop():
        return job()
    if not _WRITER:
        t = threading.Thread(target=_writer, name="cardhub-writer", daemon=True); t.start(); _WRITER.append(t)
        atexit.register(_drain)         # a clean exit never drops a queued write
    _WQ.put(job)


def _drain(timeout=5.0):
    end = time.time() + timeout
    while _WQ.unfinished_tasks and time.time() < end:
        time.sleep(0.01)


async def flush():
    """Wait (without blocking the loop) until every queued write is on disk."""
    if _WQ.unfinished_tasks:
        await asyncio.get_running_loop().run_in_executor(None, _WQ.join)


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
    """Atomic write, mode 0600 from the first byte (never a moment where the file is world-readable).
    Called on the event loop it returns at once and the write happens on the writer thread, in order."""
    _io(lambda: _write_now(path, text))


def _write_now(path, text):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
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


def _append_now(path, line):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(line)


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
    return any(k in hd for k in ("X-Forwarded-For", "X-Forwarded-Host", "X-Real-IP", "Cf-Connecting-IP", "Tailscale-User-Login", "Tailscale-User-Name", "Forwarded"))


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
    """The card's folder (created by the first write, on the writer thread: never on the loop)."""
    _check(cid)
    return CARDS / cid


_LOADED = False      # load_store() has read every card: from then on memory is the whole truth


def _cold(fn, *a):
    """A disk read for code that runs before the store is loaded (import time, unit tests, a CLI): never on the loop."""
    assert not (_LOADED and _on_loop()), "disk read on the event loop"
    return fn(*a)


def meta(cid):
    """A copy of the card's meta ({} if it doesn't exist). Reading an unknown id never creates anything.
    Once the store is loaded this is memory only: no file is touched on the event loop."""
    _check(cid)
    if cid not in _META:
        if _LOADED and _on_loop():
            return {}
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
    _META[cid] = dict(m); _wake(cid)
    for k in (cid, *SUMMARISERS):      # only this card and the ones that summarise others (never every card's cache)
        _STATE.pop(k, None)


def upd(cid, **kw):
    m = meta(cid); m.update(kw); save_meta(cid, m); return m


def _read_events(cid):
    p = CARDS / cid / "events.jsonl"
    ev = []
    if p.exists():
        for line in open(p):
            try:
                ev.append(json.loads(line))
            except ValueError:
                pass
    return ev


def events(cid):
    """The card's event log. Loaded with the store at startup; after that it is memory only."""
    _check(cid)
    if cid not in _EVENTS:
        _EVENTS[cid] = [] if (_LOADED and _on_loop()) else _cold(_read_events, cid)
    return _EVENTS[cid]


def emit(cid, kind, text="", **extra):
    rec = {"t": time.time(), "kind": kind, "text": text, **extra}
    ev = events(cid)
    p, line = cdir(cid) / "events.jsonl", json.dumps(rec) + "\n"
    _io(lambda: _append_now(p, line))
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
    """Blocking: read every card's meta and event log once. Called off-loop at startup."""
    global _LOADED
    for d in CARDS.iterdir() if CARDS.exists() else []:
        p = d / "meta.json"
        if d.is_dir() and p.exists() and ID_RE.fullmatch(d.name):
            try:
                _META[d.name] = json.load(open(p))
                _EVENTS[d.name] = _read_events(d.name)
            except Exception:
                pass
    for f in TPL.glob("*.*"):       # templates too: a card is rendered from memory unless its template changed on disk
        try:
            _tpl_text(f)
        except OSError:
            pass
    _load_settings(); _load_json(APPS_FILE, _TOGGLES); _load_json(SETUP_FILE, _SETUP); _load_json(PENDING_FILE, _PENDING)
    _LOADED = True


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


_TPL = {}      # template path -> (mtime, text): re-read only when the file changed
_STARTING = contextvars.ContextVar("cardhub_starting", default=False)     # inside an app's startup(): refresh, don't re-post


def _tpl_text(path):
    mt = os.stat(path).st_mtime_ns
    hit = _TPL.get(str(path))
    if not hit or hit[0] != mt:
        hit = _TPL[str(path)] = (mt, Path(path).read_text())
    return hit[1]


def card_file(cid, post=""):
    """Each posting of a card into the chat has its own file, so every copy knows which posting it is."""
    return OUT / (f"{cid}.{post}.html" if post else f"{cid}.html")


def write_card(cid, template, out_name=None, extra=None, post=None, folded=False):
    """Render a card file (0600). The only credential in it is this card's own scoped token.
    post: which posting this file belongs to (default: the card's current one). folded: an older posting's file
    is rewritten to start folded, so a superseded copy never makes a request until it is tapped."""
    m = meta(cid)
    post = (m.get("post") or "") if post is None else post
    html = _tpl_text(find_template(template))
    kind = m.get("kind") or template.rsplit(".", 1)[0]
    mod = APPS.get(kind)
    mod = mod or off_kind(kind)
    boot = {"base": BASE, "id": cid, "tok": card_token(cid), "kind": kind, "title": m.get("title") or kind.title(),
            "icon": getattr(mod, "ICON", None) or ICONS.get(kind, "◻️"), "post": post, **({"folded": True} if folded else {}),
            **(extra or {})}
    head = f'<meta http-equiv="Content-Security-Policy" content="{csp()}">'
    if "<!--GLASS-->" in html:      # shared design layer (templates/_glass.css)
        html = html.replace("<!--GLASS-->", head + "<style>" + _tpl_text(TPL / "_glass.css") + "</style>", 1)
    else:
        html = html.replace("<head>", "<head>" + head, 1)
    if "<!--GLASSJS-->" in html:    # shared runtime: auth'd fetch, governor, header + settings face
        html = html.replace("<!--GLASSJS-->", "<script>window.__CARD__=" + _js(boot) + ";</script><script>"
                            + _tpl_text(TPL / "_glass.js") + "</script>", 1)
    # legacy placeholders, for third-party templates: __KEY__ is the scoped card token, never the admin key
    html = html.replace("__BASE__", BASE).replace("__ID__", cid).replace("__KEY__", boot["tok"])
    out = OUT / out_name if out_name else card_file(cid, post)
    write_private(out, html)
    return str(out)


def repost(cid, template=None):
    """A fresh copy of this card for the chat: a new post id in a file of its own. The copy posted before it is
    superseded: its file is rewritten to start folded, and its polls are answered "retired" without any work."""
    m = meta(cid)
    template = template or m.get("template") or f"{m.get('kind')}.html"
    old, post = m.get("post") or "", secrets.token_hex(3)
    upd(cid, post=post)
    if m.get("card"):
        write_card(cid, template, post=old, folded=True)
    path = write_card(cid, template)
    upd(cid, card=path, template=template)
    return path


def new_card(kind, title, template="job.html", cid=None, **kw):
    cid = cid or f"{kind}_{uuid.uuid4().hex[:10]}"
    m = {"id": cid, "kind": kind, "title": title, "phase": "running", "created": time.time(), "template": template, **kw}
    save_meta(cid, m)
    m = upd(cid, card=write_card(cid, template))
    return cid, m["card"]


def singleton(kind, title, template):
    """Open (creating once) a keep-forever card whose id is its kind. Returns {"id", "card"}.
    Opened for the chat it is a new posting (see repost); from an app's startup() the current file is only refreshed."""
    if not meta(kind):
        new_card(kind, title, template=template, cid=kind, keep=True)
    if _STARTING.get():
        path = write_card(kind, template)
        if meta(kind).get("card") != path:
            upd(kind, card=path, keep=True)
    else:
        path = repost(kind, template)
    return {"id": kind, "card": path}


async def run_startup(name, mod):
    """An app's startup(), marked so singleton() refreshes files in place instead of minting a new posting."""
    tok = _STARTING.set(True)
    try:
        await mod.startup()
    finally:
        _STARTING.reset(tok)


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
PLUGIN_CAPS = set()    # what that plugin said it enforces: "ro" (read-only runs), "fence2" (every browser tool), "host" (host isolation)
RO_PREFIX = "lc-ro-"   # session id prefix of a read-only run: the plugin's pre_tool_call guard keys on it


def plugin_connected():
    return time.time() - PLUGIN_SEEN < 40


def ro_guard():
    """Is the thing that keeps a read-only run read-only actually there? (The plugin, connected, with the guard.)"""
    return plugin_connected() and "ro" in PLUGIN_CAPS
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


async def push(text, card=None, *, kind=None, cid=None, level="info", marker=None, force=False):
    """Tell the user something outside a turn. Never await this inside a request handler: spawn() it.

    failure / action -> a real phone push (`hermes send -t push`), because the user has to notice.
    info             -> the Hermes plugin posts the card straight into the chat with ctx.post_card (no model
                        turn, no throwaway push session); falls back to a push if the plugin isn't connected.
    """
    if kind is None and cid:
        kind = meta(cid).get("kind")
    if not force and not push_allowed(kind, cid, level):      # force: the user asked for this card just now (inbox "Open card")
        log("push held by settings:", kind or "-", level, text[:60]); return False
    if level == "info" and card and plugin_connected() and "host" not in PLUGIN_CAPS:
        global _OUT_SEQ
        _OUT_SEQ += 1
        OUTBOX.append({"i": _OUT_SEQ, "text": text[:1900], "card": card, "cid": cid, "kind": kind, "marker": marker, "t": time.time()})
        del OUTBOX[:-50]
        _wake("__outbox__"); return True
    return await phone_push(text, card, marker)


PUSH = {"ok": None, "target": "", "why": "", "ts": 0.0}     # ok None = not known yet; False is shown on cards and in /health


def push_targets():
    """`hermes send -t` targets to try, in order: config "push_target" (a string or a list), default ["push"]
    (the official hermes-mobile-app-connector plugin, installed by default on Hermes 0.23.6+)."""
    t = CFG.get("push_target")
    out = [str(x).strip() for x in (t if isinstance(t, list) else [t] if t else []) if re.fullmatch(r"[A-Za-z0-9_.:#@+\-]{1,120}", str(x).strip())]
    return out or ["push"]


def _push_why(text):
    t = " ".join(str(text or "").split())
    if "Unknown or unregistered" in t or "unregistered plugin platform" in t:
        return "Hermes has no push target: the hermes-mobile-app-connector plugin is not installed or not enabled"
    if "not configured" in t or "No home channel" in t or "no targets found" in t or "No live adapter" in t:
        return "no phone is paired with Hermes yet (open the Hermes mobile app and pair it)"
    return (t.replace("hermes send:", "").strip()[:160] or "hermes send failed")


def _set_push(ok, target="", why=""):
    was = PUSH["ok"]
    PUSH.update(ok=ok, target=target if ok else "", why="" if ok else why, ts=time.time())
    if was != ok:
        log("push", f"available via {target}" if ok else f"UNAVAILABLE: {why}")
        changed()


async def _hermes(*args, timeout=90):
    p = await asyncio.create_subprocess_exec(HERMES, *args, cwd=str(Path.home()), stdin=asyncio.subprocess.DEVNULL,
                                             stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await asyncio.wait_for(p.communicate(), timeout)
    return p.returncode, out.decode(errors="ignore")


async def push_probe():
    """Is any push target usable? `hermes send --list <platform>` exits 0 when the platform exists and has somewhere
    to send. Run at startup and now and then, so a card can say "push unavailable" before a push is ever lost."""
    if CFG.get("push") is False:
        return
    why = ""
    for t in push_targets():
        try:
            code, out = await _hermes("send", "--list", t.split(":")[0], timeout=60)
        except Exception as e:
            code, out = 1, f"couldn't run hermes ({type(e).__name__})"
        if code == 0:
            return _set_push(True, t)
        why = why or _push_why(out)
    _set_push(False, why=why)


async def phone_push(text, card=None, marker=None):
    """A real phone push through the first target that takes it. Never silent: a failure is logged, remembered in
    PUSH and shown on the cards."""
    body = text + (f"\n\n::preview{{file=\"{card}\"}}" if card else "")
    targets = push_targets()
    if PUSH["ok"] and PUSH["target"] in targets:      # the one that worked last time goes first
        targets = [PUSH["target"]] + [t for t in targets if t != PUSH["target"]]
    why = ""
    for t in targets:
        since = time.time()
        try:
            code, out = await _hermes("send", "-t", t, body)
        except Exception as e:
            code, out = 1, f"couldn't run hermes ({type(e).__name__})"
        if code == 0:
            _set_push(True, t)
            if marker:
                spawn(cleanup_push_sessions(marker, body, since))
            return True
        why = why or _push_why(out)
    _set_push(False, why=why)
    return False


def push_note():
    """What a card shows when pushes can't be delivered, or None."""
    if PUSH["ok"] is False and CFG.get("push") is not False:
        return {"ok": False, "why": PUSH["why"]}
    return None


def set_fence(name, on):
    if FENCE.get(name) != bool(on):
        FENCE[name] = bool(on); _wake("__outbox__")


async def scheduled_pushes():
    """Daily "send me this card at HH:MM" for the one-per-install cards. Honours push policy and mute."""
    sent, tick = {}, 0
    while True:
        await asyncio.sleep(20)
        tick += 1
        if tick % 30 == 0 and PUSH["ok"] is not True:      # every 10 minutes while push is down: has it come back?
            spawn(push_probe())                            # (while it works, every real push re-checks it for free)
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
                    spawn(push(f"{m.get('title') or kind.title()}: your daily card", repost(cid, tpl), kind=kind, cid=cid,
                               level="action", marker=f"{m.get('title') or kind.title()}: your daily card"))
        except Exception as e:
            log("scheduled push error", repr(e))


# ---------------- fold away: cards the chat has moved on from stop costing anything ----------------
# A card is one-and-done: a few messages later nobody scrolls back to it. Every 15s we read Hermes' state.db
# (read-only, only the rows added since last time) and count the user's messages after each card was posted.
# The card's poll then says "retired", and the card folds to its header and makes zero requests.
FOLD_FILE = DATA / "fold.json"
FOLD = {"last_id": None, "cards": {}}      # cards: "<cid>" or "<cid>.<post>" -> {"s": session id, "m": message id of the post, "n": user messages since}
FOLD_EVERY = float(CFG.get("fold_interval") or 15)
FINISHED = {"done", "ended", "completed", "saved", "cancelled", "sent", "discarded", "gaveup", "failed", "stopped", "expired"}
_CARD_REF = re.compile(re.escape(str(OUT)) + r"/([A-Za-z0-9_\-]{2,80}(?:\.[0-9a-f]{6})?)\.html")


def _posted_paths(role, content, kind, dmeta):
    """Card files this message put in the chat. Two shapes: an assistant message with the ::preview line in its
    text, and a card the plugin posted with ctx.post_card, which Hermes stores as a role "user" row with
    display_kind "plugin_card", a placeholder as content, and the file path in display_metadata (JSON):
    {"plugin_card": {"directive": {"name": "preview", "attrs": {"file": "<path>"}}}}."""
    if kind == "plugin_card":
        try:
            f = ((json.loads(dmeta or "{}").get("plugin_card") or {}).get("directive") or {}).get("attrs", {}).get("file")
        except (ValueError, AttributeError):
            f = None
        return set(_CARD_REF.findall(str(f))) if f else set()
    if role == "assistant" and isinstance(content, str) and str(OUT) in content:
        return set(_CARD_REF.findall(content))
    return set()


def _fold_scan():
    """Blocking (worker thread). Incremental: reads only messages with id > last_id, never the whole table."""
    if not STATE_DB.exists():
        return False
    db = sqlite3.connect(f"file:{STATE_DB}?mode=ro", uri=True, timeout=2)
    try:
        if FOLD["last_id"] is None:      # first run: start near the end
            top = db.execute("select max(id) from messages").fetchone()[0] or 0
            FOLD["last_id"] = max(0, int(top) - 400)
        have = {r[1] for r in db.execute("pragma table_info(messages)")}       # older Hermes: no display_* columns
        extra = ", display_kind, display_metadata" if {"display_kind", "display_metadata"} <= have else ", null, null"
        changed = False
        while True:
            rows = db.execute(f"select id, session_id, role, content{extra} from messages where id > ? order by id limit 2000", (FOLD["last_id"],)).fetchall()
            for mid, sid, role, content, kind, dmeta in rows:
                FOLD["last_id"] = mid
                posted = _posted_paths(role, content, kind, dmeta)
                for cid in posted:
                    FOLD["cards"][cid] = {"s": sid, "m": mid, "n": 0}; changed = True     # the latest post wins
                if role == "user" and not kind and not posted:      # a row with a display_kind is a note or a card, not the user typing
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
    await off_loop(_fold_load)
    while True:
        try:
            if await off_loop(_fold_scan):
                for cid in [c for c in FOLD["cards"] if c.split(".")[0] not in _META]:
                    FOLD["cards"].pop(cid, None)        # pruned cards
                write_private(FOLD_FILE, json.dumps(FOLD))
        except Exception as e:
            log("fold scan error", repr(e))
        await asyncio.sleep(FOLD_EVERY)


def fold_state(cid, m, st=None, post=None):
    """(retired, msgs_after) for one posting of a card. An older posting than the card's current one is always
    retired: only the newest copy of a card is ever live. A card never posted in a tracked chat has no count:
    only the battery governor applies."""
    cur = m.get("post") or ""
    if (post or "") != cur:
        return True, None
    c = FOLD["cards"].get(f"{cid}.{cur}" if cur else cid)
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


async def cleanup_run_sessions(run_id, sid=None, delay=20):
    """A run's session id is its run_id unless we chose one (sid). Also removes subagent children of it."""
    try:
        await asyncio.sleep(delay)
        ids = [run_id] + ([sid] if sid else [])
        kids = [k for i in ids for k in await off_loop(_state_db_rows, "select id from sessions where parent_session_id=?", (i,))]
        await delete_sessions(kids + ids)
        log("cleanup run", run_id, "children", len(kids))
    except Exception as e:
        log("cleanup run error", repr(e))


# `hermes send` doesn't say which session it stored a push in, so right after a send we look for the one new push
# session holding exactly the text we sent, and remember its id. Only ids remembered here are ever deleted.
PUSH_FILE = DATA / "push_sessions.json"      # {marker: [session ids this service created, oldest first]}
_PUSH_IDS = None
_PUSH_LOCK = asyncio.Lock()


def _push_load():
    try:
        d = json.loads(PUSH_FILE.read_text())
        return {str(k): [str(i) for i in v] for k, v in d.items() if isinstance(v, list)}
    except Exception:
        return {}


async def cleanup_push_sessions(marker, body, since, keep_last=1, delay=30):
    """Remember the push session our own send just created, then delete the older ones we created for the same marker,
    keeping the newest keep_last. If the new session can't be told apart, nothing is remembered. A chat the user has
    written in is never deleted."""
    global _PUSH_IDS
    try:
        async with _PUSH_LOCK:
            if _PUSH_IDS is None:
                _PUSH_IDS = await off_loop(_push_load)
            known = {i for v in _PUSH_IDS.values() for i in v}
            new = [i for i in await off_loop(_state_db_rows,
                                             "select distinct s.id from sessions s join messages m on m.session_id=s.id "
                                             "where s.source='push' and s.started_at>=? and m.role='assistant' and m.content=?",
                                             (since, body)) if i not in known]
            if len(new) != 1:
                return
            _PUSH_IDS.setdefault(marker, []).append(new[0])
            while len(_PUSH_IDS) > 300:
                _PUSH_IDS.pop(next(iter(_PUSH_IDS)))
            write_private(PUSH_FILE, json.dumps(_PUSH_IDS))
        await asyncio.sleep(delay)
        async with _PUSH_LOCK:
            ids = _PUSH_IDS.get(marker, [])
            old = ids[:-keep_last] if keep_last else list(ids)
            if not old:
                return
            _PUSH_IDS[marker] = ids[len(old):]
            write_private(PUSH_FILE, json.dumps(_PUSH_IDS))
            used = await off_loop(_state_db_rows, "select distinct session_id from messages where role='user' and session_id in (%s)"
                                  % ",".join("?" * len(old)), tuple(old))
            await delete_sessions([i for i in old if i not in used])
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


class ReadOnlyUnavailable(RuntimeError):
    """A read-only run was asked for, and nothing is in place to enforce it. Nothing was started (or it was stopped)."""


async def start_run(prompt, on_event, on_done, idem=None, read_only=False):
    """Start a Hermes run; stream its events to on_event(ev) and call on_done(status, output). Returns run_id.

    read_only=True: /v1/runs has no per-run toolset or tool allowlist, and Hermes' approval gate does not cover
    mail, MCP or connector write tools. So the run is given a session id of our own (RO_PREFIX...), and the
    live-cards plugin's pre_tool_call hook refuses every tool in such a session that is not on the read-only
    allowlist. It is refused here unless that plugin is connected and says it has the guard, and it is stopped
    at once if Hermes did not put the run under the session id we asked for."""
    body, sid = {"input": prompt}, None
    if read_only:
        if not ro_guard():
            raise ReadOnlyUnavailable("the live-cards plugin is not connected to Hermes, and it is what keeps this run read-only")
        sid = RO_PREFIX + uuid.uuid4().hex
        body["session_id"] = sid
    st, r = await api_call("POST", "/v1/runs", body, headers={"Idempotency-Key": idem or uuid.uuid4().hex})
    if st >= 300 or not r.get("run_id"):
        raise RuntimeError(f"run start failed {st}: {str(r)[:200]}")
    rid = r["run_id"]
    if read_only:
        try:
            _, d = await api_call("GET", f"/v1/runs/{rid}", timeout=10)
        except Exception:
            d = {}
        if (r.get("session_id") or d.get("session_id")) != sid:
            await run_control(rid, "stop")
            spawn(cleanup_run_sessions(rid, sid))
            raise ReadOnlyUnavailable("this Hermes did not run it under the read-only session, so it was stopped")
    spawn(follow_run(rid, on_event, on_done, sid))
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


async def follow_run(rid, on_event, on_done, sid=None):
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
            spawn(cleanup_run_sessions(rid, sid))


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
        return web.Response(status=503, text="Job cards need Hermes' API server: turn it on in Hermes (API_SERVER_KEY) and restart "
                                             "Hermes; the live-cards plugin hands the key to this service")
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
                await run_startup(name, MODS[name])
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
    out = [{**JOB_ENTRY, "ready": True, "hidden": False, "line": "", "confirm": None, "requires": [
        {"id": "api", "label": "Hermes API server key", "ok": bool(API_KEY), "optional": True, "section": None,
         "why": "Lets Hermes hand a whole task to a background run that drives its own card."}]}]
    for name, mod in CATALOG.items():
        if name in SERVER_ONLY:
            continue
        reqs = await requirements(name)
        tier = app_tier(mod)
        ready = all(r["ok"] or r["optional"] for r in reqs)
        out.append({"name": name, "title": app_title(mod), "icon": getattr(mod, "ICON", "◻️"), "tier": tier,
                    "blurb": str(getattr(mod, "BLURB", ""))[:160], "enabled": name in MODS, "locked": tier == "core",
                    "open": bool(getattr(mod, "OPEN", hasattr(mod, "CID"))), "ready": ready,
                    # HIDE_UNTIL_READY: no row, no badge and no "needs setup" count until its requirements pass:
                    # just one quiet line (STORE_LINE) with a Set up button
                    "hidden": bool(getattr(mod, "HIDE_UNTIL_READY", False)) and not ready,
                    "line": str(getattr(mod, "STORE_LINE", ""))[:160], "confirm": confirm_bundle(name),
                    "requires": [{k: r[k] for k in ("id", "label", "why", "ok", "optional", "section")} for r in reqs]})
    out.sort(key=lambda c: (TIER_ORDER[c["tier"]], c["title"].lower()))
    return out


# Guided setup may save plain values an app declares in SETUP = [{"id", "label", "hint"?, "type"?, "pattern"?}].
# Never secrets (those are Hermes plugin settings the user enters) and never anything the hub would execute.
FORBIDDEN_SETUP = re.compile(r"key|token|secret|password|passwd|command|cmd|script|exec", re.I)


# Sensitive values (SETUP field "confirm": True, and anything that names a service address) decide where a call,
# a token or a deploy goes. The agent may only PROPOSE them: the change is staged and applied by the user's tap on
# a confirm face that shows the old value next to the new one (act setup_confirm, card token only).
PENDING_FILE = DATA / "setup_pending.json"     # {app: {"nonce", "at", "changes": {id: value}}}
_PENDING = {}
_ADDRESS = re.compile(r"(^|_)(url|uri|base|origin|endpoint|webhook|address|host)($|_)", re.I)


def setup_fields(name):
    mod = CATALOG.get(name)
    return {f["id"]: f for f in (getattr(mod, "SETUP", None) or []) if isinstance(f, dict) and f.get("id")}


def sensitive(f):
    return bool(f.get("confirm")) or bool(_ADDRESS.search(str(f.get("id") or "")))


def _show_value(v):
    return ", ".join(str(x) for x in v)[:300] if isinstance(v, list) else ("" if v is None else str(v)[:300])


def confirm_bundle(name):
    """What a confirm face shows for this app's staged changes, or None."""
    p = _PENDING.get(name)
    fields = setup_fields(name)
    if not p or not p.get("changes") or name not in CATALOG:
        return None
    cur = conf(name)
    return {"app": name, "title": app_title(CATALOG[name]), "nonce": p["nonce"], "at": p.get("at", 0),
            "items": [{"id": k, "label": str((fields.get(k) or {}).get("label") or k)[:60], "old": _show_value(cur.get(k)),
                       "new": _show_value(v)} for k, v in p["changes"].items()]}


def setup_save(name, values, tapped=False):
    """Validate and save guided-setup values. Returns (stored values, ids staged for the user's confirm tap)."""
    mod = CATALOG.get(name)
    fields = setup_fields(name)
    if mod is None or not fields:
        raise web.HTTPNotFound(text="that card has nothing to set up this way")
    store, staged = dict(_SETUP.get(name) or {}), {}
    for k, v in (values or {}).items():
        f = fields.get(k)
        if f is None or FORBIDDEN_SETUP.search(k):
            raise web.HTTPBadRequest(text=f"'{k}' can't be set here. Secrets are Hermes plugin settings the user enters (hermes plugins config live-cards); commands "
                                          f"stay in config.json. Settable: {', '.join(sorted(fields)) or 'nothing'}")
        if v in (None, "", []):
            v = None
        else:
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
        if sensitive(f) and not tapped:
            if v != conf(name).get(k) and not (v is None and k not in conf(name)):
                staged[k] = v
            continue
        store.pop(k, None) if v is None else store.__setitem__(k, v)
    _SETUP[name] = store
    write_private(SETUP_FILE, json.dumps(_SETUP, indent=1))
    if staged:
        old = (_PENDING.get(name) or {}).get("changes") or {}
        _PENDING[name] = {"nonce": secrets.token_hex(8), "at": time.time(), "changes": {**old, **staged}}
        write_private(PENDING_FILE, json.dumps(_PENDING, indent=1))
    changed()
    return store, sorted(staged)


def setup_decide(name, nonce, ok):
    """The user's tap on a confirm face: apply the staged changes exactly as shown, or drop them."""
    p = _PENDING.get(name)
    if not p or not _eq(str(nonce or ""), p["nonce"]):
        raise web.HTTPConflict(text="That change is no longer waiting. Look at the card again.")
    _PENDING.pop(name, None)
    write_private(PENDING_FILE, json.dumps(_PENDING, indent=1))
    if ok:
        store = dict(_SETUP.get(name) or {})
        for k, v in p["changes"].items():
            store.pop(k, None) if v is None else store.__setitem__(k, v)
        _SETUP[name] = store
        write_private(SETUP_FILE, json.dumps(_SETUP, indent=1))
        log("setup confirmed by a tap:", name, sorted(p["changes"]))
    changed()
    return "saved" if ok else "dropped"


# ---------------- secrets: handed over by the live-cards plugin (from Hermes), or the owner's own config.json ----------------
# This service never reads Hermes' .env, auth.json or vault for a secret. The plugin declares each one in its plugin.yaml
# (config_schema, type secret), reads it inside Hermes with agent.secret_scope.get_secret and hands it over here on
# loopback with the admin key (h_plugin_secrets). It is kept in memory only, never written to disk, a card or a log.
# Telegram's bot token is never handed over at all: only the key its Mini App signatures are checked with (tg.py).
TOKENS = {      # what a card calls a token -> (env name of the id that goes with it, env name of the secret)
    "twilio": ("LIVE_CARDS_TWILIO_ACCOUNT_SID", "LIVE_CARDS_TWILIO_AUTH_TOKEN"),
    "elevenlabs": (None, "LIVE_CARDS_ELEVENLABS_API_KEY"),
    "calendar": (None, "LIVE_CARDS_CALENDAR_ICS_URL"),
    "github": (None, "LIVE_CARDS_GITHUB_TOKEN"),
    "coolify": (None, "LIVE_CARDS_COOLIFY_TOKEN"),
}
HANDED_NAMES = frozenset({"API_SERVER_KEY"} | {n for pair in TOKENS.values() for n in pair if n})
_HANDED = {}                                  # env name -> value, from the plugin; memory only
_HANDED_AT = {"t": 0.0}                       # when the plugin last handed secrets over (0: not since this start)
_TG = {"key": b"", "users": ""}               # Telegram: webapp_key(bot token) and Hermes' TELEGRAM_ALLOWED_USERS


def token_setting(token):
    """The Hermes setting a token is entered in, for setup messages: `hermes plugins config live-cards`."""
    return TOKENS.get(token, (None, ""))[1]


async def h_plugin_secrets(req):
    """POST /api/plugin/secrets {values: {NAME: value}, api_url?, tg?: {key (hex), users}}. Admin only (the plugin).
    Replaces what was handed over before. Answers with the names it holds, never a value."""
    global API_KEY, API
    b = await req.json()
    vals = b.get("values") if isinstance(b.get("values"), dict) else {}
    _HANDED.clear()
    _HANDED.update({k: str(v) for k, v in vals.items() if k in HANDED_NAMES and isinstance(v, str) and v.strip()})
    had_key = bool(API_KEY)
    API_KEY = _HANDED.get("API_SERVER_KEY") or str(CFG.get("api_key") or "")
    AUTH["Authorization"] = f"Bearer {API_KEY}"
    url = str(b.get("api_url") or "").strip().rstrip("/")
    if url and urlparse(url).scheme in ("http", "https") and urlparse(url).hostname in ("127.0.0.1", "localhost", "::1"):
        API = url                              # Hermes' API server is local; a remote address is never taken from here
    tg_in = b.get("tg") if isinstance(b.get("tg"), dict) else {}
    try:
        _TG["key"] = bytes.fromhex(str(tg_in.get("key") or ""))
    except ValueError:
        _TG["key"] = b""
    _TG["users"] = str(tg_in.get("users") or "")[:2000]
    _HANDED_AT["t"] = time.time()
    _SECRETS.clear()
    if API_KEY and not had_key:
        spawn(reconcile_runs())               # run cards left live by a restart can be re-attached now
    changed()
    return web.json_response({"ok": True, "names": sorted(_HANDED), "telegram": bool(_TG["key"])})


PY = CFG.get("hermes_python") or sys.executable
VAULT_IO = str(H / "vault_io.py")


async def vault_io(cmd, payload=None, timeout=30):
    """Run vault_io.py under Hermes' python: the vault card's save. Returns its JSON; any failure -> {"ok": False,
    "error"}. Nothing here ever reads anything back out of the vault."""
    if cmd != "save":
        return {"ok": False, "error": "unsupported"}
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


def norm_origin(url):
    """scheme://host[:port], lower-case, default ports (80, 443) dropped. "" unless it is a plain http(s) origin:
    userinfo (https://good.example@evil.example) is refused, never guessed at."""
    from urllib.parse import urlsplit
    try:
        u = urlsplit(str(url or "").strip())
        port = u.port
    except ValueError:
        return ""
    if u.scheme.lower() not in ("http", "https") or not u.hostname or u.username is not None or u.password is not None:
        return ""
    scheme, host = u.scheme.lower(), u.hostname.lower()
    host = f"[{host}]" if ":" in host else host
    return f"{scheme}://{host}" + (f":{port}" if port and port != {"http": 80, "https": 443}[scheme] else "")


_site = norm_origin
ORIGIN_TOKEN = {"https://api.twilio.com": "twilio", "https://api.elevenlabs.io": "elevenlabs",
                "https://calendar-feed.invalid": "calendar", "https://api.github.com": "github"}


def _cfg_secret(origin):
    for k, v in (CFG.get("secrets") or {}).items():
        if norm_origin(k) and norm_origin(k) == norm_origin(origin) and isinstance(v, dict) and v.get("password"):
            return {"identifier": str(v.get("identifier") or ""), "password": str(v["password"])}
    return None


def _handed_secret(token):
    ident_env, secret_env = TOKENS.get(token, (None, None))
    if not secret_env or not _HANDED.get(secret_env):
        return None
    if ident_env and not _HANDED.get(ident_env):
        return None
    return {"identifier": _HANDED.get(ident_env, "") if ident_env else "", "password": _HANDED[secret_env]}


_SECRETS = {}      # (origin, token) -> (expires, secret): only while a long task asked for a short lease (ttl)


def vault_changed():
    _SECRETS.clear()
    changed()


def forget_secrets():
    _SECRETS.clear()


async def has_secret(origin, kind="api", token=None):
    """Is a token for exactly this origin there: in config.json "secrets" (the owner's own file), or handed over by the
    plugin under its Hermes setting (TOKENS; `token` names it when the origin is the user's own, e.g. Coolify)?
    kind "login" (a website password) is always False: this service never reads one."""
    if kind != "api" or not norm_origin(origin):
        return False
    return bool(_cfg_secret(origin) or _handed_secret(token or ORIGIN_TOKEN.get(norm_origin(origin), "")))


async def get_secret(origin, kind="api", ttl=0, token=None):
    """{"identifier", "password"} for exactly this origin, or None. Never logged, written to a card, or returned over
    HTTP. ttl > 0 keeps it for that many seconds (max 300) while a live call polls its provider."""
    o = norm_origin(origin)
    if kind != "api" or not o:
        return None
    key = (o, token or "")
    hit = _SECRETS.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    val = _cfg_secret(origin) or _handed_secret(token or ORIGIN_TOKEN.get(o, ""))
    if val and ttl > 0:
        _SECRETS[key] = (time.time() + min(float(ttl), 300.0), val)
    return val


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
    The inbox card never gets another card's token: it asks the hub to press one of these exact actions
    (apps/inbox.py), and anything that needs a tap (needs_tap) is only ever pressed in the owner card itself.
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
    for name in list(_PENDING):                # sensitive setup values the agent proposed: confirmed only in a card
        cb = confirm_bundle(name)
        if cb and "cards" in _META:
            items.append({"id": f"setup:{name}:{cb['nonce']}", "app": "cards", "app_label": "Setup", "owner_cid": "cards",
                          "title": f"Confirm a change to {cb['title']} setup", "updated": cb["at"], "low_risk": False,
                          "why": "\n".join(f"{i['label']}: {i['old'] or 'not set'} → {i['new'] or 'not set'}" for i in cb["items"]),
                          "actions": [{"label": "Review", "action": "setup_confirm", "payload": {}, "style": "orange"}]})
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
            spawn(run_startup(n, MODS[n]), app=n)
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
        c["settable"] = [{**{k: f.get(k) for k in ("id", "label", "hint", "type") if f.get(k)}, **({"needs_confirm": True} if sensitive(f) else {})}
                         for f in (getattr(mod, "SETUP", None) or [])]
        c["agent_actions"] = list(getattr(mod, "AGENT_ACTIONS", ()))
    return web.json_response({"cards": cards, "push": {k: PUSH[k] for k in ("ok", "target", "why")}})


async def h_setup(req):
    """POST /api/setup/<app> {values?, verify?}: save guided-setup values (non-secret, declared by the app), then
    report what is still missing. verify=true also runs each requirement's real round-trip check."""
    name = req.match_info["app"]
    if name not in CATALOG or name in SERVER_ONLY:
        raise web.HTTPNotFound(text="no such card")
    b = await req.json() if req.can_read_body else {}
    b = b if isinstance(b, dict) else {}
    saved, staged = setup_save(name, b["values"]) if b.get("values") else (None, [])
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
    if staged:      # the agent proposed a sensitive value: nothing changed until the user confirms it in a card
        out["needs_confirm"] = staged
    out["confirm"] = confirm_bundle(name)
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
    PLUGIN_CAPS.clear(); PLUGIN_CAPS.update(c for c in req.query.get("caps", "").split(",") if c)
    since = int(req.query.get("since", 0))
    fence = req.query.get("fence", "")
    end = time.time() + 25
    while True:
        items = [o for o in OUTBOX if o["i"] > since]
        cur = "1" if FENCE["browser"] else "0"
        left = end - time.time()
        if items or cur != fence or left <= 0:
            PLUGIN_SEEN = time.time()
            return web.json_response({"items": items, "seq": _OUT_SEQ, "fence": {"browser": FENCE["browser"]},
                                      "secrets": _HANDED_AT["t"] > 0, "version": VERSION})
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


# ---------------- Telegram: a card opened from a web_app button (tg.py) ----------------
_SAID = {}      # outbox item -> did the plugin's ctx.inject_message take it
_TG_LAST = {}   # Telegram user -> time of their last model-turn button (one a second at most)


def tg_conf():
    """(telegram config, the Mini App signature key the plugin handed over, allowed user ids). No file is read:
    without the plugin there is no key, and Telegram cards don't open."""
    c = CFG.get("telegram") or {}
    return c, _TG["key"], tg.allowed(c, _TG["users"])


async def tg_user(init_data):
    """The allowed Telegram user behind this initData, else 403 (never saying why)."""
    _c, key, users = tg_conf()
    uid = tg.check(init_data, key, users)
    if uid is None:
        raise web.HTTPForbidden(text="forbidden")
    return uid


async def h_tg(req):
    """GET /tg/<cid>: the page a Telegram web_app button opens. No key and no card content: it posts Telegram's
    initData back. POST /tg/<cid> (body: initData): the card itself, for an allowed Telegram user only."""
    cid = req.match_info["cid"]; m = meta(cid)
    if not (m.get("card") and m.get("tg")):        # only cards that were sent to Telegram open there
        raise web.HTTPNotFound()
    if req.method == "GET":
        if not tg_conf()[1]:
            raise web.HTTPNotFound()
        pol = csp().replace("script-src 'unsafe-inline'", "script-src 'unsafe-inline' " + tg.SCRIPT, 1)
        return web.Response(text=tg.LOADER, content_type="text/html", headers={"Content-Security-Policy": pol})
    await tg_user((await req.text())[:8192])
    return web.Response(text=tg.card_html(await off_loop(Path(m["card"]).read_text)), content_type="text/html")


async def h_tg_say(req):
    """POST /tg/<cid>/say {init_data, text}: a button that needs a model turn, pressed in Telegram. The Hermes plugin
    hands it to Hermes' public ctx.inject_message as the user's next message in their Telegram chat with Hermes."""
    try:
        b = await req.json()
    except ValueError:
        raise web.HTTPBadRequest(text="bad json")
    uid = await tg_user(str(b.get("init_data") or ""))
    text = " ".join(str(b.get("text") or "").split())[:500]
    if not text or not meta(req.match_info["cid"]) or time.time() - _TG_LAST.get(uid, 0) < 1:
        raise web.HTTPBadRequest(text="nothing to send")
    if not (plugin_connected() and "say" in PLUGIN_CAPS):
        return web.json_response({"ok": False})
    global _OUT_SEQ
    _TG_LAST[uid] = time.time(); _OUT_SEQ += 1; i = _OUT_SEQ
    OUTBOX.append({"i": i, "say": text, "tg_user": uid, "t": time.time()}); del OUTBOX[:-50]; _wake("__outbox__")
    end = time.time() + 12
    while i not in _SAID and time.time() < end:
        await wait_change(f"__said{i}", end - time.time())
    return web.json_response({"ok": _SAID.pop(i, False)})


async def h_outbox_said(req):
    """POST /api/outbox/said {i, ok}: the plugin's answer for a Telegram model-turn button. Admin only."""
    b = await req.json()
    i = int(b.get("i") or 0)
    if any(o["i"] == i and "say" in o for o in OUTBOX):
        _SAID[i] = bool(b.get("ok")); _wake(f"__said{i}")
    return web.Response(text="ok")


async def h_tg_send(req):
    """POST /api/tg/send {id, text?, button?, chat?}: get a card ready to go into Telegram as a web_app button. Admin
    only (the plugin). The plugin then sends the message itself, through Hermes' own bot, with the token it reads inside
    Hermes: this service never holds the bot token. The button URL is <base>/tg/<id>: no key in it."""
    b = await req.json()
    cid = str(b.get("id") or ""); m = meta(cid)
    if not m.get("card"):
        raise web.HTTPNotFound(text="no such card")
    _c, key, users = tg_conf()
    if not key:
        raise web.HTTPConflict(text="Telegram isn't set up in Hermes, or the live-cards plugin hasn't handed its key over yet "
                                    "(needs TELEGRAM_BOT_TOKEN in Hermes).")
    chat = str(b.get("chat") or "").strip() or (str(next(iter(users))) if len(users) == 1 else "")
    if not re.fullmatch(r"-?\d{1,20}", chat):
        raise web.HTTPBadRequest(text="Say which Telegram chat id to send to (there isn't exactly one allowed user).")
    url = f"{BASE}/tg/{cid}"
    upd(cid, tg=True)
    if urlparse(url).scheme != "https" and urlparse(url).hostname not in ("127.0.0.1", "localhost"):
        raise web.HTTPConflict(text=f"Telegram only opens https addresses, and the card base is {BASE}. Use Tailscale "
                                    "(companion setup without --no-tailscale) or setup.sh --public-url https://...")
    try:
        async with http().get(url, timeout=ClientTimeout(total=10)) as r:
            ok = r.status == 200 and tg.SCRIPT in await r.text()
    except Exception:
        ok = False
    if not ok:
        raise web.HTTPBadGateway(text=f"{url} doesn't answer from here, so Telegram couldn't open it either. Check the "
                                      "hermes-cardhub service and tailscale serve (or your --public-url proxy).")
    return web.json_response({"ok": True, "chat": chat, "url": url, "text": str(b.get("text") or m.get("title") or "Live card")[:1000],
                              "button": str(b.get("button") or "Open card")[:60]})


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
    if name in ("hook", "tg", "tg_say"):      # hook: the app checks its own signature; tg: Telegram's initData (h_tg)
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
    await flush()                    # the answer leaves only once what it reports is on disk
    resp.headers.update(CORS)
    if isinstance(resp, web.HTTPException):
        raise resp
    return resp


PUBLIC = ("id", "kind", "title", "subtitle", "phase", "created", "started", "ended", "progress", "approval", "question",
          "result", "error", "actions", "v", "origin")
_STATE = {}    # cid -> (ts, state): thirty old copies of one card polling together cost one state() call per second
SUMMARISERS = ("inbox", "today", "cards")     # cards whose state is built from other cards: dropped when any card changes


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
    post = req.query.get("post", "")
    if req.query.get("peek"):       # a copy's first look after it mounts: a retired one learns so without any app work
        retired, n = fold_state(cid, m, None, post)
        if retired:
            return web.json_response({"id": cid, "title": m.get("title"), "peek": True, "retired": True, "msgs_after": n, "now": time.time()})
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
    if mod is not None and _PENDING.get(getattr(mod, "__cardhub_name__", "")):
        out["confirm"] = confirm_bundle(mod.__cardhub_name__)
    # a card that still needs setup never runs its app code: it shows the checklist instead of failing
    st = None if (setup and not setup["ready"]) else await card_state(cid, m)
    if st is not None:
        sv = f"{st.get('v')}.{_SET['v']}"
        if sv != req.query.get("sv"):
            out["state"] = st
        out["sv"] = sv
    out["retired"], out["msgs_after"] = fold_state(cid, m, st, post)
    if str(_SET["v"]) != req.query.get("cv"):
        out["cfg"] = settings_bundle(cid, m)
    out["cv"] = _SET["v"]
    pn = push_note()
    if pn and settings_for(m.get("kind"), cid).get("push") != "never":
        out["push"] = pn
    return web.json_response(out)


SETUP_ACTS = ("setup_confirm", "setup_reject")


def needs_tap(m, action, body=None):
    """Does this action change something outside the card, so that only a tap in that card may do it (its own
    token: never the admin key, a script, the agent, or the inbox)? Apps list theirs in TAP_ONLY. A job card's
    approval is one too, unless it is a refusal; so is confirming a sensitive setup change."""
    if action == "setup_confirm":
        return True
    mod = APPS.get(m.get("kind"))
    if mod is not None:
        return action in getattr(mod, "TAP_ONLY", ())
    if action == "approval":
        return str((body or {}).get("choice") or "deny") not in ("deny", "reject")
    return False


async def press(cid, action, b):
    """Run one action on a card through its own handler. h_act (a tap, or the admin key for what it may do) and
    the inbox's proxy both end here, after their own checks."""
    m = meta(cid)
    mod = APPS.get(m.get("kind"))
    if mod is None and off_kind(m.get("kind")) is not None:
        raise web.HTTPConflict(text="This card is switched off. Turn it on in the Cards card.")
    _STATE.pop(cid, None)
    try:
        if mod and hasattr(mod, "act"):
            res = await mod.act(cid, action, b)
            if res is not None:
                return str(res)
        return await act_generic(cid, action, b)
    finally:
        _STATE.pop(cid, None)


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
    if needs_tap(m, action, b) and req.get("cid") != cid:
        # approvals that reach the outside world (dial, buy, deploy, send, fix) need the card's own token: a tap
        raise web.HTTPForbidden(text="Only a tap in the card can do that.")
    try:
        if action in SETUP_ACTS:
            app = str(b.get("app") or getattr(mod, "__cardhub_name__", ""))
            if m.get("kind") != "cards" and getattr(mod, "__cardhub_name__", None) != app:
                raise web.HTTPForbidden(text="forbidden")
            return web.Response(text=setup_decide(app, b.get("nonce"), action == "setup_confirm"))
        if action == "settings":
            return web.json_response(settings_save(cid, m, b))
        return web.Response(text=await press(cid, action, b))
    except web.HTTPException:
        raise
    except Exception as e:
        log("act error", cid, action, repr(e))
        return web.Response(status=500, text="That didn't work. Check the cardhub log.")


async def h_health(req):
    out = {"ok": True, "version": VERSION, "apps": sorted(APPS)}
    if is_admin(req):
        out.update(failed=FAILED, plugin_connected=plugin_connected(), plugin_caps=sorted(PLUGIN_CAPS), cards=len(_META),
                   api=bool(API_KEY), push={k: PUSH[k] for k in ("ok", "target", "why")}, push_targets=push_targets())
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
    live = {str(m.get("card")) for m in _META.values()}
    for f in OUT.glob("*.*.html"):      # files of superseded postings: nobody scrolls back two weeks
        try:
            if str(f) not in live and f.stat().st_mtime < cut:
                f.unlink()
        except OSError:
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
        web.post("/api/act/{app}", h_app_act), web.post("/api/outbox/said", h_outbox_said), web.post("/api/tg/send", h_tg_send),
        web.post("/tg/{cid}/say", h_tg_say, name="tg_say"), web.post("/api/plugin/secrets", h_plugin_secrets),
    ])
    t = app.router.add_resource("/tg/{cid}", name="tg")
    t.add_route("GET", h_tg); t.add_route("POST", h_tg)
    app.router.add_resource("/hook/{app}/{tail:.*}", name="hook").add_route("POST", h_hook)
    x = app.router.add_resource("/x/{app}/{tail:.*}", name="x")
    x.add_route("GET", h_x); x.add_route("POST", h_x)
    app.router.add_route("OPTIONS", "/{tail:.*}", h_options)

    async def _close(app):
        for name in list(MODS):
            await _stop_app(name)
        if _HTTP and not _HTTP.closed:
            await _HTTP.close()
        await flush()
    app.on_cleanup.append(_close)
    return app


async def start():
    """Bring the hub up. Returns the AppRunner (tests call this; main() then waits forever)."""
    global BOOT
    await off_loop(load_store)       # cards, event logs, templates, settings, toggles, setup: all read off the loop
    load_apps()
    r = web.AppRunner(build_app(), access_log=None); await r.setup()
    for name, mod in list(MODS.items()):       # before listening: the first request already finds every card
        if hasattr(mod, "startup"):
            try:
                await run_startup(name, mod)
            except Exception as e:
                log("startup error", name, repr(e))
    await flush()
    await web.TCPSite(r, CFG.get("bind") or "127.0.0.1", CFG["port"]).start()
    spawn(prune()); spawn(scheduled_pushes()); spawn(fold_loop()); spawn(push_probe())
    BOOT = False
    spawn(reconcile_runs())
    log("cardhub", VERSION, "up on", CFG["port"], "as uid", os.getuid())
    return r


async def main():
    await start()
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):      # systemd stop: leave only once every queued write is on disk
        try:
            asyncio.get_running_loop().add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    await stop.wait()
    await flush()
    os._exit(0)      # and go at once, as a kill would: unwinding would "finish" live runs and calls as failed; a restart re-attaches them


if __name__ == "__main__":
    sys.modules["hub"] = sys.modules[__name__]
    asyncio.run(main())
