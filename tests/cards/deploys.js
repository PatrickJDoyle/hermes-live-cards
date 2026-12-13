// Deploys card fixtures. demo: realistic made-up state. hostile: every string hostile. faces: extra states to screenshot.
const dep = (now, status, ago, commit, message) => ({ id: 'd' + ago, status, commit, message, started: now - ago, finished: status === 'running' || status === 'queued' ? 0 : now - ago + 90, url: '' });
const base = now => ({ loaded: true, errors: [], running: 1, failed: 1, pending: null, last: null, working: false, targets: [
  { key: 'github:acme/web:7', provider: 'github', app: 'acme/web · Deploy', latest: dep(now, 'failed', 240, 'd4c3b2a1908f7e6d5c4b3a29181716151413121f', 'Add the pricing page'), dots: ['failed', 'ok', 'ok', 'ok', 'failed', 'ok'], action: { kind: 'rollback', label: 'Roll back' } },
  { key: 'coolify:app1', provider: 'coolify', app: 'api', latest: dep(now, 'running', 45, 'f1e2d3c4b5a69788796a5b4c3d2e1f0011223344', 'Speed up search'), dots: ['running', 'ok', 'ok', 'ok'], action: { kind: 'redeploy', label: 'Redeploy' } },
  { key: 'coolify:app2', provider: 'coolify', app: 'docs', latest: dep(now, 'ok', 86400 * 2, '0a1b2c3d4e5f60718293a4b5c6d7e8f901234567', 'Update the install guide'), dots: ['ok', 'ok', 'cancelled', 'ok', 'ok'], action: { kind: 'redeploy', label: 'Redeploy' } }] });
module.exports = {
  demo: now => ({ state: { v: 1, ...base(now) } }),
  hostile: (E, EVIL) => ({ state: { v: 2, loaded: true, running: 1, failed: 1, working: false, errors: EVIL.map(t => ({ provider: t, error: t })),
    targets: EVIL.map((t, i) => ({ key: t, provider: t, app: t, latest: { id: t, status: i % 2 ? t : 'failed', commit: t, message: t, started: 1, finished: 1, url: t }, dots: EVIL, action: { kind: t, label: t } })),
    pending: null, last: { ok: false, text: E(1) } } }),
  faces: {
    approval: now => ({ state: { v: 3, ...base(now), pending: { id: 'p1', kind: 'rollback', label: 'Roll back', title: 'Roll acme/web · Deploy back to 9f8e7d6?',
      detail: 'Re-runs the last successful run on an older commit (9f8e7d6: Fix the header), which deploys that commit again.',
      command: 'POST https://api.github.com/repos/acme/web/actions/runs/102/rerun' } } }),
    hostile_approval: (now, E) => ({ state: { v: 4, ...base(now), pending: { id: E(0), kind: E(1), label: E(4), title: E(1), detail: E(3), command: E(0) } } }),
  },
};
