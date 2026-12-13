// Hermes update card fixtures. demo: realistic made-up state. hostile: every string hostile. faces: extra states to screenshot.
const incoming = [['a1b2c3d', 'Fix the cron parser for ranges with steps'], ['9f8e7d6', 'Faster startup: load skills lazily'], ['4c5d6e7', 'Vault: support passkeys'], ['1a2b3c4', 'Docs: clearer install notes']].map(c => ({ sha: c[0], subject: c[1] }));
const base = now => ({ loaded: true, head: '7e6d5c4', head_date: '2026-12-01', version: 'Hermes Agent 2.4.0', behind: 4, incoming, dirty: false, error: '', checked: now - 1800,
  running: '', log: [], can_rollback: false, prev: '', pending: null, last: null });
module.exports = {
  demo: now => ({ state: { v: 1, ...base(now) } }),
  hostile: (E, EVIL) => ({ state: { v: 2, loaded: true, head: E(1), head_date: E(0), version: E(3), behind: 9, incoming: EVIL.map(t => ({ sha: t, subject: t })), dirty: true, error: E(1), checked: 1,
    running: '', log: EVIL, can_rollback: true, prev: E(1), pending: null, last: { ok: false, text: E(3) } } }),
  faces: {
    approval: now => ({ state: { v: 3, ...base(now), pending: { id: 'p1', kind: 'update', label: 'Update', title: 'Update Hermes (4 changes)?', command: '/usr/local/bin/hermes update',
      detail: 'Runs the command below on this machine. Hermes is at 7e6d5c4 now.\nRollback plan: if it goes wrong, Roll back returns the checkout to 7e6d5c4 (git reset --hard). Either way Hermes needs a restart to load the change.' } } }),
    running: now => ({ state: { v: 4, ...base(now), running: 'update', log: ['$ /usr/local/bin/hermes update', 'Fetching the latest version...', 'Updating 7e6d5c4..a1b2c3d', 'Installing dependencies...'] } }),
    done: now => ({ state: { v: 5, ...base(now), head: 'a1b2c3d', head_date: '2026-12-12', behind: 0, incoming: [], can_rollback: true, prev: '7e6d5c4', checked: now - 60,
      log: ['$ /usr/local/bin/hermes update', 'Update complete.'], last: { ok: true, kind: 'update', text: 'Updated 7e6d5c4 → a1b2c3d. Restart Hermes to load it.' } } }),
    hostile_approval: (now, E) => ({ state: { v: 6, ...base(now), pending: { id: E(0), kind: E(1), label: E(4), title: E(1), detail: E(3), command: E(0) } } }),
  },
};
