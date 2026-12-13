# Architecture

```
 Hermes app (iOS / desktop)                      your Hermes box
 ┌───────────────────────────┐                  ┌──────────────────────────────────────────────┐
 │ chat                      │   ::preview      │ Hermes gateway                               │
 │  ┌─────────────────────┐  │◄─────────────────│  └ live-cards plugin: tools, approval        │
 │  │ card (sandboxed     │  │                  │      transport, browser fence, post_card     │
 │  │ page, opaque origin)│  │                  │            │ loopback HTTP + admin key        │
 │  └──────────┬──────────┘  │                  │            ▼                                  │
 └─────────────┼─────────────┘                  │  cardhub (127.0.0.1:<port>, own user, 0600)  │
               │ HTTPS over your tailnet        │   card store · /v1/runs bridge · settings    │
               └───────────────────────────────►│   apps in three tiers (core / recommended /  │
                 scoped card token              │   extra) · requirements · secrets via vault  │
                                                └──────────────────────────────────────────────┘
```

## What became the plugin, and what did not

| Piece | Where | Why |
|---|---|---|
| `show_card`, `card_job`, `card_wait`, `card_run`, `card_draft`, `card_call`, `card_vault`, `card_setup`, `card_do`, `card_takeover` | plugin (`register_tool`) | The agent calls a tool instead of remembering shell or curl recipes. No key is ever in a prompt: the plugin reads the admin key from `config.json` itself. |
| Cards sent outside a turn (job finished, daily card) | plugin (`ctx.post_card`) | A card is posted into the chat with no model turn and no throwaway push session. Needs the `conversation.cards` capability; if Hermes refuses, the hub falls back to a phone push. |
| Phone pushes for failures and approvals | hub (`hermes send -t push`) | These must reach a locked phone, so they stay real pushes. |
| Answering Hermes' approvals from a card | plugin (`register_approval_transport("live-cards")`) | Hermes hands the redacted request to the transport; the plugin turns it into a card + inbox item and returns your tap. Inactive until you select it in Hermes' config. |
| Prompts open in other chats | plugin (`on_session_prompt` hooks) | Hermes lets plugins *see* these but only a transport may answer, so they show in the inbox read-only. |
| Blocking the agent's browser tools during a takeover | plugin (`pre_tool_call`) | The hub tells the plugin when the user holds the browser; mutating `browser_*` tools get a block message until hand-back. Looking (snapshot / vision) stays allowed. The fence fails open if the hub stops confirming it for 90 s. |
| Serving cards and receiving taps | **cardhub service** | A preview is a sandboxed page with an opaque origin. It cannot call a plugin or Hermes' own API (no credentials, CORS). It needs an HTTP endpoint the phone can reach, which is the tailnet-published service. If Hermes ever gives previews an authenticated bridge to plugins, this service and Tailscale stop being needed. |
| Card apps, store, settings, `/v1/runs` bridge | cardhub service | They serve the cards, so they live next to them. Routines talks to Hermes over `/api/jobs` when an API key is configured. |

## Security

**Two credentials, never mixed.**

- *Card token* = `HMAC-SHA256(card_secret, "card:<id>")`, baked into that one card's file. It authorises
  `GET /k/<id>`, `POST /k/<id>/act/*`, and the few `/x/<app>/…` paths the owning app lists in `CARD_HTTP`
  (library file previews, takeover frames, the vault form). Nothing else.
- *Admin key*, in `config.json` (0600). Needed for `/api/*`, `/admin/reload`, every `/x/<app>/open`, and admin-only
  card actions (for example a draft's "sent" report). It is refused when the request carries any proxy header
  (`X-Forwarded-For`, `Tailscale-User-Login`), which `tailscale serve` always adds, so it only works from the box.

Every route except `GET /health` and `OPTIONS` goes through one default-deny gate; comparisons use
`secrets.compare_digest`. The inbox presses other cards' buttons with *their* tokens, which it receives only for
items that are waiting right now.

**What a stolen card file gives an attacker:** that card. A stolen job card can stop or steer that job and answer
its approval. A stolen takeover card (only if you enabled takeover) can drive the browser until hand-back. No card
can start a run, read files outside its own app, or change server config.

**Cards are hardened pages.** All content is escaped (`G.esc` covers `& < > " '`), events are delegated through
`data-*` attributes (no inline handlers anywhere, enforced by a test), and each card has a CSP meta tag:
`default-src 'none'`, `connect-src` only the hub. Inline script has to stay allowed because the host app injects its
own inline bridge into the page.

**Files and process.** Card files, card state, settings and config are written 0600 from the first byte. The service
runs as the owner of the Hermes home with `NoNewPrivileges`, `PrivateTmp`, `ProtectSystem=full` and friends. If your
Hermes home belongs to root the service has to be root as well (it needs Hermes' files); the installer says so.

**Never in a card:** turning takeover on, keys, ports, extra app folders. The settings store only accepts ids the
card's schema declares, and schema ids that look like security settings are dropped at load.

**Approvals need a tap.** Actions an app lists in `TAP_ONLY` (dial a call, buy, roll back a deploy, run a server fix,
update Hermes) are refused unless the request carries that card's own token. The admin key alone gets a 403, so the
agent and the plugin, which hold the admin key, cannot approve what they asked for. The Needs-you inbox presses those
buttons with the owning card's token, exactly as before.

**Secrets.** Cards that talk to an outside API read its token from the Hermes vault at the moment of use
(`hub.get_secret(origin)`), looked up by site origin, so a token can only be sent to the site it was saved for. Tokens
are saved through a vault card and never appear in a card file, a poll, `data/`, or the log. What guided setup stores
in `data/setup.json` is plain values only (ids, phone numbers, repo names); ids that look like a key, a password or a
command are refused, and anything the hub would execute (a calendar command, an update command, a service URL that a
fixed-origin token is sent to) can only be set in `config.json` on the server.

**The one unauthenticated route besides `/health`: `POST /hook/<app>/…`.** It exists so an outside service can call
back (the Calls card uses it for mid-call questions when the owner publishes that path). The hub applies no
credential to it; the app must check a per-call HMAC token itself, and it is unreachable unless the owner publishes
it. Nothing else is ever published beyond the tailnet.

## Tiers, the card store, and "not set up yet"

- **Tiers.** Every app has one: *core* (always on), *recommended* (on at install), *extra* (off until switched on).
  The Cards card lists each card with a one-line description, what it still needs, and a switch. A switch writes
  `data/apps.json` and loads or unloads that one app in the running service: its kinds, routes, hooks and background
  tasks. No restart. Apps that are off are still imported (never started), so the store can show what they need.
- **Why a card may flip that switch:** every outside-world action a card can take already has its own tap-only
  approval. **Takeover is the exception:** it hands over a logged-in browser, so it is switched only in `config.json`
  on the server, is not imported while off, is never listed in the store, and both the store and the admin API refuse
  to switch it.
- **Requirements.** An app declares `REQUIRES = [{id, label, why, how, check}]`. Checks are cheap and local (is a
  token saved, is an id configured) and run on polls; a real round trip (`verify`) runs only on request. While a
  required item is missing the hub does not call the app's `state()` at all: the poll carries the checklist and the
  shared runtime draws the **Set up** face, with a tick or cross and one sentence of "why" per item.
- **"Set this up with Hermes"** sends one hidden turn through `window.hermes.send` naming the card and what is
  missing. The agent reads that card's section of `skill/references/setup.md`, walks the user through it one step at
  a time, saves plain values with `card_setup`, and opens a vault card for anything secret.
- **Optional parts degrade per section.** An optional requirement names a section; the runtime replaces that
  `data-sec` block with a one-line hint and the rest of the card keeps working.
- **A card whose app was switched off** says so and points at the Cards card.

## Calls

A call card has three faces: approval (number, the fixed opening line, an editable brief, Dial and Cancel), live
(status, transcript, question, "tell the agent", Take over, Hang up) and summary. Dial is tap-only.

Voice providers sit behind `voice.VoiceAdapter` (`start`, `follow`, `tell`, `answer`, `hangup`, `takeover`, `caps`).
The first one, `twilio_elevenlabs`, asks ElevenLabs to place the call over the user's Twilio number, follows the
conversation, ends it through Twilio, and takes it over by redirecting the live call to the owner's own phone.
The opening sentence ("an AI assistant calling on behalf of …") and the rules in the system prompt are added by the
hub, not by the brief, and the adapter refuses to dial when the agent's settings would not let it set them.

## Header and settings

Added by the shared runtime (`templates/_glass.js`) around whatever a template renders; templates contain no header
or settings code.

- **Header (36px):** icon, title, live dot (green live, grey asleep, red unreachable), "updated Ns ago" (the clock
  time when asleep), and a cog.
- **The cog flips the card** to a settings face with Done. The face that is not showing is `display:none`, so it
  never adds height to the chat frame. No dialogs, selects or pickers: every control is drawn in the card.
- **Schema, per app:** `SETTINGS = [{id, label, type, options, default, group}]` with types
  `toggle | select | time | number | text | color | sections`. The hub adds the shared groups: Visuals (density,
  accent, sections), Deliverables (push never / failures & approvals / always, daily send time, mute), Live
  (battery saver / normal / fast).
- **Saving** goes through the card's own action (`POST /k/<id>/act/settings`), is validated against the schema, and
  is stored per card kind, with a "Just this card" override.
- **Live everywhere:** every poll carries the settings version; a card that sees a new version gets the new values,
  so old copies in a chat follow on their next poll.
- **Enforced server-side:** every push the hub sends passes `push_allowed()` (policy + mute). The daily send time is a
  hub scheduler. Refresh feeds the governor.

## Battery governor

One poller per card (`G.live`), built on a `setTimeout` chain: when it stops, there are no timers at all.

| Since last touch or data change | Normal | Battery saver | Fast |
|---|---|---|---|
| full rate | 60 s | 20 s | 120 s |
| then one poll every | 20 s | 45 s | 10 s |
| then stop after | 3 min | 90 s | 5 min |
| floor for a running job / open form | 30 s | 60 s | 15 s |

- Only a touch in *this* card counts as use. Returning to the app makes each card do one jittered refresh and go
  back to sleep unless something changed.
- A card whose data changes on every poll for 40 polls in a row is treated as noise and no longer kept awake by it.
- Finished cards (job done, draft sent, vault saved, takeover ended) stop for good.
- Nothing is monkey-patched: `fetch`, `setInterval` and `clearInterval` are the browser's own.

## Fold away

Cards are one-and-done: a few messages later nobody scrolls back to them. The governor already stops an idle card,
but the hub can know something the card cannot: that the chat has moved on.

- **Server.** Every 15 s a background task reads Hermes' `state.db` read-only and incrementally (`id > last_id`, with
  the cursor kept in `data/fold.json`; the first run starts near the end and never scans the table). An assistant
  message containing `<out dir>/<card id>.html` is a posting of that card; every later user message in the same
  session adds one to its count. The latest posting wins.
- **Poll.** `GET /k/<id>` carries `retired` and `msgs_after`. A card is retired after "Fold away after" messages
  (Live group in the cog: 3 / 5 / 10 / never, default 5), or after 1 message once it is finished (done, sent, saved,
  cancelled, failed, expired and so on). A card that was only pushed, never posted in a tracked chat, has no count
  (`msgs_after: null`) and only the governor applies.
- **Client.** A retired card folds to its header: grey dot, "tap to open", no timers, no requests, animations and
  frame loops paused. Tapping the header (or the cog) unfolds it and it polls again; it folds again at the governor's
  idle stop if it is still retired.

## Not blocking the event loop

Card metadata and events are cached in memory (disk is the durable copy). The library scan, spreadsheet parsing and
all SQLite reads run in worker threads; calendar, weather and the library index are stale-while-revalidate. A test
fails if a blocking call appears inside a coroutine, and another proves a 1.5 s scan stalls the loop by under 250 ms.
