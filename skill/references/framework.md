# cardhub framework and API

## Service
- One aiohttp service, `{{CARDHUB}}/hub.py`, on `127.0.0.1:{{PORT}}` only. The phone reaches it through `tailscale serve` (`base` in `config.json`). Systemd unit: `hermes-cardhub`.
- State: `cards/<id>/meta.json` + `events.jsonl` (cached in memory). Rendered cards: `out/<id>.html`. Per-app state: `data/<app>/`. Card settings: `data/settings.json`. All mode 0600. Cards idle 14 days are pruned unless `keep`.
- Health: `curl -s 127.0.0.1:{{PORT}}/health` → `{"ok": true, "apps": [...], "failed": [...]}`.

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
| `POST /admin/reload {"app": name, "startup": true}` | admin | hot-reload one app |

## Phases
`running` → (`approval` while waiting for a tap) → `done` | `failed` | `cancelled` | `interrupted`. A card in a final phase stops polling.

## Background runs (`/v1/runs`)
`card_run` starts a run through the Hermes API server (`api_url`, `api_key`). The card shows tool steps, Stop and steer. When Hermes asks for an approval or a clarification (stock `approvals.mode: smart` does), the card shows it and the answer goes back with the run's own `request_id` / `execution_generation` to `/v1/runs/<id>/approval` or `/clarify`. A dropped event stream is re-attached; after a service restart, live run cards are re-attached or closed as interrupted. The run's session is deleted 20s after it ends. A run costs a full agent turn: start one only on a request, never in a loop.

## Settings
Each card kind has a schema: the app's `SETTINGS` plus shared Visuals / Deliverables / Live. Values are saved per kind, with an optional per-card override, through `POST /k/<id>/act/settings {values, scope: "kind"|"card"}`. Apps read them with `hub.settings_for(kind, cid)`.

## Pushes
`hub.push(text, card=path, kind=..., cid=..., level="info"|"failure"|"action")`. The hub applies the card's Deliverables settings (never / failures & approvals / always, mute) before sending anything. `failure` and `action` go out as phone pushes (`hermes send -t push`); `info` cards are posted into the chat by the plugin with no model turn when it can, else pushed. `"push": false` in config silences everything.
