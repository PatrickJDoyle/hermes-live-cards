# Hermes Live Cards

**Live, tappable cards inside your Hermes chats.** Your agent calls a tool, and the Hermes iOS or desktop app shows
a native-feeling card that keeps updating after the agent's turn ends: progress you can stop or steer, drafts you
edit and send, approvals you tap, your agent's browser when it hits a captcha.

No app changes and no Hermes patches. It uses the app's own `::preview{file=...}` hook, a small Hermes plugin, and
one small service on your Hermes box that your phone reaches only over your private Tailscale network.

## What you get

**Core** (always on)

- **Job cards**: live steps and progress for long tasks, with Stop, "tell the agent" steering, and inline approvals and answers. Hermes' own approval and clarify prompts (stock `approvals.mode: smart`) are answered from the card.
- **Needs-you inbox**: everything waiting on you, from every card, in one swipeable stack. Optionally every Hermes approval too (see "Hermes-wide approvals").
- **Vault card**: type a password, token or payment card into a one-shot card; it goes straight into the Hermes vault, never through the chat.
- **Calls**: Hermes makes a phone call for you. You see who it will call, the opening line and an editable brief; nothing dials until you tap Dial. Then a live transcript, questions you answer with a tap, "tell the agent", Take over, Hang up, and a summary at the end. The call always opens by saying it is an AI assistant calling on your behalf. Uses Twilio and ElevenLabs Conversational AI behind a small adapter, so another voice provider can be added.
- **Cards**: the card store. Every card with what it does, what it still needs, and a switch.
- **Browser takeover** (off until you opt in on the server): see and drive your agent's real browser from your phone to solve a captcha or 2FA, fill a login from the vault without typing it, then hand back. The agent's own browser tools are paused while you hold control.

**Recommended** (on at install)

- **Today**: what's waiting on you, your calendar (optional), weather, plus sections any card app can add.
- **Routines**: your Hermes scheduled jobs with ok/failed history, Run now and Pause, and a push when one fails.
- **Library**: search and preview the files your agent made (Markdown, PDF, CSV, Excel, images, HTML).
- **Draft card**: every email or reply as an editable draft (To, Cc, Subject, body, attachments). Send *is* the approval.
- **Email triage**: your unread mail sorted into "needs a reply", "to read", "FYI" and "junk" by your own Hermes, with a draft reply one tap away. It only reads; replies go through a Draft card.

**Extras** (off until you switch them on in the Cards card)

- **Price watch**: watch items, get a push when a price drops, and buy with an approval.
- **Deploys**: watch deploys (Coolify and GitHub Actions to start with), get a push when one fails, roll back with an approval.
- **Server health**: disk, memory and services for this machine and any SSH hosts you add, with fix buttons behind an approval.
- **Hermes update**: check for an update, approve it, run it, and roll back if needed.
- **Claude usage**: your Claude plan usage and when the limits reset.

**On every card**

- **Approval before the outside world**: before your agent sends, buys, posts, books, dials, deploys or deletes anything, you get a card. Nothing happens until you tap, and the agent cannot tap for you.
- **"Set up" instead of an error**: a card that still needs something (an account, a connection, a key) shows a short checklist with a tick or cross per item and why it is needed, plus a **Set this up with Hermes** button. Your agent then walks you through it in the chat, step by step. Secrets you type during setup go into a vault card, never the chat. Optional parts degrade on their own: Today without a calendar just shows a "connect calendar" hint in that section.
- **A header and settings on every card**: a live dot, "updated 5s ago", and a cog that flips the card over to its settings: density, accent colour, which sections show, push rules, mute, refresh rate, per-card options, and "Ask Hermes to change this card…".
- **A battery governor**: a card polls at full speed only while you use it, then slows, then stops. Thirty old cards in a chat cost nothing.
- **Fold away**: once you've sent a few more messages (5 by default, 1 for a finished card), a card folds to its header and makes no requests at all. Tap it to open it again.
- **Build your own**: one Python file plus one HTML template per card. See [`examples/hello`](examples/hello).

## Requirements

- **Hermes** on a Linux server with systemd, and the **Hermes iOS app or desktop app** (the cards render there).
- **Tailscale** on that server and on the phone or computer you chat from, with MagicDNS and HTTPS certificates enabled.
- Python 3.9+ on the server (the installer adds `aiohttp` if it's missing).
- Optional: Hermes' API server (`API_SERVER_KEY`) for background-run job cards, Email triage and for Routines over HTTP;
  the Hermes vault for vault cards and for the API tokens other cards use; the Hermes mobile connector for phone
  pushes (`hermes send -t push`).
- Per card, only if you use it: a Twilio number and an ElevenLabs agent (Calls), a mail connection in your Hermes
  (Email triage), a calendar feed (Today), a Coolify or GitHub token (Deploys). The installer tells you which cards
  are ready and what the others need; each card's Set up face walks you through the rest.

## Install

Paste the prompt in [`INSTALL_PROMPT.md`](INSTALL_PROMPT.md) into a chat with your own Hermes. It clones this repo,
runs the installer, and posts a demo card to prove it works.

Or by hand, on the Hermes server, from a clone of this repository:

```bash
./install.sh                    # add --enable-takeover to opt in to browser takeover
hermes plugins enable live-cards   # if the installer couldn't do it for you; then restart Hermes
```

The installer is idempotent: re-run it to upgrade. It keeps your keys, ports and config. Remove everything with
`~/.hermes/cardhub/uninstall.sh`.

At the end it prints, per card, **ready** or **needs setup** with the reason, for example:

```
==> Cards
  core         Calls               needs setup
                                     - Twilio account: Places the call, and lets you hang up or take it over.
  core         Needs you           ready
  recommended  Today               ready
                                     - optional, Calendar: Shows today's events here.
  extra        Price watch         off (switch it on in the Cards card)
```

It installs three things:

| | Where | What it is |
|---|---|---|
| **cardhub** | `<HERMES_HOME>/cardhub`, systemd unit `hermes-cardhub` | the service cards talk to (127.0.0.1 only, published on your tailnet by `tailscale serve`) |
| **plugin** | `<HERMES_HOME>/plugins/live-cards` | native tools for the agent (`show_card`, `card_job`, `card_draft`, …), the browser fence, the approval transport |
| **skill** | `<HERMES_HOME>/skills/live-cards` | tells the agent when to use which card |

## Security model

- **Tailnet only.** The service listens on `127.0.0.1` and is published only through `tailscale serve`. Nothing is exposed to the internet.
- **Every card has its own token.** A card file contains one credential: an HMAC of that card's id. It opens that card's state and buttons and nothing else. It cannot start agent runs, create cards, read another card, read files, or reload code. Someone who extracts the token from one card gets that one card.
- **The admin key never leaves the box.** Starting runs, creating cards and reloading apps need a separate admin key that only local scripts and the plugin read from `config.json` (mode 0600). It is never written into a card, never shown to the model, and is refused on any request that came through the tailnet proxy.
- **Everything is authenticated.** Every route except `GET /health` checks a token with a constant-time compare, reads included.
- **Cards can't be turned against you.** Card content is escaped, buttons are bound with `data-*` attributes (no inline handlers), and each card carries a Content-Security-Policy that only lets it talk to your hub.
- **Private files.** Card files, card state and config are mode 0600. The service runs as the user who owns your Hermes home, not as root (unless your Hermes itself runs as root), with systemd sandboxing.
- **Approval before the outside world.** Anything that sends, buys, posts, dials, deploys, fixes or deletes waits for your tap. Rejecting means nothing happens. Those approvals need the card's own token, so the agent (which holds the admin key) cannot approve its own request.
- **Secrets never touch the chat.** Vault cards send what you type straight to the Hermes vault with a single-use form token. API tokens that cards use (Twilio, ElevenLabs, GitHub, …) are saved the same way and read from the vault only at the moment of use, and only ever sent to the site they were saved for. "Fill from vault" in a takeover shows you labels only; the password goes from the vault to the page on the server, and only on the exact site it was saved for.
- **Calls say what they are.** Every call opens with "this is an AI assistant calling on behalf of …". The service adds that itself and refuses to dial if the voice agent would not let it.
- **Switching cards on is safe to do from a card** because every outside-world action a card can take has its own approval stage. **Takeover is the exception:** it is off by default and can only be turned on on the server (`./install.sh --enable-takeover`), never from a card or the card store. No security setting appears in a card's cog.

Details and the threat model: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## Hermes-wide approvals (optional)

The plugin registers an approval transport called `live-cards`. If you select it in Hermes' config, every approval
Hermes asks for, in any session, arrives as a card, an inbox item and a phone push, and your tap answers it:

```yaml
security:
  approval:
    transport: live-cards
```

This is your choice and the installer never sets it. If the card service is down, Hermes denies (its default) rather
than running the command.

## How it works

Read [`docs/STORY.md`](docs/STORY.md) for the idea, [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the design
(security, the plugin split, settings, the battery governor), [`skill/`](skill/) for how your agent uses the cards,
and [`skill/references/building-apps.md`](skill/references/building-apps.md) to write your own.

## Tests

```bash
python3 -m unittest discover -s tests -v     # service, protocol, plugin, security (needs aiohttp)
tests/clean_machine_test.sh                  # full install / re-install / uninstall in a throwaway Docker container
```

The browser tests (battery governor, XSS, layout, settings, the Set up faces, the card store, the Calls card) run
when Node, `playwright-core` and a Chromium are available; see [`tests/README.md`](tests/README.md). Nothing in the
tests places a call, sends an email or reaches a real account: Twilio, ElevenLabs, the mail run, deploy providers and
shops are all stubs on 127.0.0.1.

## Layout

```
cardhub/     the service (hub.py), card apps, voice adapters, templates, card.py
plugin/      the Hermes plugin (plugin.yaml + __init__.py)
skill/       the Hermes skill the installer adds (SKILL.md + references/)
examples/    hello: a complete card app in two files, not installed
tests/       unit + browser tests (with per-card fixtures), the clean-machine Docker test, the post-install checker
docs/        STORY.md, ARCHITECTURE.md
install.sh   uninstall.sh   INSTALL_PROMPT.md
```
