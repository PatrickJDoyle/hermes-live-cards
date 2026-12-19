"""Deploys card: watch deploys from any provider, with an approval-gated rollback.

A provider is a small class (see Provider): it lists recent deploys in one common shape and says what its
"undo" is. Two ship here; add another by writing one more class and listing it in PROVIDERS.

  Coolify         `coolify_url` (guided setup) + an API token in Hermes' plugin settings (LIVE_CARDS_COOLIFY_TOKEN).
                  GET /api/v1/applications, GET /api/v1/deployments/applications/<uuid>.
                  Coolify's API has no rollback endpoint, so the button is an honest "Redeploy"
                  (POST /api/v1/deploy?uuid=<app>): it builds the current branch head again.
  GitHub Actions  `github_repos` (owner/repo list) + a token in Hermes' plugin settings (LIVE_CARDS_GITHUB_TOKEN), optional
                  `github_workflow` (file name, e.g. deploy.yml). GET /repos/<repo>/actions/runs.
                  Rollback = re-run the last successful run of that workflow on an older commit
                  (POST /repos/<repo>/actions/runs/<id>/rerun), which redeploys that commit.

A token comes from Hermes: the live-cards plugin reads it with get_secret and hands it over (hub.get_secret, kind "api",
by the provider's token name). It is only ever sent to that provider's address. `coolify_url` is a sensitive value: the agent can only
propose it, and it takes effect after the user's tap on a confirm face showing the old and the new address.
Nothing is called on a provider until the user taps Approve in the card: `rollback` only stages the
approval, and `approve` is TAP_ONLY (the admin key alone cannot press it).

A background watch polls every 30s while something is running, otherwise every `deploys.interval` seconds
(config, default 300). A deploy that newly fails is a "failure" push; one that finishes is an "info" card
if the card's settings ask for it. What is already there at startup never pushes.
State: the card's own meta (pending approval, last result). Nothing else is written.
"""
import asyncio, json, re, time, uuid, zlib
from datetime import datetime, timezone
from urllib.parse import quote
from aiohttp import web, ClientTimeout
import hub

KINDS = ["deploys"]
CID = "deploys"
ICON = "🚀"
TIER = "extra"
TITLE = "Deploys"
BLURB = "Watch deploys on Coolify and GitHub Actions, with a rollback you approve first."
TAP_ONLY = ("approve",)
AGENT_ACTIONS = ("refresh",)
SECTIONS = [["targets", "Apps and workflows"], ["result", "Last action"]]
SETTINGS = [
    {"id": "notify_done", "label": "Tell me when a deploy finishes", "type": "toggle", "default": False, "group": "Deploys"},
    {"id": "history_dots", "label": "Deploys of history shown", "type": "number", "default": 5, "min": 3, "max": 10, "step": 1, "group": "Deploys"},
    {"id": "show_ok", "label": "Show targets that are fine", "type": "toggle", "default": True, "group": "Deploys"},
]
SETUP = [
    {"id": "coolify_url", "label": "Coolify address", "hint": "e.g. https://coolify.example.com", "type": "text", "pattern": r"https?://[^\s/?#]+/?",
     "confirm": True},      # where the deploy token is sent: the agent may propose it, only the user's tap sets it
    {"id": "github_repos", "label": "GitHub repositories", "hint": "owner/repo, one per entry", "type": "list",
     "pattern": r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}"},
    {"id": "github_workflow", "label": "Deploy workflow file", "hint": "e.g. deploy.yml (optional: all workflows if empty)", "type": "text",
     "pattern": r"[A-Za-z0-9._-]{1,100}\.ya?ml"},
]
RUNNING = ("queued", "running")
_C = {"ts": 0.0, "targets": [], "errors": [], "busy": False, "seen": None}   # seen: deploy id -> last status (None until seeded)


def _ts(s):
    """ISO time -> epoch seconds (0 if it can't be read). Keeps the offset; naive times are UTC."""
    try:
        d = datetime.fromisoformat(str(s).strip().replace("Z", "+00:00").replace(" ", "T", 1))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except Exception:
        return 0


async def _call(method, url, token, headers=None, timeout=15):
    """(status, json or {"text"}) for one provider call. The token only ever goes to the URL it was looked up for."""
    async with hub.http().request(method, url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json", **(headers or {})},
                                  timeout=ClientTimeout(total=timeout), allow_redirects=False) as r:   # never carry the token to a redirect target
        try:
            d = await r.json(content_type=None)
        except Exception:
            d = {"text": (await r.text())[:200]}
        return r.status, d


class Provider:
    """One deploy provider. Subclass it and add an instance to PROVIDERS.

    configured(c)      is it set up in conf (c = hub.conf("deploys"))?
    origin(c)          the only address its token is sent to
    token              its token's name in hub.TOKENS
    async targets(c, token) -> [target]
        target = {"key", "provider", "app", "deploys": [deploy, newest first], "action": action | None}
        deploy = {"id", "status": queued|running|ok|failed|cancelled, "commit", "message", "started", "finished", "url"}
        action = {"kind": "rollback"|"redeploy", "label", "title", "detail", "command", "ref": provider-private}
    async run(c, token, action) -> str     do the action (only ever called after an Approve tap)
    """
    id = ""; label = ""

    @property
    def token(self): return self.id

    def configured(self, c): return False
    def origin(self, c): return ""
    async def targets(self, c, token): return []
    async def run(self, c, token, action): raise NotImplementedError


class Coolify(Provider):
    id, label = "coolify", "Coolify"
    STATUS = {"queued": "queued", "in_progress": "running", "finished": "ok", "failed": "failed", "cancelled-by-user": "cancelled", "cancelled": "cancelled"}

    def configured(self, c): return bool(str(c.get("coolify_url") or "").startswith(("http://", "https://")))
    def origin(self, c): return str(c.get("coolify_url") or "").rstrip("/")

    async def targets(self, c, token):
        base = self.origin(c)
        st, apps = await _call("GET", f"{base}/api/v1/applications", token)
        if st != 200 or not isinstance(apps, list):
            raise RuntimeError(f"Coolify answered {st}" + (" (check the token)" if st in (401, 403) else ""))

        async def one(a):
            uid, name = str(a.get("uuid") or ""), str(a.get("name") or a.get("uuid") or "app")
            st, d = await _call("GET", f"{base}/api/v1/deployments/applications/{quote(uid, safe='')}?skip=0&take=8", token)
            rows = d.get("deployments") if isinstance(d, dict) else d if isinstance(d, list) else []
            deps = []
            for x in rows if st == 200 and isinstance(rows, list) else []:
                if not isinstance(x, dict) or not x.get("deployment_uuid"):
                    continue
                s = self.STATUS.get(str(x.get("status") or "").lower(), "running" if "progress" in str(x.get("status")) else "cancelled")
                url = str(x.get("deployment_url") or "")
                deps.append({"id": "coolify:" + str(x["deployment_uuid"]), "status": s, "commit": str(x.get("commit") or "")[:40],
                             "message": str(x.get("commit_message") or "").strip()[:200], "started": _ts(x.get("created_at")),
                             "finished": _ts(x.get("updated_at")) if s not in RUNNING else 0,
                             "url": (base + url if url.startswith("/") else url)[:400]})
            deps.sort(key=lambda d: -d["started"])
            act = {"kind": "redeploy", "label": "Redeploy", "title": f"Redeploy {name} on Coolify?",
                   "detail": "Builds and deploys the app's current branch again. Coolify's API offers no rollback to an earlier deployment.",
                   "command": f"POST {base}/api/v1/deploy?uuid={uid}", "ref": uid}
            return {"key": "coolify:" + uid, "provider": self.id, "app": name, "deploys": deps, "action": act}
        return list(await asyncio.gather(*[one(a) for a in apps[:20] if isinstance(a, dict) and a.get("uuid")]))

    async def run(self, c, token, action):
        st, d = await _call("POST", f"{self.origin(c)}/api/v1/deploy?uuid={quote(str(action['ref']), safe='')}", token, timeout=30)
        if st >= 300:
            raise RuntimeError(f"Coolify answered {st}: {str(d.get('message') or d.get('text') or '')[:120]}" if isinstance(d, dict) else f"Coolify answered {st}")
        first = ((d.get("deployments") or [{}])[0] if isinstance(d, dict) else {}) or {}
        return str(first.get("message") or "Redeploy queued.")[:200]


class GitHubActions(Provider):
    id, label = "github", "GitHub Actions"
    HDR = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "hermes-live-cards"}

    def _repos(self, c):
        r = c.get("github_repos") or []
        return [x for x in (r if isinstance(r, list) else str(r).split(",")) if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}", str(x))][:12]

    def configured(self, c): return bool(self._repos(c))
    def origin(self, c): return str(c.get("github_api") or "https://api.github.com").rstrip("/")

    @staticmethod
    def _status(r):
        s, con = str(r.get("status") or ""), str(r.get("conclusion") or "")
        if s == "in_progress":
            return "running"
        if s != "completed":
            return "queued"
        return {"success": "ok", "neutral": "ok", "failure": "failed", "timed_out": "failed", "startup_failure": "failed"}.get(con, "cancelled")

    async def targets(self, c, token):
        base, wf = self.origin(c), str(c.get("github_workflow") or "").strip()

        async def one(repo):
            path = f"/repos/{repo}/actions/workflows/{quote(wf, safe='')}/runs" if wf else f"/repos/{repo}/actions/runs"
            st, d = await _call("GET", f"{base}{path}?per_page=30", token, headers=self.HDR)
            if st != 200 or not isinstance(d, dict):
                raise RuntimeError(f"GitHub answered {st} for {repo}" + (" (check the token and its Actions permission)" if st in (401, 403, 404) else ""))
            by = {}
            for r in d.get("workflow_runs") or []:
                if isinstance(r, dict) and r.get("id") and r.get("conclusion") != "skipped":
                    by.setdefault(r.get("workflow_id"), []).append(r)
            out = []
            for wid, runs in by.items():
                runs.sort(key=lambda r: -_ts(r.get("run_started_at") or r.get("created_at")))
                deps = [{"id": f"github:{repo}:{r['id']}", "status": self._status(r), "commit": str(r.get("head_sha") or "")[:40],
                         "message": str(r.get("display_title") or (r.get("head_commit") or {}).get("message") or "").strip().split("\n")[0][:200],
                         "started": _ts(r.get("run_started_at") or r.get("created_at")),
                         "finished": _ts(r.get("updated_at")) if r.get("status") == "completed" else 0, "url": str(r.get("html_url") or "")[:400]}
                        for r in runs[:8]]
                name = f"{repo} · {runs[0].get('name') or 'workflow'}"
                good = next((r for r in runs[1:] if self._status(r) == "ok" and r.get("head_sha") != runs[0].get("head_sha")), None)
                act = None
                if good:
                    sha = str(good.get("head_sha") or "")[:7]
                    act = {"kind": "rollback", "label": "Roll back", "title": f"Roll {name} back to {sha}?",
                           "detail": f"Re-runs the last successful run on an older commit ({sha}: {str(good.get('display_title') or '')[:80]}), which deploys that commit again.",
                           "command": f"POST {base}/repos/{repo}/actions/runs/{good['id']}/rerun", "ref": [repo, good["id"]]}
                out.append({"key": f"github:{repo}:{wid}", "provider": self.id, "app": name, "deploys": deps, "action": act})
            return out
        return [t for ts in await asyncio.gather(*[one(r) for r in self._repos(c)]) for t in ts]

    async def run(self, c, token, action):
        repo, rid = action["ref"]
        if repo not in self._repos(c):
            raise RuntimeError("that repository is no longer configured")
        st, d = await _call("POST", f"{self.origin(c)}/repos/{repo}/actions/runs/{int(rid)}/rerun", token, headers=self.HDR, timeout=30)
        if st >= 300:
            raise RuntimeError(f"GitHub answered {st}: {str((d or {}).get('message') or '')[:120]}")
        return "Re-run started."


PROVIDERS = [Coolify(), GitHubActions()]


async def _ready():
    """[(provider, has its token)] for every provider that is configured."""
    c = hub.conf("deploys")
    return [(p, await hub.has_secret(p.origin(c), token=p.token)) for p in PROVIDERS if p.configured(c)]


async def _check():
    r = await _ready()
    if any(ok for _, ok in r):
        return True
    return (False, "no provider configured" if not r else f"{r[0][0].label} has no token (Hermes plugin settings)")


async def _verify():
    await refresh(force=True)
    if _C["errors"]:
        return False, "; ".join(f"{e['provider']}: {e['error']}" for e in _C["errors"])[:280]
    return True, f"{len(_C['targets'])} app(s) or workflow(s) found"


REQUIRES = [{
    "id": "provider", "label": "A deploy provider (Coolify or GitHub Actions)", "check": _check, "verify": _verify,
    "why": "The card reads your deploys from the provider's own API, with a token only you can create.",
    "how": "Either Coolify: card_setup set deploys coolify_url=<https://your-coolify>, and an API token created in Coolify under Keys & "
           "Tokens > API tokens with the read and deploy permissions goes in LIVE_CARDS_COOLIFY_TOKEN. Or GitHub Actions: card_setup set "
           "deploys github_repos=[owner/repo,...] (and optionally github_workflow=deploy.yml), and a fine-grained token limited to those "
           "repositories with Actions: read and write goes in LIVE_CARDS_GITHUB_TOKEN. The user enters tokens themselves, in "
           "`hermes plugins config live-cards` (terminal) or the Hermes Desktop: Settings, Plugins, Live Cards, then restarts Hermes. Never in chat.",
}]


# ---------------- watch ----------------
async def refresh(force=False):
    """Read every ready provider (in parallel). One provider failing never hides the other."""
    if _C["busy"] and not force:
        return
    _C["busy"] = True
    try:
        c = hub.conf("deploys")
        targets, errors = [], []

        async def one(p):
            try:
                sec = await hub.get_secret(p.origin(c), token=p.token)
                if not sec:
                    return
                targets.extend(await p.targets(c, sec["password"]))
            except Exception as e:
                errors.append({"provider": p.label, "error": (str(e) or type(e).__name__)[:160]})
        await asyncio.gather(*[one(p) for p, ok in await _ready() if ok])
        targets.sort(key=lambda t: (-(t["deploys"][0]["started"] if t["deploys"] else 0), t["app"]))
        _C.update(ts=time.time(), targets=targets, errors=errors)
        _notify(targets, seed=_C["seen"] is None)
    finally:
        _C["busy"] = False
        hub._STATE.pop(CID, None)


def _notify(targets, seed):
    seen = _C["seen"] if _C["seen"] is not None else {}
    card = hub.meta(CID).get("card")
    for t in targets:
        for d in t["deploys"]:
            was = seen.get(d["id"])
            seen[d["id"]] = d["status"]
            if seed or was == d["status"] or d["status"] in RUNNING:
                continue
            if was is None and time.time() - (d["finished"] or d["started"] or 0) > 1800:
                continue        # an old deploy we simply had not listed before
            line = (d["message"] or d["commit"][:7] or "deploy")[:80]
            if d["status"] == "failed":
                hub.spawn(hub.push(f"⚠️ Deploy failed: {t['app']} ({line})", card, kind="deploys", cid=CID, level="failure", marker="Deploy failed:"))
            elif d["status"] == "ok" and hub.settings_for("deploys", CID).get("notify_done"):
                hub.spawn(hub.push(f"✅ Deployed: {t['app']} ({line})", card, kind="deploys", cid=CID, level="info", marker="Deployed:"))
    for k in list(seen)[:-600]:
        seen.pop(k, None)
    _C["seen"] = seen


async def _watch():
    while True:
        try:
            if any(ok for _, ok in await _ready()):
                await refresh()
        except Exception as e:
            hub.log("deploys watch error", repr(e))
        live = any(d["status"] in RUNNING for t in _C["targets"] for d in t["deploys"][:1])
        try:
            slow = max(60, float(hub.conf("deploys").get("interval") or 300))
        except (TypeError, ValueError):
            slow = 300
        await asyncio.sleep(30 if live else slow)


# ---------------- card ----------------
def _target(key):
    return next((t for t in _C["targets"] if t["key"] == key), None)


async def state(cid, m):
    if time.time() - _C["ts"] > 600 and not _C["busy"]:      # the watch normally keeps this fresh; this covers a card opened cold
        hub.spawn(refresh(), app="deploys")
    out = []
    for t in _C["targets"]:
        a = t.get("action")
        out.append({"key": t["key"], "provider": t["provider"], "app": t["app"], "latest": t["deploys"][0] if t["deploys"] else None,
                    "dots": [d["status"] for d in t["deploys"][:10]],
                    "action": {"kind": a["kind"], "label": a["label"]} if a else None})
    p = m.get("pending")
    payload = {"targets": out, "errors": _C["errors"], "loaded": _C["ts"] > 0,
               "running": sum(1 for t in out if t["latest"] and t["latest"]["status"] in RUNNING),
               "failed": sum(1 for t in out if t["latest"] and t["latest"]["status"] == "failed"),
               "pending": {k: p.get(k) for k in ("id", "kind", "label", "title", "detail", "command")} if p else None,
               "last": m.get("last"), "working": bool(m.get("working"))}
    payload["v"] = zlib.crc32(json.dumps(payload, sort_keys=True, default=str).encode())
    return payload


async def act(cid, action, body):
    m = hub.meta(cid)
    if action == "refresh":
        await refresh(force=True)
        return "ok"
    if action == "rollback":      # stage only: nothing leaves this machine until Approve
        t = _target(str(body.get("key") or ""))
        if not t or not t.get("action"):
            raise web.HTTPConflict(text="Nothing to roll back to for that one.")
        a = t["action"]
        hub.upd(cid, pending={"id": uuid.uuid4().hex[:10], "key": t["key"], "provider": t["provider"], "at": time.time(), **a})
        hub.spawn(hub.push(f"✋ {a['title']}", m.get("card"), kind="deploys", cid=cid, level="action", marker=a["title"][:40]))
        return "staged"
    if action == "cancel":
        if m.get("pending"):
            hub.upd(cid, pending=None, last={"ok": True, "text": "Cancelled. Nothing was changed.", "at": time.time()})
        return "cancelled"
    if action == "approve":
        p = m.get("pending")
        if not p or (body.get("id") and body["id"] != p["id"]):
            raise web.HTTPConflict(text="Nothing is waiting for approval.")
        if body.get("dry_run"):
            hub.upd(cid, pending=None, last={"ok": True, "text": f"DRY RUN: {p['label']} was not sent.", "at": time.time()})
            return "dry_run ok"
        prov = next((x for x in PROVIDERS if x.id == p.get("provider")), None)
        c = hub.conf("deploys")
        sec = await hub.get_secret(prov.origin(c), token=prov.token) if prov and prov.configured(c) else None
        if not sec:
            hub.upd(cid, pending=None, last={"ok": False, "text": "That provider is no longer set up. Nothing was sent.", "at": time.time()})
            return "error: not set up"
        hub.upd(cid, pending=None, working=True)
        try:
            msg = await prov.run(c, sec["password"], p)
            hub.upd(cid, working=False, last={"ok": True, "text": f"{p['label']} approved: {msg}", "at": time.time()})
            hub.emit(cid, "approve", f"{p['label']}: {p['title']}")
        except Exception as e:
            hub.upd(cid, working=False, last={"ok": False, "text": f"{p['label']} failed: {str(e) or type(e).__name__}"[:300], "at": time.time()})
            return f"error: {e}"[:200]
        hub.spawn(refresh(force=True), app="deploys")
        return "done"
    return None


def waiting():
    m = hub.meta(CID)
    p = m.get("pending")
    if not p:
        return []
    return [{"id": "deploys:" + p["id"], "app": "deploys", "app_label": "Deploys", "owner_cid": CID, "title": p["title"],
             "why": f"{p['detail']}\n{p['command']}", "updated": p.get("at", 0), "low_risk": False, "color": "#5e5ce6",
             "actions": [{"label": "Cancel", "action": "cancel", "payload": {}, "style": "ghost"},
                         {"label": p["label"], "action": "approve", "payload": {"id": p["id"]}, "style": "orange"}]}]


def today_sections():
    bad = [t for t in _C["targets"] if t["deploys"] and t["deploys"][0]["status"] == "failed"]
    if not bad:
        return []
    return [{"id": "deploys", "title": "Deploys", "icon": ICON, "order": 35,
             "items": [{"title": t["app"], "sub": "Last deploy failed: " + (t["deploys"][0]["message"] or t["deploys"][0]["commit"][:7]),
                        "alert": True, "color": "#ff453a", "say": "show the deploys card"} for t in bad[:5]]}]


async def http(req, tail):
    if tail == "open" and req.method == "POST":
        return web.json_response(hub.singleton(CID, TITLE, "deploys.html"))
    raise web.HTTPNotFound()


async def startup():
    hub.singleton(CID, TITLE, "deploys.html")
    if hub.meta(CID).get("working"):
        hub.upd(CID, working=False, last={"ok": False, "text": "Interrupted by a service restart. Check the provider before retrying.", "at": time.time()})
    hub.spawn(_watch(), app="deploys")
