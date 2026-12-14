// Server health card fixtures. demo: realistic made-up state. hostile: every string hostile. faces: extra states to screenshot.
const local = { id: 'local', name: 'This machine', ok: true, level: 'warn', systemd: true, failed: [],
  disks: [{ mount: '/', pct: 84, level: 'warn', used_h: '67.2 GB', total_h: '80.0 GB' }, { mount: '/data', pct: 41, level: 'ok', used_h: '205.0 GB', total_h: '500.0 GB' }],
  mem: { pct: 58, used_h: '4.6 GB', total_h: '8.0 GB' }, load: { l1: 0.42, cpus: 4 }, services: [{ unit: 'nginx.service', state: 'active' }, { unit: 'postgresql.service', state: 'active' }],
  fixes: [{ fix: 'journal', arg: '', label: 'Trim journal' }, { fix: 'aptclean', arg: '', label: 'Clean package cache' }] };
const hosts = [
  { id: 'ops@web1.example.com', name: 'ops@web1.example.com', ok: true, level: 'red', systemd: true, failed: ['worker.service'], services: [],
    disks: [{ mount: '/', pct: 96, level: 'red', used_h: '38.4 GB', total_h: '40.0 GB' }], mem: { pct: 71, used_h: '2.8 GB', total_h: '4.0 GB' }, load: { l1: 1.8, cpus: 2 },
    fixes: [{ fix: 'restart', arg: 'worker.service', label: 'Restart worker.service' }, { fix: 'journal', arg: '', label: 'Trim journal' }, { fix: 'aptclean', arg: '', label: 'Clean package cache' }] },
  { id: 'backup.example.com', name: 'backup.example.com', ok: false, level: 'red', fixes: [], error: 'ssh: connect to host backup.example.com port 22: Connection timed out' }];
const FP = [{ type: 'ecdsa-sha2-nistp256', fp: 'SHA256:mVPwvezndPv/ARoIadVY98vAC0g+P/5633yTC4d/wXE' }, { type: 'ssh-ed25519', fp: 'SHA256:HbW3g8zUjNSksFbqTiUWPWg2Bq1x8xdGUrliXFzSnUw' }];
const base = () => ({ loaded: true, local, hosts, red: 2, warn: 1, pending: null, last: null, working: false });
module.exports = {
  demo: now => ({ state: { v: 1, ...base() } }),
  hostile: (E, EVIL) => {
    const m = (t, ok) => ({ id: t, name: t, ok, level: t, error: t, systemd: true, failed: EVIL, services: EVIL.map(u => ({ unit: u, state: u })),
      disks: EVIL.map(u => ({ mount: u, pct: u, level: u, used_h: u, total_h: u })), mem: { pct: E(0), used_h: E(1), total_h: E(3) }, load: { l1: E(1), cpus: E(0) },
      fixes: EVIL.map(u => ({ fix: u, arg: u, label: u })) });
    const k = (t, state) => ({ id: t, name: t, ok: false, state, level: t, error: t, tid: t, fixes: [], fps: EVIL.map(u => ({ type: u, fp: u })), was: EVIL });
    return { state: { v: 2, loaded: true, local: m(E(1), true), hosts: EVIL.map((t, i) => m(t, i % 2 === 0)).concat([k(E(1), 'pending'), k(E(0), 'changed')]), red: 6, confirm: 1, warn: 0, pending: null, working: false, last: { ok: false, text: E(1) } } };
  },
  faces: {
    approval: now => ({ state: { v: 3, ...base(), pending: { id: 'p1', label: 'Run it', title: 'Restart worker.service on ops@web1.example.com?',
      detail: 'This exact command runs once, then the card checks again. Nothing else is changed.', command: 'ssh ops@web1.example.com sudo -n systemctl restart worker.service' } } }),
    newhost: now => ({ state: { v: 5, ...base(), confirm: 1, hosts: [{ id: 'ops@db1.example.com', name: 'ops@db1.example.com', ok: false, state: 'pending', level: 'warn', fixes: [], fps: FP, tid: 't1', was: [], error: '' },
      { id: 'cache.example.com', name: 'cache.example.com', ok: false, state: 'pending', level: 'warn', fixes: [], fps: [], tid: '', was: [], error: 'Couldn\'t read this host\'s key. Is it reachable on its SSH port?' }] } }),
    keychanged: now => ({ state: { v: 6, ...base(), hosts: [{ id: 'ops@web1.example.com', name: 'ops@web1.example.com', ok: false, state: 'changed', level: 'red', fixes: [], fps: FP.slice(1), tid: 't2',
      was: ['SHA256:Yx1kq0oGm3n5cJ8RkU2bq7T4hQpWcV9sLd6eZaF0uNw'], error: 'Host key changed. This is not the key you trusted, so nothing was sent to it.' }] } }),
    healthy: now => ({ state: { v: 4, loaded: true, local: { ...local, level: 'ok', disks: local.disks.map(d => ({ ...d, pct: 41, level: 'ok' })), fixes: [] }, hosts: [], red: 0, warn: 0, pending: null, working: false,
      last: { ok: true, text: 'Done: systemctl restart nginx.service\nrestarted nginx.service' } },
      setup: { app: 'health', title: 'Server health', ready: true, items: [{ id: 'hosts', label: 'Other servers over SSH', why: 'Add a host to watch its disks, memory and failed services here too.', ok: false, optional: true, section: 'hosts' }] } }),
  },
};
