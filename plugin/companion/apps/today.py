"""Today card: a morning overview. Pure aggregator: no writes anywhere, no outside-world actions.

Sections, each shown only if its source actually answers:
 1. Waiting on you: hub.collect_waiting() (every app's waiting() hook + generic job cards), grouped per app.
 2. Calendar (optional), from either of:
    - a calendar feed (ICS): the private "secret address in iCal format" every calendar service offers. It is a
      bearer link, so it is a Hermes plugin setting (LIVE_CARDS_CALENDAR_ICS_URL, entered by the user), never typed in chat or
      written to config. Read by ics.py: repeating events included. Fetched through netguard.py: https only,
      and no hop (redirects included) may land on a private, loopback or link-local address.
    - config "today.calendar_command" (config.json only): any command that prints a JSON list of today's events,
      either Google-Calendar-shaped ({summary, start:{dateTime|date}, end, location}) or simple ({title, time, where}).
    Read-only, cached 10 min.
 3. Plugin sections: every app's today_sections() hook.
 4. Weather (optional): Open-Meteo for a place: config "location" {name, lat, lon}, or what guided setup saved
    (place, lat, lon).

Calendar and location are optional REQUIRES: without one, that section shrinks to a one-line "Set up" hint
(drawn by the shared runtime) and the rest of the card works.

Calendar and weather are stale-while-revalidate: state() never waits for them. It returns what it has and
refreshes in the background, both sources in parallel.
Time zone: config "timezone" (IANA name), else the box's local zone.
"""
import asyncio, json, shlex, time, zlib
from datetime import datetime
from aiohttp import web, ClientTimeout
import hub
import ics
import netguard

KINDS = ["today"]
TIER = "recommended"
TITLE = "Today"
BLURB = "What's waiting on you, your calendar and the weather."
CID = "today"
ICON = "☀️"
ICS_ORIGIN = "https://calendar-feed.invalid"     # the calendar feed link's name for hub.get_secret (not a real site)
ICS_MAX = 3 * 1024 * 1024
FEED_WHY = {       # netguard refusals, worded without the link
    "url": "the saved calendar link, or a page it redirects to, isn't a web address",
    "scheme": "the calendar link redirects to something that isn't https://, so it wasn't followed",
    "dns": "the calendar feed's site can't be found",
    "private": "the calendar link points at (or redirects to) a private network address, so it isn't fetched",
    "redirects": "the calendar feed redirects too many times"}
SECTIONS = [["waiting", "Waiting on you"], ["calendar", "Calendar"], ["extras", "Sections from other cards"], ["weather", "Weather"]]
SETTINGS = [
    {"id": "greeting_name", "label": "Name in the greeting", "type": "text", "default": "", "max_len": 30, "placeholder": "e.g. Sam", "group": "Today"},
    {"id": "temp_unit", "label": "Temperature", "type": "select", "default": "c", "options": [["c", "°C"], ["f", "°F"]], "group": "Today"},
    {"id": "forecast_hours", "label": "Forecast hours", "type": "number", "default": 6, "min": 3, "max": 12, "step": 1, "group": "Today"},
    {"id": "calendar_limit", "label": "Calendar events shown", "type": "number", "default": 8, "min": 3, "max": 20, "step": 1, "group": "Today"},
]

SETUP = [
    {"id": "place", "label": "Place name for the weather", "hint": "e.g. Home", "type": "text"},
    {"id": "lat", "label": "Latitude", "hint": "decimal degrees, e.g. 48.85", "type": "number"},
    {"id": "lon", "label": "Longitude", "hint": "decimal degrees, e.g. 2.35", "type": "number"},
]


def _loc():
    """Where the weather is for: config "location", overlaid by what guided setup saved. Read at use time."""
    base = hub.CFG.get("location")
    loc = dict(base) if isinstance(base, dict) else {}
    c = hub.conf("today")
    for k, to in (("place", "name"), ("lat", "lat"), ("lon", "lon")):
        if c.get(k) not in (None, ""):
            loc[to] = c[k]
    return loc


def _has_location():
    loc = _loc()
    try:
        lat, lon = float(loc.get("lat")), float(loc.get("lon"))
    except (TypeError, ValueError):
        return False
    return -90 <= lat <= 90 and -180 <= lon <= 180 and not (lat == 0 and lon == 0)


async def _has_calendar():
    return bool(hub.conf("today").get("calendar_command")) or await hub.has_secret(ICS_ORIGIN)


REQUIRES = [
    {"id": "calendar", "label": "Calendar", "optional": True, "section": "calendar", "check": _has_calendar,
     "why": "Shows today's events here.",
     "how": "The calendar's private ICS feed link goes in LIVE_CARDS_CALENDAR_ICS_URL, entered by the user in "
            "`hermes plugins config live-cards` (terminal) or the Hermes Desktop: Settings, Plugins, Live Cards, then restart Hermes. Never paste the link in chat."},
    {"id": "location", "label": "Weather location", "optional": True, "section": "weather", "check": _has_location,
     "why": "Shows the forecast for where you are.",
     "how": "Ask which town, look up its latitude and longitude, then card_setup set today place, lat, lon."},
]

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(hub.CFG["timezone"]) if hub.CFG.get("timezone") else None
except Exception:
    TZ = None

CACHE = {"calendar": {"ts": 0, "data": None, "error": None, "busy": False, "key": None},
         "weather": {"ts": 0, "data": None, "error": None, "busy": False, "key": None}}
CAL_TTL, WX_TTL = 600, 1800  # 10 min, 30 min


def now_local():
    return datetime.now(TZ) if TZ else datetime.now().astimezone()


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
    cmd = hub.conf("today").get("calendar_command")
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


async def _fetch_feed():
    """The calendar feed's text. The link comes from Hermes at the moment of use and is never logged, cached or
    put in an error message."""
    sec = await hub.get_secret(ICS_ORIGIN)
    url = str((sec or {}).get("password") or "").strip()
    if url.lower().startswith("webcal://"):
        url = "https://" + url[9:]
    c = hub.conf("today")
    schemes = ("https", "http") if c.get("allow_http_feed") is True else ("https",)
    if not url.lower().startswith(tuple(x + "://" for x in schemes)):
        raise RuntimeError("the saved calendar link isn't an https:// (or webcal://) link. Set LIVE_CARDS_CALENDAR_ICS_URL again in Hermes' plugin settings.")
    try:        # redirects are followed by netguard, each hop held to the same schemes and the same address check
        async with netguard.fetch(url, allow_private=netguard.override(hub.CFG, "today"), schemes=schemes, timeout=20) as r:
            if r.status >= 300:
                raise RuntimeError(f"the calendar feed answered {r.status}. The link may have been reset: save the new one.")
            raw = await netguard.read(r, ICS_MAX + 1)
    except RuntimeError:
        raise
    except netguard.Refused as e:
        raise RuntimeError(FEED_WHY[e.code])
    except Exception as e:      # aiohttp errors can quote the URL: keep only the kind of failure
        raise RuntimeError(f"couldn't reach the calendar feed ({type(e).__name__})")
    if len(raw) > ICS_MAX:
        raise RuntimeError("the calendar feed is too large to read")
    text = raw.decode("utf-8", "replace")
    if "BEGIN:VCALENDAR" not in text[:4000].upper():
        raise RuntimeError("that link didn't return a calendar (ICS) feed")
    return text


async def _load_calendar():
    if hub.conf("today").get("calendar_command"):
        out = [e for e in (_norm_event(ev) for ev in await _run_calendar()) if e]
        out.sort(key=lambda x: x["sort"])
        return out
    return await hub.off_loop(ics.events_on, await _fetch_feed(), now_local().date(), TZ)


# ---------------- 4. weather ----------------
async def _load_weather():
    tzq = hub.CFG.get("timezone") or "auto"
    loc = _loc()
    url = (f"https://api.open-meteo.com/v1/forecast?latitude={float(loc['lat'])}&longitude={float(loc['lon'])}"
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


def _source(name, enabled, loader, ttl, key=None):
    """Stale-while-revalidate: return the cache now; if it is old, refresh it in the background (single-flight).
    `key` says what the cache is for (which place, which kind of calendar): a new key drops the old data."""
    if not enabled:
        return None
    c = CACHE[name]
    if c["key"] != key:
        c.update(key=key, ts=0, data=None, error=None)
    if time.time() - c["ts"] > ttl and not c["busy"]:
        c["busy"] = True
        hub.spawn(_refresh(name, loader), app="today")
    return c


# ---------------- aggregate state ----------------
async def state(cid, m):
    loc = _loc()
    cal = _source("calendar", await _has_calendar(), _load_calendar, CAL_TTL,
                  key="cmd" if hub.conf("today").get("calendar_command") else "feed")
    wx = _source("weather", _has_location(), _load_weather, WX_TTL, key=f"{loc.get('lat')},{loc.get('lon')}")
    payload = {
        "date": now_local().strftime("%A %-d %B"),
        "waiting": await waiting_section(),
        "calendar": None if cal is None else {"events": cal["data"] or [], "error": cal["error"] if cal["data"] is None else None},
        "sections": await hub.collect_today_sections(),
        "weather": None if wx is None else {"data": wx["data"], "error": wx["error"], "place": loc.get("name") or "Weather"},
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
