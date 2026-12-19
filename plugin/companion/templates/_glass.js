/* ===== Shared card runtime (injected via the GLASSJS marker, after window.__CARD__) =====
   G.get / G.post      authenticated calls to the hub (this card's scoped token; no key ever leaves the card)
   G.live({...})       the ONE poller per card, driven by the battery governor
   G.on(type,sel,fn)   delegated events: templates never build inline onclick strings
   G.esc               HTML-escapes & < > " '
   Header + settings   every card gets a slim header and a flip-to-settings face, with no template code
   Set up face         a card whose app still needs something (an account, a connection) shows a checklist and
                       "Set this up with Hermes" instead of failing; optional parts get a one-line hint   */
(function(){
  const C=window.__CARD__||{base:'',id:'',tok:'',kind:'',title:'',icon:''};
  const G=window.G={card:C,set:{},state:null,data:null};
  const doc=document,root=doc.documentElement;
  const E={'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'};
  G.esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>E[c]);
  G.$=i=>doc.getElementById(i);
  const esc=G.esc;

  // ---- authenticated transport ----
  const hdr=json=>{const h={'X-Card-Token':C.tok,'X-Card-Id':C.id};if(json)h['Content-Type']='application/json';return h};
  G.get=(path,o)=>fetch(C.base+path,{cache:'no-store',...(o||{}),headers:{...hdr(),...((o&&o.headers)||{})}});
  // G.post(action, body, {quiet}): a tap on THIS card. A card only ever holds its own token and can only act on itself.
  G.post=async function(action,body,o){o=o||{};touch();
    const r=await fetch(C.base+'/k/'+C.id+'/act/'+action,{method:'POST',headers:hdr(true),body:JSON.stringify(body||{})});
    const t=await r.text();if(!r.ok)throw new Error(t&&t.length<200?t:'Request failed ('+r.status+')');
    if(!o.quiet)G.refresh();return t};
  // G.say(text): a chat turn through the host app. Resolves true only when the host accepted it.
  // G.say(text, {hidden:true}): the same turn, sent as a hidden one where the host app supports it.
  G.say=async function(text,o){const h=window.hermes;if(!h||typeof h.send!=='function')return false;
    try{const t=String(text).slice(0,480),r=o&&o.hidden?h.send(t,{hidden:true}):h.send(t);if(r&&typeof r.then==='function'){const a=await r;return !(a&&a.ok===false)}return true}catch(_){return false}};
  G.on=function(type,sel,fn){doc.addEventListener(type,e=>{const el=e.target&&e.target.closest&&e.target.closest(sel);if(el)fn(el,e)})};
  // where G.say can't reach Hermes: the hint to show (in Telegram, the answer is the chat itself)
  G.away=m=>window.__TG__?'Reply in the chat instead':m||'Open this card in the Hermes app to do that';
  G.on('click','[data-say]',el=>{G.say(el.dataset.say).then(ok=>{if(!ok)G.toast(G.away())})});

  // ---- battery governor ----
  // The iOS app keeps every card in a chat alive and reports each one as visible, so visibility alone is useless.
  // A card polls at full rate only while it is being used (touched, or its data just changed); then slowly; then it
  // stops: zero timers, zero requests. Returning to the app does NOT wake old cards: each does one jittered refresh
  // and goes back to sleep unless something changed. A running job keeps a slow floor instead of freezing.
  const PROF={saver:{mul:2,hot:20e3,slow:45e3,stop:90e3,floor:60e3},
              normal:{mul:1,hot:60e3,slow:20e3,stop:180e3,floor:30e3},
              fast:{mul:.67,hot:120e3,slow:10e3,stop:300e3,floor:15e3}};
  let prof=PROF.normal,live=null,timer=null,inflight=false,ended=false,onScreen=true,softT=null;
  let lastTouch=Date.now(),lastHot=Date.now(),lastOk=0,fails=0,streak=0,noisy=false,first=true;
  let n=0,sv='',cv='',lastV=null;
  const visible=()=>onScreen&&doc.visibilityState==='visible';
  const idle=()=>Date.now()-Math.max(lastTouch,noisy?0:lastHot);
  function nextDelay(){if(!live||ended||G.folded||!visible())return null;
    const base=Math.max(1000,(live.interval||1500)*prof.mul),i=idle();
    if(fails)return Math.min(30000,base*Math.pow(2,Math.min(fails,5)));
    if(i<prof.hot)return base;
    if(i<prof.stop)return Math.max(base,prof.slow);
    // floor: something is still open on this card. 'work' (a job running, a call in progress) keeps a slow look that
    // backs off to 4x; anything else (waiting on the user: an un-dialled call, an unused vault form, a pending approval)
    // backs off to 16x, and stops altogether once the chat has moved on (the card has scrolled into history).
    const fl=live.floor&&G.data&&live.floor(G.data);
    if(fl){const work=fl==='work';if(!work&&(G.data.msgs_after||0)>=1)return null;
      const k=Math.min(work?2:4,Math.floor((i-prof.stop)/300e3));return Math.max(base,prof.floor*Math.pow(2,k))}
    return null}
  function schedule(){clearTimeout(timer);timer=null;const d=nextDelay();if(d!=null)timer=setTimeout(tick,d);status()}
  async function tick(){if(inflight||!live)return;clearTimeout(timer);timer=null;inflight=true;
    // post: which posting of the card this copy is. peek (first look only): a copy the chat has moved on from is told
    // "retired" without the hub running any app code, and folds before it ever renders or polls again.
    try{const r=await G.get('/k/'+C.id+'?since='+n+'&sv='+encodeURIComponent(sv)+'&cv='+cv+'&post='+encodeURIComponent(C.post||'')+(first&&!opened?'&peek=1':''));
      if(!r.ok)throw new Error(r.status===403?'forbidden':r.status===404?'gone':'http '+r.status);
      const d=await r.json();fails=0;lastOk=Date.now();
      if(d.peek){if(d.title)setTitle(d.title);inflight=false;G.retire(true);status();return}
      const changed=!first&&((d.events&&d.events.length>0)||('state' in d)||d.v!==lastV);
      if(changed){streak++;if(streak>40)noisy=true;if(!noisy)lastHot=Date.now()}else{streak=0;noisy=false}
      first=false;n=d.n==null?n:d.n;lastV=d.v;if(d.sv!=null)sv=String(d.sv);if(d.cv!=null)cv=String(d.cv);
      if('state' in d)G.state=d.state;G.data=d;
      if(d.title)setTitle(d.title);
      if(d.cfg)applyCfg(d.cfg);
      if('retired' in d)G.retire(!!d.retired);
      applySetup(d.setup||null,d.off||null);applyConfirm(d.confirm||null);pushNote(d.push||null);
      if(!G.blocked){try{live.onData&&live.onData(d,G.state)}catch(e){console.error(e)}
        if(live.done&&live.done(d,G.state))ended=true}
      hints();
    }catch(e){fails++;if(e.message==='gone'||e.message==='forbidden'){ended=true;G.gone=e.message}
      try{live.onError&&live.onError(e,fails)}catch(_){}}
    inflight=false;schedule()}
  // The first poll is spread out: when the app re-mounts thirty cards at once they must not all hit the hub in the
  // same instant. A copy whose file says it was superseded (C.folded) starts folded and makes no request at all.
  G.live=function(o){live=o;ended=false;first=true;clearTimeout(timer);
    if(C.folded&&!opened){retired=true;fold();return G}
    timer=setTimeout(tick,30+Math.random()*420);status();return G};
  // G.refresh(full): poll now. full=true asks for the whole state again.
  G.refresh=function(full){if(!live||G.folded)return;if(full)sv='';if(ended&&!full)return;if(full)ended=false;if(inflight){setTimeout(()=>G.refresh(full),150);return}tick()};
  G.awake=()=>!!timer||inflight;
  G.hot=()=>{lastHot=Date.now()};
  function touch(){if(G.folded)return;const asleep=!timer&&!inflight;lastTouch=Date.now();armRefold();if(asleep&&live&&!ended)tick()}
  ['pointerdown','keydown','input','focusin'].forEach(ev=>doc.addEventListener(ev,touch,{passive:true,capture:true}));
  // back in view: one cheap look (jittered so thirty cards don't fire together), and no heat
  function soft(){if(!live||ended||G.folded||timer||inflight)return;clearTimeout(softT);softT=setTimeout(()=>{if(visible()&&!timer&&!inflight)tick()},200+Math.random()*2800)}
  function hidden(){clearTimeout(timer);timer=null;clearTimeout(softT);status()}
  doc.addEventListener('visibilitychange',()=>{visible()?soft():hidden()});
  try{new IntersectionObserver(es=>{const was=onScreen;onScreen=es[es.length-1].isIntersecting;if(onScreen&&!was)soft();else if(!onScreen)hidden()},{threshold:0}).observe(root)}catch(_){}
  // ---- fold away ----
  // The hub counts the user's messages since this card was posted. Once the chat has moved on it reports the card as
  // retired, and the card folds to its header: no timers, no requests, animations paused, until the header is tapped.
  let retired=false,opened=false,refoldT=null;G.folded=false;
  function fold(){if(G.folded||!flip||flip.classList.contains('at-back')||flip.classList.contains('flipping'))return;
    G.folded=true;opened=false;clearTimeout(timer);timer=null;clearTimeout(softT);clearTimeout(refoldT);flip.classList.add('g-folded');status()}
  function unfold(){if(!G.folded)return;G.folded=false;opened=true;flip.classList.remove('g-folded');lastTouch=Date.now();armRefold();
    if(live&&!ended)tick();else status()}
  function armRefold(){clearTimeout(refoldT);refoldT=null;if(!retired||G.folded)return;
    refoldT=setTimeout(()=>{if(retired&&Date.now()-lastTouch>=prof.stop-50)fold();else armRefold()},prof.stop)}
  // G.retire(true): called from the poll. Folds unless the user has opened the card and is still using it.
  G.retire=function(on){retired=!!on;if(!retired){clearTimeout(refoldT);opened=false;if(G.folded)unfold();return}
    if(!opened)fold();else if(!refoldT)armRefold()};
  doc.addEventListener('click',e=>{if(!G.folded)return;const h=e.target&&e.target.closest&&e.target.closest('.g-hdr');
    if(h){e.stopPropagation();e.preventDefault();unfold()}},true);      // capture: the cog only unfolds while folded
  // G.every(ms, fn): a local repaint clock (elapsed time, countdowns) that only runs while the card is awake
  const clocks=[];let clockT=null;
  G.every=function(ms,fn){clocks.push({ms,fn,last:0})};
  function runClocks(on){if(on&&!clockT){clockT=setInterval(()=>{const now=Date.now();agoText();clocks.forEach(c=>{if(now-c.last>=c.ms-30){c.last=now;try{c.fn()}catch(e){}}})},1000)}
    else if(!on&&clockT){clearInterval(clockT);clockT=null}}

  // ---- status -> header dot + "updated Ns ago" ----
  let hEl=null,dotEl=null,updEl=null,titleEl=null;
  function agoText(){if(!updEl)return;
    if(G.folded){updEl.textContent='tap to open';return}
    if(fails>=2){updEl.textContent=G.gone==='gone'?'card expired':"can't reach the service";return}
    if(!lastOk){updEl.textContent='connecting…';return}
    if(!G.awake()){updEl.textContent='updated '+new Date(lastOk).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});return}
    const s=Math.max(0,Math.round((Date.now()-lastOk)/1000));updEl.textContent='updated '+(s<2?'just now':s<60?s+'s ago':Math.floor(s/60)+'m ago')}
  function status(){const awake=G.awake()&&!G.folded,down=fails>=2&&!G.folded;
    G.status=G.folded?'folded':down?'down':awake?'live':'asleep';
    root.classList.toggle('g-off',!awake);
    if(dotEl){dotEl.className='g-live '+(down?'down':awake?'live':'');dotEl.title=G.folded?'Folded away. Tap to open':down?"Can't reach the card service. Is Tailscale on?":awake?'Live':'Asleep. Tap the card to wake it'}
    runClocks(awake);agoText()}
  function setTitle(t){if(titleEl&&t&&titleEl.textContent!==t)titleEl.textContent=t}

  // ---- iOS: no focus-zoom, and undo any zoom when the keyboard closes ----
  const VP='width=device-width,initial-scale=1,maximum-scale=1,viewport-fit=cover';
  let vm=doc.querySelector('meta[name=viewport]');
  if(!vm){vm=doc.createElement('meta');vm.name='viewport';(doc.head||root).appendChild(vm)}
  vm.setAttribute('content',VP);
  doc.addEventListener('focusout',e=>{
    if(!/^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName))return;
    setTimeout(()=>{vm.setAttribute('content',VP+',minimum-scale=1');
      requestAnimationFrame(()=>vm.setAttribute('content',VP));
      if(window.visualViewport&&visualViewport.scale>1.01)window.scrollTo(0,window.scrollY);
      if(doc.scrollingElement)doc.scrollingElement.scrollLeft=0},60)},true);
  window.addEventListener('scroll',()=>{if(window.scrollX)window.scrollTo(0,window.scrollY)},{passive:true});
  setTimeout(()=>doc.body&&doc.body.classList.add('g-settled'),1300);

  // ---- small UI helpers ----
  const reduced=()=>matchMedia('(prefers-reduced-motion:reduce)').matches;
  G.count=function(el,to,o){o=o||{};if(!el)return;const from=parseFloat(el.dataset.v||'0')||0;to=+to||0;el.dataset.v=to;
    if(from===to||reduced()||!G.awake()){el.textContent=(o.prefix||'')+to.toFixed(o.dec||0)+(o.suffix||'');return}
    const t0=performance.now(),d=o.ms||650;(function f(t){const k=Math.min(1,(t-t0)/d),e=1-Math.pow(1-k,3);
      el.textContent=(o.prefix||'')+(from+(to-from)*e).toFixed(o.dec||0)+(o.suffix||'');if(k<1)requestAnimationFrame(f)})(t0)};
  G.seg=function(c){if(!c)return;let th=c.querySelector('.g-thumb');if(!th){th=doc.createElement('i');th.className='g-thumb';c.prepend(th)}
    const on=c.querySelector('button.on');if(!on){th.style.width='0';return}th.style.left=on.offsetLeft+'px';th.style.width=on.offsetWidth+'px'};
  G.toast=function(msg){let t=doc.querySelector('.g-toast');if(!t){t=doc.createElement('div');t.className='g-toast';doc.body.appendChild(t)}
    t.textContent=msg;t.classList.add('show');clearTimeout(t._h);t._h=setTimeout(()=>t.classList.remove('show'),2200)};
  // keyed patch: swaps only when the html changed, keeps scroll. New [data-k] children animate in, but never while
  // animations are paused (an entrance animation that starts paused would leave the element at opacity 0).
  G.patch=function(c,html){if(!c||c._h===html)return false;const seen=new Set([...c.querySelectorAll('[data-k]')].map(e=>e.dataset.k));
    const st=c.scrollTop;c.innerHTML=html;c._h=html;c.scrollTop=st;
    if(doc.body.classList.contains('g-settled')&&!root.classList.contains('g-off'))c.querySelectorAll('[data-k]').forEach(e=>{if(!seen.has(e.dataset.k))e.classList.add('g-appear')});
    return true};

  // ---- "Set up" face, switched-off face, and per-section hints ----
  // The hub sends `setup` while the card's app is missing something it declared in REQUIRES. Required things
  // missing: the card body is replaced by a checklist (the app's own code is not even run). Only optional things
  // missing: the card works, and each data-sec block that depends on one shows a one-line hint instead.
  G.setup=null;G.blocked=false;let suEl=null,suKey='';
  const TICK='<svg viewBox="0 0 20 20"><path d="M5 10.5l3.2 3.2L15 7"/></svg>',CROSS='<svg viewBox="0 0 20 20"><path d="M6 6l8 8M14 6l-8 8"/></svg>';
  G.missing=id=>!!(G.setup&&G.setup.items.some(i=>i.id===id&&!i.ok));
  // the hidden turn behind "Set this up with Hermes": names the card, what is missing, and where the guide is
  G.setupText=function(s){const miss=s.items.filter(i=>!i.ok).map(i=>i.label).join('; ').slice(0,130);
    return 'Set up the "'+String(s.title).slice(0,40)+'" live card with me (card_setup app: '+s.app+'). Still missing: '+miss+
      '. Read references/setup.md in the live-cards:live-cards skill, section "'+s.app+'", then walk me through it one step at a time. '+
      'Keys and tokens I enter myself in Hermes\' plugin settings, never typed in chat. Save plain values with card_setup, then check it.'};
  G.askSetup=async function(s){const ok=await G.say(G.setupText(s),{hidden:true});
    G.toast(ok?'Hermes will walk you through it in the chat':G.away('Open this card in the Hermes app to set it up'));return ok};
  function suList(items){return '<div class=g-su-list>'+items.map(i=>'<div class="g-su-it '+(i.ok?'ok':i.optional?'opt':'no')+'"><i class=g-su-m>'+(i.ok?TICK:CROSS)+'</i>'+
    '<div class=g-su-t><b>'+esc(i.label)+(i.optional&&!i.ok?' <em>optional</em>':'')+'</b>'+(i.why?'<small>'+esc(i.why)+'</small>':'')+'</div></div>').join('')+'</div>'}
  G.setupList=suList;
  function applySetup(s,off){G.setup=s;const block=!!off||!!(s&&!s.ready);G.blocked=block;
    const card=front&&front.querySelector('.g-card');if(!card)return;
    const key=block?JSON.stringify(off||s):'';
    if(!block){if(suEl){suEl.remove();suEl=null;suKey='';card.classList.remove('g-needs-setup')}return}
    if(!suEl){suEl=doc.createElement('div');suEl.className='g-su';hEl.insertAdjacentElement('afterend',suEl);card.classList.add('g-needs-setup')}
    if(key===suKey)return;suKey=key;
    if(off){suEl.innerHTML='<div class=g-su-h>This card is switched off</div><div class=g-sub>'+esc(off.title)+' is off. Switch it back on in the Cards card and this one works again.</div>'+
      '<button type=button class="g-btn tint block" data-say="show the cards card">Open Cards</button>';return}
    const need=s.items.filter(i=>!i.ok&&!i.optional).length;
    suEl.innerHTML='<div class=g-su-h>Set up '+esc(s.title)+'</div><div class=g-sub>'+need+' thing'+(need===1?'':'s')+' to connect before this card can work.</div>'+suList(s.items)+
      '<button type=button class="g-btn tint block" data-g=setup>Set this up with Hermes</button>'+
      '<div class=g-su-note>Hermes walks you through it in the chat. Keys and tokens go into the Hermes settings, never into the chat.</div>'}
  function hints(){const card=front&&front.querySelector('.g-card');if(!card)return;
    const want={},hid=G.set.hidden_sections||[];
    if(G.setup&&!G.blocked)G.setup.items.forEach(i=>{if(!i.ok&&i.optional&&i.section&&hid.indexOf(i.section)<0&&!want[i.section])want[i.section]=i});
    card.querySelectorAll('.g-sec-off').forEach(el=>{if(!want[el.dataset.sec]){el.classList.remove('g-sec-off');const h=el.querySelector(':scope>.g-hint');if(h)h.remove()}});
    Object.keys(want).forEach(sec=>{if(!/^[a-z0-9_-]+$/i.test(sec))return;const i=want[sec];
      card.querySelectorAll('[data-sec="'+sec+'"]').forEach(el=>{let h=el.querySelector(':scope>.g-hint');
        if(!h){h=doc.createElement('button');h.type='button';h.className='g-hint';h.dataset.g='setup';el.appendChild(h);el.classList.add('g-sec-off')}
        const html='<span><b>'+esc(i.label)+'</b>'+(i.why?' · '+esc(i.why):'')+'</span><i>Set up</i>';if(h._h!==html){h.innerHTML=html;h._h=html}})})}
  G.on('click','[data-g=setup]',()=>{if(G.setup)G.askSetup(G.setup)});

  // ---- confirm face: a sensitive setup value the agent proposed (a phone number, an id, a service address) ----
  // It changes nothing until the user taps Confirm here, seeing the old value next to the new one. The tap is this
  // card's own token; the agent, the admin key and the inbox cannot press it.
  let cfEl=null,cfKey='';
  G.confirmHtml=function(c){return '<div class=g-cf-h>Confirm this change</div><div class=g-sub>Hermes wants to change the '+esc(c.title)+' setup. Nothing changes until you confirm.</div>'+
    '<div class=g-cf-list>'+c.items.map(i=>'<div class=g-cf-it><b>'+esc(i.label)+'</b><div class=g-cf-v><span class=old>'+(i.old?esc(i.old):'<em>not set</em>')+'</span><i aria-hidden=true>→</i>'+
      '<span class=new>'+(i.new?esc(i.new):'<em>removed</em>')+'</span></div></div>').join('')+'</div>'+
    '<div class=g-cf-acts><button type=button class="g-btn sm ghost" data-cf=0 data-app="'+esc(c.app)+'" data-nonce="'+esc(c.nonce)+'">Reject</button>'+
    '<button type=button class="g-btn sm orange" data-cf=1 data-app="'+esc(c.app)+'" data-nonce="'+esc(c.nonce)+'">Confirm change</button></div>'+
    '<div class=g-su-note>Only confirm values you gave Hermes yourself.</div>'};
  function applyConfirm(c){const card=front&&front.querySelector('.g-card');if(!card||!hEl)return;
    if(!c){if(cfEl){cfEl.remove();cfEl=null;cfKey=''}return}
    if(!cfEl){cfEl=doc.createElement('div');cfEl.className='g-cf';hEl.insertAdjacentElement('afterend',cfEl)}
    const key=JSON.stringify(c);if(key!==cfKey){cfKey=key;cfEl.innerHTML=G.confirmHtml(c)}}
  G.on('click','[data-cf]',async el=>{el.disabled=true;
    try{await G.post(el.dataset.cf==='1'?'setup_confirm':'setup_reject',{app:el.dataset.app,nonce:el.dataset.nonce},{quiet:true});G.toast(el.dataset.cf==='1'?'Saved':'Dropped. Nothing changed.')}
    catch(e){G.toast(e.message)}G.refresh(true)});
  // ---- "push unavailable": never silent. Shown on the card whenever the hub can't reach the phone. ----
  let pnEl=null;G.pushOff=null;
  function pushNote(p){G.pushOff=p;const card=front&&front.querySelector('.g-card');if(!card)return;
    if(!p){if(pnEl){pnEl.remove();pnEl=null}return}
    if(!pnEl){pnEl=doc.createElement('div');pnEl.className='g-pnote';card.appendChild(pnEl)}
    const t='Push unavailable: '+(p.why||'Hermes could not deliver a push')+'. This card still updates here.';if(pnEl.textContent!==t)pnEl.textContent=t}

  // ---- header + settings face (built around whatever the template rendered) ----
  let flip=null,front=null,back=null,setBox=null,cfg=null,scope='kind',saveT=null,pending={};
  const COG='<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3.2"/><path d="M19.4 13a7.6 7.6 0 0 0 0-2l2-1.5-2-3.4-2.3 1a7.6 7.6 0 0 0-1.8-1L15 3.5h-4l-.4 2.6a7.6 7.6 0 0 0-1.7 1l-2.4-1-2 3.4 2 1.5a7.6 7.6 0 0 0 0 2l-2 1.5 2 3.4 2.4-1a7.6 7.6 0 0 0 1.7 1l.4 2.6h4l.4-2.6a7.6 7.6 0 0 0 1.7-1l2.4 1 2-3.4z"/></svg>';
  function build(){const stage=doc.querySelector('.g-stage')||doc.body;
    const card=stage.querySelector('.glass,.g-card')||stage.firstElementChild;if(!card||flip)return;
    card.classList.add('g-card');
    flip=doc.createElement('div');flip.className='g-flip';card.parentNode.insertBefore(flip,card);
    front=doc.createElement('div');front.className='g-face g-front';front.appendChild(card);
    back=doc.createElement('div');back.className='g-face g-back glass g-card';back.setAttribute('aria-hidden','true');
    flip.appendChild(front);flip.appendChild(back);
    hEl=doc.createElement('div');hEl.className='g-hdr';
    hEl.innerHTML='<span class=g-hic>'+esc(C.icon)+'</span><span class=g-htitle>'+esc(C.title)+'</span><i class=g-live></i><span class=g-hsp></span>'+
      '<span class=g-hupd>connecting…</span><button type=button class=g-cog data-g=cog aria-label="Card settings">'+COG+'</button>';
    card.insertBefore(hEl,card.firstChild);
    dotEl=hEl.querySelector('.g-live');updEl=hEl.querySelector('.g-hupd');titleEl=hEl.querySelector('.g-htitle');
    back.innerHTML='<div class=g-hdr><span class=g-hic>⚙️</span><span class=g-htitle>'+esc(C.title)+' settings</span><span class=g-hsp></span>'+
      '<button type=button class="g-btn sm tint" data-g=done>Done</button></div><div class=g-set id=gSet><div class=g-sub>Loading settings…</div></div>';
    setBox=back.querySelector('#gSet')}
  function flipTo(toBack){if(!flip)return;const cur=flip.classList.contains('at-back')||flip.classList.contains('flipped');if(cur===toBack)return;
    const fromEl=toBack?front:back,toEl=toBack?back:front;back.setAttribute('aria-hidden',toBack?'false':'true');
    if(reduced()){flip.classList.add('instant');flip.classList.toggle('flipped',toBack);flip.classList.toggle('at-back',toBack);void flip.offsetWidth;flip.classList.remove('instant');if(toBack)renderSettings(true);return}
    const h0=fromEl.offsetHeight;flip.style.height=h0+'px';flip.classList.remove('at-back');flip.classList.add('flipping');
    if(toBack)renderSettings(true);   // after the face is displayed, so the segmented thumbs can be measured
    if(!toBack){flip.classList.add('instant','flipped');void flip.offsetWidth;flip.classList.remove('instant')}
    void flip.offsetWidth;flip.classList.toggle('flipped',toBack);flip.style.height=toEl.offsetHeight+'px';
    clearTimeout(flip._t);flip._t=setTimeout(()=>{flip.classList.remove('flipping');flip.classList.toggle('at-back',toBack);flip.style.height=''},520)}
  G.on('click','[data-g=cog]',()=>flipTo(true));
  G.on('click','[data-g=done]',()=>{flushSave();flipTo(false)});

  const GROUPS=['Visuals','Deliverables','Live'];
  function field(f,v){const id=esc(f.id);
    if(f.type==='toggle')return '<button type=button role=switch aria-checked="'+(!!v)+'" class="g-sw'+(v?' on':'')+'" data-set="'+id+'" data-t=toggle></button>';
    if(f.type==='select'){const o=f.options||[];
      if(o.length<=3&&o.reduce((n,x)=>n+String(x[1]).length,0)<=18)return '<div class=g-seg data-seg="'+id+'">'+o.map(x=>'<button type=button class="'+(x[0]===v?'on':'')+'" data-set="'+id+'" data-t=select data-v="'+esc(x[0])+'">'+esc(x[1])+'</button>').join('')+'</div>';
      return o.map(x=>'<button type=button class="g-opt'+(x[0]===v?' on':'')+'" data-set="'+id+'" data-t=select data-v="'+esc(x[0])+'">'+esc(x[1])+'</button>').join('')}
    if(f.type==='color')return (f.options||[]).map(x=>{const c=x[0],safe=/^#[0-9a-f]{6}$/i.test(c)?c:'';
      return '<button type=button class="g-swatch'+(c==='auto'?' auto':'')+(c===v?' on':'')+'" data-set="'+id+'" data-t=select data-v="'+esc(c)+'"'+(safe?' style="background:'+safe+'"':'')+' aria-label="'+esc(c)+'"></button>'}).join('');
    if(f.type==='time')return '<div class=g-step><button type=button data-set="'+id+'" data-t=time data-d="-15" aria-label="Earlier">−</button><output>'+esc(v||'Off')+'</output>'+
      '<button type=button data-set="'+id+'" data-t=time data-d="15" aria-label="Later">+</button></div>'+(v?'<button type=button class=g-opt data-set="'+id+'" data-t=time data-d="off">Off</button>':'');
    if(f.type==='number')return '<div class=g-step><button type=button data-set="'+id+'" data-t=number data-d="-1" aria-label="Less">−</button><output>'+esc(v)+'</output>'+
      '<button type=button data-set="'+id+'" data-t=number data-d="1" aria-label="More">+</button></div>';
    if(f.type==='text')return '<input class=g-input data-set="'+id+'" data-t=text maxlength="'+(+f.max_len||200)+'" value="'+esc(v||'')+'" placeholder="'+esc(f.placeholder||'')+'" autocomplete=off>';
    return ''}
  function renderSettings(force){if(!setBox)return;if(!force&&!(flip.classList.contains('at-back')||flip.classList.contains('flipping')))return;if(!cfg){setBox.innerHTML='<div class=g-sub>Loading settings…</div>';return}
    if(setBox.contains(doc.activeElement)&&doc.activeElement.tagName==='INPUT')return;   // never re-render under the keyboard
    const groups=[],by={};cfg.schema.forEach(f=>{if(!by[f.group]){by[f.group]=[];groups.push(f.group)}by[f.group].push(f)});
    groups.sort((a,b)=>(GROUPS.indexOf(a)<0?-1:GROUPS.indexOf(a))-(GROUPS.indexOf(b)<0?-1:GROUPS.indexOf(b)));
    let h='';groups.forEach(g=>{h+='<div class=g-sgroup><div class=g-label>'+esc(g)+'</div><div class=g-srows>';
      by[g].forEach(f=>{const v=cfg.values[f.id];
        if(f.type==='sections'){const hid=v||[];h+='<div class="g-srow sub">Show</div>';(f.options||[]).forEach(o=>{h+='<div class=g-srow><div class=l>'+esc(o[1])+'</div><div class=c>'+
          '<button type=button role=switch aria-checked="'+(hid.indexOf(o[0])<0)+'" class="g-sw'+(hid.indexOf(o[0])<0?' on':'')+'" data-set="'+esc(f.id)+'" data-t=section data-v="'+esc(o[0])+'"></button></div></div>'});return}
        const stack=f.type==='text'||f.type==='color'||(f.type==='select'&&(f.options||[]).reduce((n,x)=>n+String(x[1]).length,0)>8);
        let hint=f.hint||'';if(f.id==='push'&&G.pushOff)hint='Push unavailable: '+(G.pushOff.why||'');if(f.id==='mute'&&cfg.values.mute_until)hint='Muted until '+new Date(cfg.values.mute_until*1000).toLocaleString([],{weekday:'short',hour:'2-digit',minute:'2-digit'});
        h+='<div class="g-srow'+(stack?' stack':'')+'"><div class=l>'+esc(f.label)+(hint?'<small>'+esc(hint)+'</small>':'')+'</div><div class=c>'+field(f,v)+'</div></div>'});
      h+='</div></div>'});
    h+='<div class=g-sgroup><div class=g-label>Ask Hermes to change this card…</div><div class=g-ask><input class=g-input id=gAsk maxlength=300 placeholder="e.g. add my gym class to this" enterkeyhint=send autocomplete=off>'+
       '<button type=button class="g-btn sm tint" data-g=ask>Send</button></div></div>';
    h+='<div class=g-sfoot>'+(cfg.single?'<span>Applies to this card everywhere it appears.</span>':
        '<div class=g-seg data-seg=scope style="flex:1 1 220px"><button type=button class="'+(scope==='kind'?'on':'')+'" data-g=scope data-v=kind>All '+esc(C.kind)+' cards</button>'+
        '<button type=button class="'+(scope==='card'?'on':'')+'" data-g=scope data-v=card>Just this card</button></div>')+
       '<button type=button class=g-link data-g=reset>Reset</button></div><div class=g-smsg id=gSmsg></div>';
    setBox.innerHTML=h;setBox.querySelectorAll('.g-seg').forEach(G.seg)}
  function setVal(id,v){if(!cfg)return;cfg.values[id]=v;pending[id]=v;applySettings(cfg.values);renderSettings();clearTimeout(saveT);saveT=setTimeout(flushSave,350)}
  async function flushSave(){clearTimeout(saveT);const vals=pending;pending={};if(!Object.keys(vals).length)return;
    try{const t=await G.post('settings',{values:vals,scope:scope},{quiet:true});applyCfg(JSON.parse(t));msg('Saved')}
    catch(e){msg("Couldn't save: "+e.message)}}
  function msg(t){const m=G.$('gSmsg');if(m){m.textContent=t;clearTimeout(m._h);m._h=setTimeout(()=>{m.textContent=''},2500)}}
  function schemaOf(id){return cfg&&cfg.schema.find(f=>f.id===id)}
  G.on('click','[data-set]',el=>{const id=el.dataset.set,t=el.dataset.t,f=schemaOf(id);if(!f)return;const cur=cfg.values[id];
    if(t==='toggle')setVal(id,!cur);
    else if(t==='select')setVal(id,el.dataset.v);
    else if(t==='section'){const hid=(cur||[]).slice(),k=el.dataset.v,i=hid.indexOf(k);i<0?hid.push(k):hid.splice(i,1);setVal(id,hid)}
    else if(t==='number'){const st=+f.step||1,lo=f.min==null?-1e9:+f.min,hi=f.max==null?1e9:+f.max;setVal(id,Math.max(lo,Math.min(hi,(+cur||0)+st*(+el.dataset.d))))}
    else if(t==='time'){if(el.dataset.d==='off'){setVal(id,'');return}
      let m=cur?(+cur.slice(0,2))*60+(+cur.slice(3,5)):(+el.dataset.d>0?7*60-15:7*60+15);m=((m+(+el.dataset.d))%1440+1440)%1440;
      setVal(id,String(Math.floor(m/60)).padStart(2,'0')+':'+String(m%60).padStart(2,'0'))}});
  G.on('change','input[data-set]',el=>setVal(el.dataset.set,el.value));
  G.on('click','[data-g=scope]',el=>{scope=el.dataset.v;renderSettings()});
  G.on('click','[data-g=reset]',async()=>{pending={};try{applyCfg(JSON.parse(await G.post('settings',{values:{},scope:scope,reset:true},{quiet:true})));renderSettings();msg('Reset')}catch(e){msg(e.message)}});
  async function ask(){const i=G.$('gAsk');const v=i&&i.value.trim();if(!v)return;
    const ok=await G.say('Change the "'+C.title+'" live card (kind '+C.kind+', id '+C.id+'): '+v);
    if(ok){i.value='';msg('Sent to Hermes')}else msg(G.away('Open this card in the Hermes app to ask Hermes'))}
  G.on('click','[data-g=ask]',ask);
  G.on('keydown','#gAsk',(el,e)=>{if(e.key==='Enter'){e.preventDefault();ask()}});

  // ---- settings applied live (old copies of a card pick them up on their next poll) ----
  const setFns=[];G.onSettings=fn=>{setFns.push(fn);if(cfg)try{fn(G.set)}catch(e){}};
  function applySettings(v){G.set=v||{};
    root.dataset.density=v.density==='compact'?'compact':'comfortable';
    if(v.accent&&/^#[0-9a-f]{6}$/i.test(v.accent))root.style.setProperty('--blue',v.accent);else root.style.removeProperty('--blue');
    let st=G.$('gSecStyle');if(!st){st=doc.createElement('style');st.id='gSecStyle';doc.head.appendChild(st)}
    st.textContent=(v.hidden_sections||[]).filter(s=>/^[a-z0-9_-]+$/i.test(s)).map(s=>'[data-sec="'+s+'"]{display:none!important}').join('');
    const p=PROF[v.refresh]||PROF.normal;if(p!==prof){prof=p;if(live&&!inflight)schedule()}
    setFns.forEach(fn=>{try{fn(G.set)}catch(e){console.error(e)}});hints()}
  function applyCfg(c){if(!c||!c.schema)return;const own=cfg?scope:(c.own&&c.own.length?'card':'kind');cfg=c;scope=c.single?'kind':own;cv=String(c.v);
    Object.keys(pending).forEach(k=>{cfg.values[k]=pending[k]});applySettings(cfg.values);
    renderSettings()}
  G.flip=flipTo;

  if(doc.body)build();else doc.addEventListener('DOMContentLoaded',build);
  status();
})();
