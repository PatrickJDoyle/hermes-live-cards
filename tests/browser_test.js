// Browser-level tests for the shared card runtime, run in headless Chromium against a real throwaway hub.
// Started by tests/test_browser.py, which passes everything in CARD_TEST (JSON). Needs playwright-core.
//   governor  : full rate only while used, then slow, then zero requests; resume wakes nobody; running jobs keep a floor
//   xss       : hostile strings in every field render as text; no inline handlers exist; nothing executes
//   layout    : no horizontal overflow, every input >= 16px, header ~36px, at 320/375/960, both faces, light + dark
//   settings  : flip in place, save through the card's own action, apply live to another copy, "just this card"
//   setup     : the "Set up" face of every card that has requirements, the per-section hints, the switched-off face
//   store     : the Cards card: tiers, real toggles against the hub (no restart), setup from the store
//   confirm   : the sensitive-setup confirm face (old value next to new), applied only by a tap
//   calls     : the Calls card's approval, live and summary faces
// Per-card content lives in tests/cards/<name>.js: { demo, hostile, faces } (made-up demo copy and hostile strings).
const T = JSON.parse(process.env.CARD_TEST);
const { chromium } = require(T.playwright);
const fs = require('fs'), path = require('path');
let failed = 0, passed = 0;
const ok = (c, name, detail) => { c ? passed++ : failed++; console.log((c ? 'ok   ' : 'FAIL ') + name + (c || !detail ? '' : '  -> ' + detail)); };
const sleep = ms => new Promise(r => setTimeout(r, ms));
const THEME = dark => `:root{${dark ? '--foreground:#f2f2f7;--muted-foreground:#98989f;--border:rgba(255,255,255,.14);--card:#1c1c1e' :
  '--foreground:#0b0b0f;--muted-foreground:#6e6e78;--border:rgba(0,0,0,.12);--card:#f4f4f6'}}html{background:${dark ? '#000' : '#fff'}}body{font-family:-apple-system,system-ui,sans-serif;font-size:15px}`;

const EVIL = [`x');window.__xss=1;//`, `"><img src=x onerror="window.__xss=1">`, `\\');window.__xss=1;//`, `<script>window.__xss=1</script>`, `' onclick='window.__xss=1`, `javascript:window.__xss=1`];
const E = i => EVIL[i % EVIL.length];
const now = () => Date.now() / 1000;

// Realistic, made-up content for the screenshots (the "stubbed copy").
const DEMO = {
  job: () => ({ top: { title: 'Comparing 12 laptops', subtitle: 'prices + reviews', phase: 'running', started: now() - 95, progress: { pct: 62, label: 'Reading reviews' },
      approval: { description: 'Order the ThinkBook 14 for 1,249?', command: 'checkout --confirm', choices: ['once', 'session', 'deny'] },
      actions: [{ id: 'skip', label: 'Skip this shop', style: 'ghost' }] },
    events: [{ kind: 'system', text: 'Starting…' }, { kind: 'step', text: 'Searching 6 shops', call: 'a' }, { kind: 'step_done', call: 'a', state: 'ok' },
      { kind: 'step', text: 'Checking stock and delivery dates', call: 'b' }, { kind: 'step_done', call: 'b', state: 'ok' }, { kind: 'steer', text: 'ignore refurbished ones' },
      { kind: 'step', text: 'Reading reviews for the top 3', call: 'c' }] }),
  today: () => ({ state: { date: 'Sunday 13 December', waiting: [{ label: 'Draft: Re: Friday plans → sam@example.com', say: 'show the inbox' }, { label: 'Hermes job: 2 things need your OK', say: 'show the inbox' }],
      calendar: { events: [{ title: 'Dentist', time: '09:30', where: 'Main Street Dental' }, { title: 'Team sync', time: '11:00', where: '' }, { title: 'Pick up parcel', time: 'All day', where: 'Post office' }] },
      sections: [{ id: 'deliveries', title: 'Deliveries', icon: '📦', items: [{ title: 'Standing desk', sub: 'Out for delivery', time: '14:00', color: '#30d158' }, { title: 'Monitor arm', sub: 'Delayed', time: 'Tue', alert: true, avatar: 'M', color: '#ff9f0a' }] }],
      weather: { place: 'Home', data: { now: 7.4, now_code: 3, max: 9, min: 2, pop: 40, strip: [0, 1, 2, 3, 4, 5, 6, 7].map(i => ({ t: String(15 + i).padStart(2, '0') + ':00', temp: 7 - i * .5, code: [3, 61, 61, 2, 1, 0, 0, 0][i] })) } } } }),
  routines: () => ({ state: { total: 5, failing: 1, source: 'Hermes API', jobs: [
      { id: 'j1', name: 'Morning brief', schedule: 'daily at 07:00', ok: true, paused: false, protected: false, next_run: 'in 9h', next_ts: now() + 32400, last_run: '15h ago', dots: [1, 1, 1, 1, 1, 1].map(o => ({ ok: !!o })) },
      { id: 'j2', name: 'Inbox triage', schedule: 'weekdays at 08:30, 13:30', ok: false, paused: false, protected: false, next_run: 'in 11h', next_ts: now() + 40000, last_run: '2h ago', last_error: 'exit code 127: fetch_mail.sh: command not found',
        fix_hint: 'A script path is broken on this machine: check it still exists.', dots: [1, 1, 0, 1, 0, 0].map(o => ({ ok: !!o })) },
      { id: 'j3', name: 'Weekly backup check', schedule: 'Sun at 03:00', ok: true, paused: true, protected: false, next_run: null, last_run: '6d ago', dots: [1, 1, 1].map(o => ({ ok: !!o })) },
      { id: 'j4', name: 'Price watch', schedule: 'every 6h at :15', ok: true, paused: false, protected: false, next_run: 'in 2h', next_ts: now() + 7200, last_run: '4h ago', dots: [1, 1, 1, 1, 1, 1].map(o => ({ ok: !!o })) },
      { id: 'j5', name: 'Payroll export', schedule: 'monthly on the 1st at 06:00', ok: true, paused: false, protected: true, next_run: 'in 18d', next_ts: now() + 1.5e6, last_run: '12d ago', dots: [1, 1].map(o => ({ ok: !!o })) }] } }),
  inbox: () => ({ state: { n: 3, items: [
      { id: 'a', app: 'run', app_label: 'Laptop order', can_show: true, title: 'Order the ThinkBook 14 for 1,249?', why: 'From shop.example · delivery Thursday · card ending 4242', updated: now() - 60, low_risk: false,
        actions: [{ label: 'Deny', action: 'approval', style: 'red', tap: false }, { label: 'Allow once', action: 'approval', style: 'green', tap: true }] },
      { id: 'b', app: 'draft', app_label: 'Draft', can_show: true, title: 'Re: Friday plans → sam@example.com', why: 'Hi Sam,\n\nFriday works. Shall we say 7pm at the usual place?', updated: now() - 300, low_risk: false,
        actions: [{ label: 'Discard', action: 'discard', style: 'ghost', tap: false }, { label: 'Send', action: 'send', style: 'green', tap: true }] },
      { id: 'c', app: 'hello', app_label: 'Photo sorter', can_show: true, title: 'Move 214 screenshots to an album?', why: 'Nothing is deleted.', updated: now() - 900, low_risk: true,
        actions: [{ label: 'Skip', action: 'noop', style: 'ghost', tap: false }, { label: 'Allow', action: 'noop', style: 'green', low_risk: true, tap: false }] }] } }),
  library: () => ({ state: { n: 6, items: [['Q4 budget summary.xlsx', 'xlsx', 48211], ['Laptop comparison.md', 'md', 5120], ['flight-options.csv', 'csv', 1900], ['Garden plan.pdf', 'pdf', 880000], ['kitchen-moodboard.png', 'img', 2400000], ['report.html', 'html', 30100]]
      .map((f, i) => ({ id: 'f' + i, name: f[0], ext: f[1], size: f[2], size_h: f[2] > 1e6 ? (f[2] / 1048576).toFixed(1) + 'MB' : (f[2] / 1024).toFixed(1) + 'KB', mtime: now() - i * 86400, date: '2026-12-' + String(13 - i).padStart(2, '0'), folder: i % 2 ? 'Reports' : 'Scratch' })) } }),
  draft: () => ({ state: { v: 3, to: 'sam@example.com', cc: '', subject: 'Re: Friday plans', body: 'Hi Sam,\n\nFriday works for me. Shall we say 7pm at the usual place?\n\nThanks', thread_id: 't1', status: 'draft', attachments: [{ name: 'menu.pdf' }] } }),
  vault: () => ({ state: { v: 1, phase: 'waiting', kind: 'login', origin: 'https://shop.example', label: 'Shop account', expires: now() + 1500 } }),
  takeover: () => ({ state: { v: 'x', phase: 'error', reason: "Can't reach the agent's browser: no Hermes browser is running" } }),
};

// Cards added in 1.1 bring their own fixtures (tests/cards/<name>.js).
const FIX = {};
for (const f of fs.readdirSync(path.join(__dirname, 'cards')).filter(f => f.endsWith('.js'))) FIX[path.basename(f, '.js')] = require(path.join(__dirname, 'cards', f));
const NEW = Object.keys(FIX).filter(k => FIX[k].hostile && T.cards[k]).sort();      // cards with a full fixture and an open card
for (const k of NEW) DEMO[k] = () => FIX[k].demo(now());

// Hostile content for the XSS pass: every string a server could ever send.
const HOSTILE = {
  job: () => ({ top: { title: E(0), subtitle: E(1), phase: 'running', error: E(2), progress: { pct: 50, label: E(3) }, approval: { description: E(0), command: E(4), payload: E(1), choices: [E(0), E(4), 'deny'] },
      actions: [{ id: E(0), label: E(4), style: E(4) }], result: { summary: E(3), fields: { [E(1)]: E(0) } } }, events: EVIL.map((t, i) => ({ kind: ['step', 'log', 'steer', 'error', 'system', 'answer'][i], text: t, call: t })) }),
  jobq: () => ({ top: { title: 'q', phase: 'running', question: { text: E(1), options: EVIL } }, events: [] }),
  today: () => ({ state: { date: E(1), waiting: EVIL.map(t => ({ label: t, say: t })), calendar: { events: EVIL.map(t => ({ title: t, time: t, where: t })) },
      sections: EVIL.map(t => ({ id: t, title: t, icon: t, note: t, say: t, items: EVIL.map(u => ({ title: u, sub: u, time: u, say: u, color: u, avatar: u })) })), weather: { place: E(1), data: { now: 1, now_code: E(0), max: 1, min: 1, pop: E(1), strip: [{ t: E(1), temp: 1, code: E(0) }] } } } }),
  routines: () => ({ state: { total: 6, failing: 6, source: E(1), jobs: EVIL.map((t, i) => ({ id: t, name: t, schedule: t, ok: false, paused: i === 1, protected: i === 2, next_run: t, last_run: t, last_error: t, fix_hint: t, dots: [{ ok: false }] })) } }),
  inbox: () => ({ state: { n: 6, items: EVIL.map((t, i) => ({ id: t, app: t, app_label: t, can_show: true, title: t, why: t, color: t, low_risk: true, actions: [{ label: t, action: t, style: t, low_risk: true, tap: i % 2 === 0 }, { label: t, action: 'noop', style: t, tap: false }] })) } }),
  library: () => ({ state: { n: 6, items: EVIL.map((t, i) => ({ id: 'id' + i, name: t + '.md', ext: 'md', size: 1, size_h: t, mtime: 1, date: t, folder: t })) } }),
  draft: () => ({ state: { v: 1, to: E(1), cc: E(0), subject: E(3), body: E(1), status: 'draft', note: E(3), attachments: EVIL.map(t => ({ name: t })) } }),
  vault: () => ({ state: { v: 1, phase: 'saved', kind: 'login', origin: E(1), label: E(3), saved_label: E(1), identifier: E(3), handle: E(0) } }),
  takeover: () => ({ state: { v: 'x', phase: 'live', reason: E(1), host: E(1), title: E(3), browser: E(0), target: E(0), tabs: EVIL.map(t => ({ id: t, host: t, title: t })), browsers: EVIL.map(t => ({ id: t, label: t })), phone: true } }),
};

async function stub(page, cid, make) {
  // the real hub answers (auth, settings), then the card state is swapped for our content
  await page.route(u => u.pathname === '/k/' + cid, async route => {
    if (route.request().method() !== 'GET') return route.continue();
    let j; try { j = await (await route.fetch()).json(); } catch (e) { return route.abort(); }
    const d = make();
    Object.assign(j, d.top || {});
    if (d.events && new URL(route.request().url()).searchParams.get('since') === '0') { j.events = d.events.map(e => ({ t: now(), ...e })); j.n = d.events.length; }
    else if (d.events) { j.events = []; j.n = d.events.length; }
    if (d.state) { j.state = d.state; delete j.setup; delete j.off; }     // stubbed content: the card is "set up"
    if (d.setup) j.setup = d.setup;
    if (d.off) { j.off = d.off; delete j.state; }
    await route.fulfill({ json: j, headers: { 'access-control-allow-origin': '*' } });
  });
}

async function open(browser, file, { width = 375, dark = false, clock = false, hermes = false } = {}) {
  const ctx = await browser.newContext({ viewport: { width, height: 900 }, colorScheme: dark ? 'dark' : 'light', deviceScaleFactor: 2 });
  const page = await ctx.newPage();
  page.errors = [];
  page.on('pageerror', e => page.errors.push(e.message));
  page.on('console', m => { if (m.type() === 'error' && !/Failed to load resource|ERR_/.test(m.text())) page.errors.push(m.text()); });
  await page.addInitScript(({ css, hermes }) => {
    document.addEventListener('DOMContentLoaded', () => { const st = document.createElement('style'); st.textContent = css; document.head.prepend(st); });
    if (hermes) window.hermes = { send: (t, o) => { (window.__sent = window.__sent || []).push(t); (window.__opts = window.__opts || []).push(o || null); return Promise.resolve({ ok: true }); } };
  }, { css: THEME(dark), hermes });
  if (clock) await page.clock.install();
  page.polls = [];
  const id = path.basename(file, '.html').replace(/\.[0-9a-f]{6}$/, '');      // <cid>.<post>.html: each posting has its own file
  page.on('request', r => { const u = new URL(r.url()); if (r.method() === 'GET' && u.pathname === '/k/' + id) page.polls.push(Date.now()); });
  // requests still in flight: the fake clock must not run ahead of a real round-trip (a 100ms answer is 8 fake seconds)
  page.inflight = 0;
  page.on('request', () => page.inflight++);
  for (const ev of ['requestfinished', 'requestfailed']) page.on(ev, () => { page.inflight = Math.max(0, page.inflight - 1); });
  page.file = file; page.cid = id;
  return page;
}
const go = async (page, settle = 900) => { await page.goto('file://' + page.file); await page.waitForTimeout(settle); };
// advance fake time in 1s steps, letting real network round-trips land in between
const settled = async page => { for (let t = 0; page.inflight > 0 && t < 3000; t += 5) await sleep(5); await sleep(12); };
async function advance(page, seconds) { for (let i = 0; i < seconds; i++) { await page.clock.runFor(1000); await settled(page); } await sleep(60); }
const count = (page, fn) => { const a = page.polls.length; return fn().then(() => page.polls.length - a); };
const setVisible = (page, v) => page.evaluate(v => { Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => v ? 'visible' : 'hidden' }); document.dispatchEvent(new Event('visibilitychange')); }, v);

async function governor(browser) {
  let p = await open(browser, T.cards.today.card, { clock: true }); await go(p, 300);
  await advance(p, 2);
  ok(await p.evaluate(() => G.status) === 'live' && await p.$('.g-live.live'), 'governor: a fresh card is live (green dot)');
  const hot = await count(p, () => advance(p, 50));
  ok(hot >= 18 && hot <= 28, 'governor: full rate while fresh (2s poll)', hot + ' polls in 50s');
  await advance(p, 15);
  const slow = await count(p, () => advance(p, 100));
  ok(slow >= 4 && slow <= 6, 'governor: slows to one poll per 20s after a minute idle', slow + ' polls in 100s');
  await advance(p, 30);
  const stopped = await count(p, () => advance(p, 300));
  ok(stopped === 0, 'governor: stops completely after 3 idle minutes (0 requests in 5 min)', stopped + ' polls');
  ok(await p.evaluate(() => G.status) === 'asleep' && !(await p.$('.g-live.live')) && await p.evaluate(() => document.documentElement.classList.contains('g-off')), 'governor: asleep = grey dot, animations paused');
  ok(/^updated \d\d:\d\d/.test(await p.textContent('.g-hupd')), 'header: an asleep card shows the time it was last updated', await p.textContent('.g-hupd'));
  // returning to the app: every card gets visibilitychange. One look, then back to sleep.
  await setVisible(p, false); await advance(p, 20); await setVisible(p, true);
  const woke = await count(p, () => advance(p, 8));
  const after = await count(p, () => advance(p, 240));
  ok(woke === 1 && after === 0, 'governor: app resume = exactly one refresh, then quiet (no 3-minute re-heat)', `${woke} then ${after}`);
  await setVisible(p, false); const hid = await count(p, () => advance(p, 60)); await setVisible(p, true); await advance(p, 6);
  ok(hid === 0, 'governor: nothing is requested while hidden', hid + ' polls');
  await p.dispatchEvent('.g-card', 'pointerdown');
  const touched = await count(p, () => advance(p, 12));
  ok(touched >= 4, 'governor: a touch wakes the card at once and it polls at full rate again', touched + ' polls in 12s');
  await p.context().close();

  // running job: never frozen. Slow floor instead of a stop; stops for good once the job is finished.
  p = await open(browser, T.cards.runjob.card, { clock: true }); await go(p, 300);
  await advance(p, 200);
  const floor = await count(p, () => advance(p, 300));
  ok(floor >= 8 && floor <= 12, 'governor: a running job keeps a 30s floor after the idle stop (not frozen)', floor + ' polls in 5 min');
  ok(await p.evaluate(() => G.status) === 'live', 'governor: a running job card still reads live');
  await fetch(T.url + '/api/emit/' + p.cid, { method: 'POST', headers: { 'X-Admin-Key': T.admin, 'Content-Type': 'application/json' }, body: JSON.stringify({ type: 'result', summary: 'done' }) });
  await advance(p, 70);      // the floor has backed off to 60s by now
  ok(await p.evaluate(() => document.querySelector('#res .s') && document.querySelector('#res .s').textContent) === 'done', 'governor: the floor poll picks up the result');
  const done = await count(p, () => advance(p, 300));
  ok(done === 0, 'governor: a finished job stops polling for good', done + ' polls');
  await p.context().close();

  // a card whose version changes on every single poll must still go quiet
  p = await open(browser, T.cards.library.card, { clock: true });
  let v = 0;
  await stub(p, 'library', () => ({ state: { v: ++v, n: 0, items: [] } }));
  await go(p, 300);
  await advance(p, 420);
  const noisy = await count(p, () => advance(p, 300));
  ok(noisy === 0, 'governor: a card whose version changes every poll still goes quiet', noisy + ' polls in 5 min, after 7 min');
  await p.context().close();

  // battery saver from the cog feeds the governor
  p = await open(browser, T.cards.inbox.card, { clock: true }); await go(p, 300); await advance(p, 2);
  await p.click('[data-g=cog]'); await advance(p, 1);
  await p.click('[data-set=refresh][data-v=saver]'); await advance(p, 2);
  await p.click('[data-g=done]'); await advance(p, 1);
  const s1 = await count(p, () => advance(p, 16));
  await advance(p, 100);
  const s2 = await count(p, () => advance(p, 200));
  ok(s1 >= 3 && s1 <= 5 && s2 === 0, 'settings: "Battery saver" halves the rate and stops after 90s', `${s1} polls in 16s, then ${s2}`);
  await p.click('[data-g=cog]'); await advance(p, 1); await p.click('[data-set=refresh][data-v=normal]'); await advance(p, 2);
  await p.context().close();

  p = await open(browser, T.cards.today.card); await go(p);
  ok(await p.evaluate(() => [fetch, setInterval, clearInterval, setTimeout].every(f => /\[native code\]/.test(Function.prototype.toString.call(f)))),
    'governor: fetch / setInterval / clearInterval are not monkey-patched');
  await p.context().close();
}

async function xss(browser) {
  const kinds = [['job', 'job'], ['jobq', 'job'], ['today', 'today'], ['routines', 'routines'], ['inbox', 'inbox'], ['library', 'library'], ['draft', 'draft'], ['vault', 'vault'], ['takeover', 'takeover']];
  for (const k of NEW) { HOSTILE[k] = () => FIX[k].hostile(E, EVIL); kinds.push([k, k]); }
  // hostile strings in the Set up face, the hints and the switched-off face too (they are drawn by the shared runtime)
  HOSTILE.setupface = () => ({ setup: { app: E(0), title: E(1), ready: false, items: EVIL.map((t, i) => ({ id: t, label: t, why: t, ok: i % 2 === 0, optional: i === 3, section: t })) } });
  HOSTILE.hints = () => ({ ...DEMO.today(), setup: { app: 'today', title: E(1), ready: true, items: [{ id: 'calendar', label: E(1), why: E(3), ok: false, optional: true, section: 'calendar' }, { id: 'x', label: E(0), why: E(4), ok: false, optional: true, section: E(1) }] } });
  HOSTILE.offface = () => ({ off: { app: E(0), title: E(1) } });
  // the confirm face (a sensitive setup change waiting for a tap) and the push note are drawn by the shared runtime as well
  HOSTILE.confirmface = () => ({ ...DEMO.today(), top: { confirm: { app: E(0), title: E(1), nonce: E(4), at: 1, items: EVIL.map(t => ({ id: t, label: t, old: t, new: t })) }, push: { ok: false, why: E(1) } } });
  kinds.push(['setupface', 'update'], ['hints', 'today'], ['offface', 'update'], ['confirmface', 'today']);
  for (const [name, card] of kinds) {
    const p = await open(browser, T.cards[card].card, { hermes: true });
    await stub(p, T.cards[card].id, () => HOSTILE[name]());
    await p.route(u => u.pathname.startsWith('/x/library/file'), r => r.fulfill({ json: { text: EVIL.join('\n') }, headers: { 'access-control-allow-origin': '*' } }));
    await go(p, 1100);
    // press everything: toggles, tabs, rows, every data-* button (POSTs are swallowed so nothing real happens)
    await p.route(u => /\/act\/(?!settings)/.test(u.pathname), r => r.request().method() === 'POST' ? r.fulfill({ body: 'ok', headers: { 'access-control-allow-origin': '*' } }) : r.continue());
    for (const sel of ['[data-toggle]', '[data-type]', '#tabs button', '[data-nav]', '[data-say]', '[data-a]', '[data-act]', '[data-i]', '[data-tab]', '[data-b]', '[data-send]', '[data-row]', '[data-tog]', '[data-su]', '[data-g=setup]', '[data-id]', '[data-x]', '[data-show]', '[data-cf]', '[data-qopen]']) {
      const els = await p.$$(sel);
      for (const el of els.slice(0, 8)) { try { await el.click({ timeout: 300, force: true }); } catch (e) { } }
    }
    await p.waitForTimeout(400);
    const r = await p.evaluate(() => ({ xss: window.__xss, handlers: [...document.querySelectorAll('*')].filter(e => [...e.attributes].some(a => /^on/i.test(a.name))).length,
      imgs: document.querySelectorAll('img[src="x"]').length, scripts: [...document.querySelectorAll('.g-front script')].length, text: document.querySelector('.g-front').textContent.length }));
    ok(r.xss === undefined && r.handlers === 0 && r.imgs === 0 && r.scripts === 0 && r.text > 20, `xss: ${name} card renders hostile strings as text`, JSON.stringify(r) + ' ' + p.errors.join('|'));
    await p.context().close();
  }
  // the CSP really is enforced: an injected inline fetch to another origin is blocked
  const p = await open(browser, T.cards.today.card); await go(p);
  const blocked = await p.evaluate(() => fetch('http://127.0.0.1:9/exfil').then(() => 'sent', e => 'blocked'));
  const img = await p.evaluate(() => new Promise(res => { const i = new Image(); i.onload = () => res('loaded'); i.onerror = () => res('blocked'); i.src = 'http://127.0.0.1:9/x.png'; setTimeout(() => res('blocked'), 800); }));
  ok(blocked === 'blocked' && img === 'blocked', 'csp: the card cannot reach any origin but its hub', blocked + ' / ' + img);
  await p.context().close();
}

async function layout(browser) {
  const shots = T.shots; if (shots) fs.mkdirSync(shots, { recursive: true });
  const kinds = ['job', 'today', 'routines', 'inbox', 'library', 'draft', 'vault', 'takeover', ...NEW];
  const problems = [];
  for (const kind of kinds) for (const width of [320, 375, 960]) for (const dark of [false, true]) {
    if (width === 320 && dark) continue;
    const p = await open(browser, T.cards[kind].card, { width, dark });
    await stub(p, T.cards[kind].id, () => DEMO[kind]());
    await go(p, 1500);
    if (kind === 'routines') { const r = await p.$('[data-toggle=j2]'); if (r) await r.click(); await p.waitForTimeout(450); }
    for (const face of ['front', 'back']) {
      if (face === 'back') { await p.click('[data-g=cog]'); await p.waitForSelector('.g-flip.at-back'); await p.waitForTimeout(150); }   // measure after the flip has finished
      const m = await p.evaluate(() => {
        const vis = e => e.offsetParent !== null && getComputedStyle(e).visibility !== 'hidden';
        const se = document.scrollingElement, hdr = [...document.querySelectorAll('.g-hdr')].filter(vis)[0];
        const face = document.querySelector('.g-flip.at-back') ? document.querySelector('.g-back') : document.querySelector('.g-front');
        return { sw: se.scrollWidth, cw: se.clientWidth, hdr: hdr ? hdr.getBoundingClientRect().height : 0,
          small: [...document.querySelectorAll('input,textarea,select')].filter(vis).filter(e => parseFloat(getComputedStyle(e).fontSize) < 16).map(e => e.id || e.dataset.set || e.className),
          wide: [...face.querySelectorAll('*')].filter(vis).filter(e => { const r = e.getBoundingClientRect(); return r.right > se.clientWidth + 1 && !e.closest('.wx,.tabs,.g-snap,table,pre') }).map(e => e.className || e.tagName).slice(0, 4),
          title: (hdr && hdr.querySelector('.g-htitle') || {}).textContent, cog: !!document.querySelector('.g-front [data-g=cog]'), dot: !!(hdr && hdr.querySelector('.g-live')), upd: !!(hdr && hdr.querySelector('.g-hupd')),
          faceH: face.getBoundingClientRect().height, docH: Math.max(document.body.scrollHeight, document.body.getBoundingClientRect().height),
          hiddenFace: [...document.querySelectorAll('.g-face')].filter(f => f !== face && f.getBoundingClientRect().height > 0).length };
      });
      const tag = `${kind} ${face} ${width}px ${dark ? 'dark' : 'light'}`;
      if (m.sw > m.cw) problems.push(`${tag}: horizontal overflow ${m.sw} > ${m.cw}`);
      if (m.wide.length) problems.push(`${tag}: elements past the right edge: ${m.wide.join(', ')}`);
      if (m.small.length) problems.push(`${tag}: inputs under 16px: ${m.small.join(', ')}`);
      if (Math.abs(m.hdr - 36) > 2) problems.push(`${tag}: header is ${m.hdr}px, want ~36`);
      if (face === 'front' && !(m.cog && m.dot && m.upd && m.title)) problems.push(`${tag}: header is missing parts ${JSON.stringify(m)}`);
      if (m.hiddenFace) problems.push(`${tag}: the face that is not showing still takes up space`);
      if (m.docH > m.faceH + 40) problems.push(`${tag}: ${Math.round(m.docH - m.faceH)}px of dead space under the card`);
      if (p.errors.length) problems.push(`${tag}: page errors ${p.errors.join(' | ')}`);
      if (shots && width !== 320) await p.screenshot({ path: path.join(shots, `${kind}-${face}-${width}-${dark ? 'dark' : 'light'}.png`), fullPage: true });
    }
    await p.context().close();
  }
  ok(problems.length === 0, `layout: ${kinds.length} cards x 320/375/960 x light/dark x front/back: no overflow, inputs >= 16px, 36px header`, '\n   ' + problems.slice(0, 14).join('\n   '));
}

// One measured look at whatever the page shows now: overflow, small inputs, dead space, page errors. Optional screenshot.
async function measure(p, tag, problems, shot) {
  const m = await p.evaluate(() => {
    const vis = e => e.offsetParent !== null && getComputedStyle(e).visibility !== 'hidden';
    const se = document.scrollingElement, face = document.querySelector('.g-front');
    return { sw: se.scrollWidth, cw: se.clientWidth,
      small: [...document.querySelectorAll('input,textarea,select')].filter(vis).filter(e => parseFloat(getComputedStyle(e).fontSize) < 16).map(e => e.id || e.className),
      wide: [...face.querySelectorAll('*')].filter(vis).filter(e => { const r = e.getBoundingClientRect(); return r.right > se.clientWidth + 1 && !e.closest('.wx,.tabs,.g-snap,table,pre') }).map(e => e.className || e.tagName).slice(0, 4),
      faceH: face.getBoundingClientRect().height, docH: Math.max(document.body.scrollHeight, document.body.getBoundingClientRect().height) };
  });
  if (m.sw > m.cw) problems.push(`${tag}: horizontal overflow ${m.sw} > ${m.cw}`);
  if (m.wide.length) problems.push(`${tag}: elements past the right edge: ${m.wide.join(', ')}`);
  if (m.small.length) problems.push(`${tag}: inputs under 16px: ${m.small.join(', ')}`);
  if (m.docH > m.faceH + 40) problems.push(`${tag}: ${Math.round(m.docH - m.faceH)}px of dead space under the card`);
  if (p.errors.length) problems.push(`${tag}: page errors ${p.errors.join(' | ')}`);
  if (T.shots && shot) { fs.mkdirSync(T.shots, { recursive: true }); await p.screenshot({ path: path.join(T.shots, shot + '.png'), fullPage: true }); }
}
const VIEWS = [[375, false], [375, true], [960, false], [960, true]];
const vtag = (w, dark) => `${w}-${dark ? 'dark' : 'light'}`;

// The "Set up" face: what a card shows when its app still needs something. No stubbing of the card here: T.bare is a
// hub with nothing configured, so every checklist below is the real one.
async function setupFaces(browser) {
  const problems = [];
  for (const [name, c] of Object.entries(T.bare)) {
    for (const [width, dark] of VIEWS) {
      const p = await open(browser, c.card, { width, dark, hermes: true });
      await go(p, 1300);
      const tag = `setup ${name} ${vtag(width, dark)}`;
      const r = await p.evaluate(() => {
        const vis = e => e.offsetParent !== null;
        const card = document.querySelector('.g-front .g-card');
        return { h: (document.querySelector('.g-su-h') || {}).textContent, items: [...document.querySelectorAll('.g-su-it')].map(e => ({ cls: e.className.replace('g-su-it ', ''), mark: !!e.querySelector('.g-su-m svg'), label: e.querySelector('b').textContent, why: (e.querySelector('small') || {}).textContent || '' })),
          btn: (document.querySelector('[data-g=setup]') || {}).textContent, body: [...card.children].filter(vis).map(e => e.className.split(' ')[0]), note: (document.querySelector('.g-su-note') || {}).textContent || '',
          blocked: G.blocked, state: G.state, text: card.textContent };
      });
      const want = c.items;
      const good = r.h === 'Set up ' + c.title && r.items.length === want.length && r.items.every((it, i) => it.mark && it.why && it.cls === (want[i].ok ? 'ok' : want[i].optional ? 'opt' : 'no'))
        && r.btn === 'Set this up with Hermes' && JSON.stringify(r.body) === '["g-hdr","g-su"]' && r.blocked && r.state === null && /Hermes settings, never into the chat/.test(r.note) && !/undefined|null|NaN|Traceback|error/i.test(r.text);
      if (!good) problems.push(`${tag}: ${JSON.stringify(r).slice(0, 500)}`);
      await measure(p, tag, problems, `setup-${name}-${vtag(width, dark)}`);
      if (width === 375 && !dark) {
        await p.click('[data-g=setup]'); await p.waitForTimeout(250);
        const s = await p.evaluate(() => ({ sent: window.__sent || [], opts: window.__opts || [], toast: (document.querySelector('.g-toast') || {}).textContent }));
        const t = s.sent[0] || '';
        const firstMissing = want.find(i => !i.ok).label;
        if (!(s.sent.length === 1 && t.length <= 480 && t.includes('card_setup app: ' + name) && t.includes(firstMissing.slice(0, 20)) && t.includes('references/setup.md') && t.includes('plugin settings') && /never typed in chat/.test(t)
          && s.opts[0] && s.opts[0].hidden === true && /walk you through/.test(s.toast))) problems.push(`${tag}: the setup turn is wrong: ${JSON.stringify(s)}`);
      }
      await p.context().close();
    }
  }
  ok(problems.length === 0, `setup: ${Object.keys(T.bare).length} cards with requirements each show a clean Set up face (tick/cross + why per item) at 375/960, light/dark, and the button sends one hidden turn`, '\n   ' + problems.slice(0, 12).join('\n   '));

  // outside the Hermes app there is no window.hermes: the button says so instead of failing
  let p = await open(browser, T.bare.update.card); await go(p, 1100);
  await p.click('[data-g=setup]'); await p.waitForTimeout(200);
  ok(/Open this card in the Hermes app/.test(await p.textContent('.g-toast')), 'setup: without the host app the button explains itself');
  await p.context().close();

  // once the requirement is met, the same card simply starts working on its next poll (no reload)
  let ready = false;
  p = await open(browser, T.cards.update.card);
  await stub(p, 'update', () => ready ? DEMO.update() : { setup: { app: 'update', title: 'Hermes update', ready: false, items: [{ id: 'checkout', label: 'Hermes from a git checkout', why: 'Updates are pulled with git.', ok: false, optional: false }] } });
  await go(p, 1100);
  const before = await p.evaluate(() => ({ su: !!document.querySelector('.g-su'), blocked: G.blocked }));
  ready = true; await p.dispatchEvent('.g-card', 'pointerdown'); await p.waitForTimeout(2600);
  const after = await p.evaluate(() => ({ su: !!document.querySelector('.g-su'), blocked: G.blocked, cls: document.querySelector('.g-front .g-card').classList.contains('g-needs-setup'), shown: [...document.querySelector('.g-front .g-card').children].filter(e => e.offsetParent !== null).length }));
  ok(before.su && before.blocked && !after.su && !after.blocked && !after.cls && after.shown >= 2, 'setup: when the requirement is met the card starts working on its next poll', JSON.stringify({ before, after }));
  await p.context().close();

  // optional parts degrade per section: Today without a calendar or a location shows one-line hints, the rest works
  const hp = [];
  for (const [width, dark] of VIEWS) {
    p = await open(browser, T.cards.today.card, { width, dark, hermes: true });
    await stub(p, 'today', () => FIX.today_hints.demo(now()));
    await go(p, 1300);
    const r = await p.evaluate(() => { const cal = document.querySelector('[data-sec=calendar]'), h = cal.querySelector('.g-hint');
      return { hint: h && h.offsetParent !== null ? h.textContent : null, others: [...cal.children].filter(e => e !== h && e.offsetParent !== null).length, greet: document.getElementById('greet').offsetParent !== null,
        su: !!document.querySelector('.g-su'), wx: (document.querySelector('[data-sec=weather] .g-hint') || {}).textContent || null, hints: document.querySelectorAll('.g-hint').length }; });
    if (!(r.hint && /Calendar/.test(r.hint) && /Set up$/.test(r.hint) && r.others === 0 && r.greet && !r.su && r.wx && r.hints === 2)) hp.push(`today hints ${vtag(width, dark)}: ${JSON.stringify(r)}`);
    await measure(p, `today hints ${vtag(width, dark)}`, hp, `today-hints-${vtag(width, dark)}`);
    if (width === 375 && !dark) {
      await p.click('[data-sec=calendar] .g-hint'); await p.waitForTimeout(200);
      const sent = await p.evaluate(() => window.__sent || []);
      if (!(sent.length === 1 && sent[0].includes('card_setup app: today') && sent[0].includes('Calendar'))) hp.push('today hints: tapping the hint should send the setup turn ' + JSON.stringify(sent));
      // a section the user hid stays hidden: no hint is forced back in
      await p.click('[data-g=cog]'); await p.waitForTimeout(700); await p.click('[data-t=section][data-v=calendar]'); await p.waitForTimeout(700); await p.click('[data-g=done]'); await p.waitForTimeout(700);
      const hidden = await p.evaluate(() => getComputedStyle(document.querySelector('[data-sec=calendar]')).display);
      if (hidden !== 'none') hp.push('today hints: a section hidden in the cog must stay hidden, got display ' + hidden);
      await p.click('[data-g=cog]'); await p.waitForTimeout(600); await p.click('[data-g=reset]'); await p.waitForTimeout(600);
    }
    await p.context().close();
  }
  ok(hp.length === 0, 'setup: Today without a calendar or location keeps working and shows a "connect" hint per section', '\n   ' + hp.join('\n   '));

  // a card whose app was switched off says so (and where to switch it back on)
  const op = [];
  for (const [width, dark] of VIEWS) {
    p = await open(browser, T.cards.update.card, { width, dark, hermes: true });
    await stub(p, 'update', () => ({ off: { app: 'update', title: 'Hermes update' } }));
    await go(p, 1100);
    const r = await p.evaluate(() => ({ h: (document.querySelector('.g-su-h') || {}).textContent, btn: (document.querySelector('.g-su [data-say]') || {}).textContent, body: [...document.querySelector('.g-front .g-card').children].filter(e => e.offsetParent !== null).length }));
    if (!(r.h === 'This card is switched off' && r.btn === 'Open Cards' && r.body === 2)) op.push(`off face ${vtag(width, dark)}: ${JSON.stringify(r)}`);
    await measure(p, `off face ${vtag(width, dark)}`, op, `off-update-${vtag(width, dark)}`);
    if (width === 375 && !dark) { await p.click('.g-su [data-say]'); await p.waitForTimeout(200); if ((await p.evaluate(() => window.__sent || []))[0] !== 'show the cards card') op.push('off face: Open Cards should ask for the cards card'); }
    await p.context().close();
  }
  ok(op.length === 0, 'setup: a switched-off card says so and points at the Cards card', '\n   ' + op.join('\n   '));
}

// The Cards card against the real hub: what is listed, and toggles that really load and unload apps.
async function store(browser) {
  const admin = async (pth, body) => (await fetch(T.store.url + pth, { method: body ? 'POST' : 'GET', headers: { 'X-Admin-Key': T.admin, 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined }));
  const listed = async () => Object.fromEntries((await (await admin('/api/cards')).json()).cards.map(c => [c.name, c]));
  const health = async () => (await (await fetch(T.store.url + '/health')).json()).apps;
  const problems = [];
  for (const [width, dark] of VIEWS) {
    const p = await open(browser, T.store.card, { width, dark, hermes: true });
    await go(p, 1500);
    const r = await p.evaluate(() => ({ secs: [...document.querySelectorAll('.sec')].map(s => ({ t: s.querySelector('.sh b').textContent, n: s.querySelectorAll('.it').length, sw: s.querySelectorAll('.g-sw').length, lock: s.querySelectorAll('.lock').length })),
      rows: [...document.querySelectorAll('.it')].map(e => ({ t: e.querySelector('.t1 b').textContent, blurb: e.querySelector('.t2').textContent, st: e.querySelector('.st').textContent })), text: document.querySelector('.g-front').textContent, cnt: document.getElementById('cnt').textContent }));
    const [core, rec, ext] = r.secs;
    if (!(r.secs.length === 3 && core.t === 'Core' && core.n === 4 && core.sw === 0 && core.lock === 4 && rec.t === 'Recommended' && rec.n === 5 && rec.sw === 5 && ext.t === 'Extras' && ext.n === 4 && ext.sw === 4)) problems.push(`store ${vtag(width, dark)}: tiers wrong ${JSON.stringify(r.secs)}`);
    // Calls is core but hidden until set up: no row, no "Needs setup" badge, not counted; one quiet line with a Set up button
    const q = await p.evaluate(() => ({ line: (document.querySelector('#quiet .ql span') || {}).textContent, btn: (document.querySelector('#quiet [data-qopen=calls]') || {}).textContent, row: !!document.querySelector('.it[data-k=calls]'), open: !!document.querySelector('#quiet .qmore') }));
    if (!(q.line === 'Calls: phone calls on your behalf (needs Twilio + ElevenLabs)' && q.btn === 'Set up' && !q.row && !q.open && !/usage/i.test(r.text) && /^9 of 13 cards on · 1 needs setup$/.test(r.cnt))) problems.push(`store ${vtag(width, dark)}: Calls hidden state wrong ${JSON.stringify(q)} cnt=${r.cnt}`);
    if (!r.rows.every(x => x.t && x.blurb && /^(Ready|Needs setup|Off)$/.test(x.st))) problems.push(`store ${vtag(width, dark)}: every card needs a title, a one-line description and a status ${JSON.stringify(r.rows).slice(0, 300)}`);
    if (/takeover/i.test(r.text)) problems.push('store: takeover must never be listed');
    await measure(p, `store ${vtag(width, dark)}`, problems, `store-${vtag(width, dark)}`);
    await p.click('[data-row=email]'); await p.waitForTimeout(300);
    const ex = await p.evaluate(() => ({ items: document.querySelectorAll('.it[data-k=email] .g-su-it').length, crosses: document.querySelectorAll('.it[data-k=email] .g-su-it.no').length, btn: !!document.querySelector('[data-su=email]') }));
    if (!(ex.items >= 2 && ex.crosses >= 2 && ex.btn)) problems.push(`store ${vtag(width, dark)}: an opened row shows the checklist and the setup button ${JSON.stringify(ex)}`);
    await measure(p, `store open ${vtag(width, dark)}`, problems, `store-open-${vtag(width, dark)}`);
    // the Calls Set up face: its line opens the checklist (a cross and a reason per requirement) and the guided-setup button
    await p.click('[data-row=email]'); await p.click('[data-qopen=calls]'); await p.waitForTimeout(300);
    const cs = await p.evaluate(() => ({ items: document.querySelectorAll('#quiet .g-su-it').length, crosses: document.querySelectorAll('#quiet .g-su-it.no').length, opt: document.querySelectorAll('#quiet .g-su-it.opt').length, btn: (document.querySelector('#quiet [data-su=calls]') || {}).textContent, close: document.querySelector('#quiet [data-qopen=calls]').textContent }));
    if (!(cs.items === 5 && cs.crosses === 4 && cs.opt === 1 && cs.btn === 'Set this up with Hermes' && cs.close === 'Close')) problems.push(`store ${vtag(width, dark)}: the Calls Set up face is wrong ${JSON.stringify(cs)}`);
    await measure(p, `calls set up ${vtag(width, dark)}`, problems, `calls-setup-${vtag(width, dark)}`);
    if (width === 375 && !dark) {
      await p.click('[data-su=calls]'); await p.waitForTimeout(250);
      const s = await p.evaluate(() => ({ sent: window.__sent || [], opts: window.__opts || [] }));
      if (!(s.sent.length === 1 && s.sent[0].includes('card_setup app: calls') && s.opts[0] && s.opts[0].hidden)) problems.push('store: "Set this up with Hermes" from the store should send the hidden setup turn ' + JSON.stringify(s));
    }
    await p.context().close();
  }
  ok(problems.length === 0, 'store: Core / Recommended / Extras with a description, status and toggle per card; core is locked, takeover is absent, Calls is one quiet line until set up; 375/960, light/dark', '\n   ' + problems.slice(0, 10).join('\n   '));

  const p = await open(browser, T.store.card, { hermes: true }); await go(p, 1500);
  const was = (await listed()).deploys.enabled;
  await p.click('[data-tog=deploys]'); await p.waitForTimeout(1800);
  const on = { hub: (await listed()).deploys.enabled, kinds: (await health()).includes('deploys'), sw: await p.evaluate(() => document.querySelector('[data-tog=deploys]').classList.contains('on')), st: await p.evaluate(() => document.querySelector('.it[data-k=deploys] .st').textContent),
    opened: await p.evaluate(() => document.querySelectorAll('.it[data-k=deploys] .g-su-it').length) };
  ok(!was && on.hub && on.kinds && on.sw && on.st === 'Needs setup' && on.opened >= 1, 'store: switching an extra on loads it at once, and a card that needs setup opens its checklist', JSON.stringify(on));
  await p.click('[data-tog=deploys]'); await p.waitForTimeout(1800);
  const off = { hub: (await listed()).deploys.enabled, kinds: (await health()).includes('deploys'), sw: await p.evaluate(() => document.querySelector('[data-tog=deploys]').classList.contains('on')), st: await p.evaluate(() => document.querySelector('.it[data-k=deploys] .st').textContent) };
  ok(!off.hub && !off.kinds && !off.sw && off.st === 'Off', 'store: switching it off unloads it', JSON.stringify(off));
  await p.click('[data-tog=library]'); await p.waitForTimeout(1500);
  const lib = !(await health()).includes('library');
  await p.click('[data-tog=library]'); await p.waitForTimeout(1500);
  ok(lib && (await health()).includes('library'), 'store: a recommended card can be switched off and on again');
  ok(await p.evaluate(() => !document.querySelector('[data-tog=calls]') && !document.querySelector('[data-tog=inbox]') && !document.querySelector('[data-tog=takeover]')), 'store: no switch exists for core cards or for takeover');
  await p.context().close();
}

// Visual QA of the Calls card: the approval, live and summary faces (made-up copy from tests/cards/calls.js).
async function callFaces(browser) {
  const problems = [], seen = {};
  for (const face of ['approval', 'live', 'summary']) for (const [width, dark] of VIEWS) {
    const p = await open(browser, T.cards.calls.card, { width, dark, hermes: true });
    await stub(p, T.cards.calls.id, () => FIX.calls.faces[face](now()));
    await go(p, 1500);
    const tag = `calls ${face} ${vtag(width, dark)}`;
    const text = await p.evaluate(() => { const c = document.querySelector('.g-front .g-card'); return { t: c.innerText, btns: [...c.querySelectorAll('button')].filter(b => b.offsetParent !== null).map(b => b.textContent.trim()), inputs: [...c.querySelectorAll('textarea,input')].filter(b => b.offsetParent !== null).length, disc: (document.getElementById('disclosure') || {}).textContent, opening: (document.getElementById('opening') || {}).value, su: !!document.querySelector('.g-su') }; });
    seen[face] = text;
    if (text.su) problems.push(`${tag}: the Set up face is showing over stubbed content`);
    await measure(p, tag, problems, `calls-${face}-${vtag(width, dark)}`);
    await p.context().close();
  }
  const a = seen.approval, l = seen.live, s = seen.summary;
  ok(a.btns.includes('Dial') && a.btns.includes('Cancel') && a.inputs >= 2 && /AI assistant calling on behalf of/.test(a.t) && !a.btns.includes('Hang up'), 'calls: the approval face has the fixed AI disclosure, an editable opening line, an editable brief, Dial and Cancel', JSON.stringify(a).slice(0, 400));
  ok(a.disc === '“Hello, this is an AI assistant calling on behalf of Sam Carter.”' && a.opening === 'I am calling to book an appointment.', 'calls: the disclosure box holds only the fixed sentence; the agent\'s opening text is in its own editable field', JSON.stringify([a.disc, a.opening]));
  ok(l.btns.includes('Hang up') && l.btns.some(b => /Take over/.test(b)) && !l.btns.includes('Dial') && l.inputs >= 1, 'calls: the live face has the transcript, a question with options, "tell the agent", Take over and Hang up', JSON.stringify(l).slice(0, 500));
  ok(!s.btns.includes('Hang up') && !s.btns.includes('Dial') && s.t.length > 40, 'calls: the summary face shows the outcome and no call controls', JSON.stringify(s).slice(0, 400));
  ok(problems.length === 0, 'calls: approval, live and summary faces at 375/960, light/dark: no overflow, inputs >= 16px, no page errors', '\n   ' + problems.slice(0, 10).join('\n   '));
  // extra faces other cards declare (pending approvals and the like) get the same measured look
  const fp = []; let n = 0;
  for (const k of NEW.filter(k => k !== 'calls' && FIX[k].faces)) for (const face of Object.keys(FIX[k].faces)) for (const [width, dark] of VIEWS) {
    const p = await open(browser, T.cards[k].card, { width, dark });
    await stub(p, T.cards[k].id, () => FIX[k].faces[face](now(), E, EVIL));
    await go(p, 1400); n++;
    await measure(p, `${k} ${face} ${vtag(width, dark)}`, fp, `${k}-${face}-${vtag(width, dark)}`);
    await p.context().close();
  }
  ok(fp.length === 0, `faces: ${n} more views (pending approvals, running, failed) of the new cards: no overflow, no page errors`, '\n   ' + fp.slice(0, 10).join('\n   '));
}

// The sensitive-setup confirm face: Hermes proposed a value that steers a call; only a tap here applies it.
async function confirmFace(browser) {
  const admin = async (pth, body) => (await fetch(T.store.url + pth, { method: body ? 'POST' : 'GET', headers: { 'X-Admin-Key': T.admin, 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined }));
  const calls = async () => (await (await admin('/api/cards')).json()).cards.find(c => c.name === 'calls');
  const problems = [];
  let r = await (await admin('/api/setup/calls', { values: { owner_number: '+15550100' } })).json();
  ok(JSON.stringify(r.needs_confirm) === '["owner_number"]' && (await calls()).confirm.items[0].new === '+15550100', 'confirm: the agent can only propose a sensitive value', JSON.stringify(r.needs_confirm));
  let p = await open(browser, T.store.card, { hermes: true }); await go(p, 1500);
  await p.click('#quiet [data-cf="1"]'); await p.waitForTimeout(1500);       // the first value is set by the user's tap
  ok((await calls()).confirm === null && !(await p.$('.g-cf')), 'confirm: a tap on Confirm applies it and the face goes away');
  await p.context().close();
  // now it is "re-pointed": old value next to the new one, at every size
  await admin('/api/setup/calls', { values: { owner_number: '+15550999', agent_id: 'agent_9f2c41d7' } });
  for (const [width, dark] of VIEWS) {
    p = await open(browser, T.store.card, { width, dark, hermes: true }); await go(p, 1500);
    const f = await p.evaluate(() => { const c = document.querySelector('#quiet .g-cf'); return c && { h: c.querySelector('.g-cf-h').textContent, rows: [...c.querySelectorAll('.g-cf-it')].map(e => [e.querySelector('b').textContent, e.querySelector('.old').textContent, e.querySelector('.new').textContent]),
      btns: [...c.querySelectorAll('button')].map(b => b.textContent), strike: getComputedStyle(c.querySelector('.old')).textDecorationLine }; });
    if (!(f && f.h === 'Confirm this change' && f.rows.length === 2 && f.rows.some(x => x[1] === '+15550100' && x[2] === '+15550999') && f.rows.some(x => x[1] === 'not set' && x[2] === 'agent_9f2c41d7')
      && f.btns.join('|') === 'Reject|Confirm change' && f.strike === 'line-through')) problems.push(`confirm ${vtag(width, dark)}: ${JSON.stringify(f)}`);
    await measure(p, `confirm face ${vtag(width, dark)}`, problems, `confirm-${vtag(width, dark)}`);
    await p.context().close();
  }
  ok(problems.length === 0, 'confirm: the face shows each old value next to the new one, with Reject and Confirm, at 375/960, light/dark', '\n   ' + problems.join('\n   '));
  p = await open(browser, T.store.card, { hermes: true }); await go(p, 1500);
  await p.click('#quiet [data-cf="0"]'); await p.waitForTimeout(1500);
  r = await (await admin('/api/setup/calls', {})).json();
  ok((await calls()).confirm === null && r.requires.find(x => x.id === 'owner_number').ok && !r.requires.find(x => x.id === 'agent').ok, 'confirm: Reject drops the change and the old value stays');
  await p.context().close();
}

async function settings(browser) {
  const A = await open(browser, T.cards.job.card, { hermes: true }), B = await open(browser, T.cards.job2.card);
  await go(A); await go(B);
  const hub = async cid => (await (await fetch(`${T.url}/k/${cid}`, { headers: { 'X-Admin-Key': T.admin } })).json()).cfg.values;
  ok(await A.$('.g-front .g-hdr [data-g=cog]') && (await A.evaluate(() => getComputedStyle(document.querySelector('.g-back')).display)) === 'none', 'settings: the cog is in the header and the settings face starts hidden');
  await A.click('[data-g=cog]'); await A.waitForTimeout(800);
  const st = await A.evaluate(() => ({ back: document.querySelector('.g-flip').classList.contains('at-back'), frontVis: getComputedStyle(document.querySelector('.g-front')).display === 'none' ? 'hidden' : 'visible',
    groups: [...document.querySelectorAll('.g-back .g-sgroup>.g-label')].map(e => e.textContent), done: !!document.querySelector('.g-back [data-g=done]'),
    popups: document.querySelectorAll('dialog,select,[popover]').length, within: document.querySelector('.g-back').getBoundingClientRect().right <= innerWidth }));
  ok(st.back && st.frontVis === 'hidden' && st.done && st.popups === 0 && st.within, 'settings: the card flips in place to a settings face with Done; nothing opens outside it', JSON.stringify(st));
  ok(['Job', 'Visuals', 'Deliverables', 'Live'].every(g => st.groups.includes(g)) && st.groups.some(g => /Ask Hermes/.test(g)), 'settings: app group + Visuals + Deliverables + Live + Ask Hermes', st.groups.join(', '));
  ok(!/takeover|admin|key|token|secret/i.test(await A.textContent('.g-back')), 'settings: no security setting is offered in the cog');
  await A.click('[data-set=density][data-v=compact]'); await A.waitForTimeout(900);
  ok(await A.evaluate(() => document.documentElement.dataset.density) === 'compact' && (await hub(A.cid)).density === 'compact', 'settings: saved through the card\'s own action and applied at once');
  await B.dispatchEvent('.g-card', 'pointerdown'); await B.waitForTimeout(2500);
  ok(await B.evaluate(() => document.documentElement.dataset.density) === 'compact', 'settings: another copy of the same kind picks the change up on its next poll');
  await A.click('.g-swatch[data-v="#ff453a"]'); await A.waitForTimeout(700);
  ok((await A.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue('--blue').trim())) === '#ff453a', 'settings: accent colour applies live');
  for (let i = 0; i < 3; i++) await A.click('[data-set=max_steps][data-d="1"]');
  await A.waitForTimeout(800);
  ok((await hub(A.cid)).max_steps === 17, 'settings: number stepper saves', String((await hub(A.cid)).max_steps));
  await A.click('[data-set=push_time][data-d="15"]').catch(() => { });
  // "just this card": B overrides the kind-wide value for itself only
  await B.click('[data-g=cog]'); await B.waitForTimeout(700);
  await B.click('[data-g=scope][data-v=card]'); await B.click('[data-set=density][data-v=comfortable]'); await B.waitForTimeout(900);
  ok((await hub(B.cid)).density === 'comfortable' && (await hub(A.cid)).density === 'compact', 'settings: "Just this card" overrides one card and leaves the kind alone');
  await A.click('[data-set=mute][data-v="1h"]'); await A.waitForTimeout(800);
  ok(/Muted until/.test(await A.textContent('.g-back')) && (await hub(A.cid)).mute_until > Date.now() / 1000 + 3000, 'settings: mute shows until when and is stored server-side');
  await A.fill('#gAsk', 'make the steps bigger'); await A.click('[data-g=ask]'); await A.waitForTimeout(300);
  const sent = await A.evaluate(() => window.__sent || []);
  ok(sent.length === 1 && sent[0].includes('make the steps bigger') && sent[0].includes(A.cid), 'settings: "Ask Hermes to change this card" goes through window.hermes.send', JSON.stringify(sent));
  await A.click('[data-g=reset]'); await A.waitForTimeout(800);
  await A.click('[data-g=done]'); await A.waitForTimeout(800);
  ok(await A.evaluate(() => !document.querySelector('.g-flip').classList.contains('at-back') && getComputedStyle(document.querySelector('.g-front')).display !== 'none' && getComputedStyle(document.querySelector('.g-back')).display === 'none' && document.documentElement.dataset.density === 'comfortable'), 'settings: Done flips back; Reset restored the defaults');
  await A.context().close(); await B.context().close();
  // sections (cards that declare them) and app-specific settings changing the card itself
  const t = await open(browser, T.cards.today.card);
  await stub(t, 'today', () => DEMO.today());
  await go(t, 1200);
  await t.click('[data-g=cog]'); await t.waitForTimeout(700);
  await t.click('[data-t=section][data-v=weather]'); await t.click('[data-set=temp_unit][data-v=f]'); await t.fill('input[data-set=greeting_name]', 'Sam'); await t.press('input[data-set=greeting_name]', 'Tab');
  await t.waitForTimeout(900); await t.click('[data-g=done]'); await t.waitForTimeout(800);
  let r = await t.evaluate(() => ({ wx: getComputedStyle(document.querySelector('[data-sec=weather]')).display, greet: document.getElementById('greet').textContent }));
  ok(r.wx === 'none' && /, Sam$/.test(r.greet), 'settings: Today hides a section and uses the greeting name', JSON.stringify(r));
  await t.click('[data-g=cog]'); await t.waitForTimeout(600); await t.click('[data-t=section][data-v=weather]'); await t.waitForTimeout(700); await t.click('[data-g=done]'); await t.waitForTimeout(700);
  ok(/45°/.test(await t.textContent('#secWx')), 'settings: Today shows °F after the change', (await t.textContent('#secWx')).slice(0, 30));
  await t.click('[data-g=cog]'); await t.waitForTimeout(600); await t.click('[data-g=reset]'); await t.waitForTimeout(600);
  await t.context().close();
  // offline: red dot and a plain message
  const d = await open(browser, T.cards.today.card);
  await d.route(u => u.pathname.startsWith('/k/'), r => r.abort());
  await go(d, 300); await d.waitForTimeout(9000);
  ok(await d.$('.g-live.down') && /can't reach/.test(await d.textContent('.g-hupd')), 'header: red dot and "can\'t reach the service" when the hub is unreachable', await d.textContent('.g-hupd'));
  await d.context().close();
}

async function foldAway(browser) {
  // the hub says the chat has moved on: /k answers retired:true
  let retired = true;
  const p = await open(browser, T.cards.today.card, { clock: true });
  await p.route(u => u.pathname === '/k/today', async route => {
    if (route.request().method() !== 'GET') return route.continue();
    const j = await (await route.fetch()).json(); const d = DEMO.today(); j.state = d.state; j.retired = retired; j.msgs_after = retired ? 5 : 1;
    await route.fulfill({ json: j, headers: { 'access-control-allow-origin': '*' } });
  });
  await go(p, 300); await advance(p, 2);
  const f = await p.evaluate(() => ({ folded: G.folded, status: G.status, cls: document.querySelector('.g-flip').classList.contains('g-folded'), off: document.documentElement.classList.contains('g-off'),
    upd: document.querySelector('.g-hupd').textContent, live: !!document.querySelector('.g-live.live'), h: document.querySelector('.g-front .g-card').getBoundingClientRect().height,
    shown: [...document.querySelectorAll('.g-front .g-card>*')].filter(e => e.offsetParent !== null).map(e => e.className) }));
  ok(f.folded && f.cls && f.status === 'folded' && f.shown.length === 1 && f.shown[0] === 'g-hdr' && f.h < 70, 'fold: a retired card collapses to its header only', JSON.stringify(f));
  ok(f.upd === 'tap to open' && !f.live && f.off, 'fold: header says "tap to open", grey dot, animations paused (g-off)', JSON.stringify(f));
  const loads = p.polls.length;
  const quiet = await count(p, () => advance(p, 20));
  const longer = await count(p, () => advance(p, 600));
  ok(quiet === 0 && longer === 0, 'fold: a folded card makes 0 requests in 20s (and 0 in the next 10 min)', `${loads} on load, then ${quiet} and ${longer}`);
  await setVisible(p, false); await advance(p, 5); await setVisible(p, true);
  ok(await count(p, () => advance(p, 10)) === 0, 'fold: returning to the app does not wake a folded card');
  await p.dispatchEvent('.g-front .g-card', 'pointerdown');
  ok(await count(p, () => advance(p, 3)) === 0 && await p.evaluate(() => G.folded), 'fold: touching elsewhere does nothing while folded');
  if (T.shots) { fs.mkdirSync(T.shots, { recursive: true }); await p.screenshot({ path: path.join(T.shots, 'today-folded-375-light.png'), fullPage: true }); }
  // the first fetch after unfolding is real network to the hub: let it land before the fake clock runs, or a slow box
  // burns the whole 6 fake seconds while it is still in flight
  const tapped = await count(p, async () => { await p.click('.g-front .g-htitle');
    await p.waitForFunction(() => !G.folded && document.querySelectorAll('#secCal .row').length === 3, null, { timeout: 15000 }).catch(() => {});
    await advance(p, 6); });
  const u = await p.evaluate(() => ({ folded: G.folded, status: G.status, rows: document.querySelectorAll('#secCal .row').length, back: document.querySelector('.g-flip').classList.contains('at-back') }));
  ok(!u.folded && u.status === 'live' && tapped >= 2 && u.rows === 3, 'fold: tapping the header unfolds it, and it fetches and polls again', `${tapped} polls ${JSON.stringify(u)}`);
  await advance(p, 200);
  const re = await p.evaluate(() => G.folded);
  ok(re && await count(p, () => advance(p, 120)) === 0, 'fold: it folds again at the idle stop if the chat has still moved on');
  await p.click('.g-front [data-g=cog]'); await advance(p, 2);
  ok(await p.evaluate(() => !G.folded && !document.querySelector('.g-flip').classList.contains('at-back') && !document.querySelector('.g-flip').classList.contains('flipping')), 'fold: the cog on a folded card just unfolds it');
  retired = false; await advance(p, 200); await p.dispatchEvent('.g-card', 'pointerdown'); await advance(p, 5);
  ok(await p.evaluate(() => !G.folded) && await count(p, () => advance(p, 10)) >= 3, 'fold: a card that is no longer retired behaves normally again');
  await p.context().close();
  const d = await open(browser, T.cards.today.card, { dark: true });
  await d.route(u => u.pathname === '/k/today', async route => { const j = await (await route.fetch()).json(); j.retired = true; await route.fulfill({ json: j, headers: { 'access-control-allow-origin': '*' } }); });
  await go(d, 1200);
  if (T.shots) await d.screenshot({ path: path.join(T.shots, 'today-folded-375-dark.png'), fullPage: true });
  const m = await d.evaluate(() => ({ sw: document.scrollingElement.scrollWidth, cw: document.scrollingElement.clientWidth, h: document.body.getBoundingClientRect().height }));
  ok(m.sw <= m.cw && m.h < 90, 'fold: the folded card is a ~60px strip with no overflow at 375px', JSON.stringify(m));
  await d.context().close();

  // per-post identity: the copy that was superseded (T.old.card, an older posting of Today) starts folded from its own file
  const o = await open(browser, T.old.card, { clock: true });
  const urls = []; o.on('request', q => { if (new URL(q.url()).pathname.startsWith('/k/')) urls.push(q.url()); });
  await go(o, 300); await advance(o, 120);
  const of = await o.evaluate(() => ({ folded: G.folded, post: G.card.post, baked: G.card.folded === true }));
  ok(of.folded && of.baked && urls.length === 0, 'post: a superseded copy starts folded from its file and makes no request at all', JSON.stringify(of) + ' requests=' + urls.length);
  await o.click('.g-front .g-htitle'); await advance(o, 4);
  ok(urls.length >= 1 && urls.every(u => u.includes('post=' + of.post)) && await o.evaluate(() => !G.folded), 'post: tapped, it opens and polls as the posting it is', urls[0]);
  await advance(o, 200);
  ok(await o.evaluate(() => G.folded), 'post: and folds again when left alone (the hub keeps answering "retired" to an older posting)');
  await o.context().close();
  // the newest copy: its first request is a jittered peek that carries its post id
  const n1 = await open(browser, T.cards.today.card, { clock: true });
  const first = []; n1.on('request', q => { const u = new URL(q.url()); if (u.pathname === '/k/today') first.push(u.search); });
  // freeze the clock while it loads: the jitter is 30-450ms, so a real-time wait here raced it
  await n1.clock.pauseAt(new Date(Date.now() + 1000));
  await n1.goto('file://' + n1.file); await sleep(250);
  const before = first.length;
  await advance(n1, 1);
  ok(before === 0 && first.length === 1 && /peek=1/.test(first[0]) && /post=[0-9a-f]{6}/.test(first[0]), 'post: the first poll waits a jittered moment, then is one cheap peek with the post id', `${before} then ${first.length}: ${first[0]}`);
  await advance(n1, 4);
  ok(first.length >= 2 && !/peek=1/.test(first[1]) && await n1.evaluate(() => !G.folded && G.status === 'live'), 'post: the newest copy is live and polls normally after the peek');
  await n1.context().close();

  // idle floors back off, and stop once the chat has moved on (an unused vault form waiting for its secret)
  const v = await open(browser, T.cards.vault.card, { clock: true });
  let after = 0;
  await stub(v, T.cards.vault.id, () => ({ ...DEMO.vault(), top: { msgs_after: after, retired: false } }));
  await go(v, 300); await advance(v, 200);
  const w1 = await count(v, () => advance(v, 300)), w2 = await count(v, () => advance(v, 600));
  ok(w1 >= 8 && w1 <= 12 && w2 >= 5 && w2 < w1, 'floor: a card waiting on the user keeps a slow look that backs off (30s, then 60s, 120s ...)', `${w1} polls in 5 min, then ${w2} in the next 10`);
  after = 1; await advance(v, 500);
  const w3 = await count(v, () => advance(v, 900));
  ok(w3 === 0, 'floor: it stops altogether once the chat has moved on (0 requests in 15 min)', w3 + ' polls');
  await v.dispatchEvent('.g-card', 'pointerdown');
  ok(await count(v, () => advance(v, 6)) >= 2, 'floor: a touch still wakes it at once');
  await v.context().close();
}

(async () => {
  const browser = await chromium.launch({ executablePath: T.chromium });
  const only = process.argv[2];
  try {
    for (const [name, fn] of [['governor', governor], ['fold', foldAway], ['xss', xss], ['layout', layout], ['settings', settings], ['setup', setupFaces], ['store', store], ['confirm', confirmFace], ['calls', callFaces]]) if (!only || only === name) await fn(browser);
  } catch (e) { failed++; console.log('FAIL (crashed) ' + (e.stack || e)); }
  await browser.close();
  console.log(`\n${failed ? failed + ' FAILED, ' : ''}${passed} passed`);
  process.exit(failed ? 1 : 0);
})();
