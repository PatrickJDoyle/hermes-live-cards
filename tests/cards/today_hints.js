// Browser fixture for the Today card with nothing optional connected: the calendar and weather sections shrink to
// the shared runtime's one-line "Set up" hints, and the rest of the card works. Served on the `today` card.
const ITEMS = [
  { id: 'calendar', label: 'Calendar', why: "Shows today's events here.", ok: false, optional: true, section: 'calendar' },
  { id: 'location', label: 'Weather location', why: 'Shows the forecast for where you are.', ok: false, optional: true, section: 'weather' }];
const base = { date: 'Sunday 13 December', waiting: [{ label: 'Draft: Re: Friday plans → sam@example.com', say: 'show the inbox' }],
  sections: [{ id: 'email', title: 'Email', icon: '📬', items: [{ title: '2 emails need a reply', sub: 'Friday plans · Please confirm your appointment', color: '#5e5ce6', say: 'show the email card' }] }] };
module.exports = {
  kind: 'today',
  demo: now => ({ state: { ...base, calendar: null, weather: null }, setup: { app: 'today', title: 'Today', ready: true, items: ITEMS } }),
  faces: {
    // calendar connected (and empty today), weather still to set up
    half: now => ({ state: { ...base, calendar: { events: [], error: null }, weather: null },
      setup: { app: 'today', title: 'Today', ready: true, items: [{ ...ITEMS[0], ok: true }, ITEMS[1]] } }),
  },
};
