# Hermes Live Cards (live-cards)

Live, tappable cards inside your Hermes chats, in the iOS and Desktop apps and in Telegram as a Mini App. Your agent
calls a tool and the app shows a card that keeps updating after the turn ends: job progress with Stop and steer,
editable email drafts whose Send is the approval, a needs-you inbox, a vault card that keeps passwords out of the
chat, routines, a Today card, phone calls you approve and watch, and opt-in browser takeover for a CAPTCHA or 2FA.

The project lives at https://github.com/PatrickJDoyle/hermes-live-cards. This folder is everything the Hermes plugin
catalog installs: the plugin, its skill and its companion card service, one reviewed release.

## Install

**Step 1: the plugin, from the Hermes plugin catalog.** Hermes installs, enables and updates it:

```bash
hermes plugins install live-cards
```

Hermes asks you to confirm the plugin's two Python dependencies (`aiohttp`, `yarl`, the ranges are in
`plugin.yaml`) and whether live-cards may post cards into your chats (`conversation.cards`). Restart Hermes.

**Step 2, optional: the companion card service.** A card is a small web page inside the chat, and its live updates
and taps need a service it can reach. That service ships in this plugin's folder, so it is always the same release
as the plugin; nothing is downloaded. Run, on the Hermes server, as the user Hermes runs as:

```bash
bash ~/.hermes/plugins/live-cards/companion/setup.sh            # --check looks only; --help lists the options
```

(use your own Hermes home in place of `~/.hermes` if it is elsewhere). After `hermes plugins update live-cards`, run
it again so the service matches the plugin; `card_setup list` tells your agent when they differ.

What step 2 does, and nothing else:

| | |
|---|---|
| **Checks** | that live-cards is in this Hermes, installed from the catalog (`hermes plugins list --json`). It never installs, copies, enables or edits the plugin, and never reads or writes Hermes' config, `.env` or credentials. |
| **Python** | Python 3.9+ with the plugin's declared `python_dependencies`. If missing: apt's `python3-aiohttp` when run as root on Debian/Ubuntu, else a private venv in the service folder with exactly the declared version ranges. |
| **Files** | copies `companion/` to `<HERMES_HOME>/cardhub` and writes `config.json` there (a fresh admin key and card secret, mode 0600) plus `install.json` (what it did). Re-runs keep your config, keys and cards. |
| **Service** | a systemd service, `hermes-cardhub`, on `127.0.0.1` (a free port from 8663), as the user who owns the Hermes home. `--service none` skips it. Not in systemd's sandbox unless you pass `--sandbox` (the sandbox stops the Server health fix buttons and the Hermes update card). |
| **Network** | `tailscale serve` publishes that port on your tailnet (HTTPS, a free port from 9446). Or `--public-url https://...`: an HTTPS address you already run that forwards to the port. |
| **Takeover** | stays off unless you pass `--enable-takeover`. |

Remove the service with `<HERMES_HOME>/cardhub/uninstall.sh`; it never touches the plugin. Remove the plugin with
`hermes plugins remove live-cards`.

Without step 2 the plugin loads and its tools say that the card service isn't set up.

## Settings and secrets

Everything is optional; a card that needs something shows a Set up face until it is there. Edit with
`hermes plugins config live-cards`, or the Desktop's Settings, Plugins, Live Cards. Secrets are stored by Hermes,
masked, and never go through the chat.

| Setting | Used for |
|---|---|
| `API_SERVER_KEY` (Hermes' own) | background-run job cards, email triage, Buy in the price watch, Routines over HTTP |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USERS` (Hermes' own) | sending a card to Telegram and checking who opened it |
| `LIVE_CARDS_TWILIO_ACCOUNT_SID`, `LIVE_CARDS_TWILIO_AUTH_TOKEN`, `LIVE_CARDS_ELEVENLABS_API_KEY` | Calls |
| `LIVE_CARDS_CALENDAR_ICS_URL` | the Today card's calendar |
| `LIVE_CARDS_GITHUB_TOKEN`, `LIVE_CARDS_COOLIFY_TOKEN` | Deploys |
| `read_only_tools` | exact tool names an email triage run may call (anything else is refused; needed for triage to read your mail) |
| `takeover_fenced_tools` | exact names of other browser tools to pause while you drive the browser (Hermes' own always are) |
| `companion_config`, `api_server_url` | only if the card service or Hermes' API server are not where they normally are |

How secrets travel: the plugin reads each one inside Hermes with `agent.secret_scope.get_secret` (so it is the
active agent's) and hands the ones the card service needs to it on `127.0.0.1`, authenticated with the service's
admin key, where they are kept in memory only. Each token is only ever sent to its own provider. Telegram's bot
token never leaves Hermes: the plugin sends Telegram messages itself and hands the service only the key that
Telegram's Mini App signatures are checked with. Under a multiplexing gateway the plugin can only read secrets
inside a turn, so after a service restart a card may say "needs setup" until the next tool call.

## What it registers

Tools: `show_card`, `card_job`, `card_wait`, `card_run`, `card_draft`, `card_vault`, `card_call`, `card_setup`,
`card_do`, `card_takeover`, `card_telegram`. Hooks: `pre_tool_call`, `on_session_prompt`,
`on_session_prompt_settled`. Skill: `live-cards:live-cards` (`skill_view`). Capability: `conversation.cards`.

- `pre_tool_call`: while you hold the agent's browser in a takeover card, the browser tools in `BROWSER_TOOLS`
  (`browser_exec`, `browser_cdp`, `browser_vault`, `browser_dialog`, `drive_preview`, `computer_use`) and the exact
  names in `takeover_fenced_tools` are blocked. In an email triage run (read-only unless you
  set `"email": {"read_only": false}` in the service's config) only `skills_list`, `skill_view` and the exact names in `read_only_tools` may run; every
  other tool, an unknown one included, is refused.
- `on_session_prompt` / `on_session_prompt_settled`: prompts waiting in other chats show in the inbox, read-only.
- An approval transport named `live-cards`, used only if you set `security.approval.transport: live-cards` in
  Hermes' config yourself. Every Hermes approval then becomes a card and your tap answers it; anything that goes
  wrong, or no answer before Hermes' timeout, is a denial.
- `ctx.post_card` (with `conversation.cards`) for cards sent between turns, and `ctx.inject_message` only for
  Telegram's "ask Hermes" buttons and only with `plugins.entries.live-cards.allow_gateway_injection: true`.

It never presses a card's buttons, never auto-approves, and never asks for a secret in chat.

## Disclosure

- **Background service** (step 2, opt-in): `hermes-cardhub`, described above.
- **Network**: tailnet only by default (`tailscale serve`), or your `--public-url`. Card routes need a per-card key;
  admin routes answer local callers only. Outbound calls happen only from cards you switch on and set up:
  Open-Meteo (coordinates only), your calendar feed, Twilio and ElevenLabs, Coolify or GitHub, the shop pages you
  add, and the Telegram Bot API (from the plugin, only when a card is sent to Telegram). A card opened in Telegram
  loads Telegram's `telegram-web-app.js`. No telemetry, no analytics, no update checks, no self-updates: the card
  store switches the cards in this folder on and off and never downloads anything.
- **Reads outside its own data**: Hermes' `state.db` (read-only, to fold old cards), cron job state, files Hermes
  generated (Library), `browser.cdp_url` in Hermes' `config.yaml` and the browser Hermes drives (Takeover, off by
  default).
- **Writes outside its own data**: the vault card saves a website login or payment card you type into Hermes'
  vault, using Hermes' own vault code (`agent.vault_store`) under Hermes' Python. It only writes; nothing in this
  plugin or service reads a secret back out of the vault.
- **Stored credentials**: the service's own admin key and card secret, in `<HERMES_HOME>/cardhub/config.json` (0600).
- **Shell commands** (service): `hermes send` (phone push), `hermes cron run`, `hermes update` (on your tap),
  `ssh` to hosts you add and confirm (Server health), and the three fixed Server health fixes, on your tap and
  only if you have allowed them on the server (see `docs/HEALTH.md` in the repository).
- **Code it runs**: only the card apps in this folder, plus card apps in folders you list yourself in the service's
  `config.json` (`app_dirs`, off by default, settable only in that file). Your agent may write a card app there and
  load it with `card_setup reload`; that is Python running in the service, as the service's user.
- **Approvals**: actions that reach the outside world (send, dial, buy, deploy, fix, update) run only on a tap
  with that card's own token; the agent's tools and the admin key cannot tap. Hermes' own approval and clarify
  prompts in a background run are answered from the card, or denied; a read-only triage run denies them all.

Security reviews and the threat model: `docs/SECURITY-REVIEW.md` and `docs/ARCHITECTURE.md` in the repository.

## Upgrading from 1.2 or older

Before 1.3 the repository's `install.sh` copied this plugin into Hermes itself. Replace that copy with the catalog's
reviewed release, then bring the service to the same release:

```bash
hermes plugins remove live-cards
hermes plugins install live-cards            # restart Hermes afterwards
bash ~/.hermes/plugins/live-cards/companion/setup.sh
```

Your cards, keys, ports and card settings in `<HERMES_HOME>/cardhub` are kept. The setup removes the copy of
Hermes' API server key the old installer put in the service's `config.json` (the plugin hands it over now) and the
old copy of the skill in `<HERMES_HOME>/skills/live-cards` (the skill comes with the plugin). Tokens you saved in
vault cards for Calls, Deploys or the Today calendar are no longer read from the vault: enter them once in
`hermes plugins config live-cards` (names above) and restart Hermes; delete the old vault entries ("API token: ...")
with `hermes vault rm` if you like. Takeover no longer has "Fill from vault": type the password in the card, or hand
back and let Hermes fill it with its own vault tool.
