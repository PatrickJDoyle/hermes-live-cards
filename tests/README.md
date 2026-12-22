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
| `test_email.py`, `test_today.py` | email triage as a stubbed Hermes run (read-only prompt, drafts go through the Draft card), Today's per-section degrade, ICS calendar feeds incl. recurring events, the vault form refusing tokens (Hermes plugin settings now) and saving a login |
| `test_prices.py`, `test_deploys.py`, `test_health.py`, `test_update.py` | each extra against stub shops, stub provider APIs, stub `ssh`/`ssh-keyscan`/`systemctl` and a temp git checkout; every approval blocks until a tap; a sensitive setup value (Coolify address) waits for a confirm tap; SSH hosts are pinned and trusted only by a tap |
| `test_v111.py` | the 1.1.1 security pass, one class per review item: the inbox never gets a token and can only press a pending harmless action; every outside-world action is tap-only; API tokens come from Hermes (handed over by the plugin), are only sent to their provider and a rotated one wins; sensitive setup waits for a tap; cards posted with `post_card` fold away (real `messages` columns); only the newest copy of a reopened card is live; push targets, fallback and "push unavailable"; email triage runs only under the guarded read-only session; a live call never reads the vault |
| `test_v131.py` | provider requests never follow a redirect with the key; email triage is locked unless config.json says exactly `false`; push clean-up only deletes sessions this service created, and never one the user wrote in |
| `test_telegram.py` | cards in Telegram: initData checked exactly as Telegram documents it (valid, tampered, wrong user, expired, missing), no card content or key without it, the sent button URL carries no key, the font fallback, model-turn buttons through the plugin's `inject_message` |
| `test_netguard.py` | the outbound fetch guard: redirects to loopback / cloud metadata, odd numeric hosts, IPv4-mapped IPv6 and DNS rebinding are refused for the calendar feed and Price watch; DNS and connects are simulated in-process |
| `test_install.py` | the companion setup.sh / uninstall.sh against stubs, run from a catalog-style copy of the plugin: it checks the plugin and never installs, enables or writes into it; the 1.2 upgrade path; Hermes' Python found behind every launcher shape (console script, `#!/bin/sh` wrappers), the systemd sandbox never dropped silently (`--no-sandbox` is the typed opt-out), the "push:" line with and without the mobile connector plugin, the optional grant command, uninstall leaving the plugin to Hermes |
| `test_units.py` | nothing blocks the event loop (no blocking call in a coroutine; no file write outside the writer thread, statically and at run time), Chromium discovery, the Hermes plugin (tools, the browser fence over every Hermes browser tool read from the Hermes source, the read-only run guard, host isolation, approval transport, post_card + push fallback) |
| `test_browser.py` | with a real Chromium: takeover end to end (discovery, frame, typing). With Node + `playwright-core` too: `browser_test.js` (battery governor, fold away, per-post identity, the jittered peek, idle-floor back-off, XSS, layout at 320/375/960 in light and dark, header + settings, the Set up faces, the Cards card with Calls hidden, the confirm face, the Calls card's faces) |
| `cards/<name>.js` | per-card fixtures for the browser tests: made-up demo content and hostile strings |
| `clean_machine_test.sh` | companion setup (from a catalog-style plugin copy), check, re-run, uninstall in a throwaway Docker container with systemd, as root-owned and as a normal user's Hermes; the installer's per-card "ready / needs setup" lines; a `#!/bin/sh` wrapper `hermes`, the real sandbox (own mount namespace), a machine that can't run the sandbox (install stops), the push line, uninstall leaving the plugin to Hermes |
| `check_cards.py` | post-install checker you can run against any install |

No test places a call, sends an email, buys anything or talks to a real account: every outside service is a stub on
127.0.0.1, and `HOME` is a temp dir so nothing is read from the machine the tests run on.

Browser tests are skipped with a reason when their tools are missing:

```bash
cd tests && npm i                          # once (playwright-core, pinned in tests/package.json)
CHROMIUM=/path/to/chrome CARD_SHOTS=/tmp/card-shots python3 -m unittest tests.test_browser -v
```
