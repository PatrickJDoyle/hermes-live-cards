# Live cards for Hermes: what this is and how it came about

## The goal

Hermes runs on a server, and its owner mostly talks to it from the Hermes iOS app and the Hermes desktop app. Both
apps render one special line in an agent's reply:

```
::preview{file="/abs/path/card.html"}
```

That line shows the HTML file **inline in the chat** as a sandboxed web view. The app themes it through CSS variables
(`--foreground`, `--muted-foreground`, `--border`, `--card`, `--accent`), and the frame's height follows the content.
Inside the card, `window.hermes.send("text")` sends a prompt back into the chat.

The question was whether that hook could close the gap between an agent you talk to in a chat and a polished
consumer product: live, tappable, native-feeling surfaces instead of walls of text.

## The trick

A card is a static HTML file. Once rendered, its JavaScript:
- fetches live state from a small service on the Hermes box, reached over the owner's private Tailscale network
  through `tailscale serve`;
- POSTs button presses straight back to that service, authenticated with a token that belongs to that one card.

So the agent calls one tool, and the user gets a live, interactive app inside the chat that keeps updating after the
agent's turn has ended.

Why a separate service at all: the preview is a sandboxed page with an opaque origin. It cannot call into Hermes or
into a plugin, so it needs an HTTP endpoint it can reach from the phone. Everything that *can* live inside Hermes
now does, as a plugin (see [ARCHITECTURE.md](ARCHITECTURE.md)).

## What was built

| Need | Card |
|---|---|
| Watch, stop and steer a long task | **job**: live steps from a script or from a Hermes background run, with Stop, steer, approvals and answers |
| Take over the agent's browser when it's stuck (captcha, 2FA) | **takeover**: a live screencast of the agent's real Chromium. Tap, type, scroll, switch tabs, fill a login from the vault, hand back |
| Drafts you edit, then send | **draft**: To / Cc / Subject / body all editable; Send is the approval |
| Routines with run history and failure alerts | **routines**: Hermes cron jobs with ok/failed history, Run now / Pause, and a push when a job fails |
| Approving several things at once | **inbox**: everything waiting on you in one swipeable stack |
| A library of everything the agent made | **library**: search, type filters, inline preview, send to chat |
| A morning briefing | **today**: calendar, weather, what's waiting on you, plus sections other cards add |
| Secrets that never touch the chat | **vault**: type a credential into a card and it goes straight into the Hermes vault |

Around them: one shared design layer, one shared runtime (a header and a settings face on every card, and a battery
governor), and a small app contract so a new card is one Python file plus one template.

## Things learned the hard way

- **The iOS app keeps every card in a chat alive and reports each one as visible.** Thirty cards polling every 1.5
  seconds made a phone run hot. Cards now poll at full speed only while they are being used, then slow down, then
  stop. Coming back to the app does not wake them.
- **Inputs under 16px make iOS zoom in, and inside the app it never zooms back.** The shared layer forces 16px.
- **Nothing may draw outside the card**, or the frame slides sideways.
- **One static key in every card file was a mistake.** The first version baked a single key into every card; anyone
  who could read one card could start agent runs. Each card now has its own scoped token and the powerful key never
  leaves the server.
- **Stock Hermes asks for approvals.** The first version was built on an install with approvals switched off, so the
  approval path had never run. It now follows the real protocol and is tested against a stub of it.

## Where this came from

This started as an extraction of a working personal install and was then rebuilt to be shared: the core is generic,
everything install-specific lives in `config.json`, and two independent code reviews shaped the security model, the
plugin, and the tests.
