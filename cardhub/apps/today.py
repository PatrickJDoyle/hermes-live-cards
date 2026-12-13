"""Today card: a morning overview. Pure aggregator: no writes anywhere, no outside-world actions.

Sections, each shown only if its source actually answers:
 1. Waiting on you: hub.collect_waiting() (every app's waiting() hook + generic job cards), grouped per app.
 2. Calendar (optional): config "today.calendar_command" is any command that prints a JSON list of today's
    events, either Google-Calendar-shaped ({summary, start:{dateTime|date}, end, location}) or simple
    ({title, time, where}). Not configured -> section hidden. Run read-only, cached 10 min.
 3. Plugin sections: every app's today_sections() hook.
 4. Weather (optional): Open-Meteo for config "location" {name, lat, lon}. No location -> hidden.

Calendar and weather are stale-while-revalidate: state() never waits for them. It returns what it has and
refreshes in the background, both sources in parallel.
Time zone: config "timezone" (IANA name), else the box's local zone.
"""
import asyncio, json, shlex, time, zlib
from datetime import datetime
from aiohttp import web, ClientTimeout
import hub

KINDS = ["today"]
CID = "today"
ICON = "☀️"
TCFG = hub.CFG.get("today") or {}
LOC = hub.CFG.get("location") or {}
SECTIONS = [["waiting", "Waiting on you"], ["calendar", "Calendar"], ["extras", "Sections from other cards"], ["weather", "Weather"]]
SETTINGS = [
    {"id": "greeting_name", "label": "Name in the greeting", "type": "text", "default": "", "max_len": 30, "placeholder": "e.g. Sam", "group": "Today"},
    {"id": "temp_unit", "label": "Temperature", "type": "select", "default": "c", "options": [["c", "°C"], ["f", "°F"]], "group": "Today"},
    {"id": "forecast_hours", "label": "Forecast hours", "type": "number", "default": 6, "min": 3, "max": 12, "step": 1, "group": "Today"},
    {"id": "calendar_limit", "label": "Calendar events shown", "type": "number", "default": 8, "min": 3, "max": 20, "step": 1, "group": "Today"},
]

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(hub.CFG["timezone"]) if hub.CFG.get("timezone") else None
except Exception:
    TZ = None

CACHE = {"calendar": {"ts": 0, "data": None, "error": None, "busy": False},
         "weather": {"ts": 0, "data": None, "error": None, "busy": False}}
CAL_TTL, WX_TTL = 600, 1800  # 10 min, 30 min


def now_local():
    return datetime.now(TZ) if TZ else datetime.now().astimezone()


def _has_location():
    try:
        lat, lon = float(LOC.get("lat")), float(LOC.get("lon"))
    except (TypeError, ValueError):
        return False
    return not (lat == 0 and lon == 0)


# ---------------- 1. waiting on you ----------------
async def waiting_section():
    items = await hub.collect_waiting()
    groups = {}
    for it in items:
        groups.setdefault(it.get("app") or "run", []).append(it)
    out = []
    for app, its in groups.items():
        if len(its) == 1:
            label = f"{its[0].get('app_label')}: {its[0].get('title')}"
        else:
            label = f"{its[0].get('app_label')}: {len(its)} things need your OK"
        out.append({"label": label[:140], "card": app, "say": its[0].get("say") or "show the needs-you inbox card"})
    return out


# ---------------- 2. calendar (optional, any command) ----------------
async def _run_calendar():
    cmd = TCFG.get("calendar_command")
    args = cmd if isinstance(cmd, list) else shlex.split(str(cmd))
    args = [str(hub.xpath(a)) if a.startswith(("~", "$")) else a for a in args]
    p = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(p.communicate(), 30)
    except asyncio.TimeoutError:
        p.kill(); raise RuntimeError("calendar command timed out")
    if p.returncode != 0:
        raise RuntimeError((err or out).decode(errors="ignore")[-300:] or "calendar command failed")
    return json.loads(out.decode().strip().splitlines()[-1])


def _norm_event(ev):
    if "title" in ev and "start" not in ev:     # simple shape
        return {"title": str(ev.get("title") or "(untitled)"), "time": str(ev.get("time") or ""), "where": str(ev.get("where") or ""),
                "sort": str(ev.get("sort") or ev.get("time") or "")}
    s = (ev.get("start") or {}).get("dateTime") or (ev.get("start") or {}).get("date")
    if not s:
        return None
    all_day = len(s) <= 10
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        st = "" if all_day else (dt.astimezone(TZ) if TZ else dt.astimezone()).strftime("%H:%M")
    except Exception:
        st = ""
    return {"title": ev.get("summary") or "(untitled)", "time": "All day" if all_day else st,
            "where": ev.get("location") or "", "sort": s}


async def _load_calendar():
    out = [e for e in (_norm_event(ev) for ev in await _run_calendar()) if e]
    out.sort(key=lambda x: x["sort"])
    return out


# ---------------- 4. weather ----------------
async def _load_weather():
    tzq = hub.CFG.get("timezone") or "auto"
    url = (f"https://api.open-meteo.com/v1/forecast?latitude={float(LOC['lat'])}&longitude={float(LOC['lon'])}"
           "&current=temperature_2m,weather_code&hourly=temperature_2m,precipitation_probability,weather_code"
           "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code"
           f"&timezone={tzq.replace('/', '%2F')}&forecast_days=2")
    async with hub.http().get(url, timeout=ClientTimeout(total=10)) as r:
        d = await r.json(content_type=None)
    hourly = d.get("hourly") or {}
    times = hourly.get("time") or []
    now_iso = now_local().strftime("%Y-%m-%dT%H:00")
    start = next((i for i, t in enumerate(times) if t >= now_iso), 0)
    strip = []
    for i in range(start, min(start + 12, len(times))):
        strip.append({"t": times[i][-5:], "temp": hourly["temperature_2m"][i],
                      "pop": hourly.get("precipitation_probability", [None] * len(times))[i],
                      "code": hourly["weather_code"][i]})
    daily = d.get("daily") or {}
    return {"now": (d.get("current") or {}).get("temperature_2m"), "now_code": (d.get("current") or {}).get("weather_code"),
            "max": (daily.get("temperature_2m_max") or [None])[0], "min": (daily.get("temperature_2m_min") or [None])[0],
            "pop": (daily.get("precipitation_probability_max") or [None])[0], "strip": strip}


async def _refresh(name, loader):
    c = CACHE[name]
    try:
        c.update(data=await loader(), error=None)
    except Exception as e:
        c.update(error=str(e)[:200])
    finally:
        c.update(ts=time.time(), busy=False)
        hub._STATE.pop(CID, None)


def _source(name, enabled, loader, ttl):
    """Stale-while-revalidate: return the cache now; if it is old, refresh it in the background (single-flight)."""
    if not enabled:
        return None
    c = CACHE[name]
    if time.time() - c["ts"] > ttl and not c["busy"]:
        c["busy"] = True
        hub.spawn(_refresh(name, loader), app="today")
    return c


# ---------------- aggregate state ----------------
async def state(cid, m):
    cal = _source("calendar", bool(TCFG.get("calendar_command")), _load_calendar, CAL_TTL)
    wx = _source("weather", _has_location(), _load_weather, WX_TTL)
    payload = {
        "date": now_local().strftime("%A %-d %B"),
        "waiting": await waiting_section(),
        "calendar": None if cal is None else {"events": cal["data"] or [], "error": cal["error"] if cal["data"] is None else None},
        "sections": await hub.collect_today_sections(),
        "weather": None if wx is None else {"data": wx["data"], "error": wx["error"], "place": LOC.get("name") or "Weather"},
    }
    payload["v"] = zlib.crc32(json.dumps(payload, sort_keys=True, default=str).encode())
    return payload


async def act(cid, action, body):
    if action == "refresh":
        for c in CACHE.values():
            c["ts"] = 0
        return "ok"
    return None


async def http(req, tail):
    if tail == "open" and req.method == "POST":
        return web.json_response(hub.singleton(CID, "Today", "today.html"))
    raise web.HTTPNotFound()


async def startup():
    hub.singleton(CID, "Today", "today.html")
