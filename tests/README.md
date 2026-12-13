# Tests

Nothing here touches a real Hermes: every test uses a temp `HERMES_HOME`, a stub `hermes` binary and a stub API server.

```bash
python3 -m unittest discover -s tests -v
```

| File | What it proves |
|---|---|
| `test_hub.py` | auth on every route, scoped tokens, admin key loopback-only, 0600 files, CSP, settings + push policy, the `/v1/runs` approval/clarify protocol (session authority and legacy), big SSE lines, re-attach, orphan reconcile, fold-away counting from `state.db`, routines over HTTP and CLI, cron wording, DST, draft, vault |
| `test_units.py` | nothing blocks the event loop, Chromium discovery, the Hermes plugin (tools, browser fence, approval transport, post_card + push fallback) |
| `test_browser.py` | with a real Chromium: takeover end to end (discovery, frame, typing, fill from vault). With Node + `playwright-core` too: `browser_test.js` (battery governor, fold away, XSS, layout at 320/375/960 in light and dark, header + settings) |
| `clean_machine_test.sh` | install, check, re-install, uninstall in a throwaway Docker container with systemd, as root-owned and as a normal user's Hermes |
| `check_cards.py` | post-install checker you can run against any install |

Browser tests are skipped with a reason when their tools are missing:

```bash
cd tests && npm i playwright-core          # once
CHROMIUM=/path/to/chrome CARD_SHOTS=/tmp/card-shots python3 -m unittest tests.test_browser -v
```
