"""A small iCalendar (RFC 5545) reader: "which events fall on this day?" for the Today card's calendar feed.

Pure functions, stdlib only, no I/O. Handles what real feeds (Google, iCloud, Outlook, Fastmail) actually send:
folded lines, DTSTART/DTEND with TZID=, a trailing Z, floating times and all-day VALUE=DATE, DURATION, escaped text,
STATUS:CANCELLED, and repeating events: RRULE FREQ=DAILY|WEEKLY|MONTHLY|YEARLY with INTERVAL, BYDAY (also "2TU" /
"-1FR" in a monthly rule), BYMONTHDAY, UNTIL and COUNT, minus EXDATE and minus instances a RECURRENCE-ID replaces.
Anything it can't read is skipped, never raised.

    events_on(text, day, tz=None) -> [{"title", "time", "where", "sort"}]     sorted, all-day first
"""
import re
from datetime import date, datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except Exception:      # pragma: no cover
    ZoneInfo = None

WD = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
MAX_OCC = 8000         # occurrences walked per event before giving up (22 years of a daily event)
_ESC = re.compile(r"\\([\\;,nN])")


def _unfold(text):
    out = []
    for line in str(text).replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line[:1] in (" ", "\t") and out:
            out[-1] += line[1:]
        elif line:
            out.append(line)
    return out


def _prop(line):
    """'DTSTART;TZID=Europe/Paris:20260101T090000' -> ('DTSTART', {'TZID': 'Europe/Paris'}, '20260101T090000')."""
    head, sep, value = line.partition(":")
    if '"' in head:      # a quoted parameter may itself contain ':'
        m = re.match(r'((?:[^":]|"[^"]*")*):(.*)', line, re.S)
        if m:
            head, value = m.group(1), m.group(2)
    name, *params = head.split(";")
    return name.upper(), {k.upper(): v.strip('"') for k, _, v in (p.partition("=") for p in params)}, value


def _text(v):
    return _ESC.sub(lambda m: "\n" if m.group(1) in "nN" else m.group(1), v).strip()


def _zone(tzid, local):
    if tzid and ZoneInfo:
        try:
            return ZoneInfo(tzid)
        except Exception:
            pass
    return local


def _when(value, params, local):
    """-> (naive wall-clock datetime, tzinfo it is in, all_day) or None."""
    v = value.strip()
    try:
        if params.get("VALUE") == "DATE" or re.fullmatch(r"\d{8}", v):
            return datetime.strptime(v[:8], "%Y%m%d"), local, True
        dt = datetime.strptime(v[:15], "%Y%m%dT%H%M%S")
    except ValueError:
        return None
    return dt, (timezone.utc if v.endswith("Z") else _zone(params.get("TZID"), local)), False


def _duration(v):
    m = re.fullmatch(r"([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", v.strip())
    if not m:
        return None
    w, d, h, mi, s = (int(x or 0) for x in m.groups()[1:])
    return timedelta(weeks=w, days=d, hours=h, minutes=mi, seconds=s)


def _rule(v):
    r = {k.upper(): x for k, _, x in (p.partition("=") for p in v.split(";")) if k}
    try:
        r["INTERVAL"] = max(1, int(r.get("INTERVAL", 1)))
        r["COUNT"] = int(r["COUNT"]) if r.get("COUNT") else None
    except ValueError:
        return None
    days = []
    for d in filter(None, (r.get("BYDAY") or "").split(",")):
        m = re.fullmatch(r"([+-]?\d+)?(MO|TU|WE|TH|FR|SA|SU)", d.strip().upper())
        if m:
            days.append((int(m.group(1) or 0), WD[m.group(2)]))
    r["BYDAY"] = days
    try:
        r["BYMONTHDAY"] = [int(x) for x in filter(None, (r.get("BYMONTHDAY") or "").split(","))]
    except ValueError:
        r["BYMONTHDAY"] = []
    return r if r.get("FREQ") in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY") else None


def _month_len(y, m):
    return (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)).day


def _month_days(y, m, rule, dom):
    n = _month_len(y, m)
    if rule["BYDAY"]:
        out = set()
        for nth, wd in rule["BYDAY"]:
            hits = [d for d in range(1, n + 1) if date(y, m, d).weekday() == wd]
            if nth == 0:
                out.update(hits)
            elif 0 < nth <= len(hits):
                out.add(hits[nth - 1])
            elif nth < 0 and -nth <= len(hits):
                out.add(hits[nth])
        return sorted(out)
    if rule["BYMONTHDAY"]:
        return sorted({d if d > 0 else n + 1 + d for d in rule["BYMONTHDAY"] if 0 < (d if d > 0 else n + 1 + d) <= n})
    return [dom] if dom <= n else []


def _occurrences(dt0, rule, skip_to=None):
    """Naive start times of a repeating event, ascending, endless. skip_to (only without COUNT) jumps a daily or
    weekly rule close to the day we care about instead of walking years of history."""
    freq, step = rule["FREQ"], rule["INTERVAL"]
    wds = sorted({wd for _, wd in rule["BYDAY"]})
    if freq == "DAILY":
        d = dt0
        if skip_to and skip_to > dt0:
            d += timedelta(days=((skip_to - dt0).days // step) * step)
        while True:
            if not wds or d.weekday() in wds:
                yield d
            d += timedelta(days=step)
    elif freq == "WEEKLY":
        wds = wds or [dt0.weekday()]
        week = dt0 - timedelta(days=dt0.weekday())
        if skip_to and skip_to > dt0:
            week += timedelta(weeks=((skip_to - week).days // (7 * step)) * step)
        while True:
            for wd in wds:
                d = week + timedelta(days=wd)
                if d >= dt0:
                    yield d
            week += timedelta(weeks=step)
    elif freq == "MONTHLY":
        y, m = dt0.year, dt0.month
        for _ in range(MAX_OCC):
            for day in _month_days(y, m, rule, dt0.day):
                d = dt0.replace(year=y, month=m, day=day)
                if d >= dt0:
                    yield d
            m += step; y, m = y + (m - 1) // 12, (m - 1) % 12 + 1
    else:
        for y in range(dt0.year, dt0.year + MAX_OCC * step, step):
            try:
                yield dt0.replace(year=y)
            except ValueError:      # 29 February in a short year
                pass


def _events(text, local):
    cur, out = None, []
    for line in _unfold(text):
        up = line.upper()
        if up == "BEGIN:VEVENT":
            cur = {"ex": []}
        elif up == "END:VEVENT":
            if cur is not None and cur.get("start"):
                out.append(cur)
            cur = None
        elif cur is not None:
            name, params, value = _prop(line)
            if name == "DTSTART":
                cur["start"] = _when(value, params, local)
            elif name == "DTEND":
                cur["end"] = _when(value, params, local)
            elif name == "DURATION":
                cur["dur"] = _duration(value)
            elif name == "SUMMARY":
                cur["title"] = _text(value)
            elif name == "LOCATION":
                cur["where"] = _text(value)
            elif name == "STATUS":
                cur["status"] = value.strip().upper()
            elif name == "UID":
                cur["uid"] = value.strip()
            elif name == "RRULE":
                cur["rule"] = _rule(value)
            elif name == "EXDATE":
                cur["ex"] += [w for w in (_when(x, params, local) for x in value.split(",")) if w]
            elif name == "RECURRENCE-ID":
                cur["rid"] = _when(value, params, local)
    return out


def _aware(naive, tz, local):
    return naive.replace(tzinfo=tz or local).astimezone(local)


def events_on(text, day, tz=None):
    """Events from an iCalendar feed that touch `day` (a date) in time zone `tz` (default: this machine's)."""
    local = tz or datetime.now().astimezone().tzinfo
    lo = datetime(day.year, day.month, day.day, tzinfo=local)
    hi = lo + timedelta(days=1)
    evs = _events(text, local)
    replaced = {}      # uid -> starts that a RECURRENCE-ID instance replaces
    for e in evs:
        if e.get("rid") and e.get("uid"):
            replaced.setdefault(e["uid"], set()).add(_aware(e["rid"][0], e["rid"][1], local))
    out = []
    for e in evs:
        if e.get("status") == "CANCELLED":
            continue
        s0, stz, all_day = e["start"]
        if e.get("end") and e["end"][0] > s0:
            dur = e["end"][0] - s0
        else:
            dur = e.get("dur") or (timedelta(days=1) if all_day else timedelta(0))
        skip = {_aware(x[0], x[1], local) for x in e["ex"]} | (replaced.get(e.get("uid"), set()) if not e.get("rid") else set())
        rule = None if e.get("rid") else e.get("rule")
        if rule:
            until = None      # the first instant that is past UNTIL (UNTIL itself is inclusive)
            if rule.get("UNTIL"):
                u = _when(rule["UNTIL"], {}, local)
                until = u and (_aware(u[0], u[1], local) + (timedelta(days=1) if u[2] else timedelta(seconds=1)))
            jump = None if rule["COUNT"] else (lo.replace(tzinfo=None) - dur - timedelta(days=2))
            starts = _occurrences(s0, rule, jump)
        else:
            until, starts = None, iter([s0])
        for n, s in enumerate(starts):
            if n >= MAX_OCC or (rule and rule["COUNT"] is not None and n >= rule["COUNT"]):
                break
            a = s.replace(tzinfo=local) if all_day else _aware(s, stz, local)
            if a >= hi or (until is not None and a >= until):
                break
            b = a + dur
            if (b > lo or (a == b and a >= lo)) and a not in skip:
                whole = all_day or (a <= lo and b >= hi)
                out.append({"title": e.get("title") or "(untitled)", "where": e.get("where") or "",
                            "time": "All day" if whole else a.strftime("%H:%M") if a >= lo else "until " + b.strftime("%H:%M"),
                            "sort": ("0" if whole else "1") + max(a, lo).strftime("%H:%M") + (e.get("title") or "")})
    out.sort(key=lambda x: x["sort"])
    return out
