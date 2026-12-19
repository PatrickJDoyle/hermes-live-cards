"""Routines card: every Hermes scheduled job of the default profile.

Source of truth, in order:
  1. the Hermes API server (GET /api/jobs, POST /api/jobs/<id>/pause|resume|run) when config has an api_key;
  2. otherwise <HERMES_HOME>/cron/jobs.json for the list and the `hermes cron` CLI for actions.
Recent run history comes from <HERMES_HOME>/cron/executions.db: ONE read-only query for all jobs, run off
the event loop and cached. Jobs matching config "protected_jobs" are read-only (status only, no buttons).

State: data/routines/state.json {seen_failures:[ "<id>@<last_run_at>" ]}
No jobs yet (fresh Hermes) -> an empty board, not an error.
"""
import os
import asyncio, json, re, sqlite3, time, zlib
from datetime import datetime
from aiohttp import web
import hub

KINDS = ["routines"]
TIER = "recommended"
TITLE = "Routines"
BLURB = "Your scheduled Hermes jobs: history, Run now, Pause, and a push when one fails."
CID = "routines"
ICON = "⏱"
RDIR = hub.data_dir("routines")
STATE = RDIR / "state.json"
CRON_JOBS = hub.HERMES_HOME / "cron" / "jobs.json"
CRON_DB_PATH = hub.HERMES_HOME / "cron" / "executions.db"
HERMES = hub.HERMES
SETTINGS = [
    {"id": "default_tab", "label": "Open on", "type": "select", "default": "all", "group": "Routines",
     "options": [["all", "All"], ["failing", "Failing"], ["paused", "Paused"]]},
    {"id": "sort", "label": "Sort by", "type": "select", "default": "status", "group": "Routines",
     "options": [["status", "Status"], ["name", "Name"], ["next", "Next run"]]},
    {"id": "history_dots", "label": "Runs of history shown", "type": "number", "default": 6, "min": 3, "max": 12, "step": 1, "group": "Routines"},
    {"id": "alert_streak", "label": "Alert after this many failures in a row", "type": "number", "default": 1, "min": 1, "max": 5, "step": 1, "group": "Routines"},
    {"id": "show_protected", "label": "Show protected jobs", "type": "toggle", "default": True, "group": "Routines"},
]
_jobs = {"ts": 0.0, "jobs": [], "source": "", "mtime": 0.0}
_hist = {"ts": 0.0, "by": {}}


_MEM = {}      # the state file's working copy (the hub writes files off the event loop: never read one back)


def _load_state():
    if "s" not in _MEM:
        try:
            _MEM["s"] = json.load(open(STATE))
        except Exception:
            _MEM["s"] = {"seen_failures": []}
    return json.loads(json.dumps(_MEM["s"]))


def _save_state(s):
    _MEM["s"] = json.loads(json.dumps(s))
    hub.write_private(STATE, json.dumps(s, indent=1))


def _read_jobs_file():
    """Blocking. Returns (jobs, mtime)."""
    if not CRON_JOBS.exists():
        return [], 0.0
    try:
        d = json.load(open(CRON_JOBS))
    except Exception as e:
        hub.log("routines: can't read jobs.json", repr(e)); return [], 0.0
    jobs = d.get("jobs", []) if isinstance(d, dict) else (d if isinstance(d, list) else [])
    return [j for j in jobs if isinstance(j, dict) and j.get("id")], CRON_JOBS.stat().st_mtime


async def load_jobs(force=False):
    """The job list, cached 4s. API first (no file or CLI access needed), jobs.json as the fallback."""
    if not force and time.time() - _jobs["ts"] < 4:
        return _jobs["jobs"]
    jobs, source = None, ""
    if hub.API_KEY:
        try:
            st, d = await hub.api_call("GET", "/api/jobs?include_disabled=true", timeout=6)
            if st == 200 and isinstance(d.get("jobs"), list):
                jobs, source = [j for j in d["jobs"] if isinstance(j, dict) and j.get("id")], "Hermes API"
        except Exception as e:
            hub.log("routines: /api/jobs unavailable, using jobs.json:", repr(e))
    if jobs is None:
        jobs, _ = await hub.off_loop(_read_jobs_file)
        source = "jobs.json"
    _jobs.update(ts=time.time(), jobs=jobs, source=source)
    return jobs


def is_protected(name):
    pats = [str(x).lower() for x in hub.CFG.get("protected_jobs", [])]
    return any(x in (name or "").lower() for x in pats)


# ---------------- plain-English schedule ----------------
MONTHS = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _hm(h, m):
    return f"{int(h):02d}:{int(m):02d}"


def _days(dow):
    if dow in ("1-5", "MON-FRI", "mon-fri"):
        return "weekdays"
    if dow in ("0,6", "6,0", "6,7", "SAT,SUN", "sat,sun"):
        return "weekends"
    out = []
    for part in dow.split(","):
        if "-" in part:
            a, b = part.split("-", 1)
            out.append(f"{DAYS[int(a)]}–{DAYS[int(b)]}")
        else:
            out.append(DAYS[int(part)])
    return ", ".join(out)


def _times(hr, mi):
    """"09:00", "09:00, 17:00", "hourly 09:00–17:00", "every hour at :05"."""
    if hr == "*":
        return f"every hour at :{int(mi):02d}"
    if hr.startswith("*/"):
        return f"every {int(hr[2:])}h at :{int(mi):02d}"
    parts = []
    for p in hr.split(","):
        if "-" in p:
            a, b = p.split("-", 1)
            parts.append(f"hourly {_hm(a, mi)}–{_hm(b, mi)}")
        else:
            parts.append(_hm(p, mi))
    return ", ".join(parts)


def cron_to_words(expr):
    """Plain English for the common shapes; anything unusual falls back to the raw expression. Never raises."""
    try:
        mi, hr, dom, mon, dow = str(expr).split()
        star = dom == "*" and mon == "*"
        if mi.startswith("*/") and hr == "*" and star and dow == "*":
            return f"every {int(mi[2:])} min"
        if mi == "*" and hr == "*" and star and dow == "*":
            return "every minute"
        if mi == "*" and hr.startswith("*/") and star and dow == "*":
            return f"every {int(hr[2:])}h"
        if not mi.isdigit():
            return expr
        t = _times(hr, mi)
        if star and dow == "*":
            return t if t.startswith(("every", "hourly")) else "daily at " + t
        if star:
            return f"{_days(dow)} at {t}" if not t.startswith(("every", "hourly")) else f"{_days(dow)}, {t}"
        if mon == "*" and dow == "*":
            days = dom.split(",")
            suffix = {"1": "st", "2": "nd", "3": "rd", "21": "st", "22": "nd", "23": "rd", "31": "st"}
            lbl = " and ".join(f"{int(d)}{suffix.get(d, 'th')}" for d in days)
            return f"monthly on the {lbl} at {t}"
        if dom.isdigit() and mon.isdigit() and dow == "*":
            return f"once on {MONTHS[int(mon)]} {int(dom)} at {t}"
    except Exception:
        pass
    return expr


def plain_schedule(j):
    sch = j.get("schedule") or {}
    if isinstance(sch, dict) and sch.get("kind") == "cron" and sch.get("expr"):
        return cron_to_words(sch["expr"])
    if isinstance(sch, str) and len(sch.split()) == 5:
        return cron_to_words(sch)
    return j.get("schedule_display") or "—"


def parse_ts(iso):
    """ISO timestamp -> epoch seconds, honouring its UTC offset (so it stays right across DST changes).
    A timestamp with no offset is read as this machine's local time."""
    if not iso:
        return None
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def rel_time(iso, past=False, now=None):
    t = parse_ts(iso)
    if t is None:
        return None
    now = time.time() if now is None else now
    d = (now - t) if past else (t - now)
    if d < 0:
        return "just now" if past else "due now"
    if d < 90:
        return "just now" if past else "in <1 min"
    for n, lbl in ((86400, "d"), (3600, "h"), (60, "m")):
        if d >= n:
            v = int(d // n)
            return f"{v}{lbl} ago" if past else f"in {v}{lbl}"
    return "now"


FIX_HINTS = [
    (r"blocked_config|credential|rate-limited|rate.limit", "Check `hermes auth list` / the provider API key for this profile."),
    (r"vault item.*not found|vault_[a-f0-9]+ not found", "A saved vault item is missing: add it again with a vault card."),
    (r"exit code 127|No such file|command not found", "A script path is broken on this machine: check it still exists."),
    (r"429|rate limit", "Hit a provider rate limit: wait, or pin a different model or provider."),
    (r"GatewayUnavailable|draining", "The Hermes gateway was mid-restart. This usually heals itself; run it again if it keeps happening."),
    (r"timeout|timed out", "The job ran long and timed out: check what it was waiting on."),
]


def fix_hint(err):
    if not err:
        return None
    for pat, hint in FIX_HINTS:
        if re.search(pat, err, re.I):
            return hint
    return "Check `hermes cron runs <id>` for the full error."


def one_line(s, n=170):
    if not s:
        return None
    s = str(s).strip().splitlines()[0] if str(s).strip() else ""
    return s[:n] + ("…" if len(s) > n else "")


def _read_history():
    """Blocking, read-only: the last 12 attempts per job, in ONE query for every job."""
    by = {}
    if not CRON_DB_PATH.exists():
        return by
    try:
        db = sqlite3.connect(f"file:{CRON_DB_PATH}?mode=ro", uri=True, timeout=2)
        try:
            for job_id, status, at in db.execute("select job_id, status, claimed_at from executions order by claimed_at desc limit 4000"):
                lst = by.setdefault(job_id, [])
                if len(lst) < 12:
                    lst.append({"ok": status == "completed", "t": at})
        finally:
            db.close()
    except Exception as e:
        hub.log("routines: executions.db read failed", repr(e))
    return {k: v[::-1] for k, v in by.items()}


async def history():
    if time.time() - _hist["ts"] > 20:
        _hist.update(ts=time.time(), by=await hub.off_loop(_read_history))
    return _hist["by"]


def _ok(j):
    return j.get("last_status") in ("ok", None) and j.get("state") != "failed"


# ---------------- state for the card ----------------
async def state(cid, m):
    jobs = await load_jobs()
    hist = await history()
    rows, vparts = [], []
    for j in jobs:
        protected = is_protected(j.get("name"))
        status = j.get("last_status")
        ok = _ok(j)
        dots = hist.get(j["id"]) or ([{"ok": status == "ok", "t": j.get("last_run_at")}] if j.get("last_run_at") else [])
        err = one_line(j.get("last_error"))
        rows.append({
            "id": j["id"], "name": j.get("name") or j["id"], "protected": protected,
            "schedule": plain_schedule(j), "enabled": bool(j.get("enabled", True)),
            "paused": j.get("state") == "paused", "completed_job": j.get("state") == "completed",
            "next_run": rel_time(j.get("next_run_at")) if j.get("enabled", True) else None,
            "next_ts": parse_ts(j.get("next_run_at")),
            "last_run": rel_time(j.get("last_run_at"), past=True),
            "ok": ok, "dots": dots, "last_error": err if not ok else None,
            "fix_hint": fix_hint(err) if not ok else None,
            "failure_streak": j.get("failure_streak", 0),
        })
        # relative times change every minute; fold them in at minute resolution so a quiet board stays quiet
        vparts.append((j["id"], j.get("name"), status, j.get("enabled"), j.get("state"), rows[-1]["next_run"], rows[-1]["last_run"], len(dots)))
    rows.sort(key=lambda r: (r["protected"], r["ok"], r["name"] or ""))
    failing = sum(1 for r in rows if not r["ok"] and not r["protected"])
    return {"v": zlib.crc32(json.dumps(vparts, sort_keys=True, default=str).encode()), "jobs": rows, "failing": failing,
            "total": len(rows), "source": _jobs["source"]}


# ---------------- watcher: detect NEW failures every 5 min ----------------
async def _check_new_failures(push=True):
    st = _load_state()
    seen = set(st.get("seen_failures", []))
    need = int(hub.settings_for("routines", CID).get("alert_streak") or 1)
    changed = False
    for j in await load_jobs(force=True):
        if is_protected(j.get("name")) or _ok(j):
            continue
        key = f"{j['id']}@{j.get('last_run_at')}"
        if key in seen:
            continue
        seen.add(key); changed = True
        if push and int(j.get("failure_streak") or 1) >= need:
            path = hub.write_card(CID, "routines.html")
            text = f"⚠️ Routines: \"{j.get('name')}\" failed ({one_line(j.get('last_error')) or j.get('last_status')})"
            hub.spawn(hub.push(text, path, kind="routines", cid=CID, level="failure", marker="Routines:"))
    if changed:
        st["seen_failures"] = sorted(seen)[-500:]
        _save_state(st)


async def _watch_loop():
    while True:
        await asyncio.sleep(300)
        try:
            await _check_new_failures()
        except Exception as e:
            hub.log("routines watcher error", repr(e))


# ---------------- actions ----------------
async def _run_cmd(*args, timeout=30):
    p = await asyncio.create_subprocess_exec(
        HERMES, *args, cwd=os.path.expanduser("~"), stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill(); return 124, "timed out"
    return p.returncode, out.decode(errors="ignore")


async def _cli_run_bg(jid, name):
    rc, out = await _run_cmd("cron", "run", jid, "--accept-hooks", timeout=900)
    hub.log("routines: cli run", name, "rc", rc, one_line(out, 120) or "")
    _jobs["ts"] = 0


TAP_ONLY = ("run", "pause", "resume")      # they change what Hermes does on its own: the user's tap only


async def act(cid, action, body):
    jid = str(body.get("id") or "")
    if action in ("run", "pause", "resume"):
        j = next((x for x in await load_jobs(force=True) if x["id"] == jid), None)
        if not j:
            raise web.HTTPNotFound(text="no such job")
        if is_protected(j.get("name")):
            raise web.HTTPForbidden(text="protected jobs are read-only here")
        if body.get("dry_run"):
            return f"dry-run: would {action} \"{j.get('name')}\""
        via = ""
        if hub.API_KEY:
            try:
                st, d = await hub.api_call("POST", f"/api/jobs/{jid}/{action}", {}, timeout=20)
                via = "ok" if st < 300 else ""
                if st >= 300 and st not in (404, 405, 501, 503):
                    return f"{action} failed: {one_line(str(d.get('error') or d), 160)}"
            except Exception as e:
                hub.log("routines: api action failed, trying the CLI:", repr(e))
        if not via:
            if action == "run":      # a run can take minutes: start it and return; the board shows the result
                hub.spawn(_cli_run_bg(jid, j.get("name")), app="routines")
            else:
                rc, out = await _run_cmd("cron", action, jid)
                if rc != 0:
                    return f"{action} failed: {one_line(out, 160)}"
        _jobs["ts"] = 0; _hist["ts"] = 0
        return {"run": "Started.", "pause": "Paused.", "resume": "Resumed."}[action]
    return None


async def http(req, tail):
    if tail == "open" and req.method == "POST":
        return web.json_response(hub.singleton(CID, "Routines", "routines.html"))
    raise web.HTTPNotFound()


async def startup():
    hub.singleton(CID, "Routines", "routines.html")
    # Seed seen-failures with everything already on record, so only failures AFTER this start push.
    try:
        await _check_new_failures(push=False)
    except Exception as e:
        hub.log("routines seed error", repr(e))
    hub.spawn(_watch_loop(), app="routines")
