"""Voice providers for the Calls card, behind one small interface.

The Calls app (apps/calls.py) never talks to a phone or voice API itself: it asks an adapter to dial, follows
the events the adapter reports, and passes the user's taps back. To add a provider, subclass VoiceAdapter in a
new module in this folder, decorate it with @register, import it at the bottom of this file, and select it
with config.json "calls": {"provider": "<name>"}.

What the hub guarantees whatever the provider: nothing is dialled before the user's tap, and the call opens
with a fixed sentence saying it is an AI calling on behalf of the user (`call["first_message"]`). An adapter
that cannot make its provider say that opening must refuse the call in preflight().

Events an adapter passes to on_event (an async callable) from follow():
  {"type": "status", "status": "ringing" | "in-call"}
  {"type": "say", "who": "agent" | "them", "text": str, "t": seconds into the call}
  {"type": "question", "id": str, "text": str, "options": [str]}       the AI needs a decision from the owner
  {"type": "caps"}                                                     what caps() returns has changed
  {"type": "ended", "outcome": "completed" | "no-answer" | "busy" | "failed", "summary": str,
   "duration": seconds, "success": "success" | "failure" | "unknown", "note": str}
"""

ADAPTERS = {}
DEFAULT = "twilio_elevenlabs"
E164 = r"\+[1-9]\d{6,14}"


def register(cls):
    ADAPTERS[cls.name] = cls
    return cls


def get(name=None):
    """The adapter for config "calls.provider" (an unknown name falls back to the default)."""
    return (ADAPTERS.get(str(name or DEFAULT)) or ADAPTERS[DEFAULT])()


class VoiceAdapter:
    name = ""

    def requires(self):
        """REQUIRES entries (id, label, why, how, check, optional?, section?, verify?) for this provider."""
        return []

    def setup_fields(self):
        """SETUP entries: the non-secret values guided setup may save for this provider."""
        return []

    async def preflight(self, call):
        """A reason this call must not be placed (shown to the user), or None. Called after the tap, before start()."""
        return None

    async def start(self, call):
        """Dial. call = {id, to, name, brief, first_message, prompt, owner, hook_token}. Returns a JSON-able ref
        (the provider's ids). Raises RuntimeError with a message fit for the card when the call can't be placed."""
        raise NotImplementedError

    async def follow(self, ref, on_event):
        """Report the call's events until it has ended. Also used to re-attach after a hub restart."""
        raise NotImplementedError

    async def tell(self, ref, text):
        """Pass a note from the owner to the AI mid-call. False when this provider (or plan) has no way in."""
        return False

    async def answer(self, ref, qid, text):
        """Deliver the owner's answer to a question the AI asked. False when it could not be delivered."""
        return False

    async def hangup(self, ref):
        raise NotImplementedError

    async def takeover(self, ref, number):
        """Move the other party onto the owner's own phone and drop the AI."""
        raise NotImplementedError

    def caps(self, ref):
        return {"tell": False, "question": False, "takeover": False, "live_transcript": False}


from voice import twilio_elevenlabs  # noqa: E402,F401  (registers itself)
from voice import demo  # noqa: E402,F401  (demo mode: a scripted call, nothing dialled)
