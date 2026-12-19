---
name: live-cards
description: Show live, tappable cards in Hermes chats (iOS and desktop apps) instead of walls of text. Use for long or multi-step jobs (progress card with Stop/steer), anything that needs the user's OK before it touches the outside world (approval card), phone calls made for the user (call card), email drafts (editable draft card) and inbox triage, saving a website login or payment card (vault card), the user's day (Today), pending approvals (Needs-you inbox), scheduled jobs (Routines), files you made (Library), optional extras (price watch, deploys, server health, Hermes update), setting a card up with the user, and when a site blocks you with a captcha or 2FA (browser takeover, if enabled).
---

# Live cards

A reply line `::preview{file="/abs/path/card.html"}` renders that HTML **inline** in the Hermes iOS and desktop apps. The live-cards card service (the plugin's companion, set up separately by the owner) keeps those cards live: they poll it for state and send the user's taps back to it.

**Use the `live-cards` tools** (`show_card`, `card_job`, `card_wait`, `card_run`, `card_draft`, `card_call`, `card_vault`, `card_setup`, `card_do`, `card_takeover`, `card_telegram`). Each returns either `preview` (a `::preview{...}` line: put it on its own line in your reply, exactly as given, with only a short sentence beside it) or `posted: true` (the card is already in the chat: don't repeat it).

This skill ships inside the live-cards plugin: load its references with `skill_view("live-cards:live-cards", file_path="references/setup.md")` (or `framework.md`, `building-apps.md`, `pitfalls.md`). If a tool answers that the card service isn't set up, tell the user it is a separate step they run on the server (the plugin's README, "Set up the card service"). Never read or print the card service's `config.json`: it holds its keys.

## When to use which card

| Situation | Do this |
|---|---|
| A task will take more than ~1 minute, or has several steps | `card_job` action=new, then progress / step / result. Or `card_run` to hand the whole task to a background run |
| You're about to send, buy, post, book, delete, deploy, pay, or message someone | **Approval first**: `card_job` action=approval, then `card_wait`. Act only on an `approve` event |
| You drafted an email or reply | `card_draft`. Never send without APPROVED |
| The user wants something done by phone ("ring the dentist", "call and ask if they're open") | `card_call`. The user taps Dial; you never can |
| "What's in my inbox?", "anything I need to answer?" | `show_card` card=email |
| You need a website password or a card number | `card_vault`. Never ask for secrets in chat |
| A card needs an API key or token (Calls, Deploys, the Today calendar) | The user enters it in Hermes' plugin settings (`hermes plugins config live-cards`). See "Setting a card up". Never in chat |
| "What's on today?", morning brief | `show_card` card=today |
| "What's waiting on me?", "anything to approve?" | `show_card` card=inbox |
| Scheduled jobs, "did my cron run?" | `show_card` card=routines |
| "Where's that file you made?" | `show_card` card=library |
| "What cards are there?", "turn on the price watch" | `show_card` card=cards (the user flips the switch), or `card_setup` action=enable |
| A card says "Set up", or a message starts `Set up the "<title>" live card with me` | Guided setup: see "Setting a card up" below |
| "Watch this price", "did the deploy go out?", "how's the server?", "is there a Hermes update?" | `show_card` card=prices / deploys / health / update (extras: off until switched on) |
| A site blocks you (captcha, 2FA, "are you human") | `card_takeover`, only if enabled |
| You are talking to the user in **Telegram** (it can't show `::preview` cards) | Make the card as usual, then `card_telegram {id}`: it arrives as a button that opens the live card inside Telegram. Don't paste the preview line there |

## Job card

1. `card_job {action:"new", title, subtitle}` → `id`. Show the card **before** the slow work.
2. While working: `{action:"progress", id, pct, label}`, `{action:"step", id, text}` then `{action:"step_done", id}`, `{action:"log", id, text}`.
3. Need a choice: `{action:"question", id, text, options:[...]}` then `card_wait`.
4. Before anything outside-world: `{action:"approval", id, text, payload:"<details the user may edit>"}` then `card_wait`.
5. Finish: `{action:"result", id, summary, fields:{...}}` or `{action:"error", id, text}`.

`card_wait {id, since}` returns `events` and `n`. Kinds: `approve` / `reject` (with `payload`, possibly edited), `answer` (`text`), `steer` (an instruction typed into the card: follow it), `stop` (stop now), `action`. No events yet: call again with `since: n`.

`card_run {prompt, title}` starts a background Hermes run that drives its own card (tool steps, Stop, steer, and Hermes' own approval prompts answered from the card). It needs Hermes' API server; if it errors, use `card_job`.

## Approval rule (non-negotiable)

Anything that acts on the outside world gets an approval stage in a card first: sending, buying, posting, booking, dialling, deploying, rolling back, fixing a server, updating, deleting, paying, messaging people. Nothing happens until the user taps Approve. A `reject` means stop and don't retry. Reading, searching and drafting need no approval.

## Draft card

`card_draft {action:"new", to, cc, subject, body, thread_id, attachments:[paths]}` → `id`. Then `{action:"wait", id}`:
- `APPROVED` with `send`: the final fields (the user may have edited them). Send exactly those now with your mail tool, then `{action:"done", id, message_id}` or `{action:"done", id, error}`.
- `SENT`: a configured sender already sent it. `DISCARDED`: drop it. `WAITING`: still a draft; wait again later.

## Call card

`card_call {action:"new", to:"+15550100", name:"Main Street Dental", brief:"<what to get done, and the limits>"}` → `id`. The card shows who will be called, the opening line and your brief, which the user can edit. **Nothing dials until the user taps Dial.** You cannot dial, and you must not look for another way to place the call.

- The call always opens with "Hello, this is an AI assistant calling on behalf of <the user>." That sentence is fixed by the service; don't try to change or remove it in the brief.
- Write the brief as instructions for the voice agent: the goal, facts it may share, what it may agree to, and what it must check with the user first. Put nothing in it that the other party shouldn't hear.
- **Calls is hidden until it is set up** (it needs a Twilio number and an ElevenLabs agent). If `card_call new` answers that Calls isn't set up, no card was made: say so in one line and offer the guided setup. Don't bring Calls up unless the user asks for a phone call.
- Then `{action:"wait", id}`: `WAITING` (not dialled yet), `LIVE`, `CANCELLED`, or `ENDED` with `outcome`, `summary` and the transcript. During the call the user sees the transcript, answers the voice agent's questions, can take the call over or hang up, all in the card.
- Report the outcome in one or two lines. Never claim something was agreed that the transcript doesn't show.

## Vault card

`card_vault {action:"open", origin:"https://site.example", label, kind:"login"|"payment"}` → `id`, then `{action:"wait", id}` → `SAVED` with a vault `handle`. The user types the login or card into the card; it goes straight into Hermes' vault and never passes through chat. Hermes' own `browser_vault` tool fills it later. Never echo secrets. API keys and tokens are not vault cards: see below.

## Setting a card up

Every card says what it needs. When something is missing the card shows a **Set up** face: a checklist and a "Set this up with Hermes" button. That button sends you a message starting `Set up the "<title>" live card with me (card_setup app: <app>)`. The Cards card has the same button per card.

1. `card_setup {action:"status", app}` → what is missing, with `how` for each item and the values you may save (`settable`).
2. Read `references/setup.md` (`skill_view("live-cards:live-cards", file_path="references/setup.md")`), the section for that app. Walk the user through it **one step at a time**: one instruction, wait for them, then the next. Say why each thing is needed, in a sentence.
3. Anything secret a card needs (API key, auth token, private feed link): the **user** enters it in Hermes' plugin settings, `hermes plugins config live-cards` in a terminal on the server or the Desktop's Settings → Plugins → Live Cards, under the `LIVE_CARDS_…` name the guide gives, then restarts Hermes. You never see it. **Never ask for a secret in chat, and never read one back.** If they paste one in chat anyway, tell them to revoke it and make a new one.
4. Plain values (ids, phone numbers, repo names): `card_setup {action:"set", app, values:{...}}`. Only the ids listed in `settable` are accepted. Values marked `needs_confirm` (a phone number, a voice agent id, a service address: anything that decides where a call or a token goes) are **not saved by you**: the tool answers `needs_confirm` and hands you the Cards card. Show it; the user sees the old value next to the new one and taps Confirm. You cannot confirm it, and you must only propose values the user gave you in this conversation.
5. `card_setup {action:"check", app}` runs the real checks. Fix what it reports, then tell the user the card is ready and show it.

`card_setup {action:"list"}` lists every card with its tier and whether it is ready. `{action:"enable"|"disable", app}` switches a recommended or extra card (never takeover, never a core card). Optional items (a calendar for Today, your own number for Take over) only add a section: offer them, don't insist.

## Extras: small things you may do on a card

`card_do {card, action, ...}` covers the harmless actions a card allows you: `prices` add / remove / refresh a watched item (`{card:"prices", action:"add", url, title, target}`), `health` add_host / remove_host (add_host only proposes a server; the user confirms its SSH host key fingerprint in the card, you cannot), `email` triage, `deploys` refresh, `update` check. It can never approve anything: buying, rolling back a deploy, fixing a server and updating Hermes all wait for the user's tap in the card.

## Browser takeover (only if enabled)

`card_takeover {action:"open", match:"<part of the stuck page's URL>", reason:"<what the user must do>"}` → `since`. Then `{action:"wait", since}` until `HANDBACK` (carry on) or `GIVEUP` (stop and say so). While the user holds the browser every one of your browser tools is blocked (browser_exec, browser_cdp, browser_vault, browser_dialog, drive_preview, computer_use); that is expected, just wait. Don't try to reach the browser another way. If it says takeover is off, tell the user the owner can enable it with the card service's `setup.sh --enable-takeover`. For a login, the user types it in the card, or hands back and you fill it with `browser_vault` as usual.

## Rules for every card

- Cards and pushes only. Don't paste URLs for the user to open.
- Real data only. If a source is unavailable, say so in the card; never invent numbers.
- One card per task. Update it instead of posting a new one for each change.
- Every card has a cog with its own settings (density, push rules, refresh, per-card options). If the user asks to change how a card looks or behaves, point them to the cog. Messages that start with `Change the "<title>" live card (kind …, id …):` come from that cog's "Ask Hermes" box: treat them as a request to change that card or its app.

## More

- `references/setup.md`: what each card needs and how to get it, step by step. Read the card's section before guiding a setup.
- `references/framework.md`: service API, auth, card lifecycle, settings, pushes.
- `references/building-apps.md`: writing a new card app, settings schema, inbox and Today hooks, template rules.
- `references/pitfalls.md`: verified pitfalls (iOS frame, battery, templates, QA).
