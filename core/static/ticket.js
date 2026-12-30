// On-demand, revision-bound delivery context for the editable workspace.
// Text comes from several providers. Build nodes, never interpret their HTML.
(() => {
  'use strict';
  const rows = v => Array.isArray(v) ? v.filter(row => row != null) : [];
  const text = v => typeof v === 'string' || typeof v === 'number' ? String(v).trim() : '';
  const join = values => values.map(text).filter(Boolean).join(' · ');
  const ruby = /\{([^|{}]+)\|([^|{}]+)\}/g;
  const plain = value => text(value).replace(ruby, '$1');
  const names = new Map(Object.entries({
    todo:'To do', waiting:'Waiting', hold:'On hold', done:'Done', sent:'Sent', dropped:'Dropped',
    now:'Now', next:'Next', blocked:'Blocked', 'on-track':'On track', 'off-track':'Off track', 'at-risk':'At risk'
  }));
  const state = s => names.get(s) || text(s);
  const date = s => {
    if (!/^\d{4}-\d\d-\d\d$/.test(text(s))) return text(s);
    const d = new Date(s+'T12:00:00');
    return Number.isFinite(+d) ? d.toLocaleDateString('en-GB',{day:'numeric',month:'short',year:'numeric'}) : text(s);
  };
  const due = (label,s) => s ? label+' '+date(s) : '';
  // A script belongs to one scheduled slot. Never guess between same-day
  // meetings, or silently move notes from a cancelled slot to another one.
  function meetingSlot(script={},sessions=[]) {
    const matches = rows(sessions).filter(s=>script.for_date && s.date===script.for_date &&
      (!script.at || s.at===script.at));
    const room = matches.length===1 ? matches[0] : null;
    const label = join([room?.title || room?.label || room?.kind, date(script.for_date), script.at || room?.at]);
    const warning = !room ? 'Confirm meeting' : room.skipped ? 'Cancelled' : '';
    return {room,label,warning};
  }
  function el(tag, cls='', value='') {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (value) n.textContent = value;
    return n;
  }
  function japanese(value) {
    const n = el('span'), s = text(value);
    n.lang = 'ja';
    let pos = 0;
    for (const m of s.matchAll(ruby)) {
      n.append(s.slice(pos,m.index));
      if (/[\u4e00-\u9fff]/.test(m[1])) {
        const word = el('ruby','',m[1]);
        word.append(el('rt','',m[2]));
        n.append(word);
      } else n.append(m[1]);
      pos = m.index + m[0].length;
    }
    n.append(s.slice(pos));
    return n;
  }
  function line(parent,value,cls='') {
    if (text(value)) parent.append(el('p',cls,text(value)));
  }
  function meta(parent,...values) { line(parent,join(values),'tk-meta'); }
  function section(parent,title) {
    const part = el('section','tk-section');
    if (title) part.append(el('h3','',title));
    parent.append(part);
    return part;
  }
  function fold(parent,title,key) {
    const block = el('details','tk-fold');
    block.dataset.fold = key;
    block.append(el('summary','',title));
    parent.append(block);
    return block;
  }
  function link(parent, url, label) {
    try {
      const parsed = new URL(url);
      if (parsed.protocol !== 'https:' || parsed.username || parsed.password) return;
      const a = el('a','tk-link',label+' ↗');
      a.href = parsed.href;
      a.target = '_blank';
      a.rel = 'noopener noreferrer';
      parent.append(a);
      return a;
    } catch { /* An invalid source is text only. */ }
  }
  function progress(parent,done,total,noun) {
    if (!Number.isInteger(total) || total < 1 || !Number.isInteger(done) || done < 0 || done > total) return;
    const label = done+' of '+total+' '+noun;
    const row = el('div','tk-progress'), bar = el('progress');
    bar.max = total;
    bar.value = done;
    bar.setAttribute('aria-label',label);
    row.append(bar,el('span','',label));
    parent.append(row);
  }
  function track(parent,entries,draw) {
    const ol = el('ol','tk-track');
    for (const entry of entries) {
      const row = el('li');
      row.dataset.state = text(entry.state);
      draw(row,entry);
      ol.append(row);
    }
    parent.append(ol);
  }
  function wave(parent,builds) {
    if (!rows(builds).length) return;
    const part = section(parent,'Engineering · internal');
    for (const build of builds) {
      const block = el('div','tk-entry');
      block.append(el('strong','',join([build.kt,build.name]) || 'Engineering work'));
      line(block,join([build.status || build.stage,build.wave || 'Wave unconfirmed']),'tk-emphasis');
      if (build.waiting_on) line(block,'Waiting on '+build.waiting_on);
      meta(block,due('Wave ends',build.wave_end),due('Due',build.due_on),build.engineer,build.squad);
      link(block,build.url,'View build');
      part.append(block);
    }
  }
  function timeline(parent,ticket,job) {
    const events = rows(ticket.events);
    const part = section(parent,'Ticket history');
    if (!events.length) line(part,'No activity recorded for this ticket.','tk-meta');
    const draw = (row,event) => {
      meta(row,join([date(event.on),event.at]),event.who,event.where);
      line(row,event.what);
      line(row,event.so_what,'tk-emphasis');
      link(row,event.source_url,'Source');
    };
    // Long histories are kept out of the initial layout. Always keep all evidence accessible.
    track(part,events.slice(0,12),draw);
    if (events.length > 12) {
      track(fold(part,'Earlier activity · '+(events.length-12),'earlier'),events.slice(12),draw);
    }
    if (job && rows(job.history).length) {
      const history = section(parent,'Job #'+job.id+' history');
      track(history,rows(job.history).slice().reverse(),(row,entry)=>{
        row.dataset.state=entry.state;
        meta(row,state(entry.state),text(entry.at).replace('T',' '));
        line(row,entry.note);
      });
    }
  }
  function knowledge(parent,ticket) {
    const prep = ticket.prep || {}, explainer = prep.explainer || {};
    const facts = rows(explainer.facts), terms = rows(ticket.terms), issue = rows(prep.issue);
    const journey = rows(explainer.journey);
    if (!issue.length && !terms.length && !facts.length && !journey.length && !explainer.summary && !prep.why_it_matters) return;
    const part = fold(parent,'Background & evidence','evidence');
    line(part,explainer.summary);
    for (const item of issue) line(part,item);
    line(part,prep.why_it_matters,'tk-emphasis');
    track(part,journey,(row,entry)=>{
      row.dataset.state=entry.state;
      meta(row,state(entry.state),entry.label);
      line(row,entry.detail);
    });
    for (const fact of facts) {
      line(part,join([fact.label,fact.value]));
      link(part,fact.source_url,'Source');
    }
    for (const term of terms) {
      const block = el('div','tk-entry');
      block.append(el('strong','',join([term.term,term.say])));
      line(block,term.means);
      link(block,term.source_url,'Source');
      part.append(block);
    }
  }

  window.DandoriTicket = function({root,api,flash,selectJob,selectTicket,move,drafts,onHandoff,loadDrafts,renderDrafts,askStep}) {
    const positions=new Map(), focused=new Set();
    let currentIndex, indexRequest, detailRequest, sequence=0, identity='', signature='';
    let language='both', readings=true;
    const changed = 'This ticket changed. Check the latest version.';
    const jobsById = new Map(), ticketsByRef = new Map();
    function index(revision) {
      if (revision && currentIndex?.revision === revision) return Promise.resolve(currentIndex);
      if (indexRequest && indexRequest.scope===revision) return indexRequest.promise;
      const pending = {scope:revision};
      pending.promise = api('delivery').then(data=>{
        if (!Array.isArray(data?.tickets) || !Array.isArray(data.milestones)) {
          throw Error('The delivery index is unavailable.');
        }
        if (indexRequest === pending) {
          currentIndex = data;
          jobsById.clear();
          ticketsByRef.clear();
          for (const ticket of data.tickets) {
            ticketsByRef.set(ticket.ref,ticket);
            for (const job of rows(ticket.jobs)) jobsById.set(text(job.id),ticket.ref);
          }
        }
        return data;
      });
      indexRequest = pending;
      const release = ()=>{if (indexRequest === pending) indexRequest = null;};
      pending.promise.then(release,release);
      return pending.promise;
    }
    async function readTicket(ref,revision) {
      const scope = JSON.stringify([revision,ref]);
      if (detailRequest?.scope !== scope) {
        const promise = api('delivery',{ref,revision}).then(data=>{
          if (!data?.ticket || data.revision!==revision || data.ticket.ref!==ref) throw Error(changed);
          return data.ticket;
        });
        detailRequest = {scope,promise};
      }
      const pending = detailRequest;
      try { return await pending.promise; }
      catch(e) {
        if (detailRequest===pending) detailRequest = null;
        throw e;
      }
    }
    function button(label,action,cls='tk-button') {
      const node = el('button',cls,label);
      node.type = 'button';
      node.onclick = async()=>{
        if (node.disabled) return;
        try { await action(); } catch(e) {flash(e.message || 'Could not open this item.');}
      };
      return node;
    }
    function jobLink(parent,id,label) {
      const key = text(id);
      const found = jobsById.has(key);
      if (found) parent.append(button(label || '#'+key,()=>selectJob(key),'tk-go'));
      else parent.append(el('span','tk-meta',label || '#'+key));
    }
    function milestoneBlock(parent,milestone,standalone) {
      const part = section(parent,standalone?'':milestone.name);
      const risky = ['at-risk','off-track','blocked'].includes(milestone.status);
      const status = join([state(milestone.status),due('Target',milestone.target),milestone.target_note]);
      line(part,status,risky?'tk-alert':'tk-emphasis');
      line(part,milestone.outcome);
      meta(part,milestone.lead && 'Lead · '+milestone.lead,milestone.support && 'Support · '+milestone.support);
      const phases = rows(milestone.phases);
      if (phases.length) progress(part,phases.filter(p=>p.state==='done').length,phases.length,'phases complete');
      else progress(part,milestone.done,milestone.total,'jobs closed');
      track(part,phases,(row,p)=>{
        meta(row,state(p.state),p.who,p.when,due('Due',p.due));
        line(row,p.what,'tk-emphasis');
        line(row,p.note);
        for (const id of rows(p.items)) jobLink(row,id);
      });
      if (rows(milestone.tickets).length) {
        const list = section(part,'Linked tickets');
        for (const t of milestone.tickets) {
          const row = el('div','tk-entry'), label = join([t.ref,t.title]);
          if (t.ref && ticketsByRef.has(t.ref)) {
            row.append(button(label,()=>selectTicket(t.ref,'overview'),'tk-go'));
          } else row.append(el('strong','',label));
          meta(row,t.state,t.assignee);
          link(row,t.asana_url,'Asana');
          list.append(row);
        }
      }
      const other = rows(milestone.items).filter(id=>!phases.some(p=>rows(p.items).includes(id)));
      if (other.length) {
        const list = section(part,'Linked jobs');
        for (const id of other) jobLink(list,id);
      }
      line(part,milestone.notes);
      link(part,milestone.source_url || milestone.asana_url,'View milestone');
    }
    function checklist(part,job,scope,messages,actionScope=scope) {
      const steps = rows(job.steps);
      if (!steps.length) return;
      const box = section(part,'Checklist');
      progress(box,job.done,job.total,'steps complete');
      const entries=Array.from(messages?.children||[]).filter(e=>e.dataset?.number);
      const next=job.state==='todo'&&!job.after?steps.find(s=>!s.done):null;
      const mentioned=s=>/\b(draft|reply|post|send|message|comment)\b/i.test(s.text);
      const unique=steps.filter(s=>!s.done&&mentioned(s)).length===1;
      for (const step of steps) {
        const card=el('div','tk-step-card'+(step===next?' tk-next':''));
        if(step===next)line(card,'Up next · Step '+step.index,'tk-kicker');
        const label = el('label','tk-step');
        const input = el('input');
        input.type = 'checkbox';
        input.checked = !!step.done;
        input.dataset.step = String(step.index);
        input.disabled = !step.revision || !move || ['sent','dropped'].includes(job.state);
        input.onchange = async()=>{
          const was = !input.checked;
          input.disabled = true;
          try {
            const args = [text(job.id),'step',{step:step.index,stepRevision:step.revision,off:was}];
            if(scope)args.push(scope);
            const saved = await move(...args);
            if (saved===false) input.checked = was;
          } catch(e) {
            input.checked = was;
            flash(e.message || 'Could not update this step.');
          } finally { input.disabled = false; }
        };
        label.append(input,el('span','',step.text));
        card.append(label);
        if(!step.done&&job.state==='todo'){
          const actions=el('div','tk-step-links');
          const nums=Array.from(String(step.text).matchAll(/\bdraft\s+#?(\d+)\b/gi),m=>m[1]);
          const matches=entries.filter(e=>e.dataset.step?e.dataset.step===String(step.index):
            nums.length?nums.includes(e.dataset.number):unique&&mentioned(step)&&entries.length===1);
          for(const entry of matches){
            const summary=entry.querySelector('summary');
            actions.append(button('Review '+summary.textContent.replace(/^Step \d+ · /,''),()=>{
              entry.open=true;
              summary.focus({preventScroll:true});
              entry.scrollIntoView({block:'nearest'});
            }));
          }
          if(!matches.length&&mentioned(step))line(card,entries.length?'Check the recipients above. No draft is linked to this step.':'No saved draft for this step.','tk-meta');
          if(askStep&&actionScope)actions.append(button(matches.length?'Ask about this step':'Ask DANDORI to prepare',()=>askStep(actionScope,step)));
          if(actions.children.length)card.append(actions);
        }
        box.append(card);
      }
    }
    function overview(parent,ticket,job,replies,revision) {
      const jobs = rows(ticket.jobs);
      const short = job?.where_it_stands || ticket.where_it_stands || ticket.prep?.gist;
      line(parent,short,'tk-intro');
      // Keep a single live draft editor and all controller-owned handlers.
      if(job?.progress_note && job.progress_note!==short)line(parent,job.progress_note,'tk-progress-note');
      if (drafts) parent.append(drafts);
      if (job) {
        const waits = job.waits_on || {};
        meta(parent,due('Due',job.due_by),waits.who && 'Waiting on '+waits.who,
          waits.since && 'Since '+waits.since,due('Follow up',waits.chase_on));
        if (job.state==='hold') {
          line(parent,join([job.hold?.until,job.hold?.why,due('Revisit',job.hold?.revisit)])||'Waiting for a blocker to clear.','tk-alert');
        }
        if (job.after) {
          const row = el('div','tk-meta','Depends on ');
          jobLink(row,job.after);
          parent.append(row);
        }
        if (['done','sent','dropped'].includes(job.state)) {
          meta(parent,state(job.state),text(job.closed_at).replace('T',' '),job.state_note);
        }
        if (job.link && job.link!==ticket.asana_url) link(parent,job.link,job.where || 'Job source');
        checklist(parent,job,null,drafts,{ticket:ticket.ref,job:text(job.id),revision});
        if (job.done_when) line(parent,'Done when · '+job.done_when,'tk-meta');
        if (job.why || (short && ticket.where_it_stands && short!==ticket.where_it_stands)) {
          const info = fold(parent,'Job context','context');
          line(info,job.why);
          if (short!==ticket.where_it_stands) line(info,ticket.where_it_stands);
        }
      }
      const related = jobs.filter(j=>j!==job);
      const active = related.filter(j=>['todo','waiting','hold'].includes(j.state));
      const past = related.filter(j=>!active.includes(j));
      if(active.length){
        const actions=section(parent,job?'Also on this ticket':'Next actions');
        for(const j of active.sort((a,b)=>Number(!!b.action_today)-Number(!!a.action_today))){
          const row=el('section','tk-action');
          row.dataset.state=j.state;
          const scope={ticket:ticket.ref,job:text(j.id),revision};
          jobLink(row,j.id,'#'+j.id+' · '+j.title);
          meta(row,state(j.state),due('Due',j.due_by),j.waits_on?.who && 'Waiting on '+j.waits_on.who,
            due('Follow up',j.waits_on?.chase_on),j.after && 'After #'+j.after);
          if(j.state==='hold')line(row,join([j.hold?.why,j.hold?.until,due('Revisit',j.hold?.revisit)])||'On hold','tk-alert');
          if(j.where_it_stands && j.where_it_stands!==short)line(row,j.where_it_stands);
          if(j.progress_note&&j.progress_note!==j.where_it_stands)line(row,j.progress_note,'tk-progress-note');
          if(j.link && j.link!==ticket.asana_url)link(row,j.link,j.where||'Job source');
          let target;
          if(j.draft_count){
            const messages=replies.get(scope.job);
            if(messages?.length && renderDrafts){
              target=el('div','job-drafts');
              renderDrafts(messages,target,scope,j.state);
              row.append(target);
            }else line(row,'Open job #'+j.id+' to review its latest draft.','tk-meta');
          }
          checklist(row,j,scope,target);
          if(j.done_when)line(row,'Done when · '+j.done_when,'tk-meta');
          actions.append(row);
        }
      }
      const milestones = rows(ticket.milestones);
      const open = section(parent,'Ticket progress');
      progress(open,ticket.done,ticket.total,'jobs closed');
      const closure = rows(ticket.closes_when);
      if (closure.length) track(open,closure,(row,c)=>{
        meta(row,state(c.state),c.who);
        line(row,c.what);
        line(row,c.note,'tk-meta');
      });
      if (past.length) {
        const list = fold(open,'Past jobs · '+past.length,'related');
        for (const j of past) {
          const row = el('div','tk-entry');
          jobLink(row,j.id,'#'+j.id+' · '+j.title);
          row.dataset.state=j.state;
          meta(row,state(j.state),due('Due',j.due_by),j.after && 'After #'+j.after);
          list.append(row);
        }
      }
      if (!ticket.total && !related.length && !closure.length) meta(open,ticket.status || 'No jobs linked yet.');
      wave(parent,ticket.builds);
      if (milestones.length) {
        const sectionLinks = section(parent,'Milestones');
        for (const id of milestones) {
          const ms = currentIndex.milestones.find(m=>m.id===id);
          if (!ms) continue;
          const row = el('div','tk-entry');
          row.append(button(ms.name,()=>selectTicket(ticket.ref,'milestones'),'tk-go'));
          meta(row,state(ms.status),due('Target',ms.target));
          sectionLinks.append(row);
        }
      }
      knowledge(parent,ticket);
    }

    // The delivery format uses ja_ruby for the spoken words even in
    // English-only workspaces. Never present an English prompt twice.
    const isJapanese = s => /[\u3040-\u30ff\u3400-\u9fff]/.test(text(s));
    function bilingual(parent,spoken,translation) {
      if (!spoken && !translation) return;
      const group = el('div','tk-lines');
      const ja = isJapanese(spoken);
      if (ja) group.append(japanese(spoken));
      const english = ja ? translation : spoken || translation;
      if (english && (!ja || text(english)!==plain(spoken))) {
        const copy = el('span','',english);
        copy.lang = 'en';
        group.append(copy);
      }
      parent.append(group);
    }
    function cue(parent,label,value){
      if(!text(value))return;
      const panel=el('div','tk-cue');
      panel.append(el('b','tk-label',label));
      line(panel,plain(value));
      parent.append(panel);
    }
    function asks(parent,questions){
      if(!rows(questions).length)return;
      const part=section(parent,'Questions to ask');
      for(const q of questions){
        if(q.who)meta(part,q.who);
        bilingual(part,q.ja_ruby,q.en);
      }
    }
    function speaking(parent,ticket,script,sessions) {
      const slot = meetingSlot(script,sessions);
      const prep = ticket.prep || {}, blocks = rows(prep.script);
      if (script.kind==='rollup') meta(parent,'Programme rollup',date(script.for_date),script.at);
      else if (blocks.length) {
        line(parent,slot.label,'tk-emphasis');
        if (slot.warning) line(parent,join([slot.warning,slot.room?.reason]),'tk-alert');
      }
      meta(parent,prep.estimate);
      cue(parent,'Status',ticket.completed?'Completed':ticket.status);
      if(!ticket.stale)cue(parent,'Latest update',prep.gist);
      if(blocks.length)line(parent,'What to say','tk-label');
      if (ticket.stale) {
        line(parent,'This script may be out of date. Check the timeline before speaking.','tk-alert');
      }
      if (!blocks.length) line(parent,'No speaking notes prepared for this ticket.','tk-meta');
      const controls = el('div','tk-controls');
      parent.append(controls);
      const langs = [];
      function setLanguage(value) {
        parent.dataset.language = value;
        for (const [key,b] of langs) b.setAttribute('aria-pressed',String(key===value));
      }
      // Clipboard content is constructed exclusively from the script lines.
      // Engineering, ticket evidence and private notes never enter it.
      for (const block of blocks) {
        const part = section(parent,'');
        const title = el('div','tk-heading');
        bilingual(title,block.heading,block.heading_en);
        const spoken = rows(block.lines);
        if (spoken.length && !ticket.stale && (script.kind==='rollup' || !slot.warning) && window.navigator?.clipboard?.writeText) {
          title.append(button('Copy',async()=>{
            const preferEn = parent.dataset.language==='en';
            const copy = spoken.map(l=>preferEn && isJapanese(l.ja_ruby) ? l.en || plain(l.ja_ruby) : plain(l.ja_ruby) || l.en)
              .filter(Boolean).join('\n');
            if (!copy) return;
            await window.navigator.clipboard.writeText(copy);
            flash('Script copied');
          }));
        }
        part.append(title);
        for (const l of spoken) bilingual(part,l.ja_ruby,l.en);
      }
      asks(parent,prep.open_questions);
      const answers = rows(prep.explainer?.if_asked).concat(rows(prep.pushback));
      if (answers.length) {
        const part = section(parent,'If asked');
        answers.forEach((a,i)=>{
          const group = fold(part,a.q || a.they_say || 'Suggested answer','answer-'+i);
          bilingual(group,a.say_ja,a.a || a.say_en);
        });
      }
      if (rows(prep.decisions).length) {
        const part = section(parent,'Decisions needed');
        for (const d of prep.decisions) {
          line(part,d.need,'tk-emphasis');
          line(part,d.why);
          if (d.fallback) meta(part,'Alternative',d.fallback);
        }
      }
      if (rows(prep.unknowns).length) {
        const part = section(parent,'Still unconfirmed');
        for (const value of prep.unknowns) line(part,value);
      }
      const spans = Array.from(parent.querySelectorAll('span'));
      const ja = spans.some(span=>span.lang==='ja'), en = spans.some(span=>span.lang==='en');
      if (ja && en) {
        for (const [key,label] of [['both','Both'],['ja','日本語'],['en','English']]) {
          const b = button(label,()=>{language=key;setLanguage(key);});
          langs.push([key,b]);
          controls.append(b);
        }
      }
      setLanguage(ja && en ? language : 'both');
      if (parent.querySelectorAll('ruby').length) {
        const toggle = button('Furigana',()=>{
          readings=!readings;
          parent.dataset.readings = String(readings);
          toggle.setAttribute('aria-pressed',String(readings));
        });
        parent.dataset.readings = String(readings);
        toggle.setAttribute('aria-pressed',String(readings));
        toggle.className += ' tk-furigana';
        controls.append(toggle);
      }
      controls.hidden = !controls.childElementCount;
    }
    function workDay(parent,data,day,calendarReady){
      if(day.off)line(parent,'Out of office','tk-emphasis');
      if(!calendarReady)line(parent,'Meetings may be missing for this week. Check the last calendar sync in the header.','tk-alert');
      const sessions=rows(data.sessions).filter(s=>s.date===day.date&&!s.skipped);
      if(day.events.length||sessions.length){
        const sectionEl=section(parent,'Meetings');
        for(const event of day.events){
          const row=el('div','tk-entry');
          meta(row,join([event.at,event.until].filter(Boolean)).replace(' · ',' – '),
            event.answer==='tentative'?'Tentative':event.answer==='needsAction'?'Reply needed':'');
          line(row,event.title,'tk-emphasis');
          if(event.read==='unread')line(row,'Notes available · not yet reflected on the board.','tk-alert');
          if(event.read==='read'&&event.notes?.url)meta(row,'Notes reviewed');
          const controls=el('div','tk-controls');
          link(controls,event.join,'Join');
          link(controls,event.notes?.url,'Open notes');
          link(controls,event.link,'Calendar');
          for(const ref of event.refs)if(ticketsByRef.has(ref))controls.append(button(ref,()=>selectTicket(ref,'overview'),'tk-go'));
          row.append(controls);
          sectionEl.append(row);
        }
        for(const session of sessions){
          if(day.events.some(e=>e.work&&e.at===session.at))continue;
          meta(sectionEl,session.at,session.title||session.label||session.kind);
          line(sectionEl,session.focus);
        }
        if(sessions.length)sectionEl.append(button('Meeting overview',()=>selectTicket('','meeting'),'tk-go'));
      }
      const jobs=section(parent,'Jobs and follow-ups');
      if(!day.jobs.length)meta(jobs,'No work scheduled.');
      for(const slot of day.jobs){
        const ticket=ticketsByRef.get(jobsById.get(slot.id));
        const job=ticket?.jobs.find(j=>j.id===slot.id);
        if(!job)continue;
        const row=el('div','tk-entry');
        row.dataset.state=job.state;
        meta(row,ticket.ref,state(job.state),job.waits_on?.who,slot.guess?'Suggested day':slot.late?'Overdue · '+date(slot.on):
          slot.on!==day.date?'Due '+date(slot.on):'',job.after&&'After #'+job.after);
        jobLink(row,slot.id,join(['#'+slot.id,job.title]));
        jobs.append(row);
      }
      for(const ms of data.milestones.filter(m=>m.target===day.date)){
        const row=section(parent,'Milestone');
        line(row,ms.name,'tk-emphasis');meta(row,state(ms.status),ms.lead);
        line(row,ms.outcome);
      }
    }
    function briefing(parent,data,i){
      const note=data.brief.lines[i];
      meta(parent,'Morning briefing',date(data.brief.for_date),text(data.brief.built_at).slice(11,16));
      link(parent,note.source_url,'Source');
      if(ticketsByRef.has(note.ref)){
        parent.append(button(note.ref,()=>selectTicket(note.ref,note.kind==='room'?'meeting':'overview'),'tk-go'));
      }
      for(const id of note.items){
        const t=ticketsByRef.get(jobsById.get(text(id)));
        const job=t?.jobs.find(j=>text(j.id)===text(id));
        const row=el('div','tk-entry');
        jobLink(row,id,join(['#'+id,job?.title]));
        if(job){row.dataset.state=job.state;meta(row,state(job.state),job.waits_on?.who,due('Due',job.action_date));}
        parent.append(row);
      }
    }
    function roomNotes(parent,room) {
      if(room.kind==='notes'){
        for(const n of rows(room.notes)){
          const entry=section(parent,n.title||'Meeting');
          meta(entry,date(n.date),n.found===false?'Notes not available':'Notes added');
          if(n.found!==false){
            line(entry,n.gist);
            link(entry,n.url,'Open notes');
          }
        }
        for(const s of rows(room.sessions)){
          const entry=section(parent,s.label||s.title||'Talking points');
          meta(entry,date(s.date),s.at);
          if(!s.date||s.date<room.for_date)line(entry,'Earlier session · check for changes before speaking.','tk-alert');
          for(const n of rows(s.notes)){
            if(ticketsByRef.has(n.ref))entry.append(button(n.ref,()=>selectTicket(n.ref,'overview'),'tk-go'));
            else meta(entry,n.ref);
            line(entry,n.think,'tk-meta');
            bilingual(entry,n.say_ja,n.say_en);
          }
        }
        return;
      }
      if(room.kind==='rollup'){
        line(parent,room.headline,'tk-intro');
        const script=rows(room.raised).map(entry=>({heading:join([entry.ref,entry.why]),lines:entry.say}));
        if(script.length)speaking(parent,{stale:room.stale,prep:{script}},room,[]);
        else{
          meta(parent,date(room.for_date),room.at);
          line(parent,room.stale?'Check this meeting before using these notes.':'Nothing to raise at this meeting.',room.stale?'tk-alert':'tk-meta');
        }
        return;
      }
      meta(parent,'Internal team only',date(room.for_date),room.at);
      const week=room.archive?null:room.weekly;
      if(week){
        meta(parent,'Week so far',date(week.since),date(week.through));
        const show=(label,items,empty)=>{
          const group=section(parent,label+' · '+items.length);
          if(!items.length)meta(group,empty);
          for(const item of items){
            const entry=el('div','tk-entry');
            if(ticketsByRef.has(item.ref))entry.append(button(item.ref,()=>selectTicket(item.ref,'overview'),'tk-go'));
            line(entry,item.title,'tk-emphasis');
            meta(entry,item.who&&'Waiting on '+item.who,item.why,due('Due',item.due),date(item.day));
            group.append(entry);
          }
        };
        show('My work',week.active,'No open actions recorded.');
        show('Waiting or on hold',week.waiting,'No waiting items recorded.');
        if(room.live_only)meta(parent,'No separate blocker report prepared.');
        show('Completed this week',week.finished,'No completions recorded this week.');
        if(room.live_only)return;
      }
      if(room.stale&&!room.archive)line(parent,'Review the latest milestone updates before speaking.','tk-alert');
      function copyLine(row,value){
        line(row,value);
        if(value&&!room.stale&&window.navigator?.clipboard?.writeText)row.append(button('Copy',async()=>{
          await window.navigator.clipboard.writeText(value);
          flash('Copied');
        }));
      }
      const milestones=fold(parent,'Milestones','milestones');
      for(const m of rows(room.milestones)){
        const row=el('div','tk-entry');
        line(row,m.name||m.name_ja||m.id,'tk-emphasis');
        meta(row,state(m.status),due('Target',m.target),m.confidence);
        if(m.update)copyLine(row,m.update);
        else line(row,'No update prepared.','tk-meta');
        milestones.append(row);
      }
      if(!rows(room.milestones).length)meta(milestones,'No milestones scheduled.');
      const blockers=section(parent,'Blockers');
      if(!rows(room.blockers).length)meta(blockers,room.stale?'No blockers recorded in these notes.':'No blockers.');
      for(const b of rows(room.blockers)){
        const row=el('div','tk-entry');
        meta(row,state(b.status||'blocked'),b.milestone);
        copyLine(row,b.blocker);
        meta(row,b.waiting_on&&'Waiting on '+b.waiting_on,b.next_step&&'Next · '+b.next_step);
        blockers.append(row);
      }
      if(rows(room.plate).length){
        const group=fold(parent,'On my plate, if asked','plate');
        for(const value of room.plate)line(group,value);
      }
    }
    function agenda(parent,data) {
      const {script={},sessions=[],tickets=[]} = data;
      const slot = meetingSlot(script,sessions);
      const scripted = tickets.filter(t=>t.has_script).sort((a,b)=>(a.order??Infinity)-(b.order??Infinity));
      if (scripted.length || script.for_date) {
        line(parent,slot.label,'tk-emphasis');
        if (slot.warning) line(parent,join([slot.warning,slot.room?.reason]),'tk-alert');
      }
      line(parent,script.headline,'tk-intro');
      if (rows(script.before_start).length) {
        const prep = section(parent,'Before the meeting');
        for (const action of script.before_start) {
          const row = el('div','tk-entry');
          line(row,action.label,'tk-emphasis');
          line(row,action.what);
          if (ticketsByRef.has(action.ref)) {
            row.append(button(action.ref,()=>selectTicket(action.ref,'overview'),'tk-go'));
          }
          prep.append(row);
        }
      }
      if (!scripted.length) line(parent,'No speaking notes prepared yet.','tk-meta');
      else {
        const group = section(parent,slot.warning ? 'Notes to review' : 'Speaking order');
        for (const t of scripted) {
          const row = el('div','tk-entry');
          row.append(button(join([t.ref,t.title_en || t.title_ja]),()=>selectTicket(t.ref,'meeting'),'tk-go'));
          if (t.stale) line(row,'Check latest activity','tk-alert');
          group.append(row);
        }
      }
      if (sessions.length) line(parent,'Scheduled meetings','tk-emphasis');
      for (const [i,session] of sessions.entries()) {
        const row = el('div','tk-entry');
        row.append(el('strong','',session.label || session.title || session.kind || 'Meeting'));
        meta(row,date(session.date),session.at,session.place);
        if (session.skipped) line(row,session.reason || 'Cancelled','tk-alert');
        else {
          line(row,session.focus);
          if (rows(session.agenda).length) {
            const agenda = fold(row,'Agenda · '+session.agenda.length,'agenda-'+i);
            for (const entry of session.agenda) {
              line(agenda,entry.topic,'tk-emphasis');
              meta(agenda,entry.owner,entry.why);
            }
          }
          if (rows(session.timetable).length) {
            const times = fold(row,'Schedule','schedule-'+i);
            track(times,session.timetable,(item,entry)=>{
              meta(item,entry.at,entry.mine && 'Your slot');
              line(item,entry.what,entry.mine?'tk-emphasis':'');
            });
          }
          if (rows(session.bring).length) {
            const bring = fold(row,'What to bring','bring-'+i);
            for (const entry of session.bring) line(bring,entry);
          }
        }
        parent.append(row);
      }
    }
    function meetingReader(parent,meeting,archive,revision){
      const locked=archive||!!meeting.warning;
      if(meeting.warning)line(parent,meeting.warning+' · Check the schedule before using these notes.','tk-alert');
      if(meeting.kind==='note'){
        line(parent,meeting.detail.gist,'tk-intro');
        link(parent,meeting.detail.url,'Open notes');
        return;
      }
      if(meeting.detail){
        roomNotes(parent,{...meeting.detail,archive,stale:locked||meeting.detail.stale});
        return;
      }
      const list=rows(meeting.lines);
      if(meeting.before?.length||meeting.headline||meeting.session?.agenda?.length||meeting.session?.timetable?.length||meeting.session?.bring?.length){
        const prep=fold(parent,'Before the meeting','prep');
        line(prep,meeting.headline,'tk-emphasis');
        for(const item of rows(meeting.before))line(prep,join([item.label,item.what]));
        for(const item of rows(meeting.session?.agenda))line(prep,join([item.owner,item.topic,item.why]));
        for(const item of rows(meeting.session?.timetable))line(prep,join([item.at,item.what,item.mine?'Your slot':'']));
        for(const item of meeting.session?.bring||[])line(prep,item);
      }
      if(!list.length){line(parent,'No speaking lines prepared yet.','tk-meta');return;}
      const bar=el('div','tk-controls runbar');
      const nav=el('div','run-nav'),count=el('span','run-count');
      count.setAttribute('aria-live','polite');
      const sections=[],progress=el('progress','run-progress');
      progress.max=list.length;
      progress.setAttribute('aria-label','Speaking order');
      let current=Math.max(0,list.findIndex(l=>l.ref===positions.get(meeting.id)));
      const go=(index,scroll=true)=>{
        current=Math.max(0,Math.min(index,list.length-1));
        positions.set(meeting.id,list[current].ref);
        sections.forEach((section,i)=>section.setAttribute('aria-current',String(i===current)));
        progress.value=current+1;
        parent.dataset.focused=String(focused.has(meeting.id));
        focus.setAttribute('aria-pressed',parent.dataset.focused);
        count.textContent=(current+1)+' / '+list.length;
        previous.disabled=!current;
        next.disabled=current===list.length-1;
        if(scroll)sections[current].scrollIntoView?.({block:'start',behavior:'instant'});
      };
      const previous=button('←',()=>go(current-1)),next=button('Next →',()=>go(current+1));
      previous.setAttribute('aria-label','Previous ticket');
      next.setAttribute('aria-label','Next ticket');
      const focus=button('Focus',()=>{
        if(focused.has(meeting.id))focused.delete(meeting.id);
        else focused.add(meeting.id);
        go(current);
      });
      focus.title='Show just the current ticket';
      nav.onkeydown=event=>{
        if(event.altKey||event.metaKey||event.ctrlKey||event.shiftKey)return;
        if(event.key!=='ArrowLeft'&&event.key!=='ArrowRight')return;
        event.preventDefault();
        go(current+(event.key==='ArrowLeft'?-1:1));
        if(event.target.disabled)focus.focus();
      };
      nav.append(focus,previous,count,next);
      parent.append(bar);
      for(const [i,entry] of list.entries()){
        const sectionEl=el('section','run-ticket'),heading=el('div','run-heading');
        const title=entry.title_en||entry.title_ja||entry.ref;
        const marker=button(String(i+1),()=>go(i),'run-number');
        marker.setAttribute('aria-label','Follow ticket '+(i+1));
        heading.append(marker,el('h3','',title));
        if(!archive&&entry.ref&&ticketsByRef.has(entry.ref)){
          heading.append(button('Ticket ↗',()=>selectTicket(entry.ref,'overview'),'tk-go'));
        }
        sectionEl.append(heading);
        cue(sectionEl,'Status',entry.status);
        if(!entry.stale)cue(sectionEl,'Latest update',entry.gist);
        if(entry.stale&&!archive)line(sectionEl,'Review changes before speaking','tk-alert');
        const notes=entry.stale&&!archive?fold(sectionEl,'Show earlier script','review-'+i):sectionEl;
        if(rows(entry.blocks).length)line(notes,'What to say','tk-label');
        for(const block of rows(entry.blocks)){
          const spoken=rows(block.lines);
          if(entry.blocks.length>1)bilingual(notes,block.heading,block.heading_en);
          for(const value of spoken)bilingual(notes,value.ja_ruby,value.en);
        }
        asks(notes,entry.questions);
        if(rows(entry.answers).length){
          const extra=fold(notes,'If asked','qa-'+i);
          for(const a of rows(entry.answers)){
            line(extra,a.q||a.they_say,'tk-emphasis');
            bilingual(extra,a.say_ja,a.a||a.say_en);
          }
        }
        const actions=el('div','run-actions');
        if(!locked&&entry.ref&&ticketsByRef.has(entry.ref)&&onHandoff)
          actions.append(button('Share ticket with AI…',()=>onHandoff(entry.ref,revision,meeting.kind),'tk-go'));
        if(!locked&&!entry.stale&&window.navigator?.clipboard?.writeText)
          actions.append(button('Copy script',async()=>{
            const words=rows(entry.blocks).flatMap(block=>rows(block.lines))
              .map(l=>parent.dataset.language==='en'&&isJapanese(l.ja_ruby)?l.en||plain(l.ja_ruby):plain(l.ja_ruby)||l.en)
              .filter(Boolean).join('\n');
            if(words){await window.navigator.clipboard.writeText(words);flash('Script copied');}
          }));
        if(actions.childElementCount)sectionEl.append(actions);
        sections.push(sectionEl);parent.append(sectionEl);
      }
      const spans=Array.from(parent.querySelectorAll('span'));
      if(spans.some(s=>s.lang==='ja')&&spans.some(s=>s.lang==='en')){
        const langs=[];
        const choose=value=>{
          language=value;parent.dataset.language=value;
          for(const [key,b] of langs)b.setAttribute('aria-pressed',String(key===value));
        };
        for(const [key,label] of [['both','Both'],['ja','日本語'],['en','English']]){
          const b=button(label,()=>choose(key));
          bar.append(b);langs.push([key,b]);
        }
        choose(language);
      }
      if(parent.querySelectorAll('ruby').length){
        const toggle=button('Furigana',()=>{
          readings=!readings;
          toggle.setAttribute('aria-pressed',String(readings));
          parent.dataset.readings=String(readings);
        },'tk-button tk-furigana');
        toggle.setAttribute('aria-pressed',String(readings));
        parent.dataset.readings=String(readings);
        bar.append(toggle);
      }
      bar.append(nav,progress);
      go(current,false);
    }
    function parkDrafts() {
      if (drafts && root.contains(drafts)) root.after(drafts);
    }
    function clear() {
      parkDrafts();
      ++sequence;
      identity = signature = '';
      detailRequest = null;
      root.hidden = true;
      root.removeAttribute('aria-busy');
      root.replaceChildren();
    }
    async function show(options={}) {
      const {item,ref,mode='overview',milestone,room,slot,archive,brief,day,calendarReady,revision} = options;
      const jobId = text(options.job || item?.job);
      if (!day && brief===undefined && !ref && !milestone && !jobId && mode!=='meeting') { clear(); return false; }
      const run = ++sequence;
      const key = JSON.stringify([ref,jobId,milestone,mode,room,slot,archive,brief,day?.date]);
      const same = key===identity;
      if (!same) {
        parkDrafts();
        identity = key;
        signature = '';
        root.replaceChildren();
        root.hidden = true;
      }
      root.setAttribute('aria-busy','true');
      try {
        const data = await index(revision);
        if (run!==sequence) return false;
        if (revision && data.revision!==revision) throw Error(changed);
        let notes,meeting;
        if(slot){
          const result=await api('meetings',{id:slot,revision:data.revision});
          if(run!==sequence)return false;
          if(result.revision!==data.revision||result.meeting?.id!==slot)throw Error(changed);
          meeting=result.meeting;
        }
        if(room){
          const result=await api('delivery',{room,revision:data.revision});
          if(run!==sequence)return false;
          if(result.revision!==data.revision||result.room?.kind!==room)throw Error(changed);
          notes=result.room;
        }
        const target = ref || (jobId && jobsById.get(jobId));
        const ticket = !milestone && target ? await readTicket(target,data.revision) : null;
        if (run!==sequence) return false;
        if (currentIndex!==data) throw Error(changed);
        const job = ticket && rows(ticket.jobs).find(j=>text(j.id)===jobId);
        if (!day && brief===undefined && !milestone && (jobId && !job || !ticket && mode!=='meeting')) throw Error(changed);
        const siblings = mode==='overview' && ticket ? rows(ticket.jobs).filter(j=>j!==job &&
          ['todo','hold'].includes(j.state) && j.draft_count) : [];
        const replies = siblings.length && loadDrafts ?
          await loadDrafts(ticket.ref,siblings,data.revision) : new Map();
        if(run!==sequence || currentIndex!==data)return false;
        if (ticket) options.onTicket?.(ticket,job);
        const linked = data.milestones.filter(m=>milestone ? milestone===m.id : rows(ticket?.milestones).includes(m.id));
        if (milestone && !linked.length) throw Error('This milestone is no longer on the board.');
        // Unrelated delivery edits can move the board revision without changing
        // this view. Keep its text selection, keyboard focus and folds intact.
        let visible;
        if(meeting)visible=[meeting,archive,data.revision];
        else if(day)visible=[day,calendarReady,data.revision];
        else if(brief!==undefined)visible=[data.brief,data.tickets];
        else if(notes)visible=notes;
        else if (mode==='meeting') {
          visible = [data.script,data.sessions,ticket ? [ticket.prep,ticket.stale,ticket.asana_url] : data.tickets];
        } else if (mode==='timeline') {
          visible = [ticket.events,job?.history,ticket.asana_url];
        } else if (mode==='milestones' || milestone) {
          visible = [linked,ticket?.builds,ticket?.asana_url];
        } else visible = [jobId,ticket,linked,data.revision,Array.from(replies.keys())];
        const next = JSON.stringify(visible);
        if (next===signature) {
          root.hidden = false;
          return true;
        }
        const pane = el('div','tk-pane');
        if(meeting)meetingReader(pane,meeting,archive,data.revision);
        else if(day)workDay(pane,data,day,calendarReady);
        else if(brief!==undefined)briefing(pane,data,brief);
        else if(notes)roomNotes(pane,notes);
        else if (mode==='meeting') {
          if (ticket) speaking(pane,ticket,data.script || {},rows(data.sessions));
          else agenda(pane,data);
        } else if (mode==='milestones' || milestone) {
          for (const ms of linked) milestoneBlock(pane,ms,!!milestone);
          if (!linked.length) line(pane,'No milestone linked to this ticket.','tk-meta');
          if (ticket) wave(pane,ticket.builds);
        } else if (mode==='timeline') timeline(pane,ticket,job);
        else overview(pane,ticket,job,replies,data.revision);
        if (ticket && !options.onTicket) link(pane,ticket.asana_url,'View ticket');
        const step = document.activeElement?.dataset?.step;
        if (same) {
          const opened = new Set(Array.from(root.querySelectorAll('details[open]'),d=>d.dataset.fold));
          // Draft disclosures are owned by the workspace, not this view.
          for (const node of pane.querySelectorAll('details')) {
            if (node.dataset.fold) node.open = opened.has(node.dataset.fold);
          }
        }
        root.replaceChildren(pane);
        root.hidden = false;
        signature = next;
        if (same && step) {
          for (const node of pane.querySelectorAll('input')) {
            if (node.dataset.step===step) node.focus({preventScroll:true});
          }
        }
        return true;
      } catch(e) {
        if (run!==sequence) return false;
        signature = '';
        const warning = el('div','tk-alert');
        warning.setAttribute('role','status');
        warning.append(el('p','',e.message || 'Could not verify this ticket.'),
          button('Check again',()=>show({...options,revision:null})));
        parkDrafts();
        root.replaceChildren(warning);
        root.hidden = false;
        return false;
      } finally {
        if (run===sequence) root.removeAttribute('aria-busy');
      }
    }
    return {show,clear,index,japanese,plain,meetingSlot,link};
  };
})();
