# cardhub framework and API

## Service
- One aiohttp service, `hub.py`, on `127.0.0.1` only (its port is in its `config.json`, by default `<HERMES_HOME>/cardhub/`). It is set up separately by the owner with the plugin's `companion/setup.sh`, from the same release as the plugin. The phone reaches it through `tailscale serve` or the owner's own HTTPS address (`base` in `config.json`). Systemd unit: `hermes-cardhub`.
- State: `cards/<id>/meta.json` + `events.jsonl` (cached in memory). Rendered cards: `out/<id>.html`. Per-app state: `data/<app>/`. Card settings: `data/settings.json`. All mode 0600. Cards idle 14 days are pruned unless `keep`.
- Health: `GET /health` → `{"ok": true, "version": "...", "apps": [...], "failed": [...]}`. `card_setup {action:"list"}` tells you when the service and the plugin are from different releases.
- Other state: `data/apps.json` (switches from the Cards card), `data/setup.json` (values saved by guided setup; never secrets), `data/setup_pending.json` (sensitive values the agent proposed, waiting for the user's confirm tap).

## Tiers and the Cards card
| Tier | Cards | Switch |
|---|---|---|
| core | job, inbox, vault, calls, cards (and takeover, server-side only) | always on |
| recommended | today, routines, library, draft, email | on at install; the Cards card can switch them |
| extra | prices, deploys, health, update | off until switched on in the Cards card |

Switching is hot (the hub loads or unloads that one app). Takeover is never listed and can only be enabled by the owner with `setup.sh --enable-takeover`. A card whose app is off shows "This card is switched off".

## Requirements and the Set up face
An app declares what it needs (`REQUIRES`). While a required item is missing, `GET /k/<id>` carries `setup: {app, title, ready: false, items: [{id, label, why, ok, optional, section}]}` and no `state`: the app's code is not run and the card draws a checklist with "Set this up with Hermes". Optional items leave the card working; the section that depends on one shows a one-line hint. Checks are local and cheap; `card_setup check` also runs the real round-trip checks.

## Secrets
The service never reads Hermes' `.env`, `auth.json` or vault for a secret. The live-cards plugin declares each secret a card needs as one of its Hermes settings (`LIVE_CARDS_…`, plus Hermes' own `API_SERVER_KEY`), reads it inside Hermes with `get_secret`, and hands it to the service on loopback (`POST /api/plugin/secrets`, admin), where it stays in memory. Each token is only ever sent to its own provider's address. For Telegram only the Mini App signature key is handed over; the bot token stays in Hermes, which sends the messages. The owner can also put a token in `config.json` → `"secrets": {"https://site": {"identifier": "", "password": "..."}}`. Secrets never appear in a card, a poll, a log or `data/`. The vault card only writes into Hermes' vault; nothing reads from it.

## Auth
| Credential | Header | Opens |
|---|---|---|
| card token (in that card's HTML) | `X-Card-Token` (+ `X-Card-Id` on `/x/…`) | `GET /k/<id>`, `POST /k/<id>/act/*`, and the `/x/<app>/` paths the app lists in `CARD_HTTP` |
| admin key (`config.json`, local only) | `X-Admin-Key` | everything, from the box itself. Refused on requests that came through the tailnet proxy |

Only `GET /health` and `OPTIONS` need nothing. The plugin's tools and `card.py` use the admin key for you: never put it in a prompt, a card or a log.

## Endpoints
| Method + path | Who | What |
|---|---|---|
| `GET /k/<id>?since=n&sv=v&cv=c` | card | one poll: public meta, events since n, app `state` (only when changed), `cfg` settings (only when changed), `retired` + `msgs_after` (fold away) |
| `POST /k/<id>/act/<action>` | card | a tap. `settings` is handled by the hub; then the app's `act()`; then generic `stop`, `steer`, `approval`, `answer`, or a custom action event |
| `POST /api/new {title, subtitle?, origin?}` | admin | new job card you publish to → `{id, card}` |
| `POST /api/emit/<id> {type, ...}` | admin | `progress {pct,label}`, `step`, `step_done`, `log`, `question {text,options}`, `approval {text,payload}`, `result {summary,fields}`, `error {text}`, `phase`, `actions`; optional `push` text |
| `GET /api/wait/<id>?since=n&timeout=25` | admin | long-poll for taps; wakes the moment one arrives |
| `POST /api/run {prompt, title}` | admin | job card driven by a Hermes background run |
| `POST /x/<app>/open` (or `/new`) | admin | app entry points → `{id, card}` |
| `POST /admin/reload {"app": name, "startup": true, "config": true}` | admin | hot-reload one app; `config` re-reads app options from `config.json` first |
| `GET /api/cards` | admin | every card: tier, on/off, ready, what is missing (with `how`), `settable` ids, `agent_actions` |
| `POST /api/cards {app, on}` | admin | the Cards card's switch (refuses takeover and core cards) |
| `POST /api/setup/<app> {values?, verify?}` | admin | save guided-setup values the app declares in `SETUP` (a sensitive one is only staged: the answer lists it in `needs_confirm` and it waits for the user's tap, `POST /k/<card>/act/setup_confirm {app, nonce}` with a card token); report what is still missing |
| `POST /api/act/<app> {action, ...}` | admin | one of the app's `AGENT_ACTIONS` on its one-per-install card |
| `POST /hook/<app>/<tail>` | none | callback from an outside service; the app authenticates it itself. Only reachable if the owner publishes it |

Actions an app lists in `TAP_ONLY` (dial, send, buy, roll back, fix, update, run a routine, every takeover control), a job card's `approval` unless it is a refusal, and `setup_confirm` are refused unless the request carries that card's own token: the admin key alone, so the agent, can never do them, and neither can the inbox (it has no other card's token; `POST /k/inbox/act/press {item, i, action}` only runs a pending action that is not tap-only).

## Phases
`running` → (`approval` while waiting for a tap) → `done` | `failed` | `cancelled` | `interrupted`. A card in a final phase stops polling.

## Background runs (`/v1/runs`)
`card_run` starts a run through the Hermes API server (`api_url`; the key comes from the plugin). The card shows tool steps, Stop and steer. When Hermes asks for an approval or a clarification (stock `approvals.mode: smart` does), the card shows it and the answer goes back with the run's own `request_id` / `execution_generation` to `/v1/runs/<id>/approval` or `/clarify`. A dropped event stream is re-attached; after a service restart, live run cards are re-attached or closed as interrupted. The run's session is deleted 20s after it ends. A run costs a full agent turn: start one only on a request, never in a loop.

## Settings
Each card kind has a schema: the app's `SETTINGS` plus shared Visuals / Deliverables / Live. Values are saved per kind, with an optional per-card override, through `POST /k/<id>/act/settings {values, scope: "kind"|"card"}`. Apps read them with `hub.settings_for(kind, cid)`.

## Pushes
`hub.push(text, card=path, kind=..., cid=..., level="info"|"failure"|"action")`. The hub applies the card's Deliverables settings (never / failures & approvals / always, mute) before sending anything. `failure` and `action` go out as phone pushes (`hermes send -t push`); `info` cards go out as phone pushes too (Hermes has no public way for a plugin to address a chat outside a turn). `"push": false` in config silences everything.
