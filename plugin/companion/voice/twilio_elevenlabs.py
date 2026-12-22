"""Twilio number + ElevenLabs Conversational AI (Agents Platform).

  dial       POST {el}/v1/convai/twilio/outbound-call   (ElevenLabs places the call on the Twilio number that was
             imported into it; the opening line and the system prompt are sent as per-call overrides)
  follow     GET  {el}/v1/convai/conversations/<id>     polled; status, transcript, and the summary at the end
             WSS  {el}/v1/convai/conversations/<id>/monitor   tried as well. It is an enterprise feature: a refused
             connection is normal and simply means polling only. When it connects it carries the transcript
             live, takes notes for the AI (contextual_update), and shows the AI's `ask_owner` tool calls.
  hang up    POST {tw}/2010-04-01/Accounts/<sid>/Calls/<call sid>.json   Status=completed
  take over  the same Twilio call update with Twiml=<Response><Dial>owner</Dial></Response>

Secrets come from Hermes at the moment of use (hub.get_secret): the live-cards plugin reads LIVE_CARDS_TWILIO_ACCOUNT_SID,
LIVE_CARDS_TWILIO_AUTH_TOKEN and LIVE_CARDS_ELEVENLABS_API_KEY inside Hermes and hands them over in memory. Twilio's are
only sent to https://api.twilio.com, ElevenLabs' only to https://api.elevenlabs.io (or the base URLs the owner set in
config.json). While a call is live the secret is held for up to two minutes at a time and dropped when the call ends.
Base URLs can be changed in config.json only ("calls": {"elevenlabs_url", "twilio_url"}), never by guided
setup: a key is only ever sent to the place the box's owner configured. The values that steer a call (agent id,
phone number id, your own number, the published hook address) can be proposed by the agent but only take effect
after your tap on a confirm face that shows the old and the new value.
"""
import asyncio, json, re, time, uuid
from collections import Counter
from xml.sax.saxutils import escape as xml_escape
from aiohttp import BasicAuth, ClientSession, ClientTimeout, WSMsgType
import hub
from voice import VoiceAdapter, register, E164

EL_ORIGIN, TW_ORIGIN = "https://api.elevenlabs.io", "https://api.twilio.com"
ID = r"[A-Za-z0-9_\-]{4,80}"
OVERRIDES_HELP = ("Your ElevenLabs agent doesn't allow the opening line and the system prompt to be set per call, so the call "
                  "can't be made to open by saying it is an AI. In the agent's Security tab, enable the overrides for "
                  "\"First message\" and \"System prompt\", then tap Dial again.")
_RT = {}      # conversation id -> {"ws": live monitor socket or None, "ws_sent": Counter, "poll_sent": Counter}


def _server():
    return hub.CFG.get("calls") if isinstance(hub.CFG.get("calls"), dict) else {}


def _el_base():
    return str(_server().get("elevenlabs_url") or EL_ORIGIN).rstrip("/")


def _tw_base():
    return str(_server().get("twilio_url") or TW_ORIGIN).rstrip("/")


def _valid(key, pattern):
    return bool(re.fullmatch(pattern, str(hub.conf("calls").get(key) or "")))


async def _el(method, path, body=None, timeout=20, ttl=0):
    sec = await hub.get_secret(EL_ORIGIN, ttl=ttl)      # ttl: a live call polls every few seconds
    if not sec:
        raise RuntimeError("No ElevenLabs API key in Hermes (LIVE_CARDS_ELEVENLABS_API_KEY).")
    async with hub.http().request(method, _el_base() + path, json=body, headers={"xi-api-key": sec["password"]},
                                  timeout=ClientTimeout(total=timeout), allow_redirects=False) as r:   # never carry the key to a redirect target
        try:
            d = await r.json(content_type=None)
        except Exception:
            d = {}
        return r.status, d


async def _tw(method, path, form=None, timeout=20):
    sec = await hub.get_secret(TW_ORIGIN)
    if not sec or not sec.get("identifier"):
        raise RuntimeError("No Twilio Account SID and auth token in Hermes (LIVE_CARDS_TWILIO_*).")
    sid = sec["identifier"]
    async with hub.http().request(method, f"{_tw_base()}/2010-04-01/Accounts/{sid}{path}", data=form,
                                  auth=BasicAuth(sid, sec["password"]), timeout=ClientTimeout(total=timeout), allow_redirects=False) as r:
        try:
            d = await r.json(content_type=None)
        except Exception:
            d = {}
        return r.status, d if isinstance(d, dict) else {}


def _detail(d):
    """A short, safe reason out of a provider error body."""
    if isinstance(d, dict):
        x = d.get("detail") or d.get("message") or d.get("error") or ""
        if isinstance(x, list) and x:
            x = x[0].get("msg") if isinstance(x[0], dict) else x[0]
        if isinstance(x, dict):
            x = x.get("message") or x.get("status") or ""
        return str(x)[:200]
    return ""


def _overrides_allowed(agent):
    try:
        ov = agent["platform_settings"]["overrides"]["conversation_config_override"]["agent"]
        return ov.get("first_message") is True and (ov.get("prompt") or {}).get("prompt") is True
    except (KeyError, TypeError, AttributeError):
        return False


# ---- verify(): real round trips, run only when setup asks for a check ----
async def _v_twilio():
    st, d = await _tw("GET", ".json")
    if st == 200 and d.get("status", "active") == "active":
        return True, f"Twilio account is active ({d.get('type') or 'ok'})"
    return False, "Twilio refused the Account SID / auth token" if st in (401, 403, 404) else f"Twilio answered {st}"


async def _v_elevenlabs():
    st, d = await _el("GET", "/v1/convai/phone-numbers")
    return (True, "ElevenLabs accepted the API key") if st == 200 else (False, "ElevenLabs refused the API key" if st in (401, 403) else f"ElevenLabs answered {st}")


async def _v_agent():
    st, d = await _el("GET", f"/v1/convai/agents/{hub.conf('calls').get('agent_id')}")
    if st != 200:
        return False, f"ElevenLabs has no such agent (answered {st})"
    if not _overrides_allowed(d):
        return False, OVERRIDES_HELP
    return True, f"Agent \"{str(d.get('name') or '')[:60]}\" found; opening line and prompt overrides are allowed"


async def _v_number():
    st, d = await _el("GET", "/v1/convai/phone-numbers")
    want = hub.conf("calls").get("phone_number_id")
    hit = next((n for n in (d if isinstance(d, list) else []) if isinstance(n, dict) and n.get("phone_number_id") == want), None)
    if st != 200 or not hit:
        return False, "That phone number id isn't among the numbers imported into ElevenLabs"
    return True, f"Number {hit.get('phone_number') or ''} ({hit.get('provider') or 'twilio'}) is imported"


async def _v_owner():
    return True, "Used only if you tap Take over"


@register
class TwilioElevenLabs(VoiceAdapter):
    name = "twilio_elevenlabs"

    def requires(self):
        return [
            {"id": "twilio", "label": "Twilio account", "check": lambda: hub.has_secret(TW_ORIGIN), "verify": _v_twilio,
             "why": "The phone line. Its credentials are also how the card hangs up or hands the call to you.",
             "how": "Twilio console: Account SID and Auth Token. The user enters them as LIVE_CARDS_TWILIO_ACCOUNT_SID and "
                    "LIVE_CARDS_TWILIO_AUTH_TOKEN in `hermes plugins config live-cards` (terminal) or the Hermes Desktop: Settings, Plugins, Live Cards, then restarts Hermes."},
            {"id": "elevenlabs", "label": "ElevenLabs API key", "check": lambda: hub.has_secret(EL_ORIGIN), "verify": _v_elevenlabs,
             "why": "The voice. ElevenLabs runs the AI that speaks on the call.",
             "how": "ElevenLabs: Developers, API keys, create a key with Agents (Conversational AI) write access. The user "
                    "enters it as LIVE_CARDS_ELEVENLABS_API_KEY in `hermes plugins config live-cards` (terminal) or the Hermes Desktop: Settings, Plugins, Live Cards, then restarts Hermes."},
            {"id": "agent", "label": "ElevenLabs agent", "check": lambda: _valid("agent_id", ID), "verify": _v_agent,
             "why": "The agent that makes the calls. Each call gives it its brief and its opening line.",
             "how": "Create an agent in ElevenLabs Agents; in its Security tab enable the First message and System prompt "
                    "overrides. Save its id with card_setup set calls agent_id=<id>."},
            {"id": "number", "label": "Phone number in ElevenLabs", "check": lambda: _valid("phone_number_id", ID), "verify": _v_number,
             "why": "Calls go out from your Twilio number, which ElevenLabs has to know.",
             "how": "ElevenLabs Agents, Phone numbers, import the Twilio number. Save its id with card_setup set calls "
                    "phone_number_id=<id>."},
            {"id": "owner_number", "label": "Your own phone number", "check": lambda: _valid("owner_number", E164), "verify": _v_owner,
             "optional": True, "section": "takeover",
             "why": "Take over moves a live call onto your own phone.",
             "how": "card_setup set calls owner_number=+<country code and number>."},
        ]

    def setup_fields(self):
        return [
            {"id": "agent_id", "label": "ElevenLabs agent id", "hint": "From the agent's page in ElevenLabs, e.g. agent_…", "type": "text", "pattern": ID, "confirm": True},
            {"id": "phone_number_id", "label": "ElevenLabs phone number id", "hint": "From Phone numbers in ElevenLabs, e.g. phnum_…", "type": "text", "pattern": ID, "confirm": True},
            {"id": "owner_number", "label": "Your own phone number", "hint": "International format, e.g. +15550100.", "type": "text", "pattern": E164, "confirm": True},
            {"id": "hook_base", "label": "Published callback address (optional)", "type": "text", "pattern": r"https://[A-Za-z0-9.\-]+(:\d+)?", "confirm": True,
             "hint": "Only if you published /hook for mid-call questions, e.g. https://machine.tailnet.ts.net:8443"},
        ]

    async def preflight(self, call):
        if _server().get("skip_override_check") is True:
            return None
        st, d = await _el("GET", f"/v1/convai/agents/{hub.conf('calls').get('agent_id')}")
        if st != 200:
            return f"ElevenLabs didn't return the agent (answered {st}). Check the agent id and the API key."
        return None if _overrides_allowed(d) else OVERRIDES_HELP

    async def start(self, call):
        c = hub.conf("calls")
        body = {"agent_id": c.get("agent_id"), "agent_phone_number_id": c.get("phone_number_id"), "to_number": call["to"],
                "conversation_initiation_client_data": {
                    "dynamic_variables": {"call_id": call["id"], "call_token": call.get("hook_token") or "", "owner_name": call.get("owner") or ""},
                    "conversation_config_override": {"agent": {"first_message": call["first_message"], "prompt": {"prompt": call["prompt"]}}}}}
        st, d = await _el("POST", "/v1/convai/twilio/outbound-call", body, timeout=30)
        if st >= 300 or not isinstance(d, dict) or d.get("success") is False or not d.get("conversation_id"):
            raise RuntimeError(f"ElevenLabs didn't place the call ({st}). {_detail(d)}".strip())
        return {"provider": self.name, "conversation_id": str(d["conversation_id"]), "call_sid": str(d.get("callSid") or "")}

    async def follow(self, ref, on_event):
        conv = ref["conversation_id"]
        rt = _RT.setdefault(conv, {"ws": None, "ws_sent": Counter(), "poll_sent": Counter()})
        every = max(0.1, float(_server().get("poll_secs") or 2))
        limit = max(60.0, float(hub.conf("calls").get("max_minutes") or 20) * 60)
        mon = asyncio.get_running_loop().create_task(self._monitor(conv, rt, on_event))
        seen, last, misses, t0, cut = 0, None, 0, time.time(), False
        try:
            while True:
                try:
                    st, d = await _el("GET", f"/v1/convai/conversations/{conv}", ttl=120)
                except RuntimeError:
                    raise
                except Exception as e:
                    hub.log("calls: poll failed", type(e).__name__); st, d = 0, {}
                if st == 404:
                    misses += 1
                    if misses >= 5:
                        await on_event({"type": "ended", "outcome": "failed", "summary": "", "duration": 0, "success": "unknown",
                                        "note": "The voice provider no longer knows this call."})
                        return
                elif st == 200 and isinstance(d, dict):
                    misses = 0
                    status = d.get("status")
                    now = {"initiated": "ringing", "in-progress": "in-call"}.get(status)
                    if now and now != last:
                        last = now; await on_event({"type": "status", "status": now})
                    items = d.get("transcript") if isinstance(d.get("transcript"), list) else []
                    for it in items[seen:]:
                        text = str((it or {}).get("message") or "").strip() if isinstance(it, dict) else ""
                        if not text:
                            continue
                        who = "agent" if it.get("role") == "agent" else "them"
                        key = (who, " ".join(text.lower().split()))
                        if rt["ws_sent"][key] > 0:       # the monitor already delivered this line
                            rt["ws_sent"][key] -= 1; continue
                        rt["poll_sent"][key] += 1
                        await on_event({"type": "say", "who": who, "text": text, "t": it.get("time_in_call_secs") or 0})
                    seen = max(seen, len(items))
                    if status in ("done", "failed"):
                        an = d.get("analysis") if isinstance(d.get("analysis"), dict) else {}
                        md = d.get("metadata") if isinstance(d.get("metadata"), dict) else {}
                        dur = int(md.get("call_duration_secs") or 0)
                        result = str(((md.get("phone_call") or {}) if isinstance(md.get("phone_call"), dict) else {}).get("call_result") or "").lower()
                        outcome = ("failed" if status == "failed" else "busy" if "busy" in result else
                                   "no-answer" if ("no" in result and "answer" in result) or (not items and dur == 0) else "completed")
                        err = md.get("error") if isinstance(md.get("error"), dict) else {}
                        await on_event({"type": "ended", "outcome": outcome, "summary": str(an.get("transcript_summary") or "")[:4000], "duration": dur,
                                        "success": an.get("call_successful") if an.get("call_successful") in ("success", "failure") else "unknown",
                                        "note": str(err.get("reason") or md.get("termination_reason") or "")[:200]})
                        return
                if not cut and time.time() - t0 > limit:      # a call never runs away: hang up at the limit
                    cut = True
                    try:
                        await self.hangup(ref)
                    except Exception as e:
                        hub.log("calls: time-limit hang up failed", type(e).__name__)
                await asyncio.sleep(every)
        finally:
            mon.cancel()
            _RT.pop(conv, None)
            hub.forget_secrets()      # the call is over: nothing stays in memory

    async def _monitor(self, conv, rt, on_event):
        """The enterprise monitoring socket, if this account has it. Never raises; silence means polling only."""
        url = re.sub(r"^http", "ws", _el_base()) + f"/v1/convai/conversations/{conv}/monitor"
        try:
            sec = await hub.get_secret(EL_ORIGIN, ttl=120)
            async with ClientSession(timeout=ClientTimeout(total=None, sock_connect=10)) as s:
                for attempt in range(6):          # the conversation has to be active before the socket opens
                    try:
                        ws = await s.ws_connect(url, headers={"xi-api-key": sec["password"]}, heartbeat=20)
                    except Exception as e:
                        if getattr(e, "status", 0) in (401, 403):
                            return
                        await asyncio.sleep(2); continue
                    rt["ws"] = ws
                    await on_event({"type": "caps"})
                    try:
                        async for msg in ws:
                            if msg.type != WSMsgType.TEXT:
                                continue
                            try:
                                await self._monitor_event(json.loads(msg.data), rt, on_event)
                            except Exception as e:
                                hub.log("calls: monitor event skipped", type(e).__name__)
                    finally:
                        rt["ws"] = None
                        await on_event({"type": "caps"})
                    return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            hub.log("calls: monitor unavailable", type(e).__name__)

    async def _monitor_event(self, d, rt, on_event):
        if not isinstance(d, dict):
            return
        t = d.get("type")
        text, who = "", ""
        if t == "user_transcript":
            text, who = str((d.get("user_transcription_event") or {}).get("user_transcript") or ""), "them"
        elif t == "agent_response":
            text, who = str((d.get("agent_response_event") or {}).get("agent_response") or ""), "agent"
        elif t == "agent_tool_request":
            req = d.get("agent_tool_request") or d.get("agent_tool_request_event") or {}
            if isinstance(req, dict) and req.get("tool_name") == "ask_owner":
                p = req.get("parameters") or req.get("tool_parameters") or req.get("params") or {}
                if isinstance(p, str):
                    try:
                        p = json.loads(p)
                    except ValueError:
                        p = {"question": p}
                p = p if isinstance(p, dict) else {}
                opts = p.get("options") if isinstance(p.get("options"), list) else []
                if str(p.get("question") or "").strip():
                    await on_event({"type": "question", "id": str(req.get("tool_call_id") or uuid.uuid4().hex[:12]),
                                    "text": str(p["question"]), "options": [str(o) for o in opts]})
            return
        text = text.strip()
        if not text:
            return
        key = (who, " ".join(text.lower().split()))
        if rt["poll_sent"][key] > 0:        # polling got there first
            rt["poll_sent"][key] -= 1; return
        rt["ws_sent"][key] += 1
        await on_event({"type": "say", "who": who, "text": text, "t": 0})

    async def _update(self, ref, text):
        ws = (_RT.get(ref.get("conversation_id")) or {}).get("ws")
        if ws is None or ws.closed:
            return False
        try:
            await ws.send_json({"command_type": "contextual_update", "parameters": {"contextual_update": text}})
            return True
        except Exception:
            return False

    async def tell(self, ref, text):
        return await self._update(ref, f"A note from the person you are calling for: {text}")

    async def answer(self, ref, qid, text):
        return await self._update(ref, f"The person you are calling for answered your question: {text}")

    async def _call_update(self, ref, form):
        if not ref.get("call_sid"):
            raise RuntimeError("The provider gave no call id, so the call can't be controlled from here.")
        st, d = await _tw("POST", f"/Calls/{ref['call_sid']}.json", form)
        if st >= 300:
            raise RuntimeError(f"Twilio didn't accept that ({st}). {_detail(d)}".strip())

    async def hangup(self, ref):
        await self._call_update(ref, {"Status": "completed"})

    async def takeover(self, ref, number):
        if not re.fullmatch(E164, str(number or "")):
            raise RuntimeError("Your own phone number isn't set (international format, e.g. +15550100).")
        await self._call_update(ref, {"Twiml": f"<Response><Dial>{xml_escape(number)}</Dial></Response>"})

    def caps(self, ref):
        ws = (_RT.get((ref or {}).get("conversation_id")) or {}).get("ws")
        live = ws is not None and not ws.closed
        hook = bool(hub.conf("calls").get("hook_base"))
        return {"tell": live or hook, "question": live or hook, "takeover": _valid("owner_number", E164), "live_transcript": live}
