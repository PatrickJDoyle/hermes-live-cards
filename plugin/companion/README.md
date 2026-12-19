# cardhub: the live-cards companion card service

One aiohttp service (`hub.py`) behind every live card, plus the core card apps. It ships inside the live-cards plugin
the Hermes plugin catalog installs. `setup.sh` (run by you, from the installed plugin's folder) copies this folder to
`<HERMES_HOME>/cardhub` and runs it as the `hermes-cardhub` systemd service on `127.0.0.1:<port>`, published on your
tailnet with `tailscale serve`. See the plugin's [README](../README.md) for what it does, step by step.

- How the agent uses it: [`../skills/live-cards/SKILL.md`](../skills/live-cards/SKILL.md)
- API and internals: [`../skills/live-cards/references/framework.md`](../skills/live-cards/references/framework.md)
- Writing a card app: [`../skills/live-cards/references/building-apps.md`](../skills/live-cards/references/building-apps.md)
- Design and security model: `docs/ARCHITECTURE.md` in the repository

## Files
| | |
|---|---|
| `hub.py` | the service: card store, auth gate, `/v1/runs` bridge, settings, push policy, app loader |
| `apps/` | one module per card. Core: `inbox`, `vault`, `calls`, `cards` (the store), `takeover` (off, server-side only). Recommended: `today`, `routines`, `library`, `draft`, `email`. Extras (off until switched on): `prices`, `deploys`, `health`, `update` |
| `voice/` | voice providers behind one small adapter interface (`twilio_elevenlabs`), used by the Calls card |
| `ics.py` | calendar feed (ICS) parsing for Today |
| `templates/` | one HTML card per app, `job.html`, and the shared layer `_glass.css` / `_glass.js` (header, settings face, governor) |
| `card.py` | drive cards from a shell or script: `open`, `new`, `emit`, `wait`, `run`, `draft`, `call`, `vault`, `takeover` |
| `vault_io.py` | runs under the Hermes agent's Python; the only code that touches the vault, and it only writes (the vault card's save) |
| `config.json` | written by `setup.sh` into `<HERMES_HOME>/cardhub` (0600). Template: `config.example.json` |

## config.json
| key | default | meaning |
|---|---|---|
| `admin_key` | generated | for local scripts and the plugin (`X-Admin-Key`). Never in a card; refused through the tailnet proxy |
| `card_secret` | generated | HMAC secret behind each card's own token |
| `base` | `https://<machine>.<tailnet>.ts.net:<ts_port>` | what cards fetch; set by the installer |
| `port`, `bind` | `8663`, `127.0.0.1` | local listener. Keep `bind` on loopback |
| `hermes_home`, `hermes_bin`, `hermes_python`, `hermes_agent_dir` | detected | where Hermes lives |
| `api_url` | `http://127.0.0.1:8642` | Hermes API server: background-run job cards, Routines over HTTP. Its key is handed over by the plugin, from Hermes (`api_key` here only if you run the service without the plugin) |
| `owner_name`, `timezone`, `location` | | used in prompts, Today's clock and weather |
| `library_dirs` | `[["~/.hermes/cache/scratch","Scratch"]]` | folders the Library card lists |
| `protected_jobs` | `[]` | name fragments of cron jobs that are read-only on the Routines card |
| `apps` | `{"takeover": false}` | takeover can only be enabled here. Other cards are switched in the Cards card (stored in `data/apps.json`); an entry here sets a card's default |
| `secrets` | unset | tokens for your own card apps, typed here by you: `{"https://site": {"identifier": "", "password": "..."}}`. The bundled cards' tokens are the plugin's Hermes settings |
| `calls` | `{"provider": "twilio_elevenlabs"}` | voice provider; `hook_base` if you publish the question callback; `skip_override_check` |
| `<card>` | | per-card options that must stay server-side (anything that is a command or a service URL); see each app's docstring |
| `app_dirs` | `[]` | extra folders with `apps/*.py` + `templates/*.html` |
| `push` | `true` | `false` silences every push |
| `post_cards` | `true` | let the plugin post cards with `ctx.post_card`; `false` always uses phone pushes |
| `today.calendar_command`, `draft.send_command` | `""` | optional commands (see the app docstrings) |
| `takeover.browsers` | `{}` | explicit CDP endpoints; normally found automatically |

Change config, then restart the service (or, for app options only, `POST /admin/reload {"config": true, "startup": true}`).
Per-card options (density, push rules, refresh, app options) are not here: they are set from each card's cog and
stored in `data/settings.json`. What guided setup saves (ids, phone numbers, repo names; never secrets) is in
`data/setup.json`.
