// The Cards card (the store). Made-up catalog for screenshots; hostile strings for the XSS pass.
const req = (id, label, why, ok, optional, section) => ({ id, label, why, ok: !!ok, optional: !!optional, section: section || null });
const card = (name, title, icon, tier, blurb, enabled, requires) => ({ name, title, icon, tier, blurb, enabled, locked: tier === 'core', open: !['job', 'vault', 'calls', 'draft'].includes(name),
  ready: (requires || []).every(r => r.ok || r.optional), requires: requires || [], confirm: null,
  // Calls is core but hidden until it is set up: one quiet line in the store, never a "needs setup" row
  hidden: name === 'calls' && !(requires || []).every(r => r.ok || r.optional), line: name === 'calls' ? 'Calls: phone calls on your behalf (needs Twilio + ElevenLabs)' : '' });
module.exports = {
  demo: () => ({ state: { v: 1, on: 9, total: 13, todo: 1, cards: [
    card('calls', 'Calls', '📞', 'core', 'Have Hermes make a phone call for you. Nothing dials until you tap.', true, [req('twilio', 'Twilio account', 'Places and ends the call.', true), req('elevenlabs', 'ElevenLabs API key', 'The voice that speaks on the call.', true), req('agent', 'ElevenLabs agent', 'The agent that holds the conversation.', false), req('number', 'Phone number', 'The number the call comes from.', false), req('owner_number', 'Your phone number', 'Lets you take the call over.', false, true, 'takeover')]),
    card('cards', 'Cards', '🧩', 'core', 'Switch cards on and off, and see what each one still needs.', true),
    card('job', 'Job card', '⚙️', 'core', 'Live progress for long tasks, with Stop, steer and approvals.', true, [req('api', 'Hermes API server key', 'Lets Hermes hand a whole task to a background run.', true, true)]),
    card('inbox', 'Needs you', '✋', 'core', 'Everything waiting on your OK, from every card, in one stack.', true),
    card('vault', 'Vault', '🔒', 'core', 'Type a password, token or payment card into a one-shot form.', true),
    card('draft', 'Draft', '✉️', 'recommended', 'Every email or reply as an editable draft. Send is the approval.', true),
    card('email', 'Email triage', '📬', 'recommended', 'Your unread mail sorted into reply, read, FYI and junk.', true, [req('api', 'Hermes API server key', 'Triage runs as a background Hermes run.', true), req('mail', 'A mail connection in Hermes', 'Hermes reads your inbox with it.', false)]),
    card('library', 'Library', '📁', 'recommended', 'Search and preview the files your agent made.', true),
    card('routines', 'Routines', '⏱', 'recommended', 'Your scheduled Hermes jobs: history, Run now, Pause.', false),
    card('today', 'Today', '☀️', 'recommended', "What's waiting on you, your calendar and the weather.", true, [req('calendar', 'Calendar', "Shows today's events.", false, true, 'calendar'), req('location', 'Location', 'Shows the weather.', true, true, 'weather')]),
    card('deploys', 'Deploys', '🚀', 'extra', 'Watch deploys, get a push when one fails, roll back with a tap.', false, [req('provider', 'A deploy provider', 'Where your deploys are read from.', false)]),
    card('update', 'Hermes update', '⬆️', 'extra', 'Check for a Hermes update, approve it, roll back if needed.', false, [req('checkout', 'Hermes from a git checkout', 'Updates are pulled with git.', true)]),
    card('prices', 'Price watch', '🏷', 'extra', 'Watch prices, get a push on a drop, buy with an approval.', true, [req('api', 'Hermes API server key', 'Needed for Buy.', true, true, 'buy')]),
    card('health', 'Server health', '🩺', 'extra', 'Disk, memory and services, with fixes behind an approval.', false, [req('hosts', 'An SSH host', 'Adds other machines.', false, true, 'hosts')]),
  ] } }),
  hostile: (E, EVIL) => ({ state: { v: 2, on: 6, total: 6, todo: 6, cards: EVIL.map((t, i) => ({ name: t, title: t, icon: t, tier: ['core', 'recommended', 'extra'][i % 3], blurb: t, enabled: i % 2 === 0, locked: i % 3 === 0, open: true, ready: false, hidden: i === 5, line: t, confirm: i === 1 ? { app: t, title: t, nonce: t, at: 1, items: EVIL.map(u => ({ id: u, label: u, old: u, new: u })) } : null,
    requires: EVIL.map((u, j) => ({ id: u, label: u, why: u, ok: j % 2 === 0, optional: j === 1, section: u })) })) } }),
};
