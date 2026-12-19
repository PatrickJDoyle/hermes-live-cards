"""Open a live card inside Telegram as a Mini App (an inline `web_app` button).

The button URL is <base>/tg/<card id>: no key. That page only loads Telegram's script and posts Telegram's signed
initData back; the hub answers with the card (and its own per-card token) only when initData is valid per
https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app, under a day old, from an allowed user.
Pure functions; hub.py owns the routes.

This service never sees Hermes' bot token. The live-cards plugin reads it inside Hermes (agent.secret_scope.get_secret)
and hands over only the key Telegram's check is made with, HMAC-SHA256("WebAppData", token) (webapp_key below): enough to
check a signature, useless for calling the Bot API. Messages to Telegram are sent by the plugin, not by this service.
"""
import hashlib, hmac, json, time
from urllib.parse import parse_qsl

MAX_AGE = 86400
SCRIPT = "https://telegram.org/js/telegram-web-app.js"


def webapp_key(bot_token):
    """The key Telegram signs Mini App initData with, derived from the bot token. Used by the plugin and the tests."""
    return hmac.new(b"WebAppData", str(bot_token).encode(), hashlib.sha256).digest()


def allowed(conf, handed=""):
    """telegram.allowed_users in config.json, else Hermes' TELEGRAM_ALLOWED_USERS as the plugin handed it over.
    Numeric ids only."""
    v = conf.get("allowed_users")
    if v is None:
        v = handed or ""
    items = v.replace(";", ",").split(",") if isinstance(v, str) else v
    return {int(s) for s in (str(i).strip() for i in items or ()) if s.lstrip("-").isdigit()}


def check(init_data, key, users, now=None):
    """The Telegram user id if init_data is genuine, fresh and from an allowed user; else None.
    key: webapp_key(bot token), as bytes."""
    if not (init_data and key and users) or len(init_data) > 8192:
        return None
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    data = dict(pairs)
    got = data.pop("hash", "")
    if len(data) + 1 != len(pairs) or not got:      # duplicate keys or no hash: refuse
        return None
    want = hmac.new(key, "\n".join(f"{k}={data[k]}" for k in sorted(data)).encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, got.lower()):
        return None
    try:
        age = (now or time.time()) - int(data.get("auth_date", "0"))
        uid = int(json.loads(data.get("user") or "{}").get("id"))
    except (ValueError, TypeError, AttributeError):
        return None
    return uid if -300 < age <= MAX_AGE and uid in users else None


LOADER = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover"><title>Live card</title>
<script src="%s"></script></head>
<body style="font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;margin:24px;color:#888">
<p id=m>Opening card…</p><script>
(async()=>{const W=window.Telegram&&Telegram.WebApp,m=document.getElementById('m');
 if(!W||!W.initData){m.textContent='Open this card from its button in Telegram.';return}
 W.ready();W.expand();
 try{const r=await fetch(location.pathname,{method:'POST',cache:'no-store',headers:{'Content-Type':'text/plain'},body:W.initData});
  if(!r.ok){m.textContent=r.status===403?'This card is not for this Telegram account.':'Card unavailable ('+r.status+').';return}
  const h=await r.text();document.open();document.write(h);document.close()}catch(e){m.textContent='Could not reach your Hermes.'}})();
</script></body></html>""" % SCRIPT

# Injected first into the card's <head> in Telegram: Telegram's colours, a body font, and a flag the card runtime reads.
SHIM = """<script>(function(){const W=window.Telegram&&Telegram.WebApp;window.__TG__=true;
const r=document.documentElement,p=(W&&W.themeParams)||{},s=(k,v)=>{if(v)r.style.setProperty(k,v)};r.classList.add('g-tg');
s('--foreground',p.text_color);s('--muted-foreground',p.hint_color);s('--card',p.secondary_bg_color||p.section_bg_color);
s('--background',p.bg_color);s('--border',p.section_separator_color);s('--accent',p.button_color);
if(W&&W.colorScheme)r.style.colorScheme=W.colorScheme;
// buttons that need a model turn: through the hub (same initData check) to the plugin's ctx.inject_message
window.hermes={send:async t=>{try{const x=await fetch(location.pathname.replace(/\\/$/,'')+'/say',{method:'POST',cache:'no-store',
  headers:{'Content-Type':'application/json'},body:JSON.stringify({init_data:W&&W.initData||'',text:String(t)})});
  return {ok:x.ok&&!!(await x.json()).ok}}catch(e){return {ok:false}}}};
document.addEventListener('DOMContentLoaded',()=>{if(p.bg_color)document.body.style.background=p.bg_color})})();</script>"""


def card_html(html):
    return html.replace("<head>", "<head>" + SHIM, 1)
