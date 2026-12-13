"""Price watch: keep an eye on product pages, get a push when a price drops, buy only after a tap.

Items live in data/prices/items.json: {id, title, url, target, currency, price, prev, low, checked, history,
error, drop}. Add one from the card (a link, optionally a target price) or let the agent add it
(AGENT_ACTIONS: add / remove / refresh).

Reading a price is generic: structured data only, never a per-shop scraper. In order:
  1. JSON-LD Product / Offer / AggregateOffer (`price`, `lowPrice`, `priceCurrency`; also in @graph and offer lists)
  2. <meta property="product:price:amount"> / "og:price:amount" (+ the matching currency tag)
  3. itemprop="price" (its content attribute, else its text)
A page with none of these says "No price found on that page". A number is never guessed.

Fetching is guarded: http(s) only, redirects followed by hand, and any host that resolves to a loopback,
private or link-local address is refused unless config.json has "prices": {"allow_private": true}.

A background loop re-checks every `check_hours` (card setting). A price at or below the target, or down by at
least `drop_pct` percent since the last check, sends a push and is marked on the card. Adding an item is quiet
unless it is already at or below its target.

Buy is an approval, never automatic: `buy` only stages it; the card (and the inbox) show what would be bought
and for how much; `approve_buy` (a tap: the admin key alone is refused) starts a Hermes background run that
buys it at no more than the approved price, paying from the vault. Needs the Hermes API server: without it
there is no Buy button, only a hint.
"""
import asyncio, html, ipaddress, json, re, time, uuid, zlib
from urllib.parse import urljoin, urlsplit
from aiohttp import web, ClientTimeout
import hub

KINDS = ["prices"]
CID = "prices"
ICON = "🏷"
TIER = "extra"
TITLE = "Price watch"
BLURB = "Watch product pages, get a push when a price drops, and buy only after you tap."
SECTIONS = [["add", "Add a link"], ["list", "Watched items"]]
SETTINGS = [
    {"id": "check_hours", "label": "Check every (hours)", "type": "number", "default": 6, "min": 1, "max": 48, "step": 1, "group": "Price watch"},
    {"id": "drop_pct", "label": "Tell me about drops of at least (%)", "type": "number", "default": 5, "min": 1, "max": 50, "step": 1, "group": "Price watch"},
    {"id": "sort", "label": "Sort by", "type": "select", "default": "added", "group": "Price watch",
     "options": [["added", "Added"], ["name", "Name"], ["drop", "Biggest drop"]]},
]
REQUIRES = [
    {"id": "api", "label": "Hermes API server key", "optional": True, "section": "buy",
     "why": "Buy hands the purchase to a background Hermes run, which needs the API server.",
     "how": "Set API_SERVER_KEY in the Hermes .env (Hermes' API server), restart Hermes, then re-run the live-cards install.sh "
            "so cardhub picks the key up. Watching prices and drop alerts work without it.",
     "check": lambda: bool(hub.API_KEY)},
]
TAP_ONLY = ("approve_buy",)
AGENT_ACTIONS = ("add", "remove", "refresh")

MAX_ITEMS, MAX_BYTES, PENDING_TTL = 40, 1_500_000, 3600
UA = {"User-Agent": "Mozilla/5.0 (compatible; live-cards price watch)", "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
      "Accept-Language": "en"}
_S = {"loaded": False, "items": [], "pending": None, "note": None}
_LOCK = asyncio.Lock()


# ---------------- storage ----------------
def _file():
    return hub.data_dir("prices") / "items.json"


def _read():
    try:
        d = json.load(open(_file()))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


async def _load():
    if not _S["loaded"]:
        d = await hub.off_loop(_read)
        _S.update(loaded=True, items=[i for i in d.get("items") or [] if isinstance(i, dict) and i.get("id")], pending=d.get("pending"))
    return _S


def _save():
    hub.write_private(_file(), json.dumps({"items": _S["items"], "pending": _S["pending"]}, indent=1))
    hub._STATE.clear(); hub._wake(CID)      # the inbox and Today summarise this card too


def _item(iid):
    return next((i for i in _S["items"] if i["id"] == str(iid)), None)


def _pending():
    p = _S["pending"]
    if p and time.time() - p.get("at", 0) > PENDING_TTL:
        _S["pending"] = p = None
    return p


# ---------------- reading a price out of a page (pure, runs off-loop) ----------------
def to_number(v):
    """'1,249.00' / '1.249,00' / '€ 1 249' / 1249 -> float, or None."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) if v >= 0 else None
    s = re.sub(r"[^\d.,]", "", str(v))
    if not re.search(r"\d", s):
        return None
    if "," in s and "." in s:
        dec = max(s.rfind(","), s.rfind("."))
        s = re.sub(r"[.,]", "", s[:dec]) + "." + s[dec + 1:]
    elif "," in s:
        s = s.replace(",", ".") if re.search(r",\d{1,2}$", s) and s.count(",") == 1 else s.replace(",", "")
    elif s.count(".") > 1:
        s = s.replace(".", "")
    try:
        return float(s)
    except ValueError:
        return None


def _types(d):
    t = d.get("@type")
    return [str(x) for x in (t if isinstance(t, list) else [t]) if x]


def _offer_price(o):
    if not isinstance(o, dict):
        return None
    for k in ("price", "lowPrice"):
        n = to_number(o.get(k))
        if n is not None:
            return n, o.get("priceCurrency")
    spec = o.get("priceSpecification")
    for sp in (spec if isinstance(spec, list) else [spec]):
        if isinstance(sp, dict) and to_number(sp.get("price")) is not None:
            return to_number(sp["price"]), sp.get("priceCurrency") or o.get("priceCurrency")
    return None


def _walk(node, out, depth=0):
    """Collect (rank, price, currency, name): offers under a Product rank first, bare offers second."""
    if depth > 8:
        return
    if isinstance(node, list):
        for x in node[:200]:
            _walk(x, out, depth + 1)
    elif isinstance(node, dict):
        ts = _types(node)
        if "offers" in node or any(t.endswith("Product") for t in ts):
            offers = node.get("offers")
            for o in (offers if isinstance(offers, list) else [offers]):
                hit = _offer_price(o)
                if hit:
                    out.append((0, hit[0], hit[1], node.get("name")))
        elif any(t in ("Offer", "AggregateOffer") for t in ts):
            hit = _offer_price(node)
            if hit:
                out.append((1, hit[0], hit[1], None))
        for v in node.values():
            if isinstance(v, (dict, list)):
                _walk(v, out, depth + 1)


_TAG = re.compile(r"<(meta|span|div|p|strong|b|data)\b([^>]*)>", re.I)
_ATTR = re.compile(r"""([a-zA-Z:_-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""")


def _attrs(raw):
    return {m.group(1).lower(): html.unescape(m.group(2) or m.group(3) or m.group(4) or "") for m in _ATTR.finditer(raw)}


def _cur(c):
    c = str(c or "").strip().upper()
    return c if re.fullmatch(r"[A-Z]{3}", c) else None


def parse_price(page):
    """(price, currency, title) from a product page's structured data. price is None when there is none."""
    title = None
    m = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
    if m:
        title = html.unescape(re.sub(r"\s+", " ", m.group(1))).strip() or None
    found = []
    for m in re.finditer(r"<script[^>]+type\s*=\s*[\"']?application/ld\+json[\"']?[^>]*>(.*?)</script>", page, re.S | re.I):
        try:
            _walk(json.loads(m.group(1).strip()), found)
        except ValueError:
            continue
    meta, prop_price = {}, None
    for m in _TAG.finditer(page):
        a = _attrs(m.group(2))
        if m.group(1).lower() == "meta":
            k = (a.get("property") or a.get("name") or a.get("itemprop") or "").lower()
            if k and "content" in a:
                meta.setdefault(k, a["content"])
        if a.get("itemprop", "").lower() == "price" and prop_price is None:
            v = a.get("content")
            if v is None:
                tail = re.match(r"\s*([^<]{1,40})<", page[m.end():m.end() + 60])
                v = tail.group(1) if tail else None
            prop_price = to_number(v)
    if meta.get("og:title"):
        title = meta["og:title"].strip() or title
    if found:
        found.sort(key=lambda f: f[0])
        _, price, cur, name = found[0]
        return price, _cur(cur), (str(name).strip() if name else title)
    for pk, ck in (("product:price:amount", "product:price:currency"), ("og:price:amount", "og:price:currency")):
        n = to_number(meta.get(pk))
        if n is not None:
            return n, _cur(meta.get(ck)), title
    if prop_price is not None:
        return prop_price, _cur(meta.get("pricecurrency")), title
    return None, None, title


# ---------------- fetching, with the SSRF guard ----------------
async def _refuse(url):
    """Why this URL may not be fetched, or None if it may."""
    try:
        u = urlsplit(url)
        host, port = u.hostname, u.port
    except ValueError:
        return "That isn't a web address."
    if u.scheme not in ("http", "https") or not host:
        return "Only http(s) links can be watched."
    if hub.conf("prices").get("allow_private") is True:
        return None
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port or (443 if u.scheme == "https" else 80))
    except OSError:
        return "That site can't be found."
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return "That address is on a private network, so it isn't fetched."
    return None


async def fetch_page(url):
    """(text, None) or (None, why). Redirects are followed by hand so each hop passes the guard."""
    for _ in range(5):
        why = await _refuse(url)
        if why:
            return None, why
        try:
            async with hub.http().get(url, headers=UA, allow_redirects=False, timeout=ClientTimeout(total=15)) as r:
                if r.status in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                    url = urljoin(url, r.headers["Location"]); continue
                if r.status >= 400:
                    return None, f"The shop answered {r.status}."
                buf = bytearray()
                async for chunk in r.content.iter_chunked(65536):
                    buf += chunk
                    if len(buf) >= MAX_BYTES:
                        break
                return bytes(buf[:MAX_BYTES]).decode(r.charset or "utf-8", errors="ignore"), None
        except asyncio.TimeoutError:
            return None, "The shop took too long to answer."
        except Exception as e:
            return None, f"Couldn't reach the shop ({type(e).__name__})."
    return None, "Too many redirects."


def _money(n, cur):
    return f"{n:,.2f}" + (f" {cur}" if cur else "")


async def check(it, quiet=False):
    """Re-read one item's price. quiet=True (just added): only "already at or below target" counts as news."""
    page, why = await fetch_page(it["url"])
    now = time.time()
    it["checked"] = now
    if page is None:
        it["error"] = why; return
    price, cur, title = await hub.off_loop(parse_price, page)
    if not it.get("title") and title:
        it["title"] = title[:120]
    if price is None:
        it["error"] = "No price found on that page."; return
    prev = it.get("price")
    it.update(error=None, price=price, currency=cur or it.get("currency"))
    if prev is not None and prev != price:
        it["prev"] = prev
    it["low"] = price if it.get("low") is None else min(it["low"], price)
    hist = it.setdefault("history", [])
    if not hist or hist[-1][1] != price:
        hist.append([int(now), price]); del hist[:-30]
    target = it.get("target")
    s = hub.settings_for("prices", CID)
    at_target = target is not None and price <= target and (prev is None or prev > target)
    dropped = (not quiet and prev is not None and price < prev and (prev - price) / prev * 100 >= float(s.get("drop_pct") or 5))
    if at_target or dropped:
        it["drop"] = {"from": prev, "to": price, "ts": now, "why": "target" if at_target else "drop"}
        name = it.get("title") or _host(it["url"])
        text = (f"🏷 {name}: {_money(price, it.get('currency'))}" + (f" (was {_money(prev, None)})" if prev is not None else "")
                + (", at or below your target" if at_target else ""))
        hub.spawn(hub.push(text, hub.meta(CID).get("card"), kind="prices", cid=CID, level="action", marker=f"🏷 {name}"[:40]), app="prices")
    elif it.get("drop") and prev is not None and price > prev:
        it["drop"] = None      # it went back up: no longer news


def _host(url):
    try:
        return (urlsplit(url).hostname or "").removeprefix("www.")
    except ValueError:
        return ""


async def check_all(only_due=False):
    await _load()
    every = float(hub.settings_for("prices", CID).get("check_hours") or 6) * 3600
    due = [i for i in _S["items"] if not only_due or time.time() - (i.get("checked") or 0) >= every]
    if not due:
        return 0
    async with _LOCK:
        sem = asyncio.Semaphore(4)

        async def one(it):
            async with sem:
                try:
                    await check(it)
                except Exception as e:
                    hub.log("prices: check error", repr(e)); it["error"] = "Couldn't check this one."
        await asyncio.gather(*(one(i) for i in due))
        _save()
    return len(due)


async def _loop():
    while True:
        await asyncio.sleep(60 + (zlib.crc32(str(time.time()).encode()) % 30))
        try:
            await check_all(only_due=True)
        except Exception as e:
            hub.log("prices: loop error", repr(e))


# ---------------- card ----------------
async def state(cid, m):
    await _load()
    items = [{"id": i["id"], "title": i.get("title") or _host(i["url"]), "host": _host(i["url"]), "price": i.get("price"),
              "currency": i.get("currency"), "target": i.get("target"), "low": i.get("low"), "prev": i.get("prev"),
              "checked": i.get("checked"), "error": i.get("error"), "drop": i.get("drop"), "buying": bool(i.get("buying")),
              "spark": [h[1] for h in (i.get("history") or [])[-12:]]} for i in _S["items"]]
    p = _pending()
    out = {"items": items, "n": len(items), "drops": sum(1 for i in items if i["drop"]), "can_buy": bool(hub.API_KEY),
           "pending": p and {k: p.get(k) for k in ("id", "item", "title", "host", "price", "currency")}, "note": _S.get("note")}
    out["v"] = zlib.crc32(json.dumps(out, sort_keys=True, default=str).encode())
    return out


def _target(v):
    if v in (None, ""):
        return None
    n = to_number(v)
    if n is None or n <= 0:
        raise web.HTTPBadRequest(text="The target price should be a number.")
    return n


async def act(cid, action, body):
    await _load()
    if action == "add":
        url = str(body.get("url") or "").strip()[:600]
        if url and not re.match(r"https?://", url, re.I):
            url = "https://" + url
        why = await _refuse(url) if url else "Paste the product page's link."
        if why:
            raise web.HTTPBadRequest(text=why)
        if any(i["url"] == url for i in _S["items"]):
            return "already watching that"
        if len(_S["items"]) >= MAX_ITEMS:
            raise web.HTTPBadRequest(text=f"That's the limit ({MAX_ITEMS} items). Remove one first.")
        it = {"id": uuid.uuid4().hex[:8], "url": url, "title": str(body.get("title") or "").strip()[:120], "target": _target(body.get("target")),
              "currency": None, "price": None, "added": time.time(), "history": []}
        _S["items"].append(it)
        await check(it, quiet=True)
        _save()
        return f"added: {it.get('title') or _host(url)}" + (f", now {_money(it['price'], it.get('currency'))}" if it.get("price") is not None else f" ({it.get('error')})")
    if action == "remove":
        it = _item(body.get("id"))
        if not it:
            raise web.HTTPNotFound(text="no such item")
        _S["items"].remove(it)
        if (_S["pending"] or {}).get("item") == it["id"]:
            _S["pending"] = None
        _save(); return "removed"
    if action == "set_target":
        it = _item(body.get("id"))
        if not it:
            raise web.HTTPNotFound(text="no such item")
        it["target"] = _target(body.get("target")); _save(); return "ok"
    if action == "refresh":
        n = await check_all()
        return f"checked {n}"
    if action == "seen":
        it = _item(body.get("id"))
        if it and it.get("drop"):
            it["drop"] = None; _save()
        return "ok"

    # ---- Buy: stage, then a tap approves ----
    if action == "buy":
        it = _item(body.get("id"))
        if not it:
            raise web.HTTPNotFound(text="no such item")
        if not hub.API_KEY:
            raise web.HTTPConflict(text="Buy needs the Hermes API server. Set it up first.")
        if it.get("price") is None:
            raise web.HTTPConflict(text="There is no price for this item yet.")
        _S["pending"] = {"id": uuid.uuid4().hex[:8], "item": it["id"], "title": it.get("title") or _host(it["url"]), "url": it["url"],
                         "host": _host(it["url"]), "price": it["price"], "currency": it.get("currency"), "at": time.time()}
        _S["note"] = None
        _save(); return "staged"
    if action == "cancel_buy":
        if _pending():
            _S["pending"] = None; _S["note"] = "Cancelled. Nothing was bought."
            _save()
        return "cancelled"
    if action == "approve_buy":
        p = _pending()
        if not p or (body.get("id") and body["id"] != p["id"]):
            raise web.HTTPConflict(text="Nothing is waiting to be bought.")
        if body.get("dry_run"):
            _S["pending"] = None; _S["note"] = "DRY RUN: nothing was bought."
            _save(); return "dry_run ok"
        if not hub.API_KEY:
            raise web.HTTPConflict(text="Buy needs the Hermes API server. Set it up first.")
        price = _money(p["price"], p.get("currency"))
        prompt = (f"{hub.OWNER} approved one purchase from a Price watch card. Buy exactly this and nothing else.\n"
                  f"Item: {p['title']}\nPage: {p['url']}\nApproved maximum total price: {price}\n\n"
                  "Rules:\n- Quantity 1. No add-ons, warranties, subscriptions or substitutes.\n"
                  "- If the total at checkout (with delivery and fees) is higher than the approved maximum, the item is out of stock, or "
                  "anything else differs from the above, STOP before paying and report what you found.\n"
                  "- Pay with a payment card from the vault. Never ask for card details, passwords or codes in chat; if the site needs a "
                  "login that isn't in the vault, stop and say so.\n- When done, report the order reference and the exact total paid.")
        try:
            jcid, card, _ = await hub.run_job(prompt, f"Buy: {p['title']}"[:120], origin="other")
        except Exception as e:
            _S["note"] = f"Couldn't start the purchase: {str(e)[:160]}"
            _save(); return "error: couldn't start the purchase"
        it = _item(p["item"])
        if it:
            it["buying"] = {"cid": jcid, "ts": time.time(), "max": p["price"]}
        _S["pending"] = None; _S["note"] = f"Approved. Hermes is buying {p['title']} for at most {price}."
        _save()
        hub.spawn(hub.push(f"Buying {p['title']} (max {price})", card, kind="run", cid=jcid, level="info", marker=f"Buying {p['title']}"[:40]), app="prices")
        return "started"
    return None


def waiting():
    p = _pending()
    if not p:
        return []
    return [{"id": "prices:" + p["id"], "app": "prices", "app_label": "Price watch", "owner_cid": CID, "color": "#30d158",
             "title": f"Buy {p['title']} for {_money(p['price'], p.get('currency'))}?"[:140],
             "why": f"From {p['host']}. Hermes buys it only if the total at checkout is no more than this, paying from your vault.",
             "updated": p.get("at", 0), "low_risk": False,
             "actions": [{"label": "Cancel", "action": "cancel_buy", "payload": {}, "style": "ghost"},
                         {"label": "Approve", "action": "approve_buy", "payload": {"id": p["id"]}, "style": "green"}]}]


def today_sections():
    day = time.strftime("%Y-%m-%d")
    drops = [i for i in _S["items"] if i.get("drop") and time.strftime("%Y-%m-%d", time.localtime(i["drop"]["ts"])) == day]
    if not drops:
        return []
    return [{"id": "prices", "title": "Price drops", "icon": ICON, "order": 40,
             "items": [{"title": i.get("title") or _host(i["url"]), "color": "#30d158", "say": "show the prices card",
                        "sub": ("At or below your target" if i["drop"]["why"] == "target" else "Price dropped")
                               + (f", was {_money(i['drop']['from'], None)}" if i["drop"].get("from") is not None else ""),
                        "time": _money(i["drop"]["to"], i.get("currency"))} for i in drops[:6]]}]


async def http(req, tail):
    if tail == "open" and req.method == "POST":
        return web.json_response(hub.singleton(CID, TITLE, "prices.html"))
    raise web.HTTPNotFound()


async def startup():
    hub.singleton(CID, TITLE, "prices.html")
    await _load()
    hub.spawn(_loop(), app="prices")
