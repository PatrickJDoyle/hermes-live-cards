"""Demo mode for the Calls card: a scripted call, so you can try the card before setting up a phone provider.

Nothing is dialled: no phone account, no Twilio, no ElevenLabs. Select with config.json "calls": {"provider": "demo"}.
Whatever the brief, it plays the same restaurant booking: ringing, a live transcript, one question for you
(tap-to-answer), notes from "Tell the agent" spoken into the call, then a summary. Take over and Hang up end it the
way a real call would. The card itself is the real Calls card; only the voices are scripted.
"""
import asyncio, time
from voice import VoiceAdapter, register

_Q = {}      # ref id -> asyncio.Queue of owner input (answers / notes / end)


@register
class Demo(VoiceAdapter):
    name = "demo"

    async def start(self, call):
        rid = call["id"]
        _Q[rid] = asyncio.Queue()
        # the user's opening line (if any) is already in first_message: the scripted ask only stands in when there is none
        ask = "" if call.get("opening") else " I'd like to book a table for two tonight, please."
        return {"demo": rid, "first": (call.get("first_message") or "Hello, this is an AI assistant.") + ask,
                "owner": (call.get("owner") or "").strip()}

    def caps(self, ref):
        return {"tell": True, "question": True, "takeover": True, "live_transcript": True}

    async def tell(self, ref, text):
        q = _Q.get(ref.get("demo"))
        if q: await q.put(("note", text))
        return bool(q)

    async def answer(self, ref, qid, text):
        q = _Q.get(ref.get("demo"))
        if q: await q.put(("answer", text))
        return bool(q)

    async def hangup(self, ref):
        q = _Q.get(ref.get("demo"))
        if q: await q.put(("end", "hangup"))

    async def takeover(self, ref, number):
        q = _Q.get(ref.get("demo"))
        if q: await q.put(("end", "takeover"))

    async def follow(self, ref, on_event):
        rid = ref.get("demo"); q = _Q.setdefault(rid, asyncio.Queue()); t0 = time.time()
        who = ref.get("owner") or "my client"
        last = who.split()[-1] if who != "my client" else "your name"

        async def say(who, text, pause):
            # wait `pause` seconds, but react at once to Hang up / Take over / a note
            end = time.time() + pause
            while True:
                left = end - time.time()
                if left <= 0: break
                try:
                    kind, val = await asyncio.wait_for(q.get(), left)
                except asyncio.TimeoutError:
                    break
                if kind == "end":
                    raise _End(val)
                if kind == "note":
                    await on_event({"type": "say", "who": "agent", "text": "Oh, and " + val[:1].lower() + val[1:], "t": round(time.time() - t0)})
            await on_event({"type": "say", "who": who, "text": text, "t": round(time.time() - t0)})

        try:
            await on_event({"type": "status", "status": "ringing"}); await asyncio.sleep(3)
            await on_event({"type": "status", "status": "in-call"}); t0 = time.time()
            await say("them", "Good evening, Luigi's Trattoria, Marco speaking.", 1)
            await say("agent", ref.get("first"), 2)
            await say("them", "Tonight? Let me check... we're quite busy. I have 7:30 or 8:15.", 3)
            await say("agent", "Thanks, one moment while I check which suits.", 2)
            await on_event({"type": "question", "id": "q1", "text": "Luigi's has 7:30 or 8:15 tonight. Which one?",
                            "options": ["7:30", "8:15", "Neither, thanks"]})
            ans = None
            while ans is None:
                kind, val = await q.get()
                if kind == "end": raise _End(val)
                if kind == "answer": ans = val
                if kind == "note":
                    await on_event({"type": "say", "who": "agent", "text": "Oh, and " + val[:1].lower() + val[1:], "t": round(time.time() - t0)})
            if ans.lower().startswith("neither"):
                await say("agent", "No problem, we'll leave it this time. Thanks for checking.", 1)
                await say("them", "No bother, have a good evening.", 2)
                summary, ok = "Luigi's offered 7:30 or 8:15; you declined, so nothing was booked.", "failure"
            else:
                await say("agent", f"{ans} would be perfect. The booking is for {who}, a table for two.", 1)
                await say("them", f"Lovely, {ans} for two under {last}. Any allergies or a window table?", 3)
                await say("agent", "A window table if you have one, no allergies.", 2)
                await say("them", "Done, I've put you by the window. Reference L-2741.", 3)
                await say("agent", "Brilliant, thanks Marco. Have a good evening.", 2)
                summary, ok = f"Table for two booked at Luigi's Trattoria tonight at {ans}, window table, under {last}. Reference L-2741.", "success"
            await asyncio.sleep(1.5)
            await on_event({"type": "ended", "outcome": "completed", "summary": summary, "duration": round(time.time() - t0),
                            "success": ok, "note": ""})
        except _End as e:
            note = "You took over: the call moved to your phone." if e.args[0] == "takeover" else "You hung up."
            await on_event({"type": "ended", "outcome": "completed", "summary": note, "duration": round(time.time() - t0),
                            "success": "unknown", "note": note})
        finally:
            _Q.pop(rid, None)


class _End(Exception):
    pass
