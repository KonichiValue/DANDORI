// Offline delivery inspector test. No account, filesystem data or web service.
'use strict';
const assert=require('node:assert/strict'), vm=require('node:vm'), fs=require('node:fs'), path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'..','core/static/ticket.js'),'utf8');
class Node {
  constructor(tag) {
    this.tag=tag;
    this.children=[];
    this.dataset={};
    this.attributes={};
    this.value='';
  }
  set textContent(value) {this.value=String(value);this.children=[];}
  get textContent() {return this.value+this.children.map(c=>typeof c==='string'?c:c.textContent).join('');}
  get childElementCount() {return this.children.filter(c=>c instanceof Node).length;}
  set innerHTML(_) {assert.fail('Provider HTML must never be parsed');}
  append(...children) {
    for(const child of children){
      if(child instanceof Node){
        if(child.parent)child.parent.children=child.parent.children.filter(n=>n!==child);
        child.parent=this;
      }
      this.children.push(child);
    }
  }
  contains(child) {return this===child || this.children.some(n=>n instanceof Node&&n.contains(child));}
  after(child) {this.parent.append(child);}
  replaceChildren(...children) {
    for(const child of this.children)if(child instanceof Node)child.parent=null;
    this.children=[];
    this.append(...children);
  }
  setAttribute(k,v) {this.attributes[k]=v;}
  removeAttribute(k) {delete this.attributes[k];}
  focus() {document.activeElement=this;}
  querySelector(tag){return this.querySelectorAll(tag)[0];}
  scrollIntoView(){}
  querySelectorAll(tag) {
    const result=[];
    for (const child of this.children) {
      if (!(child instanceof Node)) continue;
      if (child.tag===tag || tag==='details[open]' && child.tag==='details' && child.open) result.push(child);
      result.push(...child.querySelectorAll(tag));
    }
    return result;
  }
}
const document={createElement:tag=>new Node(tag)};
const copies=[], logs=[], events=[], calls=[];
const window={navigator:{clipboard:{writeText:value=>copies.push(value)}}};
vm.runInNewContext(source,{window,document,URL});
const root=new Node('div'), drafts=new Node('section'), detail=new Node('article');
drafts.textContent='Private draft';
const targetDraft=new Node('details'), summary=new Node('summary');
summary.textContent='Step 1 · Draft 2 · Driver';
targetDraft.dataset={number:'2',step:'1'};
targetDraft.append(summary);
drafts.append(targetDraft);
detail.append(root,drafts);
const step={text:'Review <script>',index:1,done:false,revision:'s-1'};
const job={id:'13',title:'Reply',where_it_stands:'Pending approval',done:0,total:1,state:'todo',after:'12',
  steps:[step],history:[{at:'2026-12-22T09:00',state:'waiting',note:'Requested review'}]};
const ticket={ref:'T1',title_en:'Balance',status:'Review',done:1,total:2,has_script:true,
  jobs:[job,{id:'12',title:'Prepare',state:'done',state_note:'Verified'}],milestones:['m1'],
  asana_url:'https://example.org/1',builds:[{name:'Internal CE detail',wave:'Wave 4',wave_end:'2026-12-31'}],
  events:[{who:'Alex',what:'Verified details',source_url:'https://example.org/2'},
    {what:'<img onerror=alert(1)>',source_url:'javascript:alert(1)'},{source_url:'https://user:secret@example.org'}],
  prep:{script:[{heading:'{日程|にってい}',heading_en:'Schedule',lines:[
    {ja_ruby:'{確認|かくにん}しました。',en:'I checked.'}]}],
    explainer:{if_asked:[{q:'Where?',a:'Here',say_ja:'ここです。'}]},open_questions:[{who:'Alex',en:'Ready?'}]}};
const second={ref:'T2',title_en:'No open jobs',has_script:true,stale:true,jobs:[],milestones:[],prep:ticket.prep};
const milestone={id:'m1',status:'at-risk',name:'Release',target:'2026-12-31',
  phases:[{state:'done',what:'Stage'},{state:'blocked',what:'Launch',items:['13']}],
  tickets:[{ref:'T2',title:'No open jobs'}]};
let cancelled=false;
let version='v1', waitFor='', release, failed=false, failCheck=false;
async function api(action,input={}) {
  calls.push([action,input]);
  if(action==='meetings')return {revision:version,meeting:{id:input.id,kind:'main',
    lines:[ticket,second].map(t=>({ref:t.ref,title_en:t.title_en,blocks:t.prep.script,stale:t.stale}))}};
  assert.equal(action,'delivery');
  if(input.room==='rollup')return {revision:version,room:{kind:'rollup',raised:[
    {ref:'T1',say:[{ja_ruby:'{確認|かくにん}しています。',en:'Checking.'}]}]}};
  if(input.room==='huddle')return {revision:version,room:{kind:'huddle',milestones:[{name:'December',update:'QA ready'}],
    blockers:[{blocker:'Internal issue',waiting_on:'Owner',next_step:'Verify'}],plate:['Team tasks']}};
  if(!input.ref) return {revision:version,script:{for_date:'2026-12-29',at:'09:00',
    before_start:[{ref:'T1',label:'Bring deck',what:'Find the latest estimates'}]},tickets:[ticket,second],
    sessions:[{date:'2026-12-29',at:'08:00',title:'Other meeting'},
      {date:'2026-12-29',at:'09:00',title:'Delivery review',skipped:cancelled,
      agenda:[{owner:'Alex',topic:'Approvals',why:'Scope agreement'}],
      timetable:[{at:'10:30',what:'Demos',mine:true}],bring:['Agenda sheet']}],milestones:[milestone]};
  if(input.ref===waitFor) await new Promise(resolve=>release=resolve);
  if(failed) throw Error('Check source');
  return {revision:version,ticket:JSON.parse(JSON.stringify(input.ref==='T2'?second:ticket))};
}
const ui=window.DandoriTicket({api,root,drafts,onHandoff:(ref,rev,kind)=>events.push([ref,rev,kind]),flash:s=>logs.push(s),selectJob:id=>events.push(id),
  selectTicket:(ref,mode)=>events.push([ref,mode]),move:(job,verb,fields)=>{
    events.push([job,verb,fields]);
    if(failCheck) throw Error('Stale step');
  }});
const all=tag=>root.querySelectorAll(tag);
const click=async label=>{
  const node=all('button').find(b=>b.textContent===label);
  assert.ok(node,label);
  await node.onclick();
};
async function run() {
  const initial={item:{job:13},revision:version,ref:'T1'};
  const [first,duplicate]=await Promise.all([ui.index(version),ui.index(version)]);
  assert.equal(first,duplicate);
  assert.equal(calls.length,1);
  assert.equal(ui.plain(' {確認|かくにん} '),'確認');
  assert.equal(ui.japanese('{メモ|めも}').textContent,'メモ');
  assert.equal(await ui.show(initial),true);
  assert.match(root.textContent,/Pending approval/);
  await click('Review Draft 2 · Driver');
  assert.equal(targetDraft.open,true);
  assert.equal(document.activeElement,summary);
  assert.ok(root.contains(drafts));
  assert.ok(root.textContent.indexOf('Private draft')<root.textContent.indexOf('Checklist'));
  assert.match(root.textContent,/Wave 4/);
  assert.match(root.textContent,/Release/);
  assert.equal(all('progress').length,2);
  assert.equal(all('script').length,0);
  await click('#12');
  assert.equal(events.pop(),'12');
  const input=all('input')[0];
  input.checked=true;
  await input.onchange();
  assert.deepEqual(JSON.parse(JSON.stringify(events.pop())),['13','step',{step:1,stepRevision:'s-1',off:false}]);
  assert.ok(input.checked);
  failCheck=true;
  input.checked=false;
  await input.onchange();
  assert.ok(input.checked && !input.disabled);
  assert.equal(logs.pop(),'Stale step');
  assert.ok(events.pop()[2].off);
  assert.equal(await ui.show({...initial,mode:'meeting'}),true);
  assert.equal(calls.length,2);
  assert.equal(all('ruby').length,2);
  assert.match(root.textContent,/Delivery review/);
  assert.match(root.textContent,/Where\?/);
  assert.match(root.textContent,/Ready\?/);
  assert.doesNotMatch(root.textContent,/Internal CE detail|Private draft/);
  assert.equal(drafts.parent,detail);
  await click('Copy');
  assert.equal(copies.pop(),'確認しました。');
  await click('English');
  await click('Copy');
  assert.equal(copies.pop(),'I checked.');
  const slot={mode:'meeting',slot:'review',revision:version};
  assert.equal(await ui.show(slot),true);
  assert.ok(root.textContent.indexOf('Balance')<root.textContent.indexOf('No open jobs'));
  assert.doesNotMatch(root.textContent,/Internal CE detail|Private draft/);
  assert.equal(all('button').filter(b=>b.textContent==='Copy script').length,1);
  await click('English');
  await click('Copy script');
  assert.equal(copies.pop(),'I checked.');
  await click('Focus');
  assert.equal(all('section')[0].parent.dataset.focused,'true');
  assert.equal(all('progress').find(p=>p.className==='run-progress').max,2);
  await click('Next →');
  assert.equal(all('section')[0].attributes['aria-current'],'false');
  assert.match(all('section')[1].textContent,/Review changes before speaking/);
  assert.doesNotMatch(all('section')[1].textContent,/Copy script/);
  assert.equal(all('progress').find(p=>p.className==='run-progress').value,2);
  await click('Focus');
  assert.equal(all('section')[0].parent.dataset.focused,'false');
  assert.equal(all('section')[1].attributes['aria-current'],'true');
  await click('Share ticket with AI…');
  assert.deepEqual(events.pop(),['T1',version,'main']);
  await ui.show({...slot,archive:true});
  assert.doesNotMatch(root.textContent,/Share ticket with AI…|Copy script|Review changes/);
  await ui.show({...initial,mode:'meeting'});
  const original=root.children[0];
  original.querySelectorAll('details')[0].open=true;
  version='v2';
  await ui.show({...initial,revision:version,mode:'meeting'});
  assert.equal(root.children[0],original);
  assert.ok(all('details')[0].open);
  second.prep={script:[{heading:'Where it stands',heading_en:'Where it stands',
                    lines:[{ja_ruby:'User feedback',en:'User feedback'}]}],
                    open_questions:[{ja_ruby:'Ready?',en:'Ready?'}]};
  await ui.show({ref:'T2',revision:version,mode:'meeting'});
  assert.equal(root.textContent.match(/Where it stands/g)?.length,1);
  assert.equal(root.textContent.match(/Ready\?/g)?.length,1);
  assert.doesNotMatch(root.textContent,/Furigana/);
  assert.match(root.textContent,/out of date/);
  assert.ok(!all('button').some(b=>b.textContent==='Copy'));
  await ui.show({revision:version,mode:'meeting'});
  assert.match(root.textContent,/Delivery review.*09:00.*Speaking order.*T1.*Scheduled meetings.*Other meeting/s);
  const slots=first.sessions;
  assert.equal(ui.meetingSlot(first.script,slots).room.title,'Delivery review');
  assert.equal(ui.meetingSlot({for_date:first.script.for_date},slots).warning,'Confirm meeting');
  assert.equal(ui.meetingSlot(first.script,[slots[1],slots[1]]).room,null);
  assert.equal(ui.meetingSlot(first.script,[]).warning,'Confirm meeting');
  assert.match(root.textContent,/Bring deck/);
  assert.match(root.textContent,/Your slot/);
  assert.match(root.textContent,/Scope agreement/);
  assert.match(root.textContent,/Agenda sheet/);
  await click('T2 · No open jobs');
  assert.deepEqual(events.pop(),['T2','meeting']);
  cancelled=true;
  version='cancelled';
  await ui.show({revision:version,mode:'meeting'});
  assert.match(root.textContent,/Cancelled.*Notes to review/s);
  assert.doesNotMatch(root.textContent,/Speaking order/);
  await ui.show({...initial,revision:version,mode:'meeting'});
  assert.match(root.textContent,/Cancelled/);
  assert.ok(!all('button').some(b=>b.textContent==='Copy'));
  cancelled=false;
  version='rescheduled';
  await ui.show({revision:version,mode:'meeting',room:'huddle'});
  assert.match(root.textContent,/Waiting on Owner/);
  assert.match(root.textContent,/Team tasks/);
  assert.match(root.textContent,/QA ready/);
  await ui.show({revision:version,mode:'meeting',room:'rollup'});
  assert.doesNotMatch(root.textContent,/Internal issue|Team tasks|QA ready/);
  assert.equal(all('rt')[0].textContent,'かくにん');
  await click('日本語');
  await click('Copy');
  assert.equal(copies.pop(),'確認しています。');
  await ui.show({revision:version,milestone:'m1',mode:'milestones'});
  assert.match(root.textContent,/1 of 2 phases complete/);
  assert.match(root.textContent,/At risk/);
  await click('#13');
  assert.equal(events.pop(),'13');
  await click('T2 · No open jobs');
  assert.deepEqual(events.pop(),['T2','overview']);
  await ui.show({item:{job:13},revision:version,mode:'timeline'});
  assert.match(root.textContent,/Requested review/);
  assert.equal(all('img').length,0);
  assert.ok(all('a').every(a=>a.href.startsWith('https://example.org/') && a.rel==='noopener noreferrer'));
  assert.equal(all('a').length,2);
  await ui.show({job:'12',revision:version});
  assert.match(root.textContent,/Verified/);
  await ui.show({revision:version,day:{date:'2026-12-29',off:true,events:[{title:'Demo call',read:'unread',
    refs:['T1'],notes:{url:'https://example.org/doc'},join:'javascript:alert(1)'}],
    jobs:[{id:'13',guess:true}]},calendarReady:true});
  assert.match(root.textContent,/Out of office/);
  assert.match(root.textContent,/Suggested day/);
  assert.match(root.textContent,/not yet reflected/);
  assert.equal(all('a').length,1);
  assert.equal(all('a')[0].href,'https://example.org/doc');
  waitFor='T2';
  const loading=ui.show({ref:'T2',revision:version,mode:'meeting'});
  await new Promise(resolve=>setImmediate(resolve));
  await ui.show({ref:'T1',revision:version,mode:'timeline'});
  release();
  assert.equal(await loading,false);
  assert.match(root.textContent,/Verified details/);
  assert.doesNotMatch(root.textContent,/out of date/);
  ui.clear();
  assert.equal(root.hidden,true);
  assert.equal(root.textContent,'');
  failed=true;
  assert.equal(await ui.show({ref:'T1',revision:version}),false);
  assert.match(root.textContent,/Check source/);
  failed=false;
  await click('Check again');
  assert.match(root.textContent,/Ticket progress/);
  assert.ok(root.contains(drafts));
  ui.clear();
  assert.equal(drafts.parent,detail);
  const seen=[];
  const embedded=window.DandoriTicket({api,root,selectJob:id=>events.push(id),
    loadDrafts:async(ref,siblings,revision)=>{
      assert.equal(ref,'T1');assert.equal(revision,version);
      assert.deepEqual(Array.from(siblings,j=>j.id),['13']);
      return new Map([['13',[{number:2,en:'Reply for the library'}]]]);
    },
    renderDrafts:(messages,box,scope,status)=>{
      assert.equal(scope.ticket,'T1');assert.equal(scope.job,'13');assert.equal(status,'todo');
      seen.push(scope);box.textContent=messages[0].en;
    },move:(...args)=>events.push(args)});
  job.draft_count=1;
  ticket.jobs[1].draft_count=1; // Closed job must stay out of the pending drafts.
  await embedded.show({ref:'T1',revision:version});
  assert.match(root.textContent,/Next actions.*Reply for the library.*Checklist.*Past jobs/s);
  assert.equal(seen.length,1);
  const relatedStep=all('input')[0];
  relatedStep.checked=true;
  await relatedStep.onchange();
  assert.equal(events.pop()[3],seen[0]);
  await embedded.show({ref:'T1',revision:version,mode:'meeting'});
  assert.doesNotMatch(root.textContent,/Reply for the library/);
  assert.equal(seen.length,1);
  embedded.clear();
  console.log('Ticket workspace passed · progress, step conflict, ruby, scoped copy, meetings, milestones, links, late replies');
}
run().catch(e=>{console.error(e);process.exitCode=1;});
