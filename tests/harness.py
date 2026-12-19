"""Test harness: a throwaway cardhub (subprocess, temp dirs, random port) plus a stub Hermes.

Nothing here touches a real Hermes install: HERMES_HOME is a temp dir, `hermes` is a stub script that logs its
arguments, and the Hermes API server is an in-process aiohttp stub (`StubHermes`).
"""
import asyncio, base64, hashlib, hmac, json, os, shutil, socket, stat, subprocess, sys, tempfile, threading, time
import urllib.error, urllib.request
from pathlib import Path
from aiohttp import web

REPO = Path(__file__).resolve().parent.parent
ADMIN = "test-admin-key-0123456789abcdefghij"
SECRET = "test-card-secret-0123456789abcdefghij"


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def token(cid, secret=SECRET):
    return base64.urlsafe_b64encode(hmac.new(secret.encode(), b"card:" + cid.encode(), hashlib.sha256).digest())[:32].decode()


def http(url, body=None, headers=None, method=None, timeout=40, raw=False):
    req = urllib.request.Request(url, data=None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode()),
                                 headers={"Content-Type": "application/json", **(headers or {})},
                                 method=method or ("POST" if body is not None else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data, status, hdrs = r.read(), r.status, dict(r.headers)
    except urllib.error.HTTPError as e:
        data, status, hdrs = e.read(), e.code, dict(e.headers)
    if raw:
        return status, data, hdrs
    try:
        return status, json.loads(data)
    except ValueError:
        return status, data.decode(errors="replace")


STUB_HERMES = '''#!{py}
"""Stub `hermes` CLI: logs every call. `send -t <target>` and `send --list <platform>` succeed like the real one
(exit 0), unless the target is named in $HERMES_HOME/stub-push-missing (one per line): then they fail the way real
Hermes does without the mobile app connector plugin (a line on stderr, exit 1)."""
import os, sys
home = os.environ.get("HERMES_HOME", ".")
with open(os.path.join(home, "stub-hermes.log"), "a") as f:
    f.write(" ".join(sys.argv[1:])[:300].replace("\\n", " ") + "\\n")
if sys.argv[1:2] == ["send"]:
    a = sys.argv[2:]
    target = a[a.index("-t") + 1] if "-t" in a else a[a.index("--list") + 1] if "--list" in a and len(a) > a.index("--list") + 1 else ""
    try:
        missing = open(os.path.join(home, "stub-push-missing")).read().split()
    except OSError:
        missing = []
    if target.split(":")[0] in missing:
        sys.stderr.write("hermes send: Unknown or unregistered plugin platform: %s\\n" % target.split(":")[0]); sys.exit(1)
    print("sent")
'''

STUB_VAULT = '''"""Stub of Hermes' agent.vault_store for tests: a JSON file instead of an encrypted store."""
import json, os
from dataclasses import dataclass
PATH = os.path.join(os.path.dirname(__file__), "..", "vault.json")
@dataclass
class Meta:
    id: str
    kind: str
    label: str
    origin: str = None
    identifier: str = None
    has_otp: bool = False
    allowed_origins: tuple = ()
    created_at: str = ""
def totp_now(seed):
    return "123456"
class VaultStore:
    def _all(self):
        try: return json.load(open(PATH))
        except Exception: return []
    def add_item(self, kind, label, secret, origin=None):
        if kind not in ("login", "payment", "address"):      # exactly what real Hermes accepts (agent/vault_store.py)
            raise ValueError("unknown vault kind")
        items = self._all(); rec = {"id": "vault_%04d" % (len(items) + 1), "kind": kind, "label": label, "origin": origin, "secret": dict(secret),
                                    "created_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()}
        items.append(rec); json.dump(items, open(PATH, "w")); return self._meta(rec)
    def _meta(self, r):
        s = r.get("secret") or {}
        return Meta(r["id"], r["kind"], r["label"], r.get("origin"), s.get("identifier"), bool(s.get("otp_secret")), (), r.get("created_at") or "")
    def list_items(self): return [self._meta(r) for r in self._all()]
    def get_meta(self, i): return next((self._meta(r) for r in self._all() if r["id"] == i), None)
    def resolve_secret(self, i): return dict(next(r for r in self._all() if r["id"] == i)["secret"])
'''


class Hub:
    """One cardhub process on a random port with its own temp state and fake HERMES_HOME."""

    def __init__(self, api=None, apps=None, cfg=None, jobs=None):
        self.tmp = Path(tempfile.mkdtemp(prefix="cardhub-test-"))
        self.home = self.tmp / "hermes"; self.state = self.tmp / "state"
        for d in (self.home / "cron", self.home / "cache" / "scratch", self.state, self.tmp / "agentdir" / "agent"):
            d.mkdir(parents=True)
        (self.tmp / "agentdir" / "agent" / "__init__.py").write_text("")
        (self.tmp / "agentdir" / "agent" / "vault_store.py").write_text(STUB_VAULT)
        self.bin = self.tmp / "hermes-stub"
        self.bin.write_text(STUB_HERMES.format(py=sys.executable)); self.bin.chmod(0o755)
        if jobs is not None:
            (self.home / "cron" / "jobs.json").write_text(json.dumps({"jobs": jobs}))
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.cfg = {"admin_key": ADMIN, "card_secret": SECRET, "base": self.url, "port": self.port,
                    "hermes_home": str(self.home), "hermes_bin": str(self.bin), "hermes_python": sys.executable,
                    "hermes_agent_dir": str(self.tmp / "agentdir"), "state_dir": str(self.state),
                    "apps": apps or {}, "push": True, **({"api_url": api.url, "api_key": "stub-api-key"} if api else {}), **(cfg or {})}
        self.cfg_path = self.tmp / "config.json"
        self.cfg_path.write_text(json.dumps(self.cfg))
        self.proc = None
        self.start()

    def env(self):
        # HOME is a temp dir too: nothing a card app looks for under ~ (sign-ins, ssh config) can come from this machine
        (self.tmp / "home").mkdir(exist_ok=True)
        return {**os.environ, "CARDHUB_CONFIG": str(self.cfg_path), "HERMES_HOME": str(self.home), "HOME": str(self.tmp / "home"),
                "PYTHONDONTWRITEBYTECODE": "1"}

    def start(self):
        self.log = open(self.tmp / "hub.log", "a")
        self.proc = subprocess.Popen([sys.executable, str(REPO / "plugin" / "companion" / "hub.py")], env=self.env(), stdout=self.log, stderr=subprocess.STDOUT)
        for _ in range(100):
            try:
                if http(self.url + "/health", timeout=1)[0] == 200:
                    return
            except Exception:
                pass
            if self.proc.poll() is not None:
                break
            time.sleep(0.1)
        raise RuntimeError("hub didn't start:\n" + (self.tmp / "hub.log").read_text()[-3000:])

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.log.close()

    def restart(self):
        self.stop(); self.start()

    def close(self):
        self.stop(); shutil.rmtree(self.tmp, ignore_errors=True)

    # ---- callers ----
    def anon(self, path, body=None, **kw):
        return http(self.url + path, body, **kw)

    def admin(self, path, body=None, headers=None, **kw):
        return http(self.url + path, body, headers={"X-Admin-Key": ADMIN, **(headers or {})}, **kw)

    def card(self, cid, path, body=None, tok=None, headers=None, **kw):
        return http(self.url + path, body, headers={"X-Card-Token": tok or token(cid), "X-Card-Id": cid, **(headers or {})}, **kw)

    def poll(self, cid, q=""):
        """One poll of the card's CURRENT posting (an older copy of a card is answered "retired": see post())."""
        post = self.post(cid)
        if post and "post=" not in q:
            q += ("&" if "?" in q else "?") + "post=" + post
        return self.card(cid, f"/k/{cid}{q}")[1]

    def post(self, cid):
        """The post id of the card's newest copy (read from its meta, as the card file has it baked in)."""
        try:
            return json.loads((self.state / "cards" / cid / "meta.json").read_text()).get("post") or ""
        except (OSError, ValueError):
            return ""

    def hand_secrets(self, values, tg=None):
        """What the live-cards plugin does with the secrets it read through Hermes (get_secret): hand them over."""
        return self.admin("/api/plugin/secrets", {"values": dict(values), **({"tg": tg} if tg else {})})

    def save_secret(self, origin, password, identifier=None, kind="login"):
        """Save a website login the way a user does: a vault card, its one-shot form, their typing. Returns the submit result."""
        st, d = self.admin("/x/vault/open", {"kind": kind, "origin": origin, "label": origin})
        assert st == 200, d
        tok = json.loads((self.state / "cards" / d["id"] / "meta.json").read_text())["token"]
        body = {"password": password, "password2": password, **({"identifier": identifier} if identifier else {})}
        return self.card(d["id"], f"/x/vault/submit/{d['id']}", body, headers={"X-Vault-Token": tok})

    def vault(self):
        p = self.tmp / "agentdir" / "vault.json"
        return json.loads(p.read_text()) if p.exists() else []

    def plugin(self, caps="ro,fence2"):
        """Stand in for the Hermes plugin's outbox poll: the hub then counts the plugin as connected with these guards."""
        return self.admin(f"/api/outbox?since=999999999999&fence=-&caps={caps}")[1]      # fence=-: never matches, so the long-poll answers at once

    def act(self, cid, action, body=None):
        return self.card(cid, f"/k/{cid}/act/{action}", body or {})

    def hermes_calls(self):
        p = self.home / "stub-hermes.log"
        return p.read_text().splitlines() if p.exists() else []

    def logtext(self):
        return (self.tmp / "hub.log").read_text()

    def mode(self, path):
        return stat.S_IMODE(os.stat(path).st_mode)


def wait_for(fn, timeout=10, every=0.1):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(every)
    return fn()


class StubHermes:
    """A stand-in for the Hermes API server: /v1/runs (+events, approval, clarify, steer, stop), /api/jobs,
    /api/sessions, and a tiny login page for the takeover test. Runs on its own thread and loop.

    authority=True mimics session authority: approval/clarify bodies must be EXACTLY
    {request_id, execution_generation, choice|answer}, as the real server enforces.
    """

    def __init__(self, authority=True, jobs=None):
        self.authority = authority
        self.jobs = jobs or []
        self.runs = {}          # run_id -> {"status", "queue", "output"}
        self.calls = []         # (method, path, body)
        self.port = free_port(); self.url = f"http://127.0.0.1:{self.port}"
        self.loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True); self.thread.start()
        self._ready.wait(5)

    def _run(self):
        asyncio.set_event_loop(self.loop)
        app = web.Application()
        app.add_routes([
            web.post("/v1/runs", self.h_start), web.get("/v1/runs/{rid}", self.h_status), web.get("/v1/runs/{rid}/events", self.h_events),
            web.post("/v1/runs/{rid}/{what}", self.h_control), web.get("/api/jobs", self.h_jobs), web.post("/api/jobs/{jid}/{what}", self.h_job_action),
            web.delete("/api/sessions/{sid}", self.h_del), web.get("/login", self.h_login)])
        runner = web.AppRunner(app, access_log=None)
        self.loop.run_until_complete(runner.setup())
        self.loop.run_until_complete(web.TCPSite(runner, "127.0.0.1", self.port).start())
        self._ready.set()
        self.loop.run_forever()

    def close(self):
        self.loop.call_soon_threadsafe(self.loop.stop)

    # ---- test-side controls ----
    def send(self, rid, event, **fields):
        """Push one SSE event to whoever is streaming this run."""
        self.loop.call_soon_threadsafe(self.runs[rid]["queue"].put_nowait, {"event": event, "run_id": rid, **fields})

    def drop_stream(self, rid):
        self.loop.call_soon_threadsafe(self.runs[rid]["queue"].put_nowait, None)

    def finish(self, rid, status="completed", output="done"):
        self.runs[rid].update(status=status, output=output)
        self.send(rid, f"run.{status}", output=output)

    def last_run(self):
        return next(reversed(self.runs)) if self.runs else None

    # ---- handlers ----
    def _auth(self, req):
        if req.headers.get("Authorization") != "Bearer stub-api-key":
            raise web.HTTPUnauthorized()

    async def h_start(self, req):
        self._auth(req)
        b = await req.json()
        rid = f"run_{len(self.runs) + 1}"
        # like the real server: a body session_id is honoured, else the run's session is its run id. honour_session=False
        # stands in for a Hermes that ignores it.
        sid = b.get("session_id") if getattr(self, "honour_session", True) and b.get("session_id") else rid
        self.runs[rid] = {"status": "running", "queue": asyncio.Queue(), "output": "", "input": b.get("input"), "session_id": sid,
                          "idem": req.headers.get("Idempotency-Key"), "streams": 0}
        self.calls.append(("POST", "/v1/runs", b))
        return web.json_response({"run_id": rid})

    async def h_status(self, req):
        self._auth(req)
        r = self.runs.get(req.match_info["rid"])
        if not r:
            return web.json_response({"error": "not found"}, status=404)
        return web.json_response({"status": r["status"], "output": r["output"], "session_id": r["session_id"]})

    async def h_events(self, req):
        self._auth(req)
        r = self.runs.get(req.match_info["rid"])
        if not r:
            return web.json_response({"error": "not found"}, status=404)
        r["streams"] += 1
        mine = r["streams"]
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(req)
        await resp.write(b": connected\n\n")
        while True:
            ev = await r["queue"].get()
            if r["streams"] != mine:   # a newer subscriber took over (the old client is gone): hand the event on
                r["queue"].put_nowait(ev)
                break
            if ev is None:          # simulate a dropped connection
                break
            await resp.write(b"data: " + json.dumps(ev).encode() + b"\n\n")
            if ev["event"].startswith("run.") and ev["event"][4:] in ("completed", "failed", "cancelled", "interrupted"):
                break
        return resp

    async def h_control(self, req):
        self._auth(req)
        rid, what = req.match_info["rid"], req.match_info["what"]
        b = await req.json()
        self.calls.append(("POST", f"/v1/runs/{rid}/{what}", b))
        if what in ("approval", "clarify"):
            field = "choice" if what == "approval" else "answer"
            if self.authority:
                if set(b) != {"request_id", "execution_generation", field} or type(b.get("execution_generation")) is not int:
                    return web.json_response({"error": {"code": "invalid_params"}}, status=400)
            elif what == "clarify":
                return web.json_response({"error": "no clarify here"}, status=404)
            elif b.get("choice") not in ("once", "session", "always", "deny"):
                return web.json_response({"error": {"code": "invalid_approval_choice"}}, status=400)
        return web.json_response({"ok": True})

    async def h_jobs(self, req):
        self._auth(req)
        self.calls.append(("GET", "/api/jobs", None))
        return web.json_response({"jobs": self.jobs})

    async def h_job_action(self, req):
        self._auth(req)
        self.calls.append(("POST", f"/api/jobs/{req.match_info['jid']}/{req.match_info['what']}", None))
        for j in self.jobs:
            if j["id"] == req.match_info["jid"] and req.match_info["what"] in ("pause", "resume"):
                j["state"] = "paused" if req.match_info["what"] == "pause" else "scheduled"
        return web.json_response({"ok": True})

    async def h_del(self, req):
        self.calls.append(("DELETE", f"/api/sessions/{req.match_info['sid']}", None))
        return web.json_response({"ok": True})

    async def h_login(self, req):
        return web.Response(content_type="text/html", text="<!doctype html><title>Sign in</title><form><input id=u name=username type=email>"
                            "<input id=p name=password type=password><button>Go</button></form>")


class StubSite:
    """A throwaway HTTP server standing in for an outside service (a shop page, a deploy API, a voice provider).

    handler(method, path, query, body, headers) -> (status, obj) where obj is a dict/list (sent as JSON), a str or
    bytes; return None for a 404. Every request is recorded in .calls as (method, path, body, headers).
    Runs on its own thread and loop; .url is its base URL. Nothing here ever talks to the real internet.
    """

    def __init__(self, handler):
        self.handler = handler
        self.calls = []
        self.port = free_port(); self.url = f"http://127.0.0.1:{self.port}"
        self.loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True); self.thread.start()
        self._ready.wait(5)

    def _run(self):
        asyncio.set_event_loop(self.loop)
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        runner = web.AppRunner(app, access_log=None)
        self.loop.run_until_complete(runner.setup())
        self.loop.run_until_complete(web.TCPSite(runner, "127.0.0.1", self.port).start())
        self._ready.set()
        self.loop.run_forever()

    async def _handle(self, req):
        raw = await req.read()
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = raw.decode(errors="replace")
        self.calls.append((req.method, req.path, body, dict(req.headers)))
        r = self.handler(req.method, req.path, dict(req.query), body, dict(req.headers))
        if r is None:
            return web.json_response({"error": "not found"}, status=404)
        status, obj = r
        if isinstance(obj, (dict, list)):
            return web.json_response(obj, status=status)
        return web.Response(status=status, body=obj if isinstance(obj, bytes) else str(obj).encode(),
                            content_type="text/html" if isinstance(obj, str) and obj.lstrip().startswith("<") else "text/plain")

    def close(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
