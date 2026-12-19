"""Hermes update card: see whether an update is waiting, approve it, run it, and roll back if it goes wrong.

ASSUMPTIONS TO CONFIRM ON A STOCK HERMES (this card could only be tested against a stand-in):
  1. Hermes is installed as a git checkout. The repo root is found from config "hermes_agent_dir" (the folder
     that contains the `agent` package), walking up to 3 parents for a `.git`. No checkout -> Set up face.
  2. `hermes update` (run with stdin closed) updates that checkout. If your Hermes updates another way, set
     the command in config.json: "update": {"run_command": ["/path/to/hermes", "update"]}.
  3. A running Hermes needs a restart to load new code. The card says so; it restarts nothing unless you
     set "update": {"restart_command": ["systemctl", "--user", "restart", "<your unit>"]} in config.json.
Both commands are argv lists in config.json on the server. Nothing a card or the agent can set is executed.

Check     `git fetch` (at most every "Check every" hours, and on Check now), then how many commits the
          upstream branch is ahead and their subjects. A new upstream commit is one "info" card.
Update    `update` only stages an approval that shows what will run, how many commits, and the rollback
          plan. `approve` (TAP_ONLY) records the current commit, runs the command, streams a tail of its
          output to the card, and reports old -> new.
Rollback  offered after an update, approval-gated the same way: `git reset --hard <recorded commit>`.
Both are refused while the checkout has local changes (`git status --porcelain`): nothing is overwritten.

State: data/update/state.json {prev, prev_at, notified}; the pending approval and last result are in the card's meta.
"""
import asyncio, json, os, time, uuid, zlib
from aiohttp import web
import hub

KINDS = ["update"]
CID = "update"
ICON = "⬆️"
TIER = "extra"
TITLE = "Hermes update"
BLURB = "Check for a Hermes update, approve and run it, with a rollback plan."
TAP_ONLY = ("approve",)
AGENT_ACTIONS = ("check",)
SECTIONS = [["incoming", "What's new"], ["log", "Output"]]
SETTINGS = [
    {"id": "check_hours", "label": "Check every (hours)", "type": "number", "default": 12, "min": 1, "max": 168, "step": 1, "group": "Update"},
    {"id": "notify", "label": "Tell me when an update is waiting", "type": "toggle", "default": True, "group": "Update"},
    {"id": "commits_shown", "label": "Changes listed", "type": "number", "default": 8, "min": 3, "max": 20, "step": 1, "group": "Update"},
]
SFILE = hub.DATA / "update" / "state.json"
_C = {"ts": 0.0, "fetched": 0.0, "head": "", "head_date": "", "version": "", "upstream": "", "behind": 0, "incoming": [], "dirty": False,
      "error": "", "busy": False, "running": "", "log": []}


def repo_root():
    """The Hermes checkout's root, or None. Cheap (a few stats): used by the requirement check on polls."""
    d = hub.CFG.get("hermes_agent_dir")
    if not d:
        return None
    p = hub.xpath(d)
    for _ in range(4):
        if (p / ".git").exists():
            return p
        if p.parent == p:
            break
        p = p.parent
    return None


REQUIRES = [{
    "id": "checkout", "label": "Hermes installed from a git checkout", "check": lambda: repo_root() is not None,
    "why": "The card compares your Hermes with its upstream branch, and a rollback returns to the exact commit you had.",
    "how": "Nothing to type: this is about how Hermes was installed. If Hermes lives in a git checkout, re-run the live-cards install.sh so it "
           "records hermes_agent_dir. If Hermes was installed another way (pip, a package), this card can't manage it: switch the card off "
           "in the Cards card and update Hermes the way it was installed.",
}]


def _load():
    if _MEM.get("loaded"):        # memory is the working copy: the hub writes files off the event loop, so never read one back
        return dict(_MEM["s"])
    try:
        s = json.load(open(SFILE))
    except Exception:
        s = {}
    _MEM.update(loaded=True, s=s if isinstance(s, dict) else {})
    return dict(_MEM["s"])


_MEM = {}


def _save(**kw):
    s = {**_load(), **kw}
    _MEM.update(loaded=True, s=dict(s))
    hub.write_private(SFILE, json.dumps(s, indent=1))
    return s


async def _exec(argv, timeout=60, cwd=None, on_line=None):
    """(rc, output). rc None = not installed, -1 = timed out. argv only, stdin closed."""
    try:
        p = await asyncio.create_subprocess_exec(*argv, cwd=cwd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.STDOUT, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (FileNotFoundError, PermissionError, NotADirectoryError):
        return None, ""
    lines = []

    async def pump():
        async for raw in p.stdout:
            line = raw.decode(errors="replace").rstrip()[:300]
            lines.append(line)
            if on_line and line.strip():
                on_line(line)
        await p.wait()
    try:
        await asyncio.wait_for(pump(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        return -1, "\n".join(lines)
    return p.returncode, "\n".join(lines)


async def _git(*args, timeout=30):
    root = repo_root()
    if root is None:
        return None, ""
    rc, out = await _exec(["git", "-C", str(root), *args], timeout)
    return rc, out.strip()


async def refresh(fetch=False):
    """Read the checkout (cheap); with fetch=True ask the remote first (network)."""
    for _ in range(1200):          # one at a time: a second caller waits for the first, then reads fresh
        if not _C["busy"]:
            break
        await asyncio.sleep(0.1)
    _C["busy"] = True
    try:
        err = ""
        if fetch:
            rc, out = await _git("fetch", "--quiet", timeout=90)
            _C["fetched"] = time.time()
            if rc != 0:
                err = "Couldn't reach the update server: " + ((out.splitlines() or ["git fetch failed"])[-1][:140] if rc is not None else "git is not installed")
        rc, head = await _git("rev-parse", "HEAD")
        if rc != 0:
            _C.update(error="This doesn't look like a usable git checkout." if rc is not None else "git is not installed on this machine.", ts=time.time())
            return
        _, info = await _git("log", "-1", "--format=%cs")
        rc, up = await _git("rev-parse", "@{u}")
        behind, incoming = 0, []
        if rc != 0:
            err = err or "The checkout has no upstream branch to compare with."
            up = ""
        else:
            _, n = await _git("rev-list", "--count", "HEAD..@{u}")
            behind = int(n) if n.isdigit() else 0
            if behind:
                _, log = await _git("log", "--format=%h%x09%s", "-n", "20", "HEAD..@{u}")
                incoming = [{"sha": a, "subject": b[:160]} for a, _, b in (ln.partition("\t") for ln in log.splitlines()) if a]
        _, dirty = await _git("status", "--porcelain", "--untracked-files=no")
        if not _C["version"] or fetch:
            rc, v = await _exec([hub.HERMES, "--version"], 6)
            _C["version"] = (v.strip().splitlines() or [""])[0][:60] if rc == 0 else ""
        _C.update(ts=time.time(), head=head, head_date=info[:10], upstream=up, behind=behind, incoming=incoming, dirty=bool(dirty), error=err)
        if behind and up and _load().get("notified") != up and hub.settings_for("update", CID).get("notify") is not False:
            _save(notified=up)
            text = f"⬆️ A Hermes update is waiting ({behind} change{'' if behind == 1 else 's'})"
            hub.spawn(hub.push(text, hub.meta(CID).get("card"), kind="update", cid=CID, level="info", marker="A Hermes update is waiting"))
    finally:
        _C["busy"] = False
        hub._STATE.pop(CID, None)


async def _watch():
    while True:
        try:
            if repo_root() is not None and not _C["running"]:
                every = max(1.0, float(hub.settings_for("update", CID).get("check_hours") or 12)) * 3600
                await refresh(fetch=time.time() - _C["fetched"] > every)
        except Exception as e:
            hub.log("update check error", repr(e))
        await asyncio.sleep(600)


def _log(line):
    _C["log"] = (_C["log"] + [line])[-14:]
    hub._STATE.pop(CID, None); hub._wake(CID)


def _argv(key, default=None):
    v = hub.CFG.get("update") if isinstance(hub.CFG.get("update"), dict) else {}      # config.json only: never the setup store
    v = v.get(key)
    return [str(x) for x in v] if isinstance(v, list) and v else default


async def _do(p):
    """Run an approved update or rollback. In the background: the tap returns at once and the card follows the log."""
    kind, old = p["kind"], _C["head"]
    _C.update(running=kind, log=[])
    ok, note = False, ""
    try:
        _, dirty = await _git("status", "--porcelain", "--untracked-files=no")
        if dirty:
            note = "The Hermes checkout has local changes, so nothing was touched. Commit or stash them first."
            return
        if kind == "update":
            _save(prev=old, prev_at=time.time())
            argv = _argv("run_command", [hub.HERMES, "update"])
            _log("$ " + " ".join(argv))
            rc, _ = await _exec(argv, 900, on_line=_log)
        else:
            argv = ["git", "-C", str(repo_root()), "reset", "--hard", p["to"]]
            _log("$ " + " ".join(argv))
            rc, _ = await _exec(argv, 120, on_line=_log)
        ok = rc == 0
        await refresh()
        new = _C["head"]
        if not ok:
            note = f"The {kind} command {'is not installed' if rc is None else 'timed out' if rc == -1 else 'failed (exit ' + str(rc) + ')'}. Hermes is at {new[:7]}."
        elif kind == "update":
            note = f"Updated {old[:7]} → {new[:7]}." if new != old else "The command finished, but the checkout did not move."
        else:
            note = f"Rolled back to {new[:7]}."
            _save(prev=None)
        if ok and new != old:
            restart = _argv("restart_command")
            if restart:
                _log("$ " + " ".join(restart))
                rc, _ = await _exec(restart, 120, on_line=_log)
                note += " Hermes was restarted." if rc == 0 else " The restart command failed: restart Hermes yourself to load it."
            else:
                note += " Restart Hermes to load it."
    except Exception as e:
        note = f"The {kind} stopped: {type(e).__name__}."
        hub.log("update run error", repr(e))
    finally:
        _C["running"] = ""
        hub.upd(CID, last={"ok": ok, "text": note, "at": time.time(), "kind": kind})
        hub.spawn(hub.push(("✅ " if ok else "⚠️ ") + "Hermes update: " + note, hub.meta(CID).get("card"), kind="update", cid=CID,
                           level="info" if ok else "failure", marker="Hermes update:"))


# ---------------- card ----------------
async def state(cid, m):
    if time.time() - _C["ts"] > 120 and not _C["busy"] and not _C["running"]:
        hub.spawn(refresh(), app="update")
    p, prev = m.get("pending"), _load().get("prev")
    payload = {"loaded": _C["ts"] > 0, "head": _C["head"][:7], "head_date": _C["head_date"], "version": _C["version"], "behind": _C["behind"],
               "incoming": _C["incoming"], "dirty": _C["dirty"], "error": _C["error"], "checked": int(_C["fetched"]),
               "running": _C["running"], "log": _C["log"], "can_rollback": bool(prev and prev != _C["head"]), "prev": (prev or "")[:7],
               "pending": {k: p.get(k) for k in ("id", "kind", "title", "detail", "command", "label")} if p else None, "last": m.get("last")}
    payload["v"] = zlib.crc32(json.dumps(payload, sort_keys=True, default=str).encode())
    return payload


def _stage(cid, m, **p):
    hub.upd(cid, pending={"id": uuid.uuid4().hex[:10], "at": time.time(), **p})
    hub.spawn(hub.push(f"✋ {p['title']}", m.get("card"), kind="update", cid=cid, level="action", marker=p["title"][:40]))
    return "staged"


async def act(cid, action, body):
    m = hub.meta(cid)
    if action in ("check", "refresh"):
        await refresh(fetch=True)
        return "ok"
    if action in ("update", "rollback"):
        if _C["running"]:
            raise web.HTTPConflict(text="Something is already running.")
        await refresh()
        if _C["dirty"]:
            raise web.HTTPConflict(text="The Hermes checkout has local changes. Commit or stash them first: nothing was touched.")
        if action == "update":
            if not _C["behind"]:
                raise web.HTTPConflict(text="Hermes is already up to date.")
            argv = _argv("run_command", [hub.HERMES, "update"])
            n = _C["behind"]
            return _stage(cid, m, kind="update", label="Update", title=f"Update Hermes ({n} change{'' if n == 1 else 's'})?", command=" ".join(argv),
                          detail=f"Runs the command below on this machine. Hermes is at {_C['head'][:7]} now.\n"
                                 f"Rollback plan: if it goes wrong, Roll back returns the checkout to {_C['head'][:7]} (git reset --hard). "
                                 "Either way Hermes needs a restart to load the change.")
        prev = _load().get("prev")
        if not prev or prev == _C["head"]:
            raise web.HTTPConflict(text="There is no earlier version recorded to go back to.")
        return _stage(cid, m, kind="rollback", label="Roll back", to=prev, title=f"Roll Hermes back to {prev[:7]}?",
                      command=f"git -C {repo_root()} reset --hard {prev}",
                      detail=f"Returns the checkout from {_C['head'][:7]} to the commit it was at before the last update. Then restart Hermes.")
    if action == "cancel":
        if m.get("pending"):
            hub.upd(cid, pending=None, last={"ok": True, "text": "Cancelled. Nothing was changed.", "at": time.time()})
        return "cancelled"
    if action == "approve":
        p = m.get("pending")
        if not p or (body.get("id") and body["id"] != p["id"]):
            raise web.HTTPConflict(text="Nothing is waiting for approval.")
        if body.get("dry_run"):
            hub.upd(cid, pending=None, last={"ok": True, "text": f"DRY RUN: not run: {p['command']}", "at": time.time()})
            return "dry_run ok"
        if _C["running"]:
            raise web.HTTPConflict(text="Something is already running.")
        hub.upd(cid, pending=None, last=None)
        hub.emit(cid, "approve", p["title"])
        _C["running"] = p["kind"]
        hub.spawn(_do(p), app="update")
        return "started"
    return None


def waiting():
    p = hub.meta(CID).get("pending")
    if not p:
        return []
    return [{"id": "update:" + p["id"], "app": "update", "app_label": "Hermes update", "owner_cid": CID, "title": p["title"],
             "why": f"{p['detail']}\n{p['command']}", "updated": p.get("at", 0), "low_risk": False, "color": "#0a84ff",
             "actions": [{"label": "Cancel", "action": "cancel", "payload": {}, "style": "ghost"},
                         {"label": p["label"], "action": "approve", "payload": {"id": p["id"]}, "style": "orange"}]}]


async def http(req, tail):
    if tail == "open" and req.method == "POST":
        return web.json_response(hub.singleton(CID, TITLE, "update.html"))
    raise web.HTTPNotFound()


async def startup():
    hub.singleton(CID, TITLE, "update.html")
    hub.spawn(_watch(), app="update")
