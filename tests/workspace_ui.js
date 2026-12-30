// Exercise Today in a synthetic tab. No browser, account, provider or network.
'use strict';
const fs=require('node:fs'), path=require('node:path'), vm=require('node:vm');
const assert=require('node:assert/strict');
const script=fs.readFileSync(path.join(__dirname,'../core/static/workspace.js'),'utf8');
const html=fs.readFileSync(path.join(__dirname,'../core/static/workspace.html'),'utf8');
const elements=new Map(), events={}, calls=[];
function el(){
  return {value:'',hidden:false,open:false,dataset:{},children:[],textContent:'',
    options:[],getBoundingClientRect:()=>({top:0,left:0}),classList:{add(){},remove(){},contains(){return false;}},
    focus(){},scrollIntoView(){},scrollTop:0,
    addEventListener(){}, setAttribute(){}, removeAttribute(){},remove(){},
    append(...children){this.children.push(...children);},
    insertBefore(child,anchor){
      child.remove();
      this.children.splice(anchor?this.children.indexOf(anchor):this.children.length,0,child);
      child.remove=()=>{this.children=this.children.filter(n=>n!==child);};
    },
    replaceChildren(...children){this.replaced=(this.replaced||0)+1;this.children=children;},
    showModal(){this.open=true;}, close(){this.open=false;}};
}
for(const match of html.matchAll(/ id="([^"]+)"/g))elements.set(match[1],el());
const get=id=>{assert.ok(elements.has(id),id);return elements.get(id);};
const meta=(key,id)=>selector=>selector==='main'?el():({getAttribute:()=>selector.includes('desk-key')?key:id});
let session='original',fail=false,serverKey='first',response;
const context={
  document:{getElementById:get,querySelector:meta('first','original'),querySelectorAll:()=>[],
    documentElement:el(),createElement:el,createElementNS:el,addEventListener(){},elementFromPoint:()=>null},
  DOMParser:class {parseFromString(){return {querySelector:meta(serverKey,session)};}},
  crypto:{randomUUID:()=> 'sample-editor-id'},location:{hash:''},window:{innerWidth:900,DandoriTicket:()=>({clear(){}})},
  matchMedia:()=>({addEventListener(){}}),addEventListener:(n,fn)=>{events[n]=fn;},
  AbortController,setTimeout(){},clearTimeout(){},console,
  async fetch(url,request){
    const body=request.body&&JSON.parse(request.body);
    if(body?.action==='detail'){
      const r=response.items?.find(i=>i.id===body.id);
      return {ok:true,json:async()=>({...r,note:''})};
    }
    calls.push([url,body,request.headers?.['X-Desk-Key']]);
    if(url==='/workspace'){
      if(fail)throw Error('offline');
      return {ok:true,text:async()=>''};
    }
    if(request.headers['X-Desk-Key']!==serverKey)return {status:403,json:async()=>({error:'bad key'})};
    return {status:200,ok:true,json:async()=>response};
  }
};
const source={id:'demo.chat',label:'Chat',account:'demo',feature:'chat',generation:'1',due:200,checked:98};
const item={id:1,seq:1,edit:0,revision:'v1',seen:1,source:source.id,title:'First',summary:''};
response={seq:1,now:100,rev:1,prefs:{theme:'desk',interval:5},deskTheme:'christmas',reset:true,sources:[source],
  items:[item],seen:[],removed:[],legacy:true,syncHistory:{linked:4,gaps:1,attempt:'2026-01-01'},legacyCheck:'Changes pending',legacyWarning:true};
async function run(){
  vm.runInNewContext(script,context);
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(context.document.documentElement.dataset.theme,'christmas');
  assert.equal(get('themeArt').href,'/workspace-art/christmas.css');
  assert.equal(get('problem').hidden,true);
  assert.equal(get('health').className,'warn');
  assert.match(get('syncHistory').textContent,/4 linked tasks · 1 gap/);
  assert.match(get('syncHistory').textContent,/completion unconfirmed/);
  const firstResponse=response;
  response={review:[{url:'javascript:bad',refs:[]}],recent:[{ref:'Sample',at:'2026-01-01',lines:['Status A → B']}]};
  get('recentWork').hidden=true;
  get('syncStatus').hidden=false;
  get('activity').onclick();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(get('recentWork').children.length,1);
  assert.equal(get('recentWork').children[0].children[1].textContent,'Status A → B');
  response=firstResponse;
  const card=get('items').children[0], before=get('coverage').children[0];
  assert.match(before.textContent,/Checked/);
  assert.equal(get('coverage').children[1].className,'warn');
  assert.equal(card.children[1].children[0].textContent,'First');
  response={same:true,deskTheme:'sakura',now:101,legacyCheck:'Changes pending',legacyWarning:true};
  await events.online();
  assert.equal(get('coverage').children[0],before);
  assert.equal(card.replaced,1);
  assert.equal(context.document.documentElement.dataset.theme,'sakura');
  assert.equal(get('themeArt').href,'/workspace-art/sakura.css');
  get('title').value='日本語の入力中';
  serverKey='second';
  response={seq:2,now:110,rev:1,prefs:{theme:'system',interval:5},reset:true,sources:[source],
    items:[{...item,seq:2,title:'Updated'}],seen:[],removed:[],legacy:true,legacyCheck:'Checked'};
  await events.online();
  assert.equal(get('problem').hidden,true);
  assert.equal(get('title').value,'日本語の入力中');
  assert.equal(get('items').children[0],card);
  assert.equal(card.children[1].children[0].textContent,'Updated');
  assert.equal(calls.at(-1)[1].after,0);
  assert.equal(calls.at(-1)[2],'second');
  assert.equal(get('health').className,'');
  const stable=get('coverage').children[0];
  response={same:true,now:400,legacyCheck:'Last update failed',legacyWarning:true};
  await events.online();
  assert.equal(get('coverage').children[0],stable);
  assert.match(stable.textContent,/Behind schedule/);
  assert.equal(stable.className,'warn');
  assert.equal(get('health').className,'warn');
  assert.equal(get('title').value,'日本語の入力中');
  const notes={...source,id:'demo.notes',feature:'meetings',label:'Notes',checked:402,due:700};
  response={seq:4,now:405,rev:1,prefs:{theme:'system',interval:5},reset:true,sources:[source,notes],
    items:[{...item,seq:2,seen:0,draft_count:1},{...item,id:2,seq:4,source:notes.id,title:'Notes'}],
    seen:[],removed:[],legacy:true,calendarPlan:{waiting:1,checked:395,next:510}};
  await events.online();
  assert.equal(get('meetingTitle').textContent,'New meeting notes');
  assert.equal(get('newCount').textContent,'2');
  assert.ok(get('tabs').children.some(tab=>tab.textContent==='Drafts'));
  const timing=get('coverage').children.find(row=>row.textContent.includes('Awaiting notes'));
  assert.match(timing.textContent,/1 meeting · Checked .*Next around/);
  get('meetings').onclick();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(get('read').textContent,'Mark 1 shown as seen');
  // A second update arrives while scrolling. It is not on the screen yet.
  events.scroll();
  response={seq:5,now:410,rev:1,reset:false,sources:[source,notes],items:[
    {...item,id:3,seq:5,source:notes.id,title:'Another note'}],seen:[],removed:[]};
  await events.online();
  response={same:true,now:411};
  get('read').onclick();
  await new Promise(resolve=>setImmediate(resolve));
  const reviews=calls.filter(([,body])=>body?.action==='review');
  assert.equal(reviews.length,1);
  assert.deepEqual(reviews[0][1],{through:4,ids:[2],action:'review'});
  serverKey='third';fail=true;
  await events.online();
  assert.match(get('problem').textContent,/restart/);
  session='another';fail=false;
  await events.online();
  assert.match(get('problem').textContent,/different workspace/);
  assert.equal(get('title').value,'日本語の入力中');
  assert.ok(!calls.some(([,body,key])=>key==='third'||JSON.stringify(body||{}).includes('日本語')));
  assert.ok(calls.every(([,body])=>!body||['state','editor','review','activity'].includes(body.action)));
  console.log('Today passed · quiet sync, restart, offline recovery, workspace isolation, draft continuity');
}
async function nativeWake(legacy=false){
  serverKey='first';
  for(const id of elements.keys())elements.set(id,el());
  const timers=new Map();
  const observer={...context,setTimeout(fn,ms){timers.set(ms,fn);return ms;},clearTimeout(ms){timers.delete(ms);}};
  response={seq:9,now:300,rev:1,storage:'rust',legacy,deliveryCursor:6,prefs:{theme:'system',interval:5},reset:true,
    sources:[source],items:[{...item,seq:9}],seen:[],removed:[]};
  vm.runInNewContext(script,observer);
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(timers.has(3500),false);
  const watch=timers.get(100);
  response={changed:true};
  await watch();
  assert.equal(calls.at(-1)[0],'/api/workspace/watch');
  assert.equal(calls.at(-1)[1].after,9);
  assert.equal(calls.at(-1)[1].delivery,6);
  response={seq:10,now:301,rev:1,sources:[source],items:[{...item,seq:10,title:'Arrived'}],removed:[],seen:[]};
  await timers.get(0)();
  assert.equal(calls.at(-1)[1].after,9);
  assert.equal(get('items').children[0].children[1].children[0].textContent,'Arrived');
  observer.fetch=async()=>{throw Error('offline');};
  await timers.get(100)();
  assert.ok(timers.has(3500));
  console.log('Native Today passed · commit wake, incremental fetch and timer recovery');
}
async function protectDraft(){
  serverKey='first';session='original';
  for(const id of elements.keys())elements.set(id,el());
  response={seq:1,now:100,rev:1,prefs:{theme:'system',interval:5,ai:'chatgpt'},reset:true,
    sources:[source],items:[item],seen:[],removed:[]};
  vm.runInNewContext(script,context);
  await new Promise(resolve=>setImmediate(resolve));
  get('packet').value='My edited handoff';
  get('packet').dataset.changed='1';
  get('note').value='My note';
  response={...response,seq:2,items:[{...item,seq:2,revision:'v2',title:'New evidence'}]};
  await events.online();
  assert.equal(get('outdated').hidden,false);
  assert.equal(get('transfer').hidden,true);
  assert.equal(get('previousText').value,'My edited handoff');
  get('compare').onclick();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(get('note').value,'My note');
  assert.equal(get('previousText').value,'My edited handoff');
  assert.equal(get('headline').textContent,'New evidence');
  assert.ok(!calls.some(([,body])=>JSON.stringify(body||{}).includes('My edited handoff')));
  console.log('Today passed · incoming evidence preserves note and previous handoff');
}
async function weekNavigation(){
  const selected=[];
  let reads=0;
  const tick=()=>new Promise(resolve=>setImmediate(resolve));
  for(const id of elements.keys())elements.set(id,el());
  const test={...context,location:{hash:'#week'},window:{innerWidth:900,DandoriTicket:()=>({
    clear(){},index:async revision=>({revision,tickets:[],sessions:[],milestones:[]}),
    show:async options=>selected.push(options.day.date)
  })}};
  response={seq:1,now:300,rev:1,legacy:true,prefs:{theme:'system',interval:5},reset:true,
    deliveryRevision:'v1',calendarPlan:{checked:200},today:'2026-12-24',items:[],sources:[],removed:[],seen:[]};
  test.fetch=async(url,req)=>{
    const {action,revision}=JSON.parse(req.body);
    if(action==='delivery'){
      reads++;
      const days=[21,22,23,24,25].map(d=>({date:'2026-12-'+d,jobs:[],
        events:d===24?[{end:'1970-01-01T00:10:00Z',title:'Review',work:true}]:[]}));
      return {ok:true,json:async()=>({days,revision,calendar:true,offDays:['2026-12-25']})};
    }
    return {ok:true,json:async()=>response};
  };
  vm.runInNewContext(script,test);
  await tick();
  assert.equal(selected.at(-1),'2026-12-24');
  const friday=get('items').children[4];
  assert.match(friday.children[0].textContent,/Out of office/);
  friday.onclick();
  await tick();
  assert.equal(selected.at(-1),'2026-12-25');
  response={...response,same:true,reset:false,now:500};
  await events.online();
  assert.equal(reads,1,'A quiet check should not recalculate the week');
  response.now=610;
  await events.online();
  assert.equal(reads,2,'Meeting end should expire the join link');
  response.deliveryRevision='v2';
  await events.online();
  assert.equal(reads,3);
  assert.equal(selected.at(-1),'2026-12-25','Keep the selected day after a board edit');
  response.calendarPlan={checked:620};
  await events.online();
  assert.equal(reads,4,'Refresh for a new calendar receipt');
  console.log('Week passed · time off, quiet checks, meeting end, selection and calendar updates');
}
const settle=()=>new Promise(resolve=>setImmediate(resolve));

function syntheticTab(fetch,options={}){
  for(const id of elements.keys())elements.set(id,el());
  const timers=new Map(), listeners={};
  let serial=0;
  const tab={...context,fetch,AbortSignal,URL,
    Option:class{constructor(label,value){this.textContent=label;this.value=value;}},
    document:{...context.document,hidden:false,addEventListener:(name,fn)=>listeners[name]=fn},
    addEventListener:(name,fn)=>listeners[name]=fn,
    setTimeout(fn,ms){timers.set(++serial,{fn,ms});return serial;},
    clearTimeout(id){timers.delete(id);},
    ...options};
  function advance(ms){
    const entry=Array.from(timers).find(([,timer])=>timer.ms===ms);
    assert.ok(entry,'No timer set for '+ms+'ms');
    timers.delete(entry[0]);
    return entry[1].fn();
  }
  vm.runInNewContext(script,tab);
  return {listeners,advance,document:tab.document,timers};
}
const reply=(body,status=200)=>({status,ok:status>=200&&status<300,json:async()=>body});
const snapshot=()=>({seq:9,now:100,rev:1,prefs:{theme:'system',interval:5},
  reset:true,sources:[source],items:[],seen:[],removed:[]});

async function localCapture(){
  let discard=false,adds=0;
  const {listeners,document}=syntheticTab(async(url,req)=>{
    if(JSON.parse(req.body||'{}').action==='add')adds++;
    return reply(snapshot());
  },{confirm:()=>discard});
  await settle();
  document.querySelector=selector=>selector==='dialog[open]'?null:context.document.querySelector(selector);
  get('capture').hidden=true;
  get('newTask').onclick();
  assert.equal(get('capture').hidden,false);
  get('title').value='下書き';
  const event={key:'Escape',preventDefault(){},target:{closest:()=>true}};
  listeners.keydown({...event,isComposing:true});
  assert.equal(get('capture').hidden,false);
  listeners.keydown(event);
  assert.equal(get('capture').hidden,true);
  assert.equal(get('newTask').textContent,'Resume task');
  get('newTask').onclick();
  assert.equal(get('title').value,'下書き');
  listeners.click({target:{closest:()=>null}});
  assert.equal(get('capture').hidden,true);
  get('newTask').onclick();
  get('cancelTask').onclick();
  assert.equal(get('capture').hidden,false);
  discard=true;get('cancelTask').onclick();
  assert.equal(get('title').value,'');
  assert.equal(get('capture').hidden,true);
  assert.equal(adds,0);
  get('newTask').onclick();get('title').value='Personal task';
  get('capture').onsubmit({preventDefault(){}});
  await settle();
  assert.equal(adds,1);
  assert.equal(get('capture').hidden,true);
  assert.equal(get('title').value,'');
  get('profile').elements={namedItem:()=>({})};
  get('settings').onclick();await settle();
  assert.equal(get('textSize').value,'standard');
  get('textSize').value='large';get('textSize').onchange();get('profile').onchange();
  assert.equal(document.documentElement.dataset.textSize,'large');
  assert.equal(get('dismiss').textContent,'Discard');
  get('preferences').close();get('preferences').onclose();
  assert.equal(document.documentElement.dataset.textSize,'standard');
  console.log('Task dismissal, resuming, explicit submission and text-size preview passed');
}

async function nativeUpdates(){
  const signals=[];
  let quits=0;
  const {listeners}=syntheticTab(async(url,req)=>{
    if(url==='/api/desktop/quit'){
      assert.equal(req.headers['X-Desk-Key'],'first');
      quits++;
      return quits===1?reply({error:'Busy'},409):reply({state:'stopping'},202);
    }
    if(url==='/api/updates')return reply({version:'2.0.0'});
    return reply({...snapshot(),desktop:true});
  },{window:{...context.window,dandoriUpdater:true},location:{hash:'#updates',assign:path=>signals.push(path)}});
  get('profile').elements={namedItem:()=>({})};
  await settle();
  assert.deepEqual(signals,['/_updates/status']);
  const report=flags=>listeners['dandori-updates']({detail:flags});
  report(7);
  assert.equal(get('autoUpdates').checked,true);
  assert.equal(get('update').disabled,false);
  assert.equal(get('version').textContent,'2.0.0');
  get('update').onclick();
  await settle();
  get('autoUpdates').checked=false;
  get('autoUpdates').onchange();
  get('autoUpdates').checked=true;
  get('autoUpdates').onchange();
  assert.deepEqual(signals.slice(1),['/_updates/check','/_updates/disable','/_updates/enable']);
  assert.equal(get('managedInstall').hidden,true);
  report(17);
  assert.match(get('updateStatus').textContent,/Checking for updates/);
  report(83);
  assert.match(get('updateStatus').textContent,/No newer compatible/);
  report(147);
  assert.match(get('updateStatus').textContent,/Could not check/);
  report(55);
  assert.equal(get('managedInstall').hidden,false);
  assert.equal(get('quickUpdate').hidden,false);
  assert.equal(get('update').hidden,true);
  assert.match(get('updateStatus').textContent,/background service together/);
  report(9);
  assert.match(get('updateStatus').textContent,/Restart paused/);
  const restart=listeners['dandori-update-ready'];
  get('title').value='Unfinished task';
  await restart();
  assert.equal(quits,0);
  get('title').value='';
  await restart();
  await Promise.all([restart(),restart()]);
  await restart();
  assert.equal(quits,2,'Retry when safe and never quit twice');
  console.log('Signed updates passed · settings, managed service, drafts and restart coordination');
}

async function reviewSlack(){
  const review=['1700000000000000','1700000001000000'].map(ts=>({
    refs:['Book'],url:'https://example.slack.com/archives/D123/p'+ts
  }));
  review.push({refs:['Bad'],url:'https://slack.com.example.org/archives/D123/p1700000000000000'});
  const {listeners}=syntheticTab(async(url,req)=>reply(JSON.parse(req.body).action==='activity'?
    {review,recent:[]}:{...snapshot(),legacy:true,syncHistory:{unmatched:2},legacyCheck:'Checked'}));
  await settle();
  assert.match(get('health').textContent,/2 Slack messages/);
  get('syncStatus').hidden=false;
  get('reviewSlack').onclick();await settle();
  const box=get('recentWork');
  assert.equal(box.children.length,1);
  assert.equal(box.children[0].open,true);
  assert.equal(box.children[0].children[1].href,review[1].url);
  get('activity').onclick();await settle();
  assert.match(box.children[0].textContent,/No ticket changes/);
  console.log('Slack review passed · grouped matches, newest first, safe links, separate activity');
}

async function managedRestart(){
  const actions=[],signals=[];
  const {listeners,advance}=syntheticTab(async(url,req)=>{
    const action=JSON.parse(req.body).action;
    if(url!=='/api/updates')return reply({...snapshot(),desktop:true});
    actions.push(action);
    if(action==='managedStatus'){
      if(actions.filter(a=>a==='managedStatus').length===1)throw Error('disconnected');
      return reply({phase:'ready',idle:true});
    }
    return reply({version:'2.0.8'});
  },{window:{...context.window,dandoriUpdater:true},location:{hash:'#updates',assign:path=>signals.push(path)}});
  get('profile').elements={namedItem:()=>({})};
  await settle();
  listeners['dandori-updates']({detail:55});
  get('managedInstall').onclick();await settle();
  advance(1500);await settle();
  assert.match(get('managedProgress').textContent,/Reconnecting/);
  get('title').value='Unsaved';
  advance(1500);await settle();
  assert.ok(!signals.includes('/_updates/finish-managed'));
  get('title').value='';
  advance(1500);await settle();
  assert.equal(signals.at(-1),'/_updates/finish-managed');
  assert.equal(actions.filter(x=>x==='managedStart').length,1);
  console.log('Managed update passed · one launch, reconnect, protect new edits');
}

async function receipts(){
  let current={...snapshot(),sources:[{...source,checked:null}]};
  const {listeners}=syntheticTab(async()=>reply(current));
  get('preferences').open=true;
  await settle();
  const account=get('accounts').children[0],coverage=get('coverage').children[0];
  const check=account.children[3].children[0];
  assert.match(get('health').textContent,/awaiting first check/);
  assert.match(account.children[2].textContent,/Never checked/);
  assert.doesNotMatch(account.children[2].textContent,/Checked/);
  assert.match(coverage.textContent,/Never checked/);
  current={...snapshot(),sources:[{...source,checked:null,expires:250}]};
  await listeners.online();
  assert.equal(get('accounts').children[0],account);
  assert.equal(check.disabled,true);
  assert.match(coverage.textContent,/First check in progress/);
  current={...snapshot(),sources:[{...source,error:'rate_limit',retry:230,due:220}]};
  await listeners.online();
  assert.equal(check.disabled,true);
  assert.match(coverage.textContent,/Provider delayed.*Checked.*Next around/);
  assert.equal(get('health').className,'warn');
  current={...snapshot(),sources:[{...source,error:'auth',blocked:true,checked:null}]};
  await listeners.online();
  assert.match(coverage.textContent,/Sign in again.*Never checked/);
  assert.doesNotMatch(coverage.textContent,/Next around|Due now/);
  current=snapshot();
  await listeners.online();
  assert.equal(check.disabled,false);
  assert.equal(account.children[3].children[0],check);
  assert.equal(get('health').className,'');
  const prior=coverage.textContent;
  current={...snapshot(),sources:[{...source,expires:150}]};
  await listeners.online();
  assert.equal(coverage.textContent,prior,'A background lease should not blink the last receipt');
  assert.equal(get('accounts').replaced,1);
  console.log('Receipts passed · first sync, retry window, sign-in and stable settings controls');
}

async function recoverView(){
  let status=200,reads=0;
  const {listeners,advance}=syntheticTab(async(url,req)=>{
    const body=JSON.parse(req.body);
    assert.equal(body.action,'state');
    reads++;
    if(reads===1)return reply(snapshot());
    assert.equal(body.after,9,'Retry should keep the verified cursor');
    if(status===0)throw Error('disconnected');
    return reply({same:true,seq:9,now:110},status);
  });
  await settle();
  const label=get('health').textContent;
  status=409;
  await listeners.online();
  assert.equal(get('health').textContent,label);
  assert.equal(get('problem').hidden,true);
  await advance(250);
  assert.match(get('health').textContent,/Update delayed/);
  assert.match(get('problem').textContent,/Showing the view from/);
  assert.doesNotMatch(get('health').textContent,/Offline/);
  status=200;
  await advance(500);
  assert.equal(get('problem').hidden,true);
  status=0;
  await listeners.online();
  assert.match(get('health').textContent,/Reconnecting/);
  status=200;
  await advance(1500);
  assert.equal(get('problem').hidden,true);
  assert.equal(get('health').textContent,label);
  console.log('Recovery passed · quiet commit race, delayed warning, verified cursor and retry');
}

async function visibility(){
  let reads=0,live=0;
  const {listeners,advance,document}=syntheticTab(async(url,req)=>{
    const body=JSON.parse(req.body);
    if(body.action==='watch'){
      live++;
      return new Promise((resolve,reject)=>req.signal.addEventListener('abort',()=>{
        live--;reject(Error('cancelled'));
      }));
    }
    if(body.action==='state'){
      reads++;
      return reply(reads===1?{...snapshot(),storage:'rust',deliveryCursor:6}:
        {same:true,seq:9,now:105,deliveryCursor:7});
    }
    throw Error('Unexpected operation');
  });
  await settle();
  const wait=advance(100);
  assert.equal(live,1);
  document.hidden=true;
  listeners.visibilitychange();
  await wait;
  assert.equal(live,0);
  await listeners.online();
  await listeners.focus();
  assert.equal(reads,1,'Background tab performed unnecessary work');
  document.hidden=false;
  await listeners.visibilitychange();
  await listeners.focus();
  assert.equal(reads,2,'Restoring one window should need only one check');
  assert.equal(get('problem').hidden,true);
  console.log('Visibility passed · cancelled hidden watch, one check on return');
}

async function detailRecovery(){
  let reads=0,details=0;
  const {advance}=syntheticTab(async(url,req)=>{
    const {action}=JSON.parse(req.body);
    if(action==='state'){
      reads++;
      return reply(reads===1?{...snapshot(),items:[item]}:{same:true,seq:9,now:111});
    }
    if(action==='detail'){
      if(++details===1)throw Error('lost response');
      return reply({...item,note:''});
    }
    throw Error('Unexpected operation');
  });
  await settle();
  assert.match(get('hint').textContent,/Checking again/);
  const card=get('items').children[0];
  await advance(1000);
  await settle();
  assert.equal(details,2);
  assert.equal(get('headline').textContent,'First');
  assert.equal(get('hint').hidden,true);
  assert.equal(get('items').children[0],card);
  assert.equal(card.replaced,1);
  console.log('Detail recovery passed · retry on unchanged board without rebuilding list');
}

async function connectionCheck(){
  const ready={state:'ready',rows:[{name:'google',target:'google',ok:false,action:'Sign in'}]};
  let health=ready;
  const {listeners}=syntheticTab(async url=>url==='/api/status'?reply({health}):
    reply({...snapshot(),rev:0,legacy:true}));
  await settle();
  const panel=get('checks');
  panel.querySelectorAll=()=>panel.children.map(row=>row.children[2]).filter(Boolean);
  const role={};
  get('profile').elements={namedItem:()=>role};
  get('settings').onclick();
  await settle();
  assert.equal(get('save').textContent,'Save settings');
  assert.equal(get('prefsTitle').textContent,'Workspace settings');
  assert.equal(role.value,'cdl');
  assert.match(html,/form="profile" id="save"/);
  get('name').value='A name';get('profile').oninput();
  assert.equal(get('prefState').textContent,'Unsaved changes');
  assert.equal(get('dismiss').textContent,'Discard');
  get('name').value='';get('profile').oninput();
  assert.equal(get('dismiss').textContent,'Close');
  const jumps=[];
  for(const id of ['connectionsTitle','more','updatesTitle'])get(id).scrollIntoView=()=>jumps.push(id);
  for(const id of ['goConnections','goSync','goUpdates'])get(id).onclick();
  await settle();
  assert.deepEqual(jumps,['connectionsTitle','more','updatesTitle']);
  await listeners.online();
  await settle();
  const row=panel.children[0], connect=row.children[2];
  assert.equal(connect.textContent,'Sign in');
  health={state:'running',rows:[]};
  await listeners.online();
  await settle();
  assert.equal(panel.children[0],row);
  assert.equal(connect.disabled,true);
  health=ready;
  await listeners.online();
  await settle();
  assert.equal(panel.children[0],row);
  assert.equal(connect.disabled,false);
  assert.equal(panel.replaced,1);
  console.log('Connection check passed · sign-in control survives health polling');
}

async function ticketControls(older=false){
  const at='2026-12-25T12:30:00Z';
  const job={id:'17',state:'waiting',waits_on:{who:'Client'},title:'Check dates'};
  const ticket={ref:'Review',status:'In progress',priority:older?'Priority':'Top Priority',
    section:'This cycle',assignee:'A. Example',due_on:'2027-02-12',jobs:[job],asana_url:'https://app.asana.com/0/123/456'};
  const record={...item,source:'desk',job:job.id,seen:0,stamp:Date.parse(at)/1000+(older?120:0)};
  const state={...snapshot(),items:[record],legacy:true,deliveryRevision:'test',lastChange:{at}};
  const calls=[];
  const window={innerWidth:900};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../core/static/ticket.js'),'utf8'),{window,URL,document:context.document});
  const {link}=window.DandoriTicket({});
  window.DandoriTicket=()=>({link,clear(){},index:async revision=>({revision,board:'board',tickets:[ticket]}),
    async show({onTicket}){onTicket(ticket,job);return true;}});
  syntheticTab(async(url,request)=>{
    const {action}=JSON.parse(request.body);
    calls.push(action);
    if(action==='detail')return reply({...record,note:''});
    if(action==='activity')return reply({recent:[{ref:ticket.ref,at,lines:['Date changed','Client requested Monday']}]});
    return reply(state);
  },{window});
  await settle();
  assert.equal(get('statusReview').hidden,true);
  assert.equal(get('jumpDraft').hidden,true);
  assert.equal(get('ticketLink').children[0].href,ticket.asana_url);
  assert.deepEqual(get('ticketTags').children.map(n=>n.textContent),[ticket.priority,'Asana: In progress','This cycle']);
  assert.deepEqual(get('ticketFacts').children.map(n=>n.textContent),['Assignee: A. Example','Due: 12 Feb 2027']);
  const level=older?'high':'top';
  assert.equal(get('ticketTags').children[0].dataset.priority,level);
  assert.equal(get('items').children[0].children[0].children[1].dataset.priority,level);
  assert.match(get('origin').textContent,/Waiting on Client/);
  assert.equal(get('items').children[0].children[0].children[1].dataset.asanaColor,older?'blue':'red');
  assert.equal(get('ticketTags').children[0].dataset.asanaColor,older?'blue':'red');
  ticket.priority='Other';ticket.section='Other';ticket.asana_url='';
  ticket.priority_color='indigo';ticket.status_color='green';
  ticket.status_target='Ready for review';
  get('seeChanges').onclick();
  await settle();
  assert.equal(get('statusReview').hidden,false);
  assert.match(get('statusReview').textContent,/Ready for review/);
  assert.equal(get('ticketLink').children.length,0);
  assert.deepEqual(get('ticketTags').children.map(n=>n.textContent),['Priority: Other','Asana: In progress']);
  assert.equal(get('ticketTags').children[0].dataset.priority,'');
  assert.equal(get('ticketTags').children[0].dataset.asanaColor,'indigo');
  assert.equal(get('ticketTags').children[1].dataset.asanaColor,'green');
  assert.equal(get('changeSummary').children.some(n=>n.textContent==='Client requested Monday'),!older);
  assert.equal(calls.filter(a=>a==='activity').length,1);
  assert.ok(!calls.includes('asana'));
  get('ai').value='off';get('ai').onchange();
  assert.match(get('aiHint').textContent,/Copy only/);
  console.log('Ticket controls passed · tags, destination, eligible status action, receipt and assistant settings');
}

async function meetingQueue(){
  const window={innerWidth:900};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../core/static/ticket.js'),'utf8'),{window});
  const {meetingSlot}=window.DandoriTicket({});
  const script={for_date:'2026-12-28',at:'10:30'};
  const tickets=[{ref:'A',has_script:true},{ref:'B',has_script:true,stale:true},{ref:'C'}]
    .map(t=>({...t,jobs:[]}));
  for(const skipped of [false,true]){
    const sessions=[{date:script.for_date,at:script.at,title:'Delivery review',skipped},
      {date:script.for_date,at:'11:30',title:'Team huddle'}];
    const meetings=[{id:'one',kind:'main',title:'Delivery review',date:script.for_date,at:script.at,
      start:200,end:300,count:2,review:1,warning:skipped?'Cancelled':''},
      {id:'past',kind:'huddle',title:'Past meeting',date:'2026-12-22',start:5,end:40}];
    syntheticTab(async(url,req)=>reply(JSON.parse(req.body).action==='meetings'?
      {revision:'test',meetings,now:100}:{...snapshot(),legacy:true,deliveryRevision:'test'}),{
      location:{hash:'#meeting'},window:{innerWidth:900,DandoriTicket:()=>({
        meetingSlot,clear(){},show:async()=>true,index:async revision=>({revision,script,sessions,tickets})
      })}
    });
    await settle();
    assert.equal(get('count').textContent,'1 meeting');
    const first=get('items').children[0];
    assert.equal(first.children[1].children[0].textContent,'Delivery review');
    assert.match(first.children[0].textContent,/28 Dec 2026.*10:30/);
    assert.match(first.children[1].children[1].textContent,skipped?/Cancelled/:/2 tickets.*1 to review/);
    get('tabs').children[1].onclick();
    await settle();
    const meta=get('items').children.map(c=>c.children[0].textContent);
    assert.equal(get('count').textContent,'3 results');
    assert.match(meta[0],/Delivery review.*28 Dec 2026.*10:30/);
    assert.doesNotMatch(meta[0],/Team huddle/);
    assert.match(meta[0],skipped?/Cancelled/:/Script ready/);
    assert.match(meta[1],skipped?/Cancelled/:/Review changes/);
    assert.doesNotMatch(meta[2],/Delivery review/);
    get('tabs').children[2].onclick();
    await settle();
    assert.equal(get('count').textContent,'1 meeting');
    assert.equal(get('headline').textContent,'Past meeting');
    tickets[0].jobs=[{id:1,state:'waiting',title:'Review'},{id:2,state:'todo',title:'Call',action_today:true}];
    tickets[1].completed=true;
    tickets[1].jobs=[{id:3,state:'hold',title:'Later'}];
    tickets.push({ref:'D',jobs:[],completed:true});
    get('workMode').onclick();
    await settle();
    get('tabs').children.find(b=>b.textContent==='My Work').onclick();
    await settle();
    assert.equal(get('count').textContent,'3 results');
    assert.equal(get('items').children[0].dataset.state,'todo');
    assert.equal(get('items').children[1].dataset.state,'hold');
    assert.match(get('items').children[2].children[0].textContent,/C.*Tracking/);
    tickets.pop();
  }
  console.log('Meeting queue passed · only current scripts for one confirmed slot are ready');
}

async function handoffPreview(){
  for(const [pref,target] of [['off','copy-brief'],['cursor','grok-build'],['grok-build','grok-build'],
                               ['claude-desktop','claude-desktop'],['codex','codex'],['claude-code','claude-code'],['chatgpt','chatgpt']]){
    const calls=[],copies=[];
    let version="guard";
    const tickets=[{ref:'Books',title_en:'Library',jobs:[]}];
    const {listeners}=syntheticTab(async(url,request)=>{
      const a=JSON.parse(request.body);
      if(url==='/api/open-ai'){
        calls.push(a);
        if(a.action==='check-brief')return reply({current:true});
        return reply(a.action==='prepare'?{portable:true,brief:'Sample'}:{opened:true,message:'Simulated'});
      }
      const record=snapshot();
      return reply({...record,prefs:{...record.prefs,ai:pref},legacy:true,deliveryRevision:version});
    },{navigator:{clipboard:{writeText:async text=>copies.push(text)}},location:{hash:'#meeting'},window:{innerWidth:900,DandoriTicket:()=>({
      clear(){},meetingSlot:()=>({}),link(){},
    show:async({onTicket})=>{onTicket(tickets[0],tickets[0].jobs[0]);return true;},
    index:async revision=>({revision,board:'stamp',tickets})
    })}});
    await settle();
    get('tabs').children[1].onclick();
    await settle();
    const picker=get('handoffTarget');
    picker.selectedOptions=[{textContent:target}];
    assert.equal(get('jobBrief').hidden,false);
    get('jobBrief').onclick();
    await settle();
    assert.equal(picker.value,target);
    assert.equal(calls.length,1);
    assert.equal(calls[0].target,'copy-brief');
    assert.equal(calls[0].ref,'ticket:Books');
    assert.equal(get('briefText').value,'Sample');
    if(pref==='off'||pref==='chatgpt'){
      assert.equal(get('openBrief').hidden,true);
      assert.equal(get('chatLink').hidden,pref==='off');
      await get('copyBrief').onclick();
      assert.deepEqual(copies,['Sample']);
      assert.equal(calls[1].action,'check-brief');
      assert.ok(!calls[1].reviewed);
      version='updated';await listeners.online();await settle();
      assert.equal(calls.at(-1).deliveryRevision,version);
      get('briefText').value='Keep my edits';get('briefText').oninput();
      version='third';await listeners.online();await settle();
      assert.equal(get('copyBrief').disabled,true);
      assert.equal(get('briefText').value,'Keep my edits');
      get('refreshBrief').onclick();await settle();
      assert.equal(get('priorBriefText').value,'Keep my edits');
      assert.equal(calls.at(-1).deliveryRevision,version);
      get('briefGoal').value='blockers';await get('briefGoal').onchange();
      assert.match(calls.at(-1).question,/blockers/);
      for(const goal of ['reply','meeting']){
        get('briefGoal').value=goal;await get('briefGoal').onchange();
        assert.match(calls.at(-1).question,goal==='reply'?/Respect holds/:/two-sentence/);
        assert.equal(calls.at(-1).target,'copy-brief');
      }
      continue;
    }
    get('briefText').value='Reviewed';
    get('briefText').oninput();
    get('openBrief').onclick();
    await settle();
    assert.equal(calls.length,2);
    assert.equal(calls[1].reviewed,'Reviewed');
    assert.equal(calls[1].target,target);
  }
  console.log('Ticket handoff passed · copy-only default, desktop preferences and reviewed text');
}

async function reviewInPlace(){
  const jobs=[{id:'12',state:'todo',title:'Review',draft_count:1}];
  const tickets=[{ref:'Books',title_en:'Library',jobs}];
  const requests=[];
  let approved=false;
  const {listeners}=syntheticTab(async(url,request)=>{
    const a=JSON.parse(request.body);
    requests.push(a);
    if(a.action==='editor')return reply({});
    if(a.action==='asana')return reply(a.preview?{current:'Ready',target:'Review',gid:'17'}:{now:'Review'});
    if(a.action==='revise')return reply(a.history?{turns:[],models:[{key:'auto',label:'Auto'},{key:'sonnet',label:'Next'}]}:a.undo?{undone:true}:{action:'edit',undo_id:'example'});
    const job={...item,source:'desk',job:'12',status:'todo',draft_count:1};
    if(a.action==='detail')return reply({...job,note:'',drafts:[{number:1,en:'First draft'}]});
    return reply({...snapshot(),items:[job],legacy:true,deliveryRevision:'guard'});
  },{confirm:()=>approved,location:{hash:'#job-12-draft-1'},window:{innerWidth:900,DandoriTicket:()=>({
    clear(){},meetingSlot:()=>({}),link(){},
    show:async({onTicket})=>{onTicket(tickets[0],tickets[0].jobs[0]);return true;},
    index:async revision=>({revision,board:'stamp',tickets})
  })}});
  await settle();
  assert.equal(get('ticketTools').hidden,false);
  get('statusReview').onclick();await settle();
  assert.equal(requests.filter(a=>a.action==='asana').length,1);
  assert.equal(requests.find(a=>a.action==='asana').preview,true);
  approved=true;
  get('statusReview').onclick();await settle();
  assert.equal(requests.filter(a=>a.expectedStatus==='Review'&&a.gid==='17').length,1);
  const actions=get('drafts').children[0].children.find(n=>n.children[0]?.textContent==='Edit or share draft').children[1];
  actions.children.find(x=>x.textContent==='Edit draft').onclick();await settle();
  assert.equal(get('enText').value,'First draft');
  get('enText').value='Local change';
  listeners.input({target:get('enText')});
  assert.equal(requests.filter(a=>a.action==='editor').at(-1).dirty,true);
  get('saveRevision').onclick();await settle();
  const write=requests.find(a=>a.manual);
  assert.equal(write.ref,'item:12');
  assert.deepEqual(write.text,{en:'Local change'});
  assert.equal(write.deliveryRevision,'guard');
  assert.equal(requests.filter(a=>a.action==='editor').at(-1).dirty,false);
  get('undoRevision').onclick();await settle();
  assert.equal(get('enText').value,'First draft');
  assert.ok(requests.some(a=>a.undo==='example'));
  get('revisionDialog').close();get('revisionDialog').onclose();
  get('reviseTicket').onclick();await settle();
  assert.ok(requests.some(a=>a.history&&a.kind==='job'&&a.ref==='item:12'));
  assert.equal(get('reviewTier').children.length,2);
  get('reviewSuggestions').children[1].onclick();await settle();
  assert.match(get('reviewPrompt').value,/dependencies/);
  get('submitReview').onclick();await settle();
  assert.ok(requests.some(a=>a.instruction&&a.answerOnly&&a.tier==='auto'));
  assert.ok(!/['"]\/desk\b/.test(script+html));
  console.log('Unified editor passed · old job links, save, undo, approval and editor protection');
}

async function ticketLookup(){
  const tickets=[{ref:'Other',jobs:[]},{ref:'Books',jobs:[],title_en:'Library book drive'}];
  let finish;
  const {advance}=syntheticTab(async(url,req)=>{
    const body=JSON.parse(req.body);
    if(body.action==='findTickets'){
      if(body.query==='old')return new Promise(resolve=>finish=()=>resolve(reply({revision:'test',matches:{Other:'Job'}})));
      return reply({revision:'test',matches:{Other:'Timeline',Books:'Build'}});
    }
    return reply({...snapshot(),legacy:true,deliveryRevision:'test'});
  },{window:{innerWidth:900,DandoriTicket:()=>({
    clear(){},show:async()=>true,index:async revision=>({revision,tickets})
  })}});
  await settle();
  const search=get('search');
  search.value='old';search.oninput();const pending=advance(140);
  search.value='DEV-4400';search.oninput();await advance(140);await settle();
  finish();await pending;await settle();
  assert.equal(get('count').textContent,'2 results');
  assert.match(get('items').children[0].children[0].textContent,/Books.*Build match/);
  assert.equal(get('read').hidden,true);
  search.value='';search.oninput();await settle();
  assert.equal(get('count').textContent,'0 results');
  console.log('Ticket search passed · quiet tickets, build priority and late responses');
}

async function ticketReplies(){
  const jobs=['todo','hold'].map((state,i)=>({id:String(i+12),state,title:'Action '+i,draft_count:1}));
  const tickets=[{ref:'Books',title_en:'Library',jobs}];
  const items=jobs.map((j,i)=>({...item,id:i+1,source:'desk',job:j.id,status:j.state,draft_count:1}));
  let ctrl,mismatch=false;
  const writes=[];
  syntheticTab(async(url,request)=>{
    const a=JSON.parse(request.body);
    if(url==='/api/tick'){writes.push(a);return reply({said:'Recorded'});}
    if(a.action==='detail')return reply({...items[a.id-1],ref:mismatch?'Other':'Books',
      note:'',drafts:[{number:1,step:2,en:'Reply for '+a.id}]});
    return reply({...snapshot(),items,legacy:true,deliveryRevision:'guard'});
  },{window:{innerWidth:900,DandoriTicket:opts=>{
    ctrl=opts;
    return {clear(){},link(){},
      show:async({onTicket})=>{onTicket(tickets[0],undefined);return true;},
      index:async revision=>({revision,board:'stamp',tickets})};
  }}});
  await settle();
  get('tabs').children.find(b=>b.textContent==='My Work').onclick();await settle();
  assert.equal(get('jumpDraft').textContent,'View drafts · 2');
  const load=()=>ctrl.loadDrafts('Books',jobs,'guard');
  const replies=await load();
  assert.equal(replies.size,2);
  mismatch=true;assert.equal((await load()).size,0);mismatch=false;
  function controls(j,revision='guard'){
    const section=el();
    ctrl.renderDrafts(replies.get(j.id),section,{ticket:'Books',job:j.id,revision},j.state);
    const flatten=n=>[n,...(n.children||[]).flatMap(flatten)];
    return label=>flatten(section).find(n=>n.textContent===label);
  }
  const held=controls(jobs[1]);
  assert.ok(held('Step 2 · Draft 1'));
  assert.ok(held('Reply for 2'));
  assert.equal(held('Mark as posted'),undefined);
  controls(jobs[0],'old')('Mark as posted').onclick();await settle();
  assert.equal(writes.length,0);
  controls(jobs[0])('Mark as posted').onclick();await settle();
  assert.equal(writes.length,1);
  const [saved]=writes;
  assert.equal(saved.n,'12');assert.equal(saved.verb,'posted');
  assert.equal(saved.draft,1);assert.equal(saved.deliveryRevision,'guard');
  console.log('Ticket replies passed · job identity, holds and stale revisions');
}

async function openCards(){
  await ticketReplies();
  await ticketLookup();
  await reviewInPlace();
  await handoffPreview();
  const states=['todo','waiting','hold'];
  const items=states.map((status,i)=>({...item,id:i+1,status}));
  syntheticTab(async (url,request)=>reply(JSON.parse(request.body).action==='detail'?
    {...items[0],note:''}:{...snapshot(),items}));
  await settle();
  const cards=get('items').children;
  assert.deepEqual(cards.map(c=>c.dataset.state).sort(),states.sort());
  const css=fs.readFileSync(path.join(__dirname,'../core/static/workspace.css'),'utf8');
  for(const state of states)assert.ok(css.includes('[data-state='+state+']{--status:var(--'+state+')}'));
  assert.ok(css.includes('.item .rowMeta')&&css.includes('color:var(--status,'));
  console.log('Open cards passed · task states drive status text colours');
}

async function deliveryConsent(){
  const paths=[];
  const health={state:'ready',rows:[{name:'Google',target:'google',ok:false,action:'Sign in'},
    {name:'Database session',target:'database',ok:false,action:'Log in'}]};
  let status={health,db:{configured:true,state:'expired'}};
  const {listeners}=syntheticTab(async url=>{
    if(url==='/api/status')return reply(status);
    if(url.startsWith('/api/login')||url==='/api/db-login'){
      paths.push(url);
      if(url==='/api/db-login')status.db={configured:true,state:'running',said:'Approve in browser'};
      else status.repair={state:'signing_in',message:'Continue sign-in',url:'https://login.example/consent'};
      return reply({},202);
    }
    return reply({...snapshot(),legacy:true});
  });
  await settle();
  const panel=get('checks');
  panel.querySelectorAll=()=>panel.children.map(r=>r.children[2]).filter(Boolean);
  get('profile').elements={namedItem:()=>({})};
  get('settings').onclick();
  await settle();
  const sign=panel.children[0].children[2];
  sign.onclick();
  await settle();
  assert.equal(get('authLink').href,'https://login.example/consent');
  assert.equal(get('authLink').hidden,false);
  assert.equal(sign.disabled,true);
  sign.onclick();
  await settle();
  assert.deepEqual(paths,['/api/login?target=google']);
  delete status.repair;
  Object.assign(health.rows[0],{ok:true,action:''});
  await listeners.online();
  await settle();
  assert.equal(get('authLink').hidden,true);
  const login=panel.children[0].children[2];
  assert.equal(login.textContent,'Log in');
  login.onclick();
  await settle();
  assert.equal(get('checkStatus').textContent,'Approve in browser');
  assert.equal(get('checkLinks').disabled,true);
  status.db={configured:true,state:'ok',said:'Connected'};
  await listeners.online();
  await settle();
  assert.deepEqual(paths,['/api/login?target=google','/api/db-login']);
  assert.equal(get('checkStatus').textContent,'2 of 2 ready');
  assert.equal(panel.querySelectorAll('button').length,0);
  assert.equal(get('checkLinks').disabled,false);
  console.log('Delivery approval passed · one consent request, browser prompt and automatic recovery');
}

async function racingIndex(){
  let version='v1';
  const {listeners,advance}=syntheticTab(
    async()=>reply({...snapshot(),deliveryRevision:version}),
    {window:{...context.window,DandoriTicket:()=>({
      clear(){},index:async revision=>({revision:revision==='v2'?'v3':revision,tickets:[],sessions:[],milestones:[]})
    })}});
  await settle();
  version='v2';
  await listeners.online();
  assert.equal(get('problem').hidden,true);
  assert.doesNotMatch(get('health').textContent,/Offline|delayed/);
  version='v3';
  await advance(250);
  assert.equal(get('problem').hidden,true);
  console.log('Index race passed · follow a newer commit quietly');
}


async function reconnectSource(){
  const notes={...source,id:'demo.meetings',label:'Notes',feature:'meetings'};
  const mapped={id:'demo',oauth:true,endpoint:'https://demo.example/',
    capabilities:{work:{tool:'search_work'},meetings:{tool:'read_notes',arguments:{channel:'staff'}}}};
  const other={...mapped,id:'other',endpoint:'https://other.example/'};
  let catalog=[other,mapped],grant='connected',approved=false,confirmation='';
  const actions=[];
  const {advance}=syntheticTab(async(url,req)=>{
    const body=JSON.parse(req.body);
    actions.push(body);
    switch(body.action){
      case 'state':return reply({...snapshot(),presets:{},sources:[source,notes]});
      case 'catalog':return reply({catalog});
      case 'status':
        if(grant==='lost')throw Error('Network interruption');
        return reply({state:grant});
      case 'authorize':
        grant='pending';
        return reply({url:'https://login.example/authorize'});
      case 'preview':
        return reply({replace:'Notes',count:1,sample:['議事録'],token:'consent-'+actions.filter(a=>a.action==='preview').length});
      case 'connect':return reply({ok:true});
      default:throw Error('Unexpected operation');
    }
  },{confirm:message=>{confirmation=message;return approved;}});
  get('preferences').open=true;
  await settle();
  const reconnect=get('accounts').children[1].children[3].children[1];
  reconnect.onclick();
  await settle();
  assert.equal(get('sourceTitle').textContent,'Reconnect Notes');
  assert.equal(get('server').value,'demo');
  assert.equal(get('server').disabled,true);
  assert.equal(get('quick').value,'meetings');
  assert.equal(get('quick').children.length,1,'Do not offer an unrelated feature during repair');
  assert.match(get('readScope').textContent,/read_notes/);
  assert.match(get('auth').textContent,/Signed in to demo/);
  assert.deepEqual(actions.map(a=>a.action),['state','catalog','status']);
  get('quickTest').onclick();
  await settle();
  assert.equal(get('approval').hidden,false);
  assert.match(get('reviewScope').textContent,/demo.*Notes.*read_notes/);
  assert.match(get('sample').textContent,/議事録/);
  get('signin').onclick();
  await settle();
  assert.match(confirmation,/Replies, Notes/);
  assert.equal(actions.some(a=>a.action==='authorize'),false,'Respect cancelled reauthorization');
  approved=true;
  get('signin').onclick();
  await settle();
  assert.equal(get('approval').hidden,true,'Discard old preview at sign-in');
  assert.equal(get('quickTest').disabled,true);
  assert.equal(get('authorize').hidden,false);
  assert.equal(get('authorize').href,'https://login.example/authorize');
  grant='lost';
  await advance(1800);
  assert.match(get('auth').textContent,/automatically/);
  grant='connected';
  await advance(2000);
  assert.match(get('auth').textContent,/Preview records/);
  assert.equal(get('authorize').hidden,true);
  assert.equal(get('quickTest').disabled,false);
  assert.equal(actions.filter(a=>a.action==='authorize').length,1);
  assert.equal(actions.filter(a=>a.action==='preview').length,1,'Sign-in should not request records');
  assert.equal(actions.some(a=>a.action==='connect'),false);
  get('quickTest').onclick();
  await settle();
  get('accept').onclick();
  await settle();
  assert.deepEqual(actions.filter(a=>a.action==='connect'),[{action:'connect',token:'consent-2'}]);
  assert.ok(actions.filter(a=>a.action==='preview').every(a=>a.feature==='meetings'&&a.binding.tool==='read_notes'));
  catalog=[other];
  reconnect.onclick();
  await settle();
  assert.equal(get('provision').hidden,true);
  assert.match(get('noServers').textContent,/demo is unavailable/);
  catalog=[other,{...mapped,capabilities:{work:{tool:'work'}}}];
  get('reloadCatalog').onclick();
  await settle();
  assert.equal(get('recommended').hidden,true,'A missing mapping must never fall back to another feature');
  assert.ok(actions.every(a=>!a.account||a.account==='demo'));
  console.log('OAuth repair passed · mapped scope, confirmation, retry, fresh consent and missing account');
}

async function stalePreview(){
  const accounts=['first','second'].map(id=>({id,endpoint:'https://'+id+'.example/',capabilities:{work:{tool:'tickets'}}}));
  let finish;
  const actions=[];
  syntheticTab(async(url,req)=>{
    const body=JSON.parse(req.body);
    actions.push(body);
    if(body.action==='state')return reply({...snapshot(),presets:{}});
    if(body.action==='catalog')return reply({catalog:accounts});
    if(body.action==='preview')return new Promise(resolve=>finish=()=>resolve(reply({count:1,sample:['Private'],token:'stale'})));
    throw Error('Unexpected operation');
  });
  get('preferences').open=true;
  await settle();
  get('connect').onclick();
  await settle();
  get('quickTest').onclick();
  await settle();
  get('server').value='second';
  get('server').onchange();
  get('server').value='first';
  get('server').onchange();
  finish();
  await settle();
  assert.equal(get('approval').hidden,true,'Discard late preview even after a round trip to the same account');
  assert.equal(get('sample').textContent,'');
  assert.deepEqual(actions.map(a=>a.action),['state','catalog','preview']);
  console.log('Preview isolation passed · ignored stale sample after switching accounts');
}

run().then(localCapture).then(()=>ticketControls()).then(()=>ticketControls(true)).then(weekNavigation).then(protectDraft).then(()=>nativeWake()).then(()=>nativeWake(true))
  .then(receipts).then(recoverView).then(visibility).then(detailRecovery).then(connectionCheck).then(deliveryConsent).then(meetingQueue).then(openCards).then(racingIndex)
  .then(reconnectSource).then(stalePreview).then(nativeUpdates).then(reviewSlack).then(managedRestart)
  .catch(err=>{console.error('FAIL',err);process.exitCode=1;});
