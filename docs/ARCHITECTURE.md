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
                 scoped card token              │   extra) · requirements · secrets in memory  │
                                                └──────────────────────────────────────────────┘
```

## How it is installed (1.3.0)

The Hermes plugin catalog installs `plugin/` (the entry's `subdir`) at one reviewed commit: the plugin, its skill
(`plugin/skills/live-cards`, registered with `ctx.register_skill`) and the companion card service
(`plugin/companion`). Hermes installs, enables and updates the plugin. The card service is a separate, optional step
the owner runs from that installed folder (`companion/setup.sh`): it copies the service's code to
`<HERMES_HOME>/cardhub`, writes the service's own `config.json` there and installs the systemd unit. So the service is
always the release the catalog reviewed, the setup never writes into the plugin's folder, and the plugin finds the
service through a fixed path under the Hermes home (or its `companion_config` setting).

## What became the plugin, and what did not

| Piece | Where | Why |
|---|---|---|
| `show_card`, `card_job`, `card_wait`, `card_run`, `card_draft`, `card_call`, `card_vault`, `card_setup`, `card_do`, `card_takeover`, `card_telegram` | plugin (`register_tool`) | The agent calls a tool instead of remembering shell or curl recipes. No key is ever in a prompt: the plugin reads the service's admin key from the service's `config.json` itself. |
| Secrets the cards need (API server key, Twilio, ElevenLabs, calendar link, deploy tokens) | plugin (`config_schema` secrets, `agent.secret_scope.get_secret`) | Hermes stores them; the plugin reads them as the active agent and hands them to the service on loopback, in memory. The service reads no `.env`. |
| Sending a card to Telegram | plugin | The bot token stays in Hermes: the plugin calls `sendMessage` itself and hands the service only `HMAC("WebAppData", token)`, the key Mini App sign-ins are checked with. |
| Cards sent outside a turn (job finished, daily card) | hub (phone push) | A phone push that opens the card. Posting it straight into the chat would need the chat's routing key, and Hermes has no public way for a plugin to learn it (the plugin uses public surfaces only), so these go out as pushes. Cards shown during a turn are posted with `ctx.post_card` when `conversation.cards` is granted. |
| Phone pushes for failures and approvals | hub (`hermes send -t push`) | These must reach a locked phone, so they stay real pushes. |
| Answering Hermes' approvals from a card | plugin (`register_approval_transport("live-cards")`) | Hermes hands the redacted request to the transport; the plugin turns it into a card + inbox item and returns your tap. Inactive until you select it in Hermes' config. |
| Prompts open in other chats | plugin (`on_session_prompt` hooks) | Hermes lets plugins *see* these but only a transport may answer, so they show in the inbox read-only. |
| Blocking the agent's browser tools during a takeover | plugin (`pre_tool_call`) | The hub tells the plugin when the user holds the browser; every tool in the exact list `BROWSER_TOOLS` (plus the exact names in the `takeover_fenced_tools` setting) gets a block message until hand-back. The fence fails open if the hub stops confirming it for 90 s. |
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
`secrets.compare_digest`.

**The inbox holds no other card's token.** Its state carries text and button labels only. A tap is sent to the hub
as "press action N of item X" (`act press`); the hub looks the item up again in what is waiting right now and runs
that one action with the payload the owner app declared. It refuses anything that reaches the outside world
(`needs_tap`, below) whoever asks: for those the inbox shows **Open card**, which puts the owner card back in the
chat, and the tap happens there. So a copy of the inbox card can dismiss, discard and decline, never approve.

**What a stolen card file gives an attacker:** that card. A stolen job card can stop or steer that job and answer
its approval. A stolen takeover card (only if you enabled takeover) can drive the browser until hand-back. A stolen
inbox card can press the harmless buttons listed above. No card can start a run, read files outside its own app, or
change server config.

**Cards are hardened pages.** All content is escaped (`G.esc` covers `& < > " '`), events are delegated through
`data-*` attributes (no inline handlers anywhere, enforced by a test), and each card has a CSP meta tag:
`default-src 'none'`, `connect-src` only the hub. Inline script has to stay allowed because the host app injects its
own inline bridge into the page.

**Files and process.** Card files, card state, settings and config are written 0600 from the first byte. The service
runs as the owner of the Hermes home with `NoNewPrivileges`, `PrivateTmp`, `ProtectSystem=full` and friends. If your
Hermes home belongs to root the service has to be root as well (it needs Hermes' files); the installer says so. The
installer never drops that sandbox by itself: if the hardened unit does not start it stops and says why
(`--no-sandbox` is the opt-out you have to type).

**Never in a card:** turning takeover on, keys, ports, extra app folders. The settings store only accepts ids the
card's schema declares, and schema ids that look like security settings are dropped at load.

**Approvals need a tap.** `hub.needs_tap` decides, and `h_act` and the inbox proxy both obey it. An action needs the
card's own token (the admin key alone gets a 403) when the app lists it in `TAP_ONLY`:

| Card | Tap-only actions |
|---|---|
| Calls | `dial`, `takeover`, `answer`, `tell` (everything that reaches the line or the person on it) |
| Draft | `send` |
| Job, run and Hermes approval cards | `approval` with any choice except deny / reject |
| Deploys, Price watch, Hermes update | `approve`, `approve_buy`, `approve` |
| Server health | `approve`, `fix`, `trust_host` (pin an SSH host key) |
| Routines | `run`, `pause`, `resume` |
| Takeover | every control, including Hand back |
| Any card | `setup_confirm` (a sensitive setup value, below) |

A test fails if one of these leaves the list or is offered to the agent.

**What the tap rule is worth, plainly.** The agent's shell, the Hermes gateway and this service all run as the same
OS user. The rule stops the agent *as an agent*: through its tools, the plugin and the admin API it cannot dial,
send, buy, deploy, approve its own request, or confirm a setup change, and a prompt-injected agent that only has
those tools is held. It does **not** hold an agent that runs arbitrary shell commands as that user and decides to
attack the box it lives on: such a process can read `config.json` (the admin key and the card secret, from which
every card token follows), read any card file, read the vault the way Hermes itself does, or simply call Twilio
with the saved token. No file permission separates two processes of one user, and a card file has to be readable by
the gateway that renders it. Making it cheap was looked at and is not: the service would need its own OS user, and
then it could not read Hermes' vault, `state.db` or card previews. What is done instead: nothing secret is ever
shown to the model or written into a card or a log, the keys live in one 0600 file, and Hermes' own approval gate
for shell commands is the control that covers this path. If you run Hermes with shell approvals off (`yolo`), you
are trusting the model with everything this user can do, cards included.

**Sensitive setup needs a tap too.** Guided setup lets the agent save plain values (`card_setup set`). Values that
decide where a call, a token or a deploy goes are marked `confirm` in the app's `SETUP` (and anything whose id names
an address is treated the same): Calls `owner_number`, `agent_id`, `phone_number_id`, `hook_base`, `owner_name`;
Deploys `coolify_url`. For these the agent's save only stages a proposal (`data/setup_pending.json`). The Cards card
and that app's own cards show a **confirm face** with the old value next to the new one, and only `setup_confirm`
with a card's own token applies it. Base URLs of fixed services (`elevenlabs_url`, `twilio_url`, `github_api`) are
not settable at all outside `config.json`.

**Secrets.** Nothing in the plugin or the service reads Hermes' `.env`, `auth.json` or vault for a secret (catalog
rule 11). Every secret a card needs is declared in `plugin.yaml` (`config_schema`, type `secret`), entered by the user
in Hermes (`hermes plugins config live-cards`, or the Desktop's plugin settings), and read by the plugin with
`agent.secret_scope.get_secret`, which answers for the active agent. The plugin hands the ones the service needs to
it over loopback with the admin key (`POST /api/plugin/secrets`, again whenever they change or the service
restarted); the service keeps them in memory and answers with names only. `hub.get_secret(origin, token=...)` then
returns a token at the moment of use.

- *Bound to its provider.* Each token has a name (`TOKENS` in `hub.py`) and is only sent to its own provider's
  address (Twilio's to Twilio, the Coolify token to the Coolify address the user confirmed). Re-pointing a service
  URL needs the user's confirm tap (above) and still sends no other provider's token.
- *Rotation.* A changed value in Hermes is handed over on the next tool call or outbox poll and replaces the old one.
- *Short lease during a call.* The secret a live call polls with is held for up to two minutes at a time and dropped
  when the call ends.
- *Telegram* gets only the Mini App signature key (above), never the bot token.
- *Where Hermes can't answer.* Under a multiplexing gateway `get_secret` only answers inside a turn, so after a
  service restart a card may show Set up until the next tool call.
- *The owner's own file.* An owner can also put a token in the service's `config.json` `"secrets"` block by hand.

The vault card only *writes*: a login or payment card the user types goes into Hermes' vault through Hermes' own
`agent.vault_store.VaultStore.add_item`, run under Hermes' Python. That class is not on Hermes' public plugin API
list; there is no public "save to vault" route yet. Nothing reads a secret back out of the vault; the takeover card's
old "Fill from vault" is gone (Hermes' own `browser_vault` tool fills logins, with its own origin checks).

Tokens never appear in a card file, a poll, `data/`, or the log. What guided setup stores in `data/setup.json` is
plain values only; ids that look like a key, a password or a command are refused.

**Email triage is read-only by construction** (on by default; `"email": {"read_only": false}` turns it off, and the run then has full Hermes power and is only told to read). `/v1/runs` has no per-run toolset or tool allowlist, and Hermes'
approval gate does not cover mail, MCP or connector tools (it covers dangerous terminal commands, code execution,
file write guards, computer use, and MCP only on servers marked untrusted). So the hub starts the triage run under
a session id it chose (`lc-ro-<random>`), and the plugin's `pre_tool_call` hook, which Hermes calls for every tool
including MCP and connector tools, refuses everything in such a session that is not on the read-only list, by exact name
only: `RO_TOOLS` (`skills_list`, `skill_view`), plus the mail-reading tools the owner names in the plugin's
`read_only_tools` setting (or the older `"email": {"read_tools": [...]}` in the service's `config.json`). A tool the
plugin has never heard of is refused. The terminal, code execution, file tools, the browser, delegation,
memory, cron and every write-capable mail tool are refused. The run does not start unless the plugin is connected
and reports the guard, and it is stopped at once if Hermes did not put it under that session. Limits: the owner decides which
exact tools only read; a single "do anything" tool should never be listed, and a mailbox that is only reachable
through the terminal cannot be triaged. Email text is treated as data: clamped, typed, shown as text.

**The browser fence** covers every browser tool stock Hermes has (`browser_exec`, `browser_cdp`, `browser_vault`,
`browser_dialog`, `drive_preview`) and `computer_use`, by exact name, plus the exact names the owner adds in the
`takeover_fenced_tools` setting (a browser plugin's or an MCP browser server's tools). No prefix or pattern decides.
A test reads the Hermes source and fails when a new browser tool is not classified. It cannot stop an agent
that drives the browser from its shell; see the same-user paragraph above. The fence is advisory after 90 s without
contact with the hub (it fails open rather than freezing the agent if the service dies).

**Outbound fetches** made on the user's behalf (calendar feeds, shop pages) go through `netguard.py`: private,
loopback, link-local and cloud-metadata addresses are refused, redirects are followed by hand and re-checked at
every hop, and the connection is pinned to the address that was checked (no DNS-rebinding window).

**SSH hosts are pinned.** Server health uses its own `known_hosts`; a host is contacted only after the user taps
Trust on its fingerprint, and a changed key is shown, never accepted.

**The one unauthenticated route besides `/health`: `POST /hook/<app>/…`.** It exists so an outside service can call
back (the Calls card uses it for mid-call questions when the owner publishes that path). The hub applies no
credential to it; the app must check a per-call HMAC token itself, and it is unreachable unless the owner publishes
it. The token is only handed to the voice provider when `hook_base` is set, and the route answers 404 otherwise.
Nothing else is ever published beyond the tailnet.

## Why a separate service at all (and what would remove it)

This project is a working proof for one missing piece in Hermes: an **authenticated bridge from a preview page to
the plugin that posted it**. A `::preview` card is a sandboxed page with an opaque origin; it cannot call into
Hermes, so today it needs an HTTP endpoint it can reach from the phone, which is the only reason for the `cardhub`
service, `tailscale serve`, per-card HMAC tokens and the CORS and CSP plumbing. If Hermes core added (1) a host
bridge for previews, for example `window.hermes.call(action, body)` and a `window.hermes.subscribe(fn)` event
stream, delivered over the app's existing authenticated connection, (2) a plugin-side handler for those calls
(`ctx.register_card_handler`) that receives the card's id, the session, and proof that the call came from a user
gesture in that card, and (3) plugin-owned card state with a push channel to open copies, then everything here
could run inside the plugin: no listening port, no Tailscale, no tokens in files, and "only a tap can do this" would
be something Hermes guarantees rather than something a token approximates. The card apps, the approval stages and
the shared runtime would carry over unchanged; only the transport would be replaced.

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
  missing. The agent reads that card's section of the skill's `references/setup.md`, walks the user through it one
  step at a time, saves plain values with `card_setup`, and has the user enter anything secret in Hermes' plugin
  settings.
- **Optional parts degrade per section.** An optional requirement names a section; the runtime replaces that
  `data-sec` block with a one-line hint and the rest of the card keeps working.
- **A card whose app was switched off** says so and points at the Cards card.
- **Hidden until set up.** A core app can declare `HIDE_UNTIL_READY` (Calls does). Until its requirements pass it
  has no row, no "needs setup" badge and no count in the store: just one quiet line (`STORE_LINE`) with a **Set up**
  button that opens its checklist. Its tool makes no card, so it never appears in the chat as a nag. The moment the
  requirements pass it becomes an ordinary core row, with no switch to flip.

## Calls

A call card has three faces: approval (number, the fixed AI disclosure in a box of its own, the opening line Hermes
suggested in a separate editable field, an editable brief, Dial and Cancel), live (status, transcript, question,
"tell the agent", Take over, Hang up) and summary. Dial, Take over, answering and "tell the agent" are tap-only.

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
  the cursor kept in `data/fold.json`; the first run starts near the end and never scans the table). A posting of a
  card is found in two shapes: an assistant message whose text contains the card's file path, and a card the plugin
  posted with `ctx.post_card`, which Hermes stores as a `role = user` row with `display_kind = 'plugin_card'` and the
  path in `display_metadata` (`$.plugin_card.directive.attrs.file`). Every later message the user really typed in
  the same session adds one to the count (rows with a `display_kind` are notes and cards, not the user).
- **Per posting.** Each time a one-per-install card is opened for the chat it gets a new post id and a file of its
  own (`<id>.<post>.html`); the id is baked into the file and sent with every poll. Only the newest posting is live:
  a poll from an older one is answered `retired`, and the older file is rewritten to start folded, so a superseded
  copy that the app re-mounts makes no request at all. Reopening Today no longer wakes every Today above it.
- **Poll.** `GET /k/<id>` carries `retired` and `msgs_after`. A card is retired after "Fold away after" messages
  (Live group in the cog: 3 / 5 / 10 / never, default 5), or after 1 message once it is finished (done, sent, saved,
  cancelled, failed, expired and so on). A card that was only pushed, never posted in a tracked chat, has no count
  (`msgs_after: null`) and only the governor applies. A copy's first poll is a *peek*: if it is retired the hub
  answers from memory without running the card's app, and the copy folds before it renders. The first poll is also
  delayed by a random 30 to 450 ms, so thirty cards mounting together do not hit the hub in the same instant. A
  batched "which of these are retired" call is not possible from the cards themselves: each one is a sandboxed page
  with an opaque origin and cannot see its siblings; the baked flag and the peek are what that leaves.
- **Client.** A retired card folds to its header: grey dot, "tap to open", no timers, no requests, animations and
  frame loops paused. Tapping the header (or the cog) unfolds it and it polls again; it folds again at the governor's
  idle stop if it is still retired.
- **Idle floors back off.** A card with something open keeps a slow look after the governor's stop. For work in
  progress (a running job, a live call) it backs off to four times the floor. For something waiting on the user (an
  un-dialled call, an unused vault form, a pending approval) it doubles every five minutes up to sixteen times, and
  stops altogether once the chat has moved on by one message. A touch always wakes the card at once.

## Not blocking the event loop

Card metadata, event logs, settings, toggles, setup values and templates are held in memory; disk is the durable
copy. Reads happen once, off the loop, at startup. Every write made on the loop (`save_meta`, `emit`, `setup_save`,
settings, a card file) is handed to one writer thread, so writes stay in order and no request waits on a slow disk;
each HTTP response waits for that queue to drain, so "200" still means "it is on disk". The library scan,
spreadsheet parsing and all SQLite reads run in worker threads; calendar, weather and the library index are
stale-while-revalidate. Three tests guard this: a blocking call inside a coroutine fails one; a file write anywhere
in the hub or an app that is not behind `hub._io` / `hub.off_loop` fails another (static, over the syntax tree); and
a third runs the store with the loop thread forbidden from opening files for writing.

## Running under `plugins.isolation: host`

With `plugins.isolation: host` Hermes runs non-bundled plugins in a separate host process. `ctx.post_card` and
`ctx.register_approval_transport` do not exist there (they raise `PluginHostUnsupported`). The plugin detects that
mode (`HERMES_PLUGIN_HOST_PROCESS=1`), skips both, and tells the hub: cards the hub sends outside a turn then
arrive as phone pushes, and the `live-cards` approval transport is not available (Hermes approvals stay in the chat
that asked). Tools, the browser fence and the read-only guard work the same. Use `plugins.isolation: in_process`
if you want posted cards and the approval transport.

## Phone pushes

`hermes send -t push` works when the official `hermes-mobile-app-connector` plugin is installed (the default on
Hermes 0.23.6 and newer) and a phone is paired. The hub probes its targets at startup, and every ten minutes while
none works (`hermes send --list <platform>`), tries them in order (`config.json` `"push_target"`: a name or a list, default
`["push"]`), and never fails silently: when no target works every card that pushes shows "Push unavailable" with the
reason, `/health` reports it to the admin, and the installer prints the same line.
