// Browser fixture for the Email triage card: made-up mail for screenshots, hostile strings for the XSS pass.
const item = (id, from, subject, summary, category, why, mins, extra) => now => ({ id, from, subject, summary, category, why,
  received: new Date((now - mins * 60) * 1000).toISOString(), can_reply: category === 'reply', drafted: null, ...(extra || {}) });
const MAIL = [
  item('m1', 'Sam Example <sam@example.com>', 'Friday plans', 'Asks whether Friday at 7pm still works and where to meet.', 'reply', 'A person is waiting on an answer', 25),
  item('m2', 'Front desk <frontdesk@dental.example>', 'Please confirm your appointment', 'Wants a yes or no for Tuesday 09:30 by tomorrow.', 'reply', 'Asks for a confirmation', 140, { drafted: 'draft' }),
  item('m3', 'Project updates <updates@tools.example>', 'Weekly summary: 14 changes', 'Three items are assigned to you; the release moved to Thursday.', 'read', 'Mentions you, no answer needed', 260),
  item('m4', 'Billing <billing@shop.example>', 'Your receipt for order 10482', 'Receipt for the standing desk, 349.00.', 'fyi', 'Receipt', 400),
  item('m5', 'Parcel service <noreply@parcels.example>', 'Out for delivery today', 'Arriving between 13:00 and 15:00.', 'fyi', 'Delivery notice', 520),
  item('m6', 'Deals <deals@shop.example>', '50% off everything this weekend', 'Promotion.', 'junk', 'Promotion', 700),
];
const state = (now, over) => { const items = MAIL.map(f => f(now));
  return { state: { v: 1, status: 'idle', step: '', ts: now - 420, error: null, items, hidden: 2, can_draft: true, mail_tool: 'Composio Gmail',
    counts: { reply: 2, read: 1, fyi: 2, junk: 1 }, ...(over || {}) } }; };
module.exports = {
  demo: now => state(now),
  hostile: (E, EVIL) => ({ state: { v: 1, status: 'failed', step: E(1), ts: 1, error: E(3), hidden: 3, can_draft: true, mail_tool: E(1), counts: {},
    items: EVIL.map((t, i) => ({ id: t, from: t, subject: t, summary: t, why: t, received: t, category: ['reply', 'read', 'fyi', 'junk', t, 'reply'][i], can_reply: true, drafted: i % 2 ? t : null })) } }),
  faces: {
    running: now => state(now, { status: 'running', step: 'Listing unread mail' }),
    first: now => ({ state: { v: 2, status: 'idle', step: '', ts: 0, error: null, items: [], hidden: 0, can_draft: true, mail_tool: 'Composio Gmail', counts: {} } }),
    clear: now => ({ state: { v: 3, status: 'idle', step: '', ts: now - 60, error: null, items: [], hidden: 0, can_draft: true, mail_tool: 'Composio Gmail', counts: {} } }),
    failed: now => state(now, { status: 'failed', error: "Hermes didn't answer with a list of emails. Try again." }),
    setup: now => ({ setup: { app: 'email', title: 'Email triage', ready: false, items: [
      { id: 'api', label: 'Hermes API server key', why: "Triage runs as a background Hermes job, which needs Hermes' API server.", ok: true, optional: false, section: null },
      { id: 'mail', label: 'A mail connection in Hermes', why: 'Hermes reads your unread mail with its own mail tool; this card has no mailbox access itself.', ok: false, optional: false, section: null }] } }),
  },
};
