// Browser fixtures for the Calls card: made-up content for screenshots (demo + faces) and a hostile pass for XSS.
// Each returns what the card's poll should carry: `state`, and `events` for transcript lines.
const OPEN = 'Hello, this is an AI assistant calling on behalf of Sam Carter.';
const base = { to: '+15550123', name: 'Main Street Dental', disclosure: OPEN, opening: 'I am calling to book an appointment.', question: null, caps: {}, can_takeover: true,
  outcome: null, summary: null, duration: null, success: null, dialled: null, answered: null, note: null, queued: 0,
  brief: 'Book a routine cleaning for Sam Carter next week. Mornings before 10:00 are best; Tuesday or Thursday. If they need a phone number, give 555 0100. Do not agree to any payment.' };
const talk = [['agent', OPEN + ' I am calling to book an appointment.'], ['them', 'Sure. What kind of appointment is it?'],
  ['agent', 'A routine cleaning, next week if possible. Mornings before ten suit best.'], ['them', 'I have Tuesday at 9:30 or Thursday at 8:00.']];
const say = L => L.map(([who, text]) => ({ kind: 'say', who, text }));
const approval = () => ({ state: { v: 1, ...base, status: 'draft' }, events: [] });
const live = now => ({ state: { v: 2, ...base, status: 'live', dialled: now - 58, answered: now - 44, caps: { tell: true, question: true, takeover: true, live_transcript: true },
    question: { id: 'q1', text: 'They have Tuesday at 9:30 or Thursday at 8:00. Which one?', options: ['Tuesday 9:30', 'Thursday 8:00', 'Neither'] } },
  events: [...say(talk), { kind: 'ask', text: 'They have Tuesday at 9:30 or Thursday at 8:00. Which one?' }] });
const summary = now => ({ state: { v: 3, ...base, status: 'ended', outcome: 'completed', success: 'success', duration: 96, dialled: now - 130, answered: now - 110,
    summary: 'Booked a routine cleaning for Tuesday at 9:30 with Dr. Lee. They will send a text reminder the day before. No payment was discussed.' },
  events: [...say(talk), { kind: 'answer', text: 'Tuesday 9:30' }, ...say([['agent', 'Tuesday at 9:30 would be perfect.'], ['them', 'Booked. See you then.'], ['agent', 'Thank you. Goodbye.']]),
    { kind: 'system', text: 'The call has finished.' }] });
module.exports = {
  demo: live,
  faces: { approval, live, summary },
  hostile: (E, EVIL) => ({ state: { v: 9, status: 'live', to: E(0), name: E(1), brief: E(2), disclosure: E(4), opening: E(3), note: E(1), summary: E(3), outcome: E(0), success: E(4), duration: E(0),
      dialled: 1, answered: 1, queued: E(0), can_takeover: true, caps: { tell: true, question: true, takeover: true, live_transcript: true },
      question: { id: E(0), text: E(1), options: EVIL } },
    events: EVIL.map((t, i) => ({ kind: ['say', 'say', 'ask', 'answer', 'steer', 'system'][i % 6], who: i % 2 ? 'agent' : t, text: t })) }),
};
