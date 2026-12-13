// Claude usage fixtures. demo: realistic made-up state for screenshots. hostile: every string is hostile.
// faces: extra named states to screenshot (near a limit, expired sign-in, first load).
const W = (now, a, b, c) => [
  { id: 'five_hour', label: 'Current session (5 hours)', pct: a, resets: now + 2 * 3600 + 900 },
  { id: 'seven_day', label: 'This week, all models', pct: b, resets: now + 3 * 86400 + 7200 },
  { id: 'seven_day_opus', label: 'This week, Opus', pct: c, resets: now + 3 * 86400 + 7200 },
];
module.exports = {
  demo: now => ({ state: { v: 1, plan: 'max', windows: W(now, 38, 61, 12), fetched: now - 120, error: null, loading: false } }),
  hostile: (E, EVIL) => ({ state: { v: 2, plan: E(1), error: E(3), fetched: 1, loading: false,
    windows: EVIL.map((t, i) => ({ id: t, label: t, pct: i % 2 ? t : 50 + i * 9, resets: i % 2 ? t : 4102444800 })) } }),
  faces: {
    hot: now => ({ state: { v: 3, plan: 'pro', windows: W(now, 96, 78, 40), fetched: now - 30, error: null, loading: false } }),
    expired: now => ({ state: { v: 4, plan: 'max', windows: W(now, 38, 61, 12), fetched: now - 7200, loading: false,
      error: 'The Claude sign-in on this machine has expired. Open Claude Code there once, then refresh.' } }),
    loading: now => ({ state: { v: 5, plan: '', windows: [], fetched: null, error: null, loading: true } }),
  },
};
