# Live-card pitfalls (verified on the iOS and desktop apps)

## iOS app frame
- Inputs under 16px make iOS zoom on focus, and inside the Hermes app it never zooms back. The shared layer forces `font-size:max(16px,1em)` and re-asserts the viewport on blur. Keep the viewport meta `width=device-width,initial-scale=1,maximum-scale=1,viewport-fit=cover`.
- Nothing may draw outside the card: outer glows, `scale()` above 1 and big outer shadows get clipped and make the page slide sideways. Shadows ≤14px blur.
- QA gate at 320 and 375px: `document.scrollingElement.scrollWidth <= clientWidth`. (A horizontal snap strip may overflow inside itself; that's fine.)
- Anything that is hidden must be `display:none`, not `visibility:hidden` or off-screen: the frame's height follows the document, and an invisible tall element leaves dead space under the card.
- Button rows on a phone: a 3-column grid with short labels. Six buttons in a flex row overflow at 390px.
- Native pickers (`<select>`, date/time inputs) open outside the card. Draw segmented controls, chips and steppers instead.
- The preview file is read once when the card mounts, and desktop cuts files at 512 KiB. Keep cards small; never inline large data or images.
- The host app injects its own inline scripts (`window.hermes`, height reporting) before `</body>`, so a card's CSP has to allow inline script. Don't tighten it to a nonce.

## Battery
- Every card in a chat's history stays alive and the iOS app reports each one as visible. Without throttling, ~30 cards made ~1 request/s and the phone ran hot.
- Use `G.live` only. It polls at full rate while the card is used, slows, then stops; returning to the app does not wake old cards. Your own timers and fetch loops bypass it.
- A `state()` version that changes on every poll (a timestamp, `time.time()` in an item) keeps a card awake. Hash the content.
- No `backdrop-filter`, no infinite background animations. A finished card should report `done` so it stops for good.
- A media or frame stream must pause itself after a quiet spell, while hidden, and while `G.folded` (see `takeover.html`).
- Cards fold to their header once the user has sent a few more messages (the hub counts them). Post a card in the reply where it matters; an old card is expected to be folded, and tapping it opens it again.

## JS and templates
- `node --check` every template's script: a syntax error renders an empty card.
- Never build inline `onclick='...'` strings. One filename with a quote or backslash in it becomes code. Use `data-*` + `G.on`, and `G.esc()` (which also escapes `'`).
- Flex-column list rows need `flex:0 0 auto`, or `overflow:hidden` rows collapse.
- `G.patch` replaces the whole container: keep async-loaded content (previews) in a separate nested element and cache it, or every poll wipes and refetches it.
- Entrance animations added while animations are paused stay at opacity 0. `G.patch` guards this; don't hand-roll it.
- Track "the user edited this field" per field, and never overwrite a focused or dirty field from a poll.

## Service
- `hub.upd()` bumps `v` on every call. Don't keep your own version counter in meta, and don't call it when nothing changed.
- Prove send paths with a `dry_run: true` flag in the act body, checked before any outside call.
- Seed a watcher's "already seen" set at `startup()` so existing failures don't trigger pushes.
- `hermes cron run|pause|resume` needs stdin from `/dev/null`, or it waits for a TTY. Prefer the HTTP API (`/api/jobs`).
- Timestamps: parse with `datetime.fromisoformat` and keep the offset. Subtracting `time.timezone` is wrong for half the year.
- Start long-lived tasks with `hub.spawn(coro, app="name")` so a reload cancels them instead of doubling them.

## Hermes specifics
- Stock Hermes has `approvals.mode: smart`: background runs really do ask. The approval answer must echo the request's own id and `execution_generation`, or the server answers 400.
- Stock Hermes starts Chromium on a random DevTools port. Read it from `<HERMES_HOME>/cache/browser/chromium-records/*.json` → `user_data_dir/DevToolsActivePort`, never assume 9222.
- A plugin can observe prompts in other sessions (`on_session_prompt`) but only an approval transport may answer one.
- `ctx.post_card` results marked `"certain": false` may have landed: never send a fallback for those.

## Browser takeover
- A static page sends no screencast frame after a (re)start: seed one with `Page.captureScreenshot`.
- Headless Chrome ignores input to a background tab: `Page.bringToFront` + focus emulation before each tap.
- "Phone size" emulation outlives the CDP session: always restore (zero override, clear, touch off) on hand-back and on every tab switch.
- Take the page's origin from `Page.getNavigationHistory`, not from script in the page, before filling a credential.
- Compare origins as (scheme, host, port) with the default port filled in, never as strings: `https://shop.example:443` is `https://shop.example`, and `https://shop.example@evil.example` is `evil.example`.
- Script the hub injects into a page (finding the login fields) runs in an isolated world (`Page.createIsolatedWorld` + `Runtime.evaluate` with its `contextId`). In the page's own world the page can replace `querySelectorAll` or `focus` and watch or misdirect it. No isolated world, no script: never fall back.

## Visual QA
- Browser tools usually block loopback and tailnet addresses, so a `file://` copy of a card shows a red dot. Use the repo's browser tests: they serve real cards from a throwaway hub and stub the state (`tests/browser_test.js`, `CARD_SHOTS=dir` saves screenshots).
