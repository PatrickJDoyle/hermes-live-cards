"""Browser takeover card: watch and drive the agent's real browser from the chat (phone or desktop).

OFF BY DEFAULT: whoever holds a takeover card can see and drive the agent's logged-in browser. It is turned on
only server-side (config "apps": {"takeover": true}, i.e. `install.sh --enable-takeover`), never from a card.

Finding the browser. Stock Hermes starts Chromium with --remote-debugging-port=0, so there is no fixed port.
discover() looks, in order, at:
  1. config "takeover": {"browsers": {"name": {"port": N | "cdp_url": "...", "label": "..."}}}  (explicit)
  2. BROWSER_CDP_URL, then `browser.cdp_url` in <HERMES_HOME>/config.yaml                       (attached browser)
  3. <HERMES_HOME>/cache/browser/chromium-records/*.json -> user_data_dir -> DevToolsActivePort  (Hermes' own launches)
  4. `browser.user_data_dir` in config.yaml -> DevToolsActivePort                                (persistent profile)
Only loopback endpoints are used. Discovery is repeated every time a takeover is opened.

Frames come from CDP Page.startScreencast (JPEG, only when the page repaints) and are only produced while a
card is pulling them; 12s without a viewer stops the screencast.
Input: tap (fractional x/y -> CSS px), text, keys, scroll, back/reload, and "Fill from vault": the card only
ever sees labels; the hub reads the login from the vault and types it into the page server-side, and only on
the exact origin the item was saved for.

While a takeover is live the hub raises a "browser fence": the Hermes plugin blocks the agent's own browser
tools, so the agent can't drive the page from under the user's finger.
"""
import asyncio, base64, json, os, re, time
from urllib.parse import urlsplit
from aiohttp import web, ClientSession, ClientTimeout, WSMsgType
import hub

KINDS = ["takeover"]
TIER = "core"
TITLE = "Browser takeover"
BLURB = "Drive your agent's browser from your phone to get past a captcha or 2FA."
CID = "takeover"
ICON = "🖥"
CARD_HTTP = ("frame",)
# Everything this card does drives the real browser or ends the takeover: only the user's own taps (the card's token).
# The agent, through the admin key, can open the card and wait, never press its controls or hand the browser back to itself.
TAP_ONLY = ("handback", "giveup", "phone", "tab", "browser", "vault_list", "vault_fill", "tap", "text", "key", "scroll", "back", "reload")
TCFG = hub.CFG.get("takeover") or {}
SETTINGS = [
    {"id": "quality", "label": "Stream quality", "type": "select", "default": "normal", "group": "Takeover",
     "options": [["low", "Low data"], ["normal", "Normal"], ["high", "Sharp"]]},
    {"id": "pause_after", "label": "Pause the stream after idle seconds", "type": "number", "default": 60, "min": 20, "max": 300, "step": 20, "group": "Takeover"},
]
QUALITY = {"low": 40, "normal": 62, "high": 80}
SKIP_URL = ("chrome://", "devtools://", "chrome-extension://", "about:blank")
_disc = {"ts": 0.0, "eps": {}}


class Sess:
    def __init__(self):
        self.browser = None; self.target = None; self.url = ""; self.title = ""
        self.ws = None; self.http = None; self.reader = None
        self.msg_id = 0; self.pending = {}
        self.frame = None; self.fn = 0; self.meta = {}; self.cond = asyncio.Condition()
        self.last_pull = 0; self.casting = False; self.lock = asyncio.Lock(); self.phone = True


S = Sess()


# ---------------- finding Hermes' Chromium ----------------
def _http_base(url):
    """ws://127.0.0.1:1234/devtools/browser/x or http://localhost:1234 -> http://127.0.0.1:1234 (loopback only)."""
    u = urlsplit(url if "//" in str(url) else f"http://{url}")
    host, port = u.hostname or "", u.port
    if host not in ("127.0.0.1", "localhost", "::1") or not port:
        return None
    return f"http://127.0.0.1:{port}"


def _yaml_browser(key):
    """`browser.<key>` from Hermes' config.yaml, without needing PyYAML."""
    p = hub.HERMES_HOME / "config.yaml"
    try:
        text = p.read_text()
    except OSError:
        return None
    try:
        import yaml
        v = ((yaml.safe_load(text) or {}).get("browser") or {}).get(key)
        return str(v) if v else None
    except Exception:
        pass
    m = re.search(r"^browser:\s*\n((?:[ \t]+.*\n?)+)", text, re.M)
    if not m:
        return None
    m2 = re.search(rf"^[ \t]+{re.escape(key)}:\s*['\"]?([^'\"\n#]+)", m.group(1), re.M)
    return m2.group(1).strip() if m2 else None


def _active_port(user_data_dir):
    try:
        with open(os.path.join(user_data_dir, "DevToolsActivePort")) as f:
            return int(f.readline().strip())
    except (OSError, ValueError):
        return None


def _alive(pid):
    try:
        os.kill(int(pid), 0); return True
    except (OSError, ValueError, TypeError):
        return False


def _discover():
    """Blocking (worker thread). Returns {name: {"base": "http://127.0.0.1:port", "label": str}}."""
    eps = {}

    def add(name, base, label):
        if base and name not in eps and base not in [e["base"] for e in eps.values()]:
            eps[name] = {"base": base, "label": label}
    for name, v in (TCFG.get("browsers") or {}).items():          # 1. explicit config
        v = v if isinstance(v, dict) else {"port": v}
        base = _http_base(v["cdp_url"]) if v.get("cdp_url") else (f"http://127.0.0.1:{int(v['port'])}" if v.get("port") else None)
        add(str(name), base, v.get("label") or str(name).title())
    for src in (os.environ.get("BROWSER_CDP_URL"), _yaml_browser("cdp_url")):   # 2. an attached browser
        if src:
            add("attached", _http_base(src), "Attached browser")
    rec_dir = hub.HERMES_HOME / "cache" / "browser" / "chromium-records"       # 3. Hermes' own launches
    try:
        recs = sorted(rec_dir.glob("*.json"), key=lambda p: -p.stat().st_mtime)
    except OSError:
        recs = []
    n = 0
    for p in recs:
        try:
            r = json.load(open(p))
        except Exception:
            continue
        port = _active_port(r.get("user_data_dir") or "")
        if port and (r.get("pid") is None or _alive(r.get("pid"))):
            n += 1
            add("agent" if n == 1 else f"agent{n}", f"http://127.0.0.1:{port}", "Agent browser" if n == 1 else f"Agent browser {n}")
    udd = _yaml_browser("user_data_dir")                                        # 4. a persistent profile
    if udd:
        port = _active_port(os.path.expanduser(udd))
        if port:
            add("profile", f"http://127.0.0.1:{port}", "Hermes profile")
    return eps


async def discover(force=False):
    if force or time.time() - _disc["ts"] > 15:
        _disc.update(ts=time.time(), eps=await hub.off_loop(_discover))
    return _disc["eps"]


async def targets(browser):
    eps = await discover()
    if browser not in eps:
        eps = await discover(force=True)
    if browser not in eps:
        raise RuntimeError("that browser isn't running any more")
    async with hub.http().get(eps[browser]["base"] + "/json/list", timeout=ClientTimeout(total=5)) as r:
        ts = await r.json(content_type=None)
    return [t for t in ts if t.get("type") == "page" and t.get("webSocketDebuggerUrl") and not t.get("url", "").startswith(SKIP_URL)]


async def cdp(method, params=None, timeout=8):
    if not S.ws or S.ws.closed:
        raise RuntimeError("not connected")
    S.msg_id += 1; i = S.msg_id
    fut = asyncio.get_running_loop().create_future(); S.pending[i] = fut
    try:
        await S.ws.send_str(json.dumps({"id": i, "method": method, "params": params or {}}))
        return await asyncio.wait_for(fut, timeout)
    finally:
        S.pending.pop(i, None)


async def _reader(ws):
    try:
        async for m in ws:
            if m.type != WSMsgType.TEXT:
                continue
            d = json.loads(m.data)
            if "id" in d and d["id"] in S.pending:
                f = S.pending.pop(d["id"])
                if not f.done(): f.set_result(d.get("result", d.get("error")))
            elif d.get("method") == "Page.screencastFrame":
                p = d["params"]
                hub.spawn(ws.send_str(json.dumps(
                    {"id": 10**9 + p["sessionId"] % 10**6, "method": "Page.screencastFrameAck", "params": {"sessionId": p["sessionId"]}})))
                async with S.cond:
                    S.frame = base64.b64decode(p["data"]); S.meta = p["metadata"]; S.fn += 1
                    S.cond.notify_all()
                _sharpen_soon()
            elif d.get("method") == "Page.frameNavigated" and not d["params"]["frame"].get("parentId"):
                S.url = d["params"]["frame"].get("url", S.url)
                hub._STATE.pop(CID, None)
    except Exception as e:
        hub.log("takeover reader", repr(e))
    finally:
        if S.ws is ws:
            S.casting = False
            for f in list(S.pending.values()):       # fail fast instead of letting every caller wait out its timeout
                if not f.done(): f.set_exception(RuntimeError("the browser connection dropped"))
            S.pending.clear()


_sharp = {"task": None, "lock": None, "t": 0.0}     # t: when the last screenshot finished


def _shot_lock():
    """A screenshot in flight makes Chrome read input coords at half scale (2x screens): taps and shots never overlap."""
    if _sharp["lock"] is None: _sharp["lock"] = asyncio.Lock()
    return _sharp["lock"]


def _sharpen_soon():
    """Screencast frames are CSS-px size (412 wide on a phone-size page) and soft. ~0.3s after the page settles,
    swap in a full-resolution screenshot (device px). Taps map through the visual viewport, not the frame size."""
    t = _sharp["task"]
    if t and not t.done(): t.cancel()
    _sharp["task"] = asyncio.get_running_loop().create_task(_sharpen(S.fn))


async def _sharpen(fn):
    try:
        await asyncio.sleep(0.3)
        if S.fn != fn or not S.casting: return
        q = max(QUALITY.get(hub.settings_for("takeover", CID).get("quality"), 62), 85)
        async with _shot_lock():
            if S.fn != fn: return
            try:
                shot = await cdp("Page.captureScreenshot", {"format": "jpeg", "quality": q}, timeout=6)
            finally:
                _sharp["t"] = time.monotonic()
        if shot and shot.get("data") and S.fn == fn:
            async with S.cond:
                S.frame = base64.b64decode(shot["data"]); S.fn += 1
                S.cond.notify_all()
    except asyncio.CancelledError:
        pass
    except Exception as e:
        hub.log("takeover sharpen", repr(e))


async def connect(browser, match=None, target_id=None):
    async with S.lock:
        ts = await targets(browser)
        if not ts:
            raise RuntimeError("no open tabs in that browser")
        t = None
        if target_id:
            t = next((x for x in ts if x["id"] == target_id), None)
        if not t and match:
            t = next((x for x in ts if str(match).lower() in (x.get("url", "") + x.get("title", "")).lower()), None)
        t = t or ts[0]
        if S.ws and not S.ws.closed:
            await restore_size()          # the tab we're leaving goes back to desktop size
        await disconnect()
        S.http = ClientSession()
        S.ws = await S.http.ws_connect(t["webSocketDebuggerUrl"], max_msg_size=0)
        S.browser, S.target, S.url, S.title = browser, t["id"], t.get("url", ""), t.get("title", "")
        S.reader = hub.spawn(_reader(S.ws), app="takeover")
        await cdp("Page.enable")
        await front()
        await apply_size()
        S.frame = None; S.fn += 1
        await start_cast()


async def front():
    """Hidden/background tabs in headless Chrome don't process input (taps time out): make ours the active one."""
    for m, p in (("Page.bringToFront", {}), ("Emulation.setFocusEmulationEnabled", {"enabled": True})):
        try: await cdp(m, p, timeout=4)
        except Exception as e: hub.log("takeover front", m, repr(e))


async def apply_size():
    """Phone size: render the tab at phone width while the user drives it (readable, tappable). Cleared on hand-back."""
    try:
        if S.phone:
            await cdp("Emulation.setDeviceMetricsOverride", {"width": 412, "height": 860, "deviceScaleFactor": 2, "mobile": True})
            await cdp("Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 1})
        else:
            await cdp("Emulation.clearDeviceMetricsOverride"); await cdp("Emulation.setTouchEmulationEnabled", {"enabled": False})
        if S.casting:   # re-seed so the card shows the new size straight away
            S.casting = False; await start_cast()
    except Exception as e:
        hub.log("takeover size", repr(e))


async def restore_size():
    try:
        # zero-override then clear: a bare clear doesn't always restore, and the override outlives the CDP session
        await cdp("Emulation.setDeviceMetricsOverride", {"width": 0, "height": 0, "deviceScaleFactor": 0, "mobile": False}, timeout=3)
        await cdp("Emulation.clearDeviceMetricsOverride", timeout=3); await cdp("Emulation.setTouchEmulationEnabled", {"enabled": False}, timeout=3)
    except Exception:
        pass


async def start_cast():
    if S.casting or not S.ws:
        return
    q = QUALITY.get(hub.settings_for("takeover", CID).get("quality"), 62)
    await cdp("Page.startScreencast", {"format": "jpeg", "quality": q, "maxWidth": 1100, "maxHeight": 2000, "everyNthFrame": 1})
    S.casting = True
    try:   # a static page sends no screencast frame until it repaints: seed one with a screenshot
        shot = await cdp("Page.captureScreenshot", {"format": "jpeg", "quality": q}, timeout=10)
        if shot and shot.get("data"):
            lm = await cdp("Page.getLayoutMetrics")
            vp = (lm or {}).get("cssVisualViewport") or (lm or {}).get("cssLayoutViewport") or {}
            async with S.cond:
                S.frame = base64.b64decode(shot["data"]); S.fn += 1
                S.meta = {"deviceWidth": vp.get("clientWidth", 1280), "deviceHeight": vp.get("clientHeight", 800)}
                S.cond.notify_all()
    except Exception as e:
        hub.log("takeover seed", repr(e))


async def stop_cast():
    if S.casting and S.ws and not S.ws.closed:
        try: await cdp("Page.stopScreencast", timeout=3)
        except Exception: pass
    S.casting = False


async def disconnect():
    await stop_cast()
    for x in (S.ws, S.http):
        try:
            if x: await x.close()
        except Exception: pass
    S.ws = S.http = None


async def release(phase, why):
    """End the takeover: give the tab back at desktop size, drop the stream, lower the fence."""
    hub.upd(CID, phase=phase, ended=time.time())
    hub.emit(CID, "action", why, action="handback" if phase == "done" else "giveup")
    await stop_cast(); await restore_size(); await disconnect()
    hub.set_fence("browser", False)


async def idle_guard():
    while True:
        await asyncio.sleep(4)
        if S.casting and time.time() - S.last_pull > 12:
            await stop_cast(); hub.log("takeover: no viewer, screencast stopped")
        m = hub.meta(CID)
        # A takeover nobody is looking at must not keep the agent locked out of its own browser for ever.
        if m.get("phase") == "live" and time.time() - max(S.last_pull, m.get("started", 0)) > 900:
            await release("gaveup", "Takeover timed out with nobody watching")


# ---------------- card state / actions ----------------
def _host(url):
    return urlsplit(url).netloc if "//" in url else url


async def state(cid, m):
    tabs, browsers = [], []
    if m.get("phase") == "live" and S.browser:
        if TCFG.get("show_tabs"):      # off by default: the card would list the sites in the browser's other tabs
            try:
                tabs = [{"id": t["id"], "title": (t.get("title") or t.get("url", ""))[:60], "host": _host(t.get("url", ""))}
                        for t in (await targets(S.browser))[:6]]
            except Exception:
                tabs = []
        browsers = [{"id": k, "label": v["label"]} for k, v in (await discover()).items()]
    host = _host(S.url)
    return {"v": f"{m.get('v')}-{S.target}-{host}-{','.join(t['id'] for t in tabs)}-{S.phone}-{len(browsers)}", "phase": m.get("phase"),
            "reason": m.get("reason"), "browser": S.browser, "target": S.target, "host": host, "title": S.title, "tabs": tabs,
            "w": S.meta.get("deviceWidth"), "h": S.meta.get("deviceHeight"), "phone": S.phone, "browsers": browsers}


def _xy(b):
    w, h = S.meta.get("deviceWidth") or 1280, S.meta.get("deviceHeight") or 800
    return max(0, min(w - 1, float(b.get("x", 0)) * w)), max(0, min(h - 1, float(b.get("y", 0)) * h))


_VV = "(()=>{const v=visualViewport;return v?[v.offsetLeft,v.offsetTop,v.width,v.height]:null})()"
_PROBE = "(()=>{if(!window.__tkp){window.__tkp=1;addEventListener('mousemove',e=>{window.__tkm=[e.clientX,e.clientY]},true)}window.__tkm=null;return 1})()"


async def _calibrate(x, y):
    """Some Chrome builds (headless + 2x screen + zoomed-out page) read input coords at another scale than the page
    reports. A harmless mouse move near the top-left shows where the page receives it; correct the tap by that ratio."""
    try:
        seen = []
        for px in (40.0, 44.0, 40.0, 44.0, 40.0, 44.0):      # two probes must agree (the scale can be mid-change)
            await cdp("Runtime.evaluate", {"expression": _PROBE, "returnByValue": True}, timeout=3)
            await cdp("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": px, "y": px}, timeout=3)
            r = await cdp("Runtime.evaluate", {"expression": "window.__tkm", "returnByValue": True}, timeout=3)
            got = ((r or {}).get("result") or {}).get("value")
            if not (got and got[0] > 0 and got[1] > 0):
                return x, y
            seen.append((px / got[0], px / got[1]))
            if len(seen) >= 2 and abs(seen[-1][0] - seen[-2][0]) < 0.05 and abs(seen[-1][1] - seen[-2][1]) < 0.05:
                rx, ry = seen[-1]
                if abs(rx - 1) > 0.08 or abs(ry - 1) > 0.08:
                    return x * rx, y * ry
                return x, y
            await asyncio.sleep(0.1)
    except Exception as e:
        hub.log("takeover calibrate", repr(e))
    return x, y


async def _page_xy(b):
    """A tap (fraction of the frame) in page CSS px. Phone-size pages are often zoomed out to fit (scale ~0.82), and
    CDP input takes page px, so frame px landed up-left of the finger. The frame shows the visual viewport: map through it."""
    try:
        r = await cdp("Runtime.evaluate", {"expression": _VV, "returnByValue": True}, timeout=3)
        v = ((r or {}).get("result") or {}).get("value")
        if v and v[2] and v[3]:
            fx = max(0.0, min(1.0, float(b.get("x", 0)))); fy = max(0.0, min(1.0, float(b.get("y", 0))))
            return await _calibrate(v[0] + fx * v[2], v[1] + fy * v[3])
    except Exception as e:
        hub.log("takeover xy", repr(e))
    return _xy(b)


async def _page_origin():
    """The tab's real origin, read from the browser's own navigation history (the page can't fake this)."""
    h = await cdp("Page.getNavigationHistory")
    e = (h or {}).get("entries") or []
    url = e[h.get("currentIndex", len(e) - 1)]["url"] if e else S.url
    u = urlsplit(url)
    return f"{u.scheme}://{u.netloc}".lower(), u.netloc


_DEFAULT_PORT = {"http": 80, "https": 443}


def _origin(url):
    """(scheme, host, port) of an http(s) URL, the way a browser sees its origin: host and scheme lower-cased, the
    default port filled in. None for anything a credential must not be matched on: another scheme, no host, a bad
    port, userinfo (https://good.example@evil.example is evil.example), or a host with characters a browser would
    read differently (a backslash, a space, a control character)."""
    try:
        u = urlsplit(str(url or "").strip())
        port = u.port
    except ValueError:
        return None
    scheme, host = u.scheme.lower(), (u.hostname or "").lower()
    if scheme not in _DEFAULT_PORT or "@" in u.netloc or not re.fullmatch(r"[a-z0-9]([a-z0-9._-]*[a-z0-9.])?|[0-9a-f:.]*:[0-9a-f:.]*", host):
        return None
    return scheme, host, _DEFAULT_PORT[scheme] if port is None else port


def _same_origin(a, b):
    oa = _origin(a)
    return oa is not None and oa == _origin(b)


FOCUS_JS = """(function(kind){
  function vis(e){var r=e.getBoundingClientRect(),s=getComputedStyle(e);return r.width>0&&r.height>0&&s.visibility!=='hidden'&&s.display!=='none'&&!e.disabled&&!e.readOnly}
  var all=[].slice.call(document.querySelectorAll('input')).filter(vis),pw=all.filter(function(e){return e.type==='password'})[0],t=null;
  if(kind==='password')t=pw;
  else if(kind==='otp')t=all.filter(function(e){return e.autocomplete==='one-time-code'||/otp|2fa|totp|verif|one.?time|auth.?code/i.test((e.name||'')+' '+(e.id||'')+' '+(e.placeholder||''))})[0];
  else{var c=all.filter(function(e){return ['text','email','tel',''].indexOf(e.type)>=0});
    t=c.filter(function(e){return /user|email|login|ident|account/i.test((e.name||'')+' '+(e.id||'')+' '+(e.autocomplete||''))})[0];
    if(!t&&pw){var i=all.indexOf(pw);for(var k=i-1;k>=0;k--){if(c.indexOf(all[k])>=0){t=all[k];break}}}
    if(!t&&!pw)t=c[0]}
  if(!t)return false;t.focus();try{t.select()}catch(e){}return true})"""


async def _focus(kind):
    """Runs FOCUS_JS in an isolated world of the top frame: it shares the DOM with the page but none of its
    JavaScript, so the page can neither see the script nor swap out what it calls (querySelectorAll, focus, ...).
    If the browser can't give us that world, nothing runs: never fall back to the page's own world."""
    tree = await cdp("Page.getFrameTree", timeout=5)
    fid = (((tree or {}).get("frameTree") or {}).get("frame") or {}).get("id")
    world = await cdp("Page.createIsolatedWorld", {"frameId": fid, "worldName": "cardhub"}, timeout=5) if fid else None
    ctx = (world or {}).get("executionContextId")
    if not ctx:
        raise RuntimeError("the browser gave no isolated script context for this page")
    r = await cdp("Runtime.evaluate", {"expression": f"{FOCUS_JS}({json.dumps(kind)})", "contextId": ctx, "returnByValue": True}, timeout=5)
    return bool(((r or {}).get("result") or {}).get("value"))


async def vault_list():
    from apps import vault
    origin, host = await _page_origin()
    r = await vault.vault_io("list")
    if not r.get("ok"):
        return {"error": r.get("error") or "The vault isn't available.", "host": host}
    items = [{"id": i["id"], "label": i.get("label") or host, "hint": (i.get("identifier") or "") + (" · 2FA code" if i.get("has_otp") else "")}
             for i in r.get("items", []) if i.get("kind") == "login" and not hub._is_api(i) and any(_same_origin(o, origin) for o in (i.get("origins") or [i.get("origin")]))]
    return {"items": items, "host": host}      # labels and usernames only; never a password


async def vault_fill(item_id):
    """Type a saved login into the page. The secret goes vault -> hub -> browser; the card only gets a status line."""
    from apps import vault
    origin, host = await _page_origin()
    r = await vault.vault_io("resolve", {"id": str(item_id)[:80]})
    try:
        if not r.get("ok"):
            raise web.HTTPBadRequest(text=r.get("error") or "The vault didn't answer.")
        if hub._is_api(r):
            raise web.HTTPForbidden(text="That's an API token, not a website login.")
        if not any(_same_origin(o, origin) for o in (r.get("origins") or [r.get("origin")])):
            raise web.HTTPForbidden(text=f"That login was saved for a different site, not {host}.")
        done = []
        await front()
        if r.get("identifier") and await _focus("username"):
            await cdp("Input.insertText", {"text": r["identifier"]}); done.append("username")
        if r.get("password") and await _focus("password"):
            await cdp("Input.insertText", {"text": r["password"]}); done.append("password")
        if r.get("otp") and "password" not in done and await _focus("otp"):
            await cdp("Input.insertText", {"text": r["otp"]}); done.append("2FA code")
        hub.emit(CID, "system", f"Filled {' + '.join(done) or 'nothing'} from the vault on {host}")
        return ("Filled " + " and ".join(done)) if done else "No login fields found on this page"
    finally:
        r = None


async def act(cid, action, b):
    m = hub.meta(cid)
    if action in ("handback", "giveup"):
        if m.get("phase") == "live":
            await release("done" if action == "handback" else "gaveup",
                          "Handed back to Hermes" if action == "handback" else "The user couldn't finish it")
        return "ok"
    if m.get("phase") != "live":
        raise web.HTTPConflict(text="This takeover has ended.")
    if action == "phone":
        S.phone = bool(b.get("on")); await apply_size(); hub.upd(cid); return "ok"
    if action == "tab":
        await connect(S.browser or m.get("browser"), target_id=b.get("id")); hub.upd(cid); return "ok"
    if action == "browser":
        if b.get("browser") not in await discover(force=True):
            raise web.HTTPBadRequest(text="unknown browser")
        await connect(b["browser"]); hub.upd(cid, browser=b["browser"]); return "ok"
    if not S.ws or S.ws.closed:
        await connect(m.get("browser"), match=m.get("match"))
    if action == "vault_list":
        return json.dumps(await vault_list())
    if action == "vault_fill":
        return await vault_fill(b.get("id"))
    if action == "tap":
        t = _sharp["task"]
        if t and not t.done(): t.cancel()
        async with _shot_lock():
            # Chrome needs a moment after a screenshot before input coords are read at the right scale again
            settle = 0.3 - (time.monotonic() - _sharp["t"])
            if settle > 0: await asyncio.sleep(settle)
            x, y = await _page_xy(b)
            await front()
            try:
                if not S.phone: raise RuntimeError("mouse")
                await cdp("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]}, timeout=3)
                await cdp("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []}, timeout=3)
            except Exception:
                for typ in ("mouseMoved", "mousePressed", "mouseReleased"):
                    await cdp("Input.dispatchMouseEvent", {"type": typ, "x": x, "y": y, "button": "left", "clickCount": 1}, timeout=4)
        return "ok"
    if action == "text":
        await cdp("Input.insertText", {"text": str(b.get("text", ""))[:2000]}); return "ok"
    if action == "key":
        k = b.get("key")
        codes = {"Enter": (13, "\r"), "Backspace": (8, ""), "Tab": (9, ""), "Escape": (27, ""), "ArrowDown": (40, ""), "ArrowUp": (38, "")}
        if k not in codes: raise web.HTTPBadRequest(text="bad key")
        vk, txt = codes[k]
        await cdp("Input.dispatchKeyEvent", {"type": "keyDown", "key": k, "code": k, "windowsVirtualKeyCode": vk, **({"text": txt} if txt else {})})
        await cdp("Input.dispatchKeyEvent", {"type": "keyUp", "key": k, "code": k, "windowsVirtualKeyCode": vk})
        return "ok"
    if action == "scroll":
        x, y = _xy({"x": .5, "y": .5})
        await cdp("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": x, "y": y, "deltaX": 0, "deltaY": max(-3000.0, min(3000.0, float(b.get("dy", 400))))}); return "ok"
    if action == "back":
        await cdp("Runtime.evaluate", {"expression": "history.back()"}); return "ok"
    if action == "reload":
        await cdp("Page.reload"); return "ok"
    raise web.HTTPBadRequest(text="unknown action")


def waiting():
    m = hub.meta(CID)
    if m.get("phase") != "live":
        return []
    return [{"id": "takeover:live", "app": "takeover", "app_label": "Browser takeover", "owner_cid": CID,
             "title": "Hermes is waiting for you in its browser", "why": m.get("reason") or "Open the takeover card to finish the step.",
             "updated": m.get("started", 0), "low_risk": False, "say": "show the browser takeover card",
             "actions": [{"label": "I can't", "action": "giveup", "payload": {}, "style": "ghost"},
                         {"label": "Hand back", "action": "handback", "payload": {}, "style": "green"}]}]


# ---------------- HTTP ----------------
async def _open(req):
    b = await req.json() if req.can_read_body else {}
    hub.singleton(CID, "Browser takeover", "takeover.html")
    eps = await discover(force=True)
    browser = b.get("browser") if b.get("browser") in eps else next(iter(eps), None)
    try:
        if not browser:
            raise RuntimeError("no Hermes browser is running (nothing in chromium-records, no browser.cdp_url)")
        await connect(browser, match=b.get("match"))
    except Exception as e:
        hub.upd(CID, phase="error", reason=f"Can't reach the agent's browser: {e}"[:300])
        return web.json_response({"id": CID, "card": hub.write_card(CID, "takeover.html"), "error": str(e)[:300]})
    n = len(hub.events(CID))
    hub.upd(CID, phase="live", browser=browser, match=b.get("match"), reason=str(b.get("reason") or "")[:300], started=time.time(), since=n)
    hub.emit(CID, "system", "Takeover started")
    S.last_pull = time.time()
    hub.set_fence("browser", True)
    # a fresh posting per takeover: the iOS app keeps one preview per file path, so a reused file showed a stale finished
    # card ("Returned to Hermes"). repost() gives this one its own file and folds the copy posted before it.
    return web.json_response({"id": CID, "card": hub.repost(CID, "takeover.html"), "since": n + 1})


async def _frame(req):
    """GET /x/takeover/frame?after=N: long-poll (8s) for a frame newer than N. Pulling keeps the screencast alive."""
    S.last_pull = time.time()
    m = hub.meta(CID)
    if m.get("phase") != "live":
        return web.Response(status=204)
    if not S.ws or S.ws.closed or not S.casting:
        try:
            if not S.ws or S.ws.closed:      # e.g. after a hub restart
                await connect(S.browser or m.get("browser"), target_id=S.target, match=m.get("match"))
            else:
                await start_cast()
        except Exception as e:
            return web.Response(status=503, text=str(e)[:200])
    try:
        after = int(req.query.get("after", -1))
    except ValueError:
        after = -1
    async with S.cond:
        try:
            await asyncio.wait_for(S.cond.wait_for(lambda: S.frame is not None and S.fn > after), 8)
        except asyncio.TimeoutError:
            return web.Response(status=204, headers={"X-Frame": str(S.fn)})
        data, fn = S.frame, S.fn
    return web.Response(body=data, content_type="image/jpeg", headers={"X-Frame": str(fn)})


async def http(req, tail):
    if tail == "open" and req.method == "POST":
        return await _open(req)
    if tail == "frame" and req.method == "GET":
        return await _frame(req)
    raise web.HTTPNotFound()


async def startup():
    hub.spawn(idle_guard(), app="takeover")
    hub.set_fence("browser", hub.meta(CID).get("phase") == "live")


async def shutdown():
    await disconnect()
