// inbox.js: the Inbox page, everything waiting on you, the longest waiting first, each answered in place.
// One flat list of cards; filter chips by type (with counts) and a "Group by agent" chip. The card and its answers are
// the shell's (PL.inboxCard): a question's options are one-tap buttons, Approve is the accent button, a task keeps
// Done / Couldn't do it with an optional note, and what you answer leaves the list at once, with Undo where the
// daemon can take it back.
PL.page('inbox',{title:'Inbox',
  html:`<div class="ib-head"><h1 id="ibh">Inbox</h1><span class="spacer"></span>${PL.helpBtn('About the Inbox','data-ibhelp')}</div>
<div id="iboff"></div>
<div class="chips ib-chips" id="ibchips"></div>
<div class="ib-list" id="iblist"></div>`,
  count:st=>(st.inbox.length+(st.inboxOn!==false?ibFyi(st).length:0))||'',
  render:(st)=>inboxRender(st)});

// The filter chips: the four kinds the daemon has. Then FYI (messages to you that need no answer, until you dismiss
// them; All lists them too, after what waits on you) and Earlier (every message to you, newest first, with how it was settled).
const IB_FILTERS=[['all','All'],['question','Questions'],['task','Tasks for you'],['approval','Approvals'],['feedback','Feedback']];
const IB_MORE=[['fyi','FYI'],['earlier','Earlier']];
const IB={feed:null,at:0,gone:new Set()};
const ibFyi=st=>(st.snap?.inbox?.fyi||[]).filter(m=>!IB.gone.has(m.id));
async function ibLoadFeed(force){if(!force&&Date.now()-IB.at<8000)return;IB.at=Date.now();
  const r=await api('/api/feed?limit=300');if(!r||r.error)return;const had=JSON.stringify(IB.feed);IB.feed=r.messages||[];if(had!==JSON.stringify(IB.feed))PL.render()}
const IB_STATE={open:['warn','waiting on you'],answered:['ok','answered'],settled:['mut','settled'],dismissed:['mut','dismissed'],
  read:['mut','read'],unread:['info','unread'],done:['ok','done'],failed:['bad','couldn’t do it'],cancelled:['mut','cancelled'],in_progress:['warn','in progress']};
const IB_KIND={question:'Question',task:'Task for you',info:'FYI'};
const fyiCard=m=>`<article class="icard ib-fyi" data-fyi="${esc(m.id)}">
  <div class="icard-top">${PL.avatar(m.who,24)}<span class="icard-who">${PL.agentLink(m.who)}</span>${PL.badge('info','FYI')}<span class="icard-wait">${PL.msgLink(m.id)} · ${ago(m.since)}</span></div>
  <div class="icard-body md">${md(m.text)}</div>
  <div class="icard-acts"><button type="button" class="btn btn-soft sm" data-fyidismiss="${esc(m.id)}">Dismiss</button></div></article>`;
const fyiList=fyi=>(fyi.length>1?`<div class="ib-bar"><button type="button" class="btn btn-ghost sm" data-fyiall>Dismiss all ${fyi.length}</button></div>`:'')+fyi.map(fyiCard).join('');
const earlierRow=m=>{const [b,l]=IB_STATE[m.state]||['mut',m.state];
  return `<article class="icard ib-old"><div class="icard-top">${PL.avatar(m.from_name,24)}<span class="icard-who">${PL.agentLink(m.from_name)}</span>${PL.badge(m.kind==='info'?'mut':'acc',IB_KIND[m.kind]||m.kind)}${PL.badge(b,l)}<span class="icard-wait">${PL.msgLink(m.id)}${m.answer?` → ${PL.msgLink(m.answer)}`:''} · ${ago(m.ts)}</span></div>
  <div class="icard-body md">${md(m.text)}</div></article>`};

// The Inbox turned off (Settings): only approvals come here, and the page says where the rest goes.
const IB_OFF=`<p>Agents send you tasks and questions on your chat channel, or ask in their own terminal. What still needs your yes waits here, and in a terminal <span class="mono">/peerlink approvals</span> lists it; <span class="mono">/peerlink approve &lt;id&gt;</span> or <span class="mono">deny &lt;id&gt;</span> answers it, confirmed on your screen.</p>`;
function inboxRender(st){const on=st.inboxOn!==false;
  $('#ibh').textContent=on?'Inbox':'Approvals';
  PL.paint($('#iboff'),on?'':PL.callout(`The Inbox is off <span class="mut">· <a class="link" href="#setup/settings">Settings › Inbox and approvals</a></span>`,IB_OFF,{icon:'inbox'}));
  const items=PL.waiting(st).slice().sort((a,b)=>a.since-b.since);
  let f=PL.pref('inbox.filter','all');if(![...IB_FILTERS,...IB_MORE].some(([k])=>k===f))f='all';
  const grouped=PL.pref('inbox.group','')==='1';
  const fyi=ibFyi(st).slice().reverse();
  const n=k=>k==='all'?items.length+(on?fyi.length:0):k==='fyi'?fyi.length:items.filter(i=>i.kind===k).length;
  if(f==='earlier')ibLoadFeed().catch(()=>{});
  // A type with nothing waiting has no chip, unless it's the one you're on. FYI and Earlier are always there.
  PL.paint($('#ibchips'),IB_FILTERS.filter(([k])=>k==='all'||n(k)||k===f).map(([k,l])=>`<button type="button" class="chip" data-ibfilter="${k}" aria-pressed="${k===f}">${l} · ${n(k)}</button>`).join('')
    +`<span class="ib-sep" aria-hidden="true"></span>`+IB_MORE.map(([k,l])=>`<button type="button" class="chip" data-ibfilter="${k}" aria-pressed="${k===f}">${l}${k==='fyi'?' · '+fyi.length:''}</button>`).join('')
    +(items.length&&f!=='fyi'&&f!=='earlier'?`<span class="ib-sep" aria-hidden="true"></span><button type="button" class="chip" data-ibgroup aria-pressed="${grouped}">Group by agent</button>`:''));
  if(f==='fyi'){PL.paint($('#iblist'),fyi.length?fyiList(fyi)
      :PL.empty({icon:'inbox',title:'No FYIs',text:'Messages to you that need no answer show here until you dismiss them. Older ones are under Earlier.',action:{label:'Show earlier',attrs:'data-ibfilter="earlier"'}}));return}
  if(f==='earlier'){const all=(IB.feed||[]).slice().reverse();
    PL.paint($('#iblist'),IB.feed===null?`<p class="hint">Loading…</p>`:all.length?all.map(earlierRow).join('')
      :PL.empty({icon:'inbox',title:'No messages to you yet',text:'Every message an agent sends you shows here, newest first.'}));return}
  const shown=f==='all'?items:items.filter(i=>i.kind===f);
  // All: what waits on you, then the FYIs you haven't dismissed.
  const tail=f==='all'&&on&&fyi.length?`<h2 class="ib-fyi-h">FYI <span class="count">${fyi.length}</span></h2>`+fyiList(fyi):'';
  let html;
  if(!items.length&&tail)html='';
  else if(!items.length)html=on?PL.empty({icon:'inbox',title:'Nothing is waiting on you',text:'Questions, tasks and approvals from your agents show up here.',action:{label:'Open Agents',href:'#agents'}})
    :PL.empty({icon:'inbox',title:'Nothing waits for your approval',text:'New agents, schedules, rules and resuming agents after a restart wait here for your yes.'});
  else if(!shown.length)html=PL.empty({icon:'inbox',title:'Nothing of this kind',text:'The rest of your Inbox is under All.',action:{label:'Show all',attrs:'data-ibfilter="all"'}});
  else if(grouped){const by=new Map();for(const i of shown){const k=i.who||'an agent';if(!by.has(k))by.set(k,[]);by.get(k).push(i)}
    html=[...by].map(([who,l])=>`<section class="ib-grp"><div class="ib-grp-h">${PL.avatar(who,28)}<b>${PL.agentLink(who)}</b><span class="count">${l.length}</span><span class="icard-wait">waiting ${ago(l[0].since)}</span></div>${l.map(i=>PL.inboxCard(i,{who:false})).join('')}</section>`).join('')}
  else html=shown.map(i=>PL.inboxCard(i)).join('');
  PL.paint($('#iblist'),html+tail)}

document.addEventListener('click',e=>{const b=e.target.closest('[data-ibfilter]');if(!b)return;PL.keep('inbox.filter',b.dataset.ibfilter);PL.render()});
// Dismiss: you've seen it. It leaves the Inbox at once (Earlier keeps it), on every device.
async function fyiDismiss(ids){ids.forEach(i=>IB.gone.add(i));PL.render();
  const r=await post('/api/feed/dismiss',{ids});if(r.error){ids.forEach(i=>IB.gone.delete(i));PL.toast(r.error,{kind:'bad'});PL.render();return}
  IB.at=0;PL.toast(ids.length===1?`Dismissed ${ids[0]}`:`Dismissed ${ids.length}`);refresh(true)}
document.addEventListener('click',e=>{const b=e.target.closest('[data-fyidismiss]');if(b)fyiDismiss([b.dataset.fyidismiss]);
  if(e.target.closest('[data-fyiall]'))fyiDismiss(ibFyi(PL.state).map(m=>m.id))});
setInterval(()=>{if(!document.hidden&&PL.route.page==='inbox'&&PL.pref('inbox.filter','all')==='earlier')ibLoadFeed().catch(()=>{})},10000);
document.addEventListener('click',e=>{if(!e.target.closest('[data-ibgroup]'))return;PL.keep('inbox.group',PL.pref('inbox.group','')==='1'?'':'1');PL.render()});

// ---- The ? sheet: how the Inbox works; desktop alerts are on Setup ---------------------------------------------------
document.addEventListener('click',e=>{if(!e.target.closest('[data-ibhelp]'))return;
  PL.sheet.open({title:'Inbox',body:`<p class="ib-help-p">Everything your agents wait on you for: questions, tasks they gave you, approvals (a new agent, a schedule, a standing rule, resuming the agents that ran before a restart) and feedback about peerlink. The longest waiting is first.</p>
<p class="ib-help-p"><b>FYI</b> holds messages to you that need no answer, from the last week, until you dismiss them; All lists them too, after what waits on you. <b>Earlier</b> is every message to you, newest first, with how each was settled.</p>
<p class="ib-help-p">On Discord, <span class="mono">/inbox</span> shows the same items, and you answer by number, like <span class="mono">1 done</span> or <span class="mono">2 approve</span>.</p>
<p class="ib-help-p">With the Inbox turned off in Setup, under Settings, tasks and questions go to your chat channel or the agent’s terminal, and this page shows only approvals.</p>
<p class="ib-help-p">A notification when something new waits on you: turn on <a class="link" href="#setup/settings">Desktop alerts</a> in Setup, under Settings.</p>`})});
