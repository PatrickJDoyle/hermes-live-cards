# Security review

Before release, two independent, read-only reviews were run by a different AI model (Gemini, extra-effort reasoning)
than the one that wrote the code. Each review read every file, ran the test suite, and checked every claim about
Hermes against the real Hermes source. It made no changes. This page lists what they found and where each item
stands. New findings go to GitHub issues.

## Review 1: v1.1

Verdict: *"No, not as it stands; yes after a targeted security and compatibility pass."*

| # | Finding | Severity | Status |
|---|---|---|---|
| 1 | The Needs-you inbox handed out other cards' keys, so a leaked inbox card could act on any waiting card | High | Fixed in 1.1.1. The inbox holds labels only. A press is re-checked server-side against what is actually waiting, and tap-only actions open the owner card instead. |
| 2 | The takeover browser fence covered 1 of Hermes' 5 browser tools | High | Fixed in 1.1.1. Every browser tool and `computer_use` is blocked, and a test reads the Hermes source and fails if a new browser tool appears unhandled. |
| 3 | Email triage claimed to be read-only, but Hermes' approval gate doesn't cover mail tools | High | Changed. Triage now runs with the user's Hermes at full power by default, and the docs say so plainly. `"email": {"read_only": true}` makes the plugin refuse every non-read tool for that run. |
| 4 | Draft Send and job approvals were not tap-only | High | Fixed in 1.1.1, along with Routines run/pause, Calls answer/tell, Health fix/trust and every takeover control. |
| 5 | The agent could rewrite sensitive setup (call transfer number, deploy server address) | High | Fixed in 1.1.1. These changes are staged and need a tap on a screen showing old → new. |
| 6 | API tokens shared a vault kind with website logins | Medium | Fixed in 1.1.1. They are filed under a reserved address no website can match, and Takeover's "Fill from vault" never offers them (re-checked on fill in 1.1.3). |
| 7 | SSRF via calendar-feed redirects and DNS rebinding in Price watch | Medium | Fixed in 1.1.1 (`netguard.py`). Every redirect hop is re-checked and the connection is pinned to the vetted IP. |
| 8 | Installer and SSH hardening (wildcard sudo advice, trust-on-first-use host keys) | Medium | Fixed in 1.1.1. Sudo advice is per unit, SSH host keys are pinned, and trusting one is a tap. |
| 9 | Calls disclosure box mixed in agent-written text | Low | Fixed in 1.1.1. The fixed AI disclosure line and the editable opening are separate. |
| C1–C6 | Stock-Hermes compatibility (installer on `#!/bin/sh` launchers, vault rotation, fold-away for plugin-posted cards, push target, host isolation, blocking file writes) | | Fixed in 1.1.1 and 1.1.2 |
| B1–B4 | Battery and load (old copies waking, polling bursts on chat open, a subprocess per poll during calls) | | Fixed in 1.1.1 |

## Review 2: v1.1.1

Verdict: *"A narrow no; an enthusiastic yes once a small patch lands."* It confirmed every Review 1 item fixed or
mostly fixed, and found:

| Finding | Status |
|---|---|
| Vault crashed on real Hermes (date format) and couldn't load Hermes' crypto library on store-python installs | Fixed in 1.1.2, proven against a real Hermes vault and from a real iPhone |
| The systemd sandbox broke the Server health fix buttons and the Hermes update card | Fixed in 1.1.2: the sandbox is opt-in (`--sandbox`) |
| Email lock allowed read-named tools on any MCP server | Applies only when the optional lock is on. Open: scope it to the configured mail server |
| Deploys followed redirects carrying its API token | Fixed in 1.1.3 (no redirects) |
| The takeover fence missed MCP browser servers with `_` or `-` in the name | Fixed in 1.1.3 |
| Takeover "Fill from vault" didn't re-check for API tokens | Fixed in 1.1.3 |
| Draft and Calls field edits (not Send or Dial) can be made by the agent while a card is open | Open, low: Send and Dial still need a tap on the card |
| A leaked card-store card can confirm staged setup changes for any app | Open, low |
| Adding an SSH host scans it before any tap | Open, low |
| A few small synchronous file reads on the event loop | Open, low |

## Accepted, by design

- **An agent with a shell on the same machine can read card files and keys.** The service runs as the same OS user as
  Hermes. Closing this would need its own OS user, which would break cards that use Hermes' files. Documented in the
  README.
- **Full power by default.** Hermes keeps every tool it has; nothing here restricts the user's own agent. The optional
  locks are opt-in.
