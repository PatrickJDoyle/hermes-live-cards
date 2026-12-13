// Browser-level tests for the shared card runtime, run in headless Chromium against a real throwaway hub.
// Started by tests/test_browser.py, which passes everything in CARD_TEST (JSON). Needs playwright-core.
//   governor  : full rate only while used, then slow, then zero requests; resume wakes nobody; running jobs keep a floor
//   xss       : hostile strings in every field render as text; no inline handlers exist; nothing executes
//   layout    : no horizontal overflow, every input >= 16px, header ~36px, at 320/375/960, both faces, light + dark
//   settings  : flip in place, save through the card's own action, apply live to another copy, "just this card"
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
  inbox: (tok) => ({ state: { n: 3, items: [
      { id: 'a', app: 'run', app_label: 'Laptop order', owner_cid: T.cards.job.id, tok, title: 'Order the ThinkBook 14 for 1,249?', why: 'From shop.example · delivery Thursday · card ending 4242', updated: now() - 60, low_risk: false,
        actions: [{ label: 'Deny', action: 'approval', payload: { choice: 'deny' }, style: 'red' }, { label: 'Allow once', action: 'approval', payload: { choice: 'once' }, style: 'green' }] },
      { id: 'b', app: 'draft', app_label: 'Draft', owner_cid: T.cards.job.id, tok, title: 'Re: Friday plans → sam@example.com', why: 'Hi Sam,\n\nFriday works. Shall we say 7pm at the usual place?', updated: now() - 300, low_risk: false,
        actions: [{ label: 'Discard', action: 'discard', payload: {}, style: 'ghost' }, { label: 'Send', action: 'send', payload: {}, style: 'green' }] },
      { id: 'c', app: 'hello', app_label: 'Photo sorter', owner_cid: T.cards.job.id, tok, title: 'Move 214 screenshots to an album?', why: 'Nothing is deleted.', updated: now() - 900, low_risk: true,
        actions: [{ label: 'Skip', action: 'noop', payload: {}, style: 'ghost' }, { label: 'Allow', action: 'noop', payload: {}, style: 'green', low_risk: true }] }] } }),
  library: () => ({ state: { n: 6, items: [['Q4 budget summary.xlsx', 'xlsx', 48211], ['Laptop comparison.md', 'md', 5120], ['flight-options.csv', 'csv', 1900], ['Garden plan.pdf', 'pdf', 880000], ['kitchen-moodboard.png', 'img', 2400000], ['report.html', 'html', 30100]]
      .map((f, i) => ({ id: 'f' + i, name: f[0], ext: f[1], size: f[2], size_h: f[2] > 1e6 ? (f[2] / 1048576).toFixed(1) + 'MB' : (f[2] / 1024).toFixed(1) + 'KB', mtime: now() - i * 86400, date: '2026-12-' + String(13 - i).padStart(2, '0'), folder: i % 2 ? 'Reports' : 'Scratch' })) } }),
  draft: () => ({ state: { v: 3, to: 'sam@example.com', cc: '', subject: 'Re: Friday plans', body: 'Hi Sam,\n\nFriday works for me. Shall we say 7pm at the usual place?\n\nThanks', thread_id: 't1', status: 'draft', attachments: [{ name: 'menu.pdf' }] } }),
  vault: () => ({ state: { v: 1, phase: 'waiting', kind: 'login', origin: 'https://shop.example', label: 'Shop account', expires: now() + 1500 } }),
  takeover: () => ({ state: { v: 'x', phase: 'error', reason: "Can't reach the agent's browser: no Hermes browser is running" } }),
};

// Hostile content for the XSS pass: every string a server could ever send.
const HOSTILE = {
  job: () => ({ top: { title: E(0), subtitle: E(1), phase: 'running', error: E(2), progress: { pct: 50, label: E(3) }, approval: { description: E(0), command: E(4), payload: E(1), choices: [E(0), E(4), 'deny'] },
      actions: [{ id: E(0), label: E(4), style: E(4) }], result: { summary: E(3), fields: { [E(1)]: E(0) } } }, events: EVIL.map((t, i) => ({ kind: ['step', 'log', 'steer', 'error', 'system', 'answer'][i], text: t, call: t })) }),
  jobq: () => ({ top: { title: 'q', phase: 'running', question: { text: E(1), options: EVIL } }, events: [] }),
  today: () => ({ state: { date: E(1), waiting: EVIL.map(t => ({ label: t, say: t })), calendar: { events: EVIL.map(t => ({ title: t, time: t, where: t })) },
      sections: EVIL.map(t => ({ id: t, title: t, icon: t, note: t, say: t, items: EVIL.map(u => ({ title: u, sub: u, time: u, say: u, color: u, avatar: u })) })), weather: { place: E(1), data: { now: 1, now_code: E(0), max: 1, min: 1, pop: E(1), strip: [{ t: E(1), temp: 1, code: E(0) }] } } } }),
  routines: () => ({ state: { total: 6, failing: 6, source: E(1), jobs: EVIL.map((t, i) => ({ id: t, name: t, schedule: t, ok: false, paused: i === 1, protected: i === 2, next_run: t, last_run: t, last_error: t, fix_hint: t, dots: [{ ok: false }] })) } }),
  inbox: (tok) => ({ state: { n: 6, items: EVIL.map((t, i) => ({ id: t, app: t, app_label: t, owner_cid: T.cards.job.id, tok, title: t, why: t, color: t, low_risk: true, actions: [{ label: t, action: 'noop', payload: { x: t }, style: t, low_risk: true }] })) } }),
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
    if (d.state) { j.state = d.state; }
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
    if (hermes) window.hermes = { send: t => { (window.__sent = window.__sent || []).push(t); return Promise.resolve({ ok: true }); } };
  }, { css: THEME(dark), hermes });
  if (clock) await page.clock.install();
  page.polls = [];
  const id = path.basename(file, '.html');
  page.on('request', r => { const u = new URL(r.url()); if (r.method() === 'GET' && u.pathname === '/k/' + id) page.polls.push(Date.now()); });
  page.file = file; page.cid = id;
  return page;
}
const go = async (page, settle = 900) => { await page.goto('file://' + page.file); await page.waitForTimeout(settle); };
// advance fake time in 1s steps, letting real network round-trips land in between
async function advance(page, seconds) { for (let i = 0; i < seconds; i++) { await page.clock.runFor(1000); await sleep(12); } await sleep(60); }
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
  await advance(p, 40);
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
  for (const [name, card] of kinds) {
    const p = await open(browser, T.cards[card].card, { hermes: true });
    await stub(p, T.cards[card].id, () => HOSTILE[name](T.cards.job.tok));
    await p.route(u => u.pathname.startsWith('/x/library/file'), r => r.fulfill({ json: { text: EVIL.join('\n') }, headers: { 'access-control-allow-origin': '*' } }));
    await go(p, 1100);
    // press everything: toggles, tabs, rows, every data-* button (POSTs are swallowed so nothing real happens)
    await p.route(u => /\/act\/(?!settings)/.test(u.pathname), r => r.request().method() === 'POST' ? r.fulfill({ body: 'ok', headers: { 'access-control-allow-origin': '*' } }) : r.continue());
    for (const sel of ['[data-toggle]', '[data-type]', '#tabs button', '[data-nav]', '[data-say]', '[data-a]', '[data-act]', '[data-i]', '[data-tab]', '[data-b]', '[data-send]']) {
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
  const kinds = ['job', 'today', 'routines', 'inbox', 'library', 'draft', 'vault', 'takeover'];
  const problems = [];
  for (const kind of kinds) for (const width of [320, 375, 960]) for (const dark of [false, true]) {
    if (width === 320 && dark) continue;
    const p = await open(browser, T.cards[kind].card, { width, dark });
    await stub(p, T.cards[kind].id, () => DEMO[kind](T.cards.job.tok));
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
  ok(problems.length === 0, 'layout: 8 cards x 320/375/960 x light/dark x front/back: no overflow, inputs >= 16px, 36px header', '\n   ' + problems.slice(0, 14).join('\n   '));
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
  const tapped = await count(p, async () => { await p.click('.g-front .g-htitle'); await advance(p, 6); });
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
}

(async () => {
  const browser = await chromium.launch({ executablePath: T.chromium });
  const only = process.argv[2];
  try {
    for (const [name, fn] of [['governor', governor], ['fold', foldAway], ['xss', xss], ['layout', layout], ['settings', settings]]) if (!only || only === name) await fn(browser);
  } catch (e) { failed++; console.log('FAIL (crashed) ' + (e.stack || e)); }
  await browser.close();
  console.log(`\n${failed ? failed + ' FAILED, ' : ''}${passed} passed`);
  process.exit(failed ? 1 : 0);
})();
