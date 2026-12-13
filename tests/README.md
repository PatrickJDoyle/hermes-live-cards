# Tests

Nothing here touches a real Hermes: every test uses a temp `HERMES_HOME`, a stub `hermes` binary and a stub API server.

```bash
python3 -m unittest discover -s tests -v
```

| File | What it proves |
|---|---|
| `test_hub.py` | auth on every route, scoped tokens, admin key loopback-only, 0600 files, CSP, settings + push policy, the `/v1/runs` approval/clarify protocol (session authority and legacy), big SSE lines, re-attach, orphan reconcile, fold-away counting from `state.db`, routines over HTTP and CLI, cron wording, DST, draft, vault |
| `test_store.py` | tiers and defaults, the Cards card's switches (hot, persisted, never takeover, never a core card), the Set up face for every card that has requirements, guided-setup values (validated, never secrets), tap-only approvals, the hook route, config reload |
| `test_calls.py` | the Calls card against a **stubbed** Twilio + ElevenLabs: nothing dials before the tap, the fixed AI disclosure, live transcript, question and answer, tell, take over, hang up, summary, restart mid-call |
| `test_email.py`, `test_today.py` | email triage as a stubbed Hermes run (read-only prompt, drafts go through the Draft card), Today's per-section degrade, ICS calendar feeds incl. recurring events, the vault form for pasted secrets |
| `test_prices.py`, `test_deploys.py`, `test_health.py`, `test_update.py`, `test_usage.py` | each extra against stub shops, stub provider APIs, stub `ssh`/`systemctl`, a temp git checkout and a stub usage API; every approval blocks until a tap |
| `test_units.py` | nothing blocks the event loop, Chromium discovery, the Hermes plugin (tools, browser fence, approval transport, post_card + push fallback) |
| `test_browser.py` | with a real Chromium: takeover end to end (discovery, frame, typing, fill from vault). With Node + `playwright-core` too: `browser_test.js` (battery governor, fold away, XSS, layout at 320/375/960 in light and dark, header + settings, the Set up faces, the Cards card, the Calls card's faces) |
| `cards/<name>.js` | per-card fixtures for the browser tests: made-up demo content and hostile strings |
| `clean_machine_test.sh` | install, check, re-install, uninstall in a throwaway Docker container with systemd, as root-owned and as a normal user's Hermes; the installer's per-card "ready / needs setup" lines |
| `check_cards.py` | post-install checker you can run against any install |

No test places a call, sends an email, buys anything or talks to a real account: every outside service is a stub on
127.0.0.1, and `HOME` is a temp dir so nothing is read from the machine the tests run on.

Browser tests are skipped with a reason when their tools are missing:

```bash
cd tests && npm i playwright-core          # once
CHROMIUM=/path/to/chrome CARD_SHOTS=/tmp/card-shots python3 -m unittest tests.test_browser -v
```
