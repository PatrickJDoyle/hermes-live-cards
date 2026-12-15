# live-cards (Hermes plugin)

The Hermes side of [Hermes Live Cards](../README.md): tools that let the agent post and drive live, tappable cards
in the chat (iOS and desktop apps). The cards themselves are served by the small `cardhub` service that
`install.sh` sets up next to Hermes. This plugin only talks to that service on `127.0.0.1`.

Install it with the repo's installer, which also sets up the service and the skill:

```bash
git clone https://github.com/PatrickJDoyle/hermes-live-cards && cd hermes-live-cards && ./install.sh
```

Plugins are opt-in in Hermes. On a terminal the installer runs `hermes plugins enable live-cards`, and Hermes asks you
(y/N) whether live-cards may post cards into your chats. Without a terminal it prints that command for you to run.

## Tools

| Tool | What it does |
|---|---|
| `show_card` | Post any card into the chat |
| `card_job` | A live job card: steps as they happen, Stop and steer |
| `card_wait` | Wait for the user's tap on a card (approve, answer, hand back) |
| `card_run` | Start a background Hermes run that reports into a job card |
| `card_draft` | An editable email/message draft; nothing is sent until the user taps Send |
| `card_vault` | A card for typing a secret into Hermes' own vault, so it never goes through the chat |
| `card_call` | A phone call the user approves, watches live and can take over (Calls card) |
| `card_setup` | Guided setup for a card that still needs something (calendar, phone provider, ...) |
| `card_do` | The small things a card allows without a tap: add or remove a price watch, refresh, propose a server to watch. Never approve, buy, dial, deploy or fix |
| `card_takeover` | Hand the user the browser inside the chat to solve a CAPTCHA, 2FA or login, then wait for hand-back |
| `card_telegram` | Put a card into the user's Telegram chat as a button that opens the live card inside Telegram (Hermes' own bot) |

Hooks:
- `pre_tool_call`: while you hold the agent's browser in a takeover card, every browser tool is blocked. A read-only background run (email triage, if you switch read-only on) may only call its allowlisted tools.
- `on_session_prompt` / `on_session_prompt_settled`: approval prompts open in other chats show in the inbox, read-only.

Optional approval transport `live-cards` (`security.approval.transport: live-cards`, never switched on for you):
every Hermes approval becomes a card plus an inbox item, and your tap answers it.

Optional `allow_gateway_injection` (`plugins.entries.live-cards.allow_gateway_injection: true`, never switched on for
you): a card opened in Telegram can then send its "ask Hermes" buttons as your next message in that Telegram chat,
through Hermes' public `ctx.inject_message`. Without it those buttons say "Reply in the chat instead".

Capability `conversation.cards`: cards go into the chat without spending an agent turn. Without it, cards sent
between turns arrive as a phone push instead.

## What it will never do

- Press a card's buttons itself. Every outward action (Dial, Send, Approve, hand back) is tap-only, enforced by
  the service, not by the prompt.
- Read or send secrets through the chat. Secrets go into Hermes' own vault through a vault card.
- Reach anything but the local `cardhub` service.

See the main [README](../README.md) for what gets installed and [docs/SECURITY-REVIEW.md](../docs/SECURITY-REVIEW.md)
for both independent reviews.
