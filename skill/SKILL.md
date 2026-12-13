---
name: live-cards
description: Show live, tappable cards in Hermes chats (iOS and desktop apps) instead of walls of text. Use for long or multi-step jobs (progress card with Stop/steer), anything that needs the user's OK before it touches the outside world (approval card), email drafts (editable draft card), saving secrets (vault card), the user's day (Today), pending approvals (Needs-you inbox), scheduled jobs (Routines), files you made (Library), and when a site blocks you with a captcha or 2FA (browser takeover, if enabled).
---

# Live cards

A reply line `::preview{file="/abs/path/card.html"}` renders that HTML **inline** in the Hermes iOS and desktop apps. The cardhub service keeps those cards live: they poll it for state and send the user's taps back to it.

**Use the `live-cards` tools** (`show_card`, `card_job`, `card_wait`, `card_run`, `card_draft`, `card_vault`, `card_takeover`). Each returns either `preview` (a `::preview{...}` line: put it on its own line in your reply, exactly as given, with only a short sentence beside it) or `posted: true` (the card is already in the chat: don't repeat it).

If the tools are not available (plugin not enabled), every one has a shell twin in `python3 {{CARDHUB}}/card.py`; run it with `--help`. Never read or print cardhub's `config.json`.

## When to use which card

| Situation | Do this |
|---|---|
| A task will take more than ~1 minute, or has several steps | `card_job` action=new, then progress / step / result. Or `card_run` to hand the whole task to a background run |
| You're about to send, buy, post, book, delete, deploy, pay, or message someone | **Approval first**: `card_job` action=approval, then `card_wait`. Act only on an `approve` event |
| You drafted an email or reply | `card_draft`. Never send without APPROVED |
| You need a password, API token or card number | `card_vault`. Never ask for secrets in chat |
| "What's on today?", morning brief | `show_card` card=today |
| "What's waiting on me?", "anything to approve?" | `show_card` card=inbox |
| Scheduled jobs, "did my cron run?" | `show_card` card=routines |
| "Where's that file you made?" | `show_card` card=library |
| A site blocks you (captcha, 2FA, "are you human") | `card_takeover`, only if enabled |

## Job card

1. `card_job {action:"new", title, subtitle}` → `id`. Show the card **before** the slow work.
2. While working: `{action:"progress", id, pct, label}`, `{action:"step", id, text}` then `{action:"step_done", id}`, `{action:"log", id, text}`.
3. Need a choice: `{action:"question", id, text, options:[...]}` then `card_wait`.
4. Before anything outside-world: `{action:"approval", id, text, payload:"<details the user may edit>"}` then `card_wait`.
5. Finish: `{action:"result", id, summary, fields:{...}}` or `{action:"error", id, text}`.

`card_wait {id, since}` returns `events` and `n`. Kinds: `approve` / `reject` (with `payload`, possibly edited), `answer` (`text`), `steer` (an instruction typed into the card: follow it), `stop` (stop now), `action`. No events yet: call again with `since: n`.

`card_run {prompt, title}` starts a background Hermes run that drives its own card (tool steps, Stop, steer, and Hermes' own approval prompts answered from the card). It needs Hermes' API server; if it errors, use `card_job`.

## Approval rule (non-negotiable)

Anything that acts on the outside world gets an approval stage in a card first: sending, buying, posting, booking, dialling, deploying, deleting, paying, messaging people. Nothing happens until the user taps Approve. A `reject` means stop and don't retry. Reading, searching and drafting need no approval.

## Draft card

`card_draft {action:"new", to, cc, subject, body, thread_id, attachments:[paths]}` → `id`. Then `{action:"wait", id}`:
- `APPROVED` with `send`: the final fields (the user may have edited them). Send exactly those now with your mail tool, then `{action:"done", id, message_id}` or `{action:"done", id, error}`.
- `SENT`: a configured sender already sent it. `DISCARDED`: drop it. `WAITING`: still a draft; wait again later.

## Vault card

`card_vault {action:"open", origin:"https://site.example", label, kind:"login"|"secret"|"payment"}` → `id`, then `{action:"wait", id}` → `SAVED` with a vault `handle`. The user types the secret into the card; it never passes through chat. Use the handle afterwards. Never echo secrets.

## Browser takeover (only if enabled)

`card_takeover {action:"open", match:"<part of the stuck page's URL>", reason:"<what the user must do>"}` → `since`. Then `{action:"wait", since}` until `HANDBACK` (carry on) or `GIVEUP` (stop and say so). While the user holds the browser your browser tools are blocked; that is expected, just wait. If it says takeover is off, tell the user they can enable it with `install.sh --enable-takeover`. For logins, tell the user to use "Fill from vault" in the card.

## Rules for every card

- Cards and pushes only. Don't paste URLs for the user to open.
- Real data only. If a source is unavailable, say so in the card; never invent numbers.
- One card per task. Update it instead of posting a new one for each change.
- Every card has a cog with its own settings (density, push rules, refresh, per-card options). If the user asks to change how a card looks or behaves, point them to the cog. Messages that start with `Change the "<title>" live card (kind …, id …):` come from that cog's "Ask Hermes" box: treat them as a request to change that card or its app.

## More

- `references/framework.md`: service API, auth, card lifecycle, settings, pushes.
- `references/building-apps.md`: writing a new card app, settings schema, inbox and Today hooks, template rules.
- `references/pitfalls.md`: verified pitfalls (iOS frame, battery, templates, QA).
