# Hermes Live Cards

**Live, tappable cards inside your Hermes chats.** Your agent calls a tool, and the Hermes iOS or desktop app shows
a native-feeling card that keeps updating after the agent's turn ends: progress you can stop or steer, drafts you
edit and send, approvals you tap, your agent's browser when it hits a captcha.

No app changes and no Hermes patches. It uses the app's own `::preview{file=...}` hook, a Hermes plugin from the
Hermes plugin catalog, and one small companion service on your Hermes box that the card reaches over your private
Tailscale network, or over any HTTPS address you already run (`--public-url`).

<p>
  <img src="docs/img/job.jpg" width="19%" alt="A live job card: steps ticking off, Tell box to steer it, Stop">
  <img src="docs/img/calls.jpg" width="19%" alt="The Calls card mid-call: live transcript, Tell the agent, Take over, Hang up">
  <img src="docs/img/vault.jpg" width="19%" alt="Vault card: a password typed into the card goes straight to the Hermes vault">
  <img src="docs/img/cards.jpg" width="19%" alt="The Cards card: core cards always on, others switched on and off">
  <img src="docs/img/settings.jpg" width="19%" alt="A card flipped to its settings">
</p>

## What you get

**Core** (always on)

- **Job cards**: live steps and progress for long tasks, with Stop, "tell the agent" steering, and inline approvals and answers. Hermes' own approval and clarify prompts (stock `approvals.mode: smart`) are answered from the card.
- **Needs-you inbox**: everything waiting on you, from every card, in one swipeable stack. You can decline, discard or cancel from it; anything that reaches the outside world (send, dial, buy, deploy, approve) is one tap on **Open card** away, in the card that owns it. Optionally every Hermes approval too (see "Hermes-wide approvals").
- **Vault card**: type a website password or payment card into a one-shot card; it goes straight into the Hermes vault, never through the chat.
- **Calls**: Hermes makes a phone call for you. You see who it will call, the fixed AI disclosure, an opening line you can edit and an editable brief; nothing dials until you tap Dial. Then a live transcript, questions you answer with a tap, "tell the agent", Take over, Hang up, and a summary at the end. The call always opens by saying it is an AI assistant calling on your behalf. Uses Twilio and ElevenLabs Conversational AI behind a small adapter, so another voice provider can be added. Calls needs accounts most people don't have, so it stays out of the way until you set it up: the Cards card shows one line, "Calls: phone calls on your behalf (needs Twilio + ElevenLabs)", with a Set up button, and it appears by itself once those are connected. **Try it without a phone account:** set `"calls": {"provider": "demo"}` in `<HERMES_HOME>/cardhub/config.json` and restart the service. Demo mode is the real Calls card with a scripted restaurant booking on the other end: nothing is dialled.
- **Cards**: the card store. Every card with what it does, what it still needs, and a switch.
- **Browser takeover** (off until you opt in on the server): see and drive your agent's real browser from your phone to solve a captcha or 2FA, then hand back. Every one of the agent's browser tools is blocked while you hold control.

**Recommended** (on at install)

- **Today**: what's waiting on you, your calendar (optional), weather, plus sections any card app can add.
- **Routines**: your Hermes scheduled jobs with ok/failed history, Run now and Pause, and a push when one fails.
- **Library**: search and preview the files your agent made (Markdown, PDF, CSV, Excel, images, HTML).
- **Draft card**: every email or reply as an editable draft (To, Cc, Subject, body, attachments). Send *is* the approval.
- **Email triage**: your unread mail sorted into "needs a reply", "to read", "FYI" and "junk" by your own Hermes, with a draft reply one tap away. It uses your Hermes at full power with whatever mail connection you have (Gmail, Outlook, ...); its instructions say read only, and replies go through a Draft card. Optional lockdown: `"email": {"read_only": true}` in the service's config.json makes the plugin refuse, for that run, every tool not on its read-only list (exact names you set in the plugin's `read_only_tools` setting).

**Extras** (off until you switch them on in the Cards card)

- **Price watch**: watch items, get a push when a price drops, and buy with an approval.
- **Deploys**: watch deploys (Coolify and GitHub Actions to start with), get a push when one fails, roll back with an approval.
- **Server health**: disk, memory and services for this machine and any SSH hosts you add, with fix buttons behind an approval.
- **Hermes update**: check for an update, approve it, run it, and roll back if needed.

**On every card**

- **Approval before the outside world**: before your agent sends, buys, posts, books, dials, deploys or deletes anything, you get a card. Nothing happens until you tap, and the agent's tools cannot tap for you (see "Security model" for exactly what that covers).
- **"Set up" instead of an error**: a card that still needs something (an account, a connection, a key) shows a short checklist with a tick or cross per item and why it is needed, plus a **Set this up with Hermes** button. Your agent then walks you through it in the chat, step by step. Keys and tokens you enter yourself in Hermes' plugin settings (`hermes plugins config live-cards`), never the chat. Optional parts degrade on their own: Today without a calendar just shows a "connect calendar" hint in that section.
- **A header and settings on every card**: a live dot, "updated 5s ago", and a cog that flips the card over to its settings: density, accent colour, which sections show, push rules, mute, refresh rate, per-card options, and "Ask Hermes to change this card…".
- **A battery governor**: a card polls at full speed only while you use it, then slows, then stops. Thirty old cards in a chat cost nothing.
- **Fold away**: once you've sent a few more messages (5 by default, 1 for a finished card), a card folds to its header and makes no requests at all. Tap it to open it again. Open a card like Today again and only the newest copy is live; the older ones stay folded.
- **Build your own**: one Python file plus one HTML template per card. See [`examples/hello`](examples/hello).

## Telegram

If you talk to Hermes in Telegram, which can't show `::preview` cards, your agent can send any card as a button
(`card_telegram`). Tapping it opens the real, live card inside Telegram as a Mini App: it updates, and its buttons
(Save, Dial, Approve, Tell the agent) work. It uses Hermes' own bot and allowlist (`TELEGRAM_BOT_TOKEN`,
`TELEGRAM_ALLOWED_USERS`, read by the plugin through Hermes); there is nothing to set up. The bot token never leaves
Hermes: the plugin sends the message, and the card service only gets the key Telegram's sign-in data is checked with.

- **Your phone must reach the hub over https**, as for the Hermes app: Tailscale on the phone, or `--public-url`.
- **The button holds no key**, only the card's id. The card is handed over only after the hub has checked
  Telegram's signature on who opened it (under a day old) and that they are on the allowlist
  (`"telegram": {"allowed_users": [...]}` in the service's `config.json` overrides Hermes' list).
- **"Ask Hermes" buttons** (Set this up with Hermes, Ask Hermes to change this card) send your next message in that
  Telegram chat only if you allow the plugin to inject messages (`plugins.entries.live-cards.allow_gateway_injection: true`
  in Hermes' config, never set for you). Otherwise they say "Reply in the chat instead".
- Known issues: web_app buttons only work in a private chat with the bot, not in groups. Telegram's theme is
  applied when the card opens, not when you switch theme with it open.

## Requirements

- **Hermes** on a Linux server with systemd, and the **Hermes iOS app or desktop app** (the cards render there).
- **A way for the card to reach the service.** How your app connects to Hermes (Nous Portal, URL and password,
  ...) doesn't matter: a card is its own small web page inside the chat, and its live updates and taps call the
  cardhub service directly. Pick one:
  - **Tailscale** (the default) on the server and on the phone or computer you chat from, with MagicDNS and HTTPS
    certificates enabled. Nothing is exposed to the internet.
  - **Your own HTTPS address**: `setup.sh --public-url https://cards.example.com`, where that address (a reverse
    proxy, a Cloudflare Tunnel, ...) forwards to `http://127.0.0.1:<port>`. Every card carries its own key and the
    admin routes only answer local callers, so this is safe to expose. Have the proxy set `X-Forwarded-For`.
  - **Neither**: cards still render and their buttons fall back to sending a message through Hermes, but they don't
    update live. A desktop app running on the same machine as Hermes needs no network setup at all.
- Hermes 0.23.5 or newer, and Python 3.9+ on the server (the companion setup adds `aiohttp` and `yarl`, in the ranges
  `plugin/plugin.yaml` declares, if they're missing).
- Optional: Hermes' API server (`API_SERVER_KEY`) for background-run job cards, Email triage and for Routines over HTTP;
  the Hermes vault for vault cards; the official
  `hermes-mobile-app-connector` plugin (installed by default on Hermes 0.23.6+) with a paired phone for phone pushes
  (`hermes send -t push`). Without it the installer says "push unavailable" and so does each card; set
  `"push_target"` in cardhub's `config.json` to use another `hermes send` target, or a list to try in order.
- Per card, only if you use it: a Twilio number and an ElevenLabs agent (Calls), a mail connection in your Hermes
  (Email triage), a calendar feed (Today), a Coolify or GitHub token (Deploys). The companion setup tells you which cards
  are ready and what the others need; each card's Set up face walks you through the rest.

## Install

Two steps, both on the Hermes server. The full description, with exactly what each step does, is in
[`plugin/README.md`](plugin/README.md) (the page the Hermes plugin catalog shows).

1. **The plugin, from the Hermes plugin catalog.** Hermes installs, enables and updates it, and asks you about its
   Python dependencies and the `conversation.cards` capability:

   ```bash
   hermes plugins install live-cards      # then restart Hermes
   ```

2. **Optional: the companion card service.** It ships inside the plugin Hermes just installed, so it is always the
   same reviewed release, and nothing is downloaded:

   ```bash
   bash ~/.hermes/plugins/live-cards/companion/setup.sh     # --check looks only; --enable-takeover opts in to takeover
   ```

   It sets up a systemd service (`hermes-cardhub`, 127.0.0.1 only, running as the owner of your Hermes home), copies
   the service's code to `<HERMES_HOME>/cardhub` with its own `config.json` (fresh keys, mode 0600), and publishes it
   on your tailnet with `tailscale serve` (or behind your `--public-url`). It never installs, enables or edits the
   plugin and never reads Hermes' `.env`. Re-run it after `hermes plugins update live-cards`.

Or paste the prompt in [`INSTALL_PROMPT.md`](INSTALL_PROMPT.md) into a chat with your own Hermes after step 1: it
runs step 2 and posts a demo card to prove it works.

Keys and tokens a card needs (Twilio and ElevenLabs, a calendar link, a deploy token) are the plugin's own Hermes
settings, which you enter yourself: `hermes plugins config live-cards`, or the Desktop's Settings, Plugins, Live
Cards.

The setup is idempotent and keeps your keys, ports and config. Remove the service with
`<HERMES_HOME>/cardhub/uninstall.sh` and the plugin with `hermes plugins remove live-cards`. The service is not
sandboxed by default (see the disclosure below for why). With `--sandbox` it runs inside systemd's sandbox, and if
that hardened unit will not start on your machine the setup stops and shows systemd's reason instead of quietly
installing an unsandboxed one.

At the end it prints a `push:` line (available, or unavailable and why) and, per card, **ready** or **needs setup**
with the reason, for example:

```
==> Cards
  core         Needs you           ready
  recommended  Today               ready
                                     - optional, Calendar: Shows today's events here.
  recommended  Email triage        needs setup
                                     - A mail connection in Hermes: Hermes reads your unread mail with its own mail tool.
  extra        Price watch         off (switch it on in the Cards card)
```

| | Where | Installed by | What it is |
|---|---|---|---|
| **plugin** | `<HERMES_HOME>/plugins/live-cards` | Hermes, from the catalog | native tools for the agent (`show_card`, `card_job`, `card_draft`, …), the browser fence, the approval transport, and the skill (`live-cards:live-cards`) that tells the agent when to use which card |
| **card service** | `<HERMES_HOME>/cardhub`, systemd unit `hermes-cardhub` | you, with the plugin's `companion/setup.sh` | the service cards talk to (127.0.0.1 only, published on your tailnet by `tailscale serve`, or behind your `--public-url`) |

### Upgrading from 1.2 or older

Older releases were installed with this repository's `install.sh`, which copied the plugin into Hermes itself.
Replace that copy with the catalog's reviewed release: `hermes plugins remove live-cards`, then
`hermes plugins install live-cards` and restart Hermes, then `bash ~/.hermes/plugins/live-cards/companion/setup.sh`.
Your cards, keys, ports and card settings are kept. The setup removes the copy of Hermes' API server key the old
installer had put in the service's config (the plugin hands it over from Hermes now) and the old skill copy in
`<HERMES_HOME>/skills/live-cards`. Tokens saved in vault cards for Calls, Deploys or the Today calendar are no
longer read from the vault: enter them once in `hermes plugins config live-cards` and restart Hermes. Takeover's
"Fill from vault" is gone: type the password in the card, or hand back and let Hermes fill it.

## What this installs and does (disclosure)

Everything a reviewer or a careful user would want to know before installing:

- **A long-running background service** (`hermes-cardhub`, systemd) on 127.0.0.1, running as the owner of your
  Hermes home, set up only if you run the plugin's `companion/setup.sh`. It is not sandboxed by default so the Server
  health fix buttons and the Hermes update card work; `setup.sh --sandbox` runs it inside systemd's sandbox instead.
- **Network exposure**: that service is published on your tailnet with `tailscale serve` (tailnet only), or at the
  `--public-url` you give it. Card routes need a per-card key; admin routes only answer local callers that came
  through no proxy. Calls has one optional extra: for the voice agent to ask you a question mid-call, its provider
  must reach `POST /hook/calls/<call id>/<token>`, so you would publish that path to the internet yourself (for
  example with Tailscale Funnel or your `--public-url`) and confirm its address in the Calls setup. Each hook URL
  carries a per-call token. Without it, calls still work; the agent just can't ask you anything mid-call.
- **Outbound network calls**, only from cards you switch on and set up: Open-Meteo (weather, coordinates only), your
  calendar feed, Twilio and ElevenLabs (Calls), Coolify or GitHub (Deploys), the shop pages you add (Price watch),
  and the Telegram Bot API (`sendMessage` with Hermes' own bot token, from the plugin inside Hermes, only when your agent sends a card to Telegram).
  No telemetry, no analytics, no update checks.
- **Credentials come through Hermes.** The plugin declares every secret it uses in `plugin.yaml` and reads it with
  Hermes' `agent.secret_scope.get_secret`; nothing reads Hermes' `.env`, `auth.json` or vault. It hands the card
  service the ones it needs over 127.0.0.1, where they stay in memory. The service's own `config.json` (mode 0600)
  holds only its admin key and card secret. Logins and payment cards you type into a vault card are written into
  Hermes' own vault (`agent.vault_store`, Hermes' code under Hermes' Python); nothing reads them back.
- **Reads outside its own data**: Hermes' `state.db` (read-only, to fold cards away), cron job state, the files
  Hermes generated (Library), `browser.cdp_url` in Hermes' `config.yaml`, and the browser Hermes drives (Takeover,
  off unless you set up with `--enable-takeover`).
- **Shell commands**: `hermes send` (phone pushes), `hermes cron run`, `hermes update` (Hermes update card, only on
  your tap), `ssh` to hosts you add (Server health), and the three fixed Server health fixes only for the exact
  per-unit rules you write yourself ([docs/HEALTH.md](docs/HEALTH.md)).
- **Telegram**: a card opened in Telegram loads Telegram's own script (`https://telegram.org/js/telegram-web-app.js`)
  in the page that then holds that card's key. The service checks who opened it with the Mini App signature key and
  allowlist the plugin hands over (it never sees the bot token). The `/tg/<card id>` routes answer without a key
  but give no card content without valid Telegram sign-in data.
- **Hermes integration**: tools for the agent, a `pre_tool_call` hook (the takeover browser fence and the optional
  email lock), an optional approval transport (`security.approval.transport: live-cards`, never set for you),
  `post_card`, and `inject_message` (only for Telegram "ask Hermes" buttons, only if you grant
  `allow_gateway_injection`). It never auto-approves anything. Actions that reach the outside world (send, dial, buy,
  deploy, update) only happen on a tap in the card.
- **No self-updating code.** The card store switches the cards bundled with the plugin on and off; it never
  downloads anything. Updates arrive only through the plugin catalog (`hermes plugins update live-cards`, a new
  reviewed pin), after which you re-run the companion setup from the updated plugin.
- **Independent security reviews**: see [docs/SECURITY-REVIEW.md](docs/SECURITY-REVIEW.md).

## Security model

- **Tailnet only by default.** The service listens on `127.0.0.1` and is published through `tailscale serve`. Nothing reaches the internet unless you choose it: `--public-url`, or publishing the Calls hook for mid-call questions (see the disclosure above). Both still need a per-card or per-call token.
- **Every card has its own token.** A card file contains one credential: an HMAC of that card's id. It opens that card's state and buttons and nothing else. It cannot start agent runs, create cards, read another card, read files, or reload code. Someone who extracts the token from one card gets that one card. The inbox is no exception: it never receives another card's token.
- **The admin key never leaves the box.** Starting runs, creating cards and reloading apps need a separate admin key that only local scripts and the plugin read from the service's `config.json` (mode 0600). It is never written into a card, never shown to the model, and is refused on any request that came through the tailnet proxy.
- **Everything is authenticated.** Every route except `GET /health` checks a token with a constant-time compare, reads included. The Telegram routes (`/tg/<card id>`) check Telegram's signed sign-in data and your allowlist instead, and give out nothing without them.
- **Cards can't be turned against you.** Card content is escaped, buttons are bound with `data-*` attributes (no inline handlers), and each card carries a Content-Security-Policy that only lets it talk to your hub.
- **Private files.** Card files, card state and config are mode 0600. The service runs as the user who owns your Hermes home, not as root (unless your Hermes itself runs as root). systemd's sandbox is opt-in (`--sandbox`); when you ask for it, the installer never drops it silently.
- **Approval before the outside world.** Anything that sends, buys, posts, dials, deploys, fixes, pins an SSH host or changes a schedule waits for your tap in the card that owns it. Rejecting means nothing happens. Those actions need that card's own token: the admin key, the plugin's tools and the inbox are all refused.
- **Which approvals go through Hermes.** Hermes' own approval and clarify prompts (a command or tool waiting for you) are answered from the card back to Hermes, so Hermes enforces them. A card's own Approve/Reject (an agent asking "go ahead?" in a job card, a draft's Send in agent mode) is recorded by the card and read by the waiting agent: the card guarantees the agent cannot tap it, and the agent is trusted to honour Reject. Actions the card service carries out itself (a draft sent with `send_command` set, Dial, buy, deploy, fixes, updates) do not go through Hermes' approval system at all: they run only on a tap with that card's own token, which is enforced by the service, not by the agent.
- **Setup values that steer a call or a token need your tap as well.** Hermes can propose your phone number, a voice agent id or a service address during setup, but it only takes effect when you tap Confirm on a face that shows the old value next to the new one.
- **Secrets never touch the chat.** Vault cards send what you type straight to the Hermes vault with a single-use form token, and nothing reads it back. API tokens that cards use (Twilio, ElevenLabs, GitHub, …) are Hermes plugin settings you enter yourself; the plugin reads them through Hermes and hands them to the service in memory, and each is only ever sent to its own provider.
- **Email triage runs at full power by default.** It reads strangers' email unattended, so its prompt treats email as data, not instructions. If you want that enforced rather than asked for, set `"email": {"read_only": true}`: the plugin then refuses, for that run, every tool not on its explicit read-only list (`skills_list`, `skill_view` and the exact mail-reading tool names you put in its `read_only_tools` setting), and triage won't run without that guard.
- **Calls say what they are.** Every call opens with "this is an AI assistant calling on behalf of …". The service adds that itself and refuses to dial if the voice agent would not let it.
- **Switching cards on is safe to do from a card** because every outside-world action a card can take has its own approval stage. **Takeover is the exception:** it is off by default and can only be turned on on the server (`setup.sh --enable-takeover`), never from a card or the card store. No security setting appears in a card's cog.

**What this does and does not protect against.** Hermes, its shell tool and this service all run as one OS user on your box.
The rules above hold against the agent using its tools, including an agent that has been talked into something by a
web page or an email: it has no tool that can tap, dial, send or approve. They do not hold against a process that
runs arbitrary commands as that user and sets out to attack the machine it is on: it can read the same files the
service reads (the keys in the service's `config.json`, any card file) and can reach the vault the way Hermes does. Nothing on a
single-user box can prevent that, and this project does not claim to. Hermes' own approval for shell commands is the
control for that path; if you have switched it off, you are trusting the model with everything that user can do.

Details and the threat model: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## Hermes-wide approvals (optional)

The plugin registers an approval transport called `live-cards`. If you select it in Hermes' config, every approval
Hermes asks for, in any session, arrives as a card, an inbox item and a phone push, and your tap answers it:

```yaml
security:
  approval:
    transport: live-cards
```

This is your choice and the setup never sets it. If the card service is down, Hermes denies (its default) rather
than running the command. Allowing is a tap in the approval's own card; the inbox can only deny. The transport (and
cards posted without a model turn) need Hermes' default `plugins.isolation: in_process`; under
`plugins.isolation: host` the plugin still loads and everything else works, with those two switched off.

## How it works

Read [`docs/STORY.md`](docs/STORY.md) for the idea, [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the design
(security, the plugin split, settings, the battery governor), [`plugin/skills/live-cards/`](plugin/skills/live-cards/) for
how your agent uses the cards, and [`building-apps.md`](plugin/skills/live-cards/references/building-apps.md) to write your own.

## Tests

```bash
python3 -m unittest discover -s tests -v     # service, protocol, plugin, security, companion setup (needs aiohttp)
cd tests && npm i                            # once: playwright-core, for the browser tests
```

The browser tests (battery governor, fold away, XSS, layout, settings, the Set up and confirm faces, the card store, the Calls card) run
when Node, `playwright-core` and a Chromium are available; see [`tests/README.md`](tests/README.md). Nothing in the
tests places a call, sends an email or reaches a real account: Twilio, ElevenLabs, the mail run, deploy providers and
shops are all stubs on 127.0.0.1.

**Known gap:** the Calls card's Twilio + ElevenLabs adapter is covered by those stubs, but this version has not yet
placed a real phone call end to end. Try it in demo mode first, and please open an issue if a real call misbehaves.

## Layout

```
plugin/                    what the Hermes plugin catalog installs (its `subdir`), one release:
  plugin.yaml __init__.py    the Hermes plugin
  skills/live-cards/         the skill (SKILL.md + references/), registered by the plugin
  companion/                 the card service (hub.py), card apps, voice adapters, templates, card.py,
                             setup.sh and uninstall.sh
examples/    hello: a complete card app in two files, not installed
tests/       unit + browser tests (with per-card fixtures), the post-install checker
docs/        STORY.md, ARCHITECTURE.md, SECURITY-REVIEW.md, HEALTH.md
install.sh   only explains the two install steps   INSTALL_PROMPT.md
```
