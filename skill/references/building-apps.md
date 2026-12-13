# Building a card app

A card kind is one Python module plus one HTML template. Start from the working example in the repo: `examples/hello/`. Put **your own** apps in a separate folder (`<dir>/apps/*.py` + `<dir>/templates/*.html`) and list it in `config.json` → `"app_dirs"`, so upgrades never touch them. Restart the service (or hot-reload, below).

## Module contract
```python
import hub
from aiohttp import web

KINDS = ["mykind"]                          # card kinds this module owns
ICON = "📦"                                 # shown in the shared header
SETTINGS = [                                # options behind the card's cog (optional)
    {"id": "sort", "label": "Sort by", "type": "select", "options": [["new", "Newest"], ["name", "Name"]], "default": "new", "group": "My card"},
    {"id": "limit", "label": "Rows", "type": "number", "default": 10, "min": 5, "max": 50, "step": 5, "group": "My card"},
]                                           # types: toggle | select | time | number | text | color | sections
SECTIONS = [["summary", "Summary"], ["list", "List"]]   # parts the user may hide; mark them data-sec="summary" in the template
CARD_HTTP = ("file",)                       # /x/<app>/ paths a card's own token may call; everything else needs the admin key
ADMIN_ACTIONS = ("mark_done",)              # act() actions only local scripts may call

async def state(cid, meta) -> dict:         # must include "v": change it when, and only when, the content changes
async def act(cid, action, body) -> str | None:   # taps: POST /k/<cid>/act/<action>; None = fall back to generic
async def http(req, tail) -> web.Response:  # /x/<app>/<tail>; "open" is the entry point. req["cid"] is set for card callers
async def startup():                        # at service start, or reload with "startup": true
def shutdown():                             # optional: close connections before a reload

def waiting() -> list[dict]:                # items for the Needs-you inbox and Today's "Waiting on you"
def today_sections() -> list[dict]:         # extra sections on the Today card
```

Rules that keep a card cheap and safe:
- `state()` must return fast. Cache slow sources and refresh them in the background (`hub.spawn(...)`); run blocking work with `await hub.off_loop(fn, *args)`. Never open SQLite, walk directories or read big files inside a coroutine.
- `"v"` must be a hash of the content, not a timestamp. A version that changes on every poll keeps the card awake.
- Read options with `hub.settings_for("mykind", cid)`. Never declare a setting that changes access, keys or which apps are on: such ids are refused.

`waiting()` item:
```python
{"id": "myapp:42", "app": "myapp", "app_label": "My app", "owner_cid": "myapp",   # card that owns the action
 "title": "Order #42", "why": "Ready to buy · 1,249", "updated": 1765600000,      # when it started waiting (stable!)
 "low_risk": False, "color": "#0a84ff",
 "actions": [{"label": "Cancel", "action": "cancel", "payload": {"id": 42}, "style": "ghost"},
             {"label": "Approve", "action": "approve", "payload": {"id": 42}, "style": "green"}]}
```
The inbox POSTs the action to `/k/<owner_cid>/act/<action>` with your payload and that card's own token. Mark `low_risk` only for actions that don't send, buy, post, deploy, delete or touch the vault.

`today_sections()` section:
```python
{"id": "myapp", "title": "Deliveries", "icon": "📦", "order": 30, "note": "optional footnote",
 "items": [{"title": "Parcel", "sub": "Out for delivery", "time": "14:00", "color": "#30d158",
            "avatar": "P", "alert": False, "say": "show the deliveries card"}]}
```

## Core helpers (`import hub`)
- `hub.singleton(kind, title, "x.html")` → `{"id", "card"}` for a one-per-install card. `hub.new_card(kind, title, template="x.html", **meta)` → `(cid, card_path)` for per-item cards.
- `hub.meta(cid)`, `hub.upd(cid, **fields)`, `hub.emit(cid, kind, text, **extra)`, `hub.events(cid)`, `hub.all_metas()`.
- `hub.data_dir("myapp")` → your private state folder; `hub.write_private(path, text)` writes atomically, mode 0600.
- `hub.CFG`, `hub.HERMES_HOME`, `hub.xpath(path)`, `hub.http()` (the shared `ClientSession`), `hub.api_call(method, path, body)` (Hermes API).
- `hub.start_run(prompt, on_event, on_done)`, `hub.run_event_to_card(cid)`.
- `hub.push(text, card=path, kind="mykind", level="failure")`: always `hub.spawn(...)` it. Deliverables settings are applied for you.
- `hub.spawn(coro, app="myapp")` for background work (cancelled before a reload re-runs `startup()`).

Hot-load without a restart (from the box, admin key in `config.json`):
```bash
curl -s -X POST -H "X-Admin-Key: $ADMIN_KEY" 127.0.0.1:{{PORT}}/admin/reload -d '{"app":"myapp","startup":true}'
```

## Template rules
- Put `<!--GLASS-->` in `<head>` before your `<style>` and `<!--GLASSJS-->` before your `<script>`. That gives you the design layer, the header, the settings face, and the runtime `G`. Wrap your content in `<div class="wrap g-stage"><div class="glass g-card">…</div></div>`. Don't draw your own title bar, "live" chip or "updated" line.
- Poll with **one** `G.live({interval: 2000, onData(d, state){…}, done: (d, state) => finished, floor: d => stillRunning})`. No `setInterval`, no `fetch` loops. `G.refresh(true)` re-reads everything; `G.every(1000, fn)` is a repaint clock that stops when the card sleeps.
- Buttons: `<button data-a="approve" data-id="42">` plus `G.on('click', '[data-a]', el => G.post(el.dataset.a, {id: el.dataset.id}))`. **Never** build `onclick="…"` strings. Escape everything you interpolate with `G.esc()`.
- Other calls to your app: `G.get('/x/myapp/file?id=…')` (the path must be in `CARD_HTTP`). Load images as blobs: `URL.createObjectURL(await r.blob())`.
- A chat turn from a tap: `data-say="show the inbox card"` on any element, or `await G.say(text)` (true only if the app accepted it). Use it for navigation, never as a fallback for an approval.
- Read options from `G.set` and re-render in `G.onSettings(render)`.
- Theme with the provided variables; never set your own background, font or body margin. Must work from 320px to 960px. Inputs use class `g-input` (16px minimum is enforced). Use `G.patch(container, html)` for re-renders and don't re-render under a focused input.
- The card's CSP only allows requests to the hub: no external scripts, fonts or images.

## Verify every card
1. `python3 -m unittest discover -s tests` still passes; add your app's cases next to it.
2. The entry point returns a card path; `GET /k/<cid>` with the card token returns state; without a token it is 403.
3. Outside-world actions: prove the approval stage blocks (Reject = nothing happens) with a `dry_run` flag, without really sending.
4. `node --check` on the card's script, and look at it at 320 / 375 / 960px in light and dark (`tests/README.md`).
