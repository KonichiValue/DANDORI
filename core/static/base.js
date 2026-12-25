
(function(){
  // The owner's preferences: the theme, the folds, which view opens. The server's copy
  // (state/prefs.json, drawn into the page) is the truth, because localStorage
  // belongs to one origin in one browser profile and the page is opened from
  // more than one. localStorage stays as the copy a page opened from disk uses.
  var P=window.deskPrefs||{};
  var KEY='__DESK_KEY__';
  if((!KEY||KEY.indexOf('DESK_KEY')>-1)&&document.querySelector){
    var km=document.querySelector('meta[name="desk-key"]');
    if(km&&km.content)KEY=km.content;
  }
  var hasKey=!!(KEY&&KEY.indexOf('DESK_KEY')<0);
  function keyHeaders(extra){
    var h={};
    if(extra)for(var k in extra)if(Object.prototype.hasOwnProperty.call(extra,k))h[k]=extra[k];
    if(hasKey)h['X-Desk-Key']=KEY;
    return h;
  }
  var sendTimer=null,unsent={};
  function getPref(k){
    if(Object.prototype.hasOwnProperty.call(P,k))return P[k];
    try{return localStorage.getItem(k)}catch(e){return null}
  }
  function setPref(k,v){
    if(v==null)delete P[k];else P[k]=v;
    try{if(v==null)localStorage.removeItem(k);else localStorage.setItem(k,v)}catch(e){}
    unsent[k]=v==null?null:v;
    if(location.protocol!=='http:')return;
    // Batched, so shutting four folds in a row is one write, not four.
    clearTimeout(sendTimer);
    sendTimer=setTimeout(saveChoices,400);
  }
  var saving=false,retryDelay=1000;
  function saveChoices(){
    if(saving||!Object.keys(unsent).length)return;
    var batch=unsent, notice=document.getElementById('pref-error');
    unsent={};saving=true;
    fetch('/api/prefs',{method:'POST',headers:keyHeaders({'Content-Type':'application/json'}),
      body:JSON.stringify(batch),keepalive:true,
      signal:typeof AbortSignal!=='undefined'&&AbortSignal.timeout?AbortSignal.timeout(10000):undefined})
      .then(function(response){
        if(!response.ok)throw new Error('Settings unavailable');
        if(notice)notice.hidden=true;
        saving=false;retryDelay=1000;
        if(Object.keys(unsent).length)saveChoices();
      }).catch(function(){
        saving=false;
        unsent=Object.assign(batch,unsent);
        if(notice)notice.hidden=false;
        clearTimeout(sendTimer);
        sendTimer=setTimeout(saveChoices,retryDelay);
        retryDelay=Math.min(30000,retryDelay*2);
      });
  }
  window.addEventListener('pagehide',saveChoices);
  window.addEventListener('online',saveChoices);
  window.deskPref={get:getPref,set:setPref};

  // Image load-error fallback (replaces inline onerror="..." attributes).
  // Error events do not bubble, so listen in the capture phase.
  function safeFallbackUrl(u){
    u=String(u==null?'':u).trim();
    if(!u||u.indexOf('//')===0)return '';
    return /^(?:https?:\/\/|\/doc\/|\.\.\/docs\/)/i.test(u)?u:'';
  }
  function handleImgError(img){
    if(!img||img.tagName!=='IMG')return;
    if(img.dataset&&img.dataset.errRemove){
      if(img.parentNode)img.remove();
      return;
    }
    if(img.dataset&&img.dataset.fb&&!img.dataset.fbApplied){
      var fb=safeFallbackUrl(img.dataset.fb);
      img.dataset.fbApplied='1';
      if(fb&&img.getAttribute('src')!==fb){
        img.src=fb;
        var a=img.closest?img.closest('a'):null;
        if(a)a.href=fb;
      }
    }
  }
  document.addEventListener('error',function(e){handleImgError(e.target)},true);
  if(document.querySelectorAll){
    var failedImgs=document.querySelectorAll('img[data-err-remove],img[data-fb]')||[];
    for(var fi=0;fi<failedImgs.length;fi++){
      if(failedImgs[fi].complete&&failedImgs[fi].naturalWidth===0)handleImgError(failedImgs[fi]);
    }
  }
  // A browser that remembered things before the server did hands them over
  // once, so the first load after this change keeps their theme and their folds.
  try{
    for(var li=0;li<localStorage.length;li++){
      var lk=localStorage.key(li);
      if(lk&&(lk.indexOf('desk-')===0||lk.indexOf('fold-')===0)&&lk!=='desk-place'
         &&!Object.prototype.hasOwnProperty.call(P,lk))setPref(lk,localStorage.getItem(lk));
    }
  }catch(e){}
  var el=document.getElementById('countdown');
  var target=new Date(document.body.dataset.meeting);
  var what=(document.body.dataset.meetingLabel||'standup').toLowerCase();
  function tick(){
    var d=Math.floor((target-new Date())/1000);
    if(d<=0){el.textContent=what+' started';el.classList.add('soon');return}
    var h=Math.floor(d/3600),m=Math.floor(d%3600/60);
    el.textContent=(h?h+'h ':'')+m+'m to '+what;
    if(d<1800)el.classList.add('soon');
  }
  function updateMeeting(){
    target=new Date(document.body.dataset.meeting);
    what=(document.body.dataset.meetingLabel||'standup').toLowerCase();
    if(!el)return;
    el.classList.remove('soon');
    if(isNaN(target))el.textContent='';else tick();
  }
  if(el){updateMeeting();setInterval(function(){if(!isNaN(target))tick()},20000)}
  function putPlain(s,h){
    if(h&&navigator.clipboard&&navigator.clipboard.write&&typeof ClipboardItem!=='undefined'){
      var items={'text/plain':new Blob([s],{type:'text/plain'}),
                 'text/html':new Blob([h],{type:'text/html'})};
      return navigator.clipboard.write([new ClipboardItem(items)]).catch(function(){legacy(s,h)});
    }
    if(navigator.clipboard&&navigator.clipboard.writeText){
      return navigator.clipboard.writeText(s).catch(function(){legacy(s,h)});
    }
    legacy(s,h);
  }
  function legacy(s,h){
    function onCopy(e){
      if(!e.clipboardData)return;
      e.clipboardData.setData('text/plain',s);
      if(h)e.clipboardData.setData('text/html',h);
      e.preventDefault();
    }
    document.addEventListener('copy',onCopy,true);
    var a=document.createElement('textarea');
    a.value=s;a.setAttribute('readonly','');
    a.style.cssText='position:fixed;top:-1000px';
    document.body.appendChild(a);a.select();
    try{document.execCommand('copy')}finally{
      document.removeEventListener('copy',onCopy,true);
      document.body.removeChild(a);
    }
  }
  document.querySelectorAll('.copy').forEach(function(b){
    b.addEventListener('click',function(){
      putPlain(b.dataset.copy,b.dataset.copyHtml);
      var o=b.textContent;b.textContent='copied';
      setTimeout(function(){b.textContent=o},1200);
    });
  });
  // The button's own label is the client language's ("Japanese only",
  // "Script only"), so keep it rather than writing one in here.
  var t=document.getElementById('scriptonly');
  if(t){
    var only=t.textContent;
    t.addEventListener('click',function(){
      document.body.classList.toggle('script-only');
      t.textContent=document.body.classList.contains('script-only')
        ?'Show everything':only;
    });
  }

  // The view lives on the body, so CSS does the switching and nothing reloads.
  // A hash link from one view to the other lands on the right ticket because we
  // switch first and let the browser scroll after.
  var tabs=[].slice.call(document.querySelectorAll('.views button'));
  var where={};
  function show(view,remember){
    if(!tabs.length)return;
    var from=document.body.dataset.view;
    if(from&&from!==view)where[from]=window.scrollY;
    document.body.dataset.view=view;
    tabs.forEach(function(b){b.setAttribute('aria-selected',b.dataset.view===view)});
    if(remember!==false)try{sessionStorage.setItem('desk-view',view)}catch(e){}
    // Coming back to a view lands where you left it. Arriving for the first
    // time starts at the top, not halfway down because the other view was.
    if(from&&from!==view&&!location.hash)window.scrollTo(0,where[view]||0);
    if(from!==view&&removeSpy)bindSpy();
  }
  tabs.forEach(function(b){
    b.addEventListener('click',function(){show(b.dataset.view)});
  });
  // These are per-tab reading choices. They survive data updates without
  // changing the shared preferences or the jobs that a sweep researches.
  var deskView=document.getElementById('view-desk');
  function paintChoices(){
    if(!deskView)return;
    ['focus-board','today-only'].forEach(function(name){
      var btn=deskView.querySelector('[data-'+name+']');
      if(btn)btn.setAttribute('aria-pressed',String(deskView.classList.contains(name)));
    });
  }
  window.deskChoices=paintChoices;
  document.addEventListener('click',function(e){
    if(!deskView)return;
    var focus=e.target.closest('[data-focus-board]');
    if(focus){
      deskView.classList.toggle('focus-board');
      paintChoices();
      window.scrollTo(0,0);
    }else if(e.target.closest('[data-today-only]')){
      deskView.classList.toggle('today-only');
      paintChoices();
    }else if(e.target.closest('.jb-rest')){
      deskView.classList.remove('today-only');
      paintChoices();
      var waiting=deskView.querySelector('details[data-remember="waiting"]');
      if(waiting){e.preventDefault();reveal(waiting)}
    }
  });
  function reveal(target){
    var fold=target.closest('details');
    while(fold){fold.open=true;fold=fold.parentElement&&fold.parentElement.closest('details')}
    if(!target.hasAttribute('tabindex'))target.tabIndex=-1;
    target.focus({preventScroll:true});
    var motion=window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    target.scrollIntoView({behavior:motion?'instant':'smooth',block:'start'});
  }
  // A job number on the milestone lands on the job itself, not the top of its
  // ticket, and opens it if it was folded. Without script it is a ticket link.
  document.addEventListener('click',function(e){
    if(e.target.closest&&e.target.closest('.brief-note')){e.stopPropagation();return}
    var a=e.target.closest('a[data-job-link]');
    if(!a)return;
    var job=document.querySelector('.tk [data-job="'+a.dataset.jobLink+'"]');
    if(!job)return;
    e.preventDefault();
    show('desk');
    reveal(job);
    history.replaceState(null,'',a.getAttribute('href'));
  });
  document.addEventListener('click',function(e){
    var a=e.target.closest('a[data-goto]');
    if(!a)return;
    e.preventDefault();
    show(a.dataset.goto);
    var target=document.querySelector(a.getAttribute('href'));
    if(target){target.scrollIntoView({behavior:'smooth',block:'start'});
      history.replaceState(null,'',a.getAttribute('href'))}
  });
  // Pedagogical explainer tabs on speaking cards, kept across live updates.
  function activateExpTab(shell,key,save){
    if(!shell||!key)return;
    [].forEach.call(shell.querySelectorAll('[data-exp-tab]'),function(b){
      b.setAttribute('aria-selected',String(b.dataset.expTab===key));
    });
    [].forEach.call(shell.querySelectorAll('[data-exp-pane]'),function(p){
      p.hidden=p.dataset.expPane!==key;
    });
    if(save&&shell.dataset.expGroup){
      try{sessionStorage.setItem('exptab-'+shell.dataset.expGroup,key)}catch(e){}
    }
  }
  [].forEach.call(document.querySelectorAll('.exp-shell[data-exp-group]'),function(shell){
    try{
      var saved=sessionStorage.getItem('exptab-'+shell.dataset.expGroup);
      if(saved&&shell.querySelector('[data-exp-pane="'+saved+'"]'))activateExpTab(shell,saved,false);
    }catch(e){}
  });
  document.addEventListener('click',function(e){
    var b=e.target.closest&&e.target.closest('[data-exp-tab]');
    if(!b)return;
    activateExpTab(b.closest('.exp-shell'),b.dataset.expTab,true);
  });
  // In-page screenshot Lightbox so evidence & walkthrough images enlarge in 1 click.
  var lb=document.getElementById('img-lb');
  var lbImg=document.getElementById('lb-img');
  var lbTitle=document.getElementById('lb-title');
  var lbCap=document.getElementById('lb-cap');
  var lbOpen=document.getElementById('lb-open');
  var lbClose=document.getElementById('lb-close');
  document.addEventListener('click',function(e){
    var shot=e.target&&e.target.closest&&e.target.closest('a[data-lightbox]');
    if(!shot||!lb||typeof lb.showModal!=='function')return;
    if(e.metaKey||e.ctrlKey||e.shiftKey||e.altKey)return;
    e.preventDefault();
    var img=shot.querySelector('img');
    var src=(img&&img.currentSrc)||(img&&img.src)||shot.getAttribute('href')||'';
    if(lbImg){lbImg.src=src;lbImg.alt=shot.dataset.lightbox||''}
    if(lbTitle)lbTitle.textContent=shot.dataset.lightbox||'Screenshot';
    if(lbCap)lbCap.textContent=shot.dataset.caption||'';
    if(lbOpen)lbOpen.href=src;
    if(!lb.open)lb.showModal();
  });
  if(lbClose&&lb)lbClose.addEventListener('click',function(){lb.close()});
  if(lb)lb.addEventListener('click',function(e){if(e.target===lb)lb.close()});
  // The finder. Everything on the page is in one index, so a ticket tag, an
  // item number or a word out of a title all land in the same place.
  var pal=document.getElementById('pal');
  var palIn=pal&&pal.querySelector('input');
  var palList=pal&&pal.querySelector('ul');
  var index=[];
  try{index=JSON.parse(document.getElementById('desk-index').textContent)}catch(e){}
  var hits=[],at=0;

  function jump(row){
    closePal();
    if(row.view)show(row.view);
    var el=document.getElementById(row.id);
    if(el){
      var job=/^\d+$/.test(row.job)?el.querySelector('[data-job="'+row.job+'"]'):null;
      reveal(job||el);
      history.replaceState(null,'','#'+row.id)}
  }
  function draw(){
    if(!hits.length){palIn.removeAttribute('aria-activedescendant');palList.innerHTML='<li class="p-none">Nothing matches</li>';return}
    // Text, never markup: the labels are ticket titles, which other people write.
    palList.textContent='';
    hits.forEach(function(r,i){
      var li=document.createElement('li');
      li.setAttribute('role','option');
      li.dataset.i=i;li.id='find-hit-'+i;
      li.setAttribute('aria-selected',String(i===at));
      [['p-tag',r.tag],['p-t',r.label],['p-s',r.sub]].forEach(function(p){
        var s=document.createElement('span');
        s.className=p[0];
        s.textContent=p[1]==null?'':String(p[1]);
        li.appendChild(s);
      });
      palList.appendChild(li);
    });
    palIn.setAttribute('aria-activedescendant','find-hit-'+at);
    if(palList.children[at])palList.children[at].scrollIntoView({block:'nearest'});
  }
  function filter(q){
    q=(q||'').normalize('NFKC').trim().toLowerCase();
    var terms=q.split(/\s+/);
    var number=/^#?(\d+)$/.exec(terms[0]);
    if(number)terms[0]=number[1];
    var exact=[],rest=[];
    for(var i=0;i<index.length;i++){
      var r=index[i],hay=r.hay.normalize('NFKC').toLowerCase();
      if(!terms.every(function(term){return hay.indexOf(term)!==-1}))continue;
      if(number&&r.job===number[1])exact.push(r);
      else if(rest.length<12)rest.push(r);
      if(!number&&rest.length===12)break;
    }
    hits=exact.concat(rest).slice(0,12);
    at=0;draw();
  }
  function openPal(){
    if(!pal)return;
    palReturn=document.activeElement;pal.hidden=false;palIn.value='';filter('');palIn.focus();
  }
  var palReturn;
  function closePal(){
    if(!pal||pal.hidden)return;
    pal.hidden=true;
    if(palReturn&&palReturn.isConnected)palReturn.focus({preventScroll:true});
  }
  if(pal){
    palIn.addEventListener('input',function(){filter(palIn.value)});
    palIn.addEventListener('keydown',function(e){
      if(e.isComposing||e.keyCode===229)return;
      if(e.key==='Tab'){closePal();return}
      if(e.key==='ArrowDown'){at=Math.max(0,Math.min(at+1,hits.length-1));draw();e.preventDefault()}
      else if(e.key==='ArrowUp'){at=Math.max(at-1,0);draw();e.preventDefault()}
      else if(e.key==='Enter'&&hits[at]){jump(hits[at]);e.preventDefault()}
      else if(e.key==='Escape')closePal();
    });
    palList.addEventListener('click',function(e){
      var li=e.target.closest('li[data-i]');
      if(li&&hits[li.dataset.i])jump(hits[li.dataset.i]);
    });
    pal.addEventListener('click',function(e){if(e.target===pal)closePal()});
    document.addEventListener('click',function(e){
      if(e.target.closest('[data-find]'))openPal();
    });
  }

  // A fold the owner shut stays shut. Reopening the page every hour and closing the
  // same three sections again is how a page stops being used.
  //
  // A fold that is drawn shut is the other way round: the owner opened it to look at
  // one thing, and remembering that forever is how The detail and the finished
  // work came back open on every page. So an open one is remembered against the
  // board it was opened on. A reload for an answer or a restart keeps it open;
  // a board that moved draws it shut again.
  var board=document.body.dataset.board||'';
  function rememberFolds(root) {
  [].forEach.call(root.querySelectorAll('details[data-remember]'),function(d){
    var key='fold-'+d.dataset.remember;
    var skey='sfold-'+d.dataset.remember;
    var shut=!d.open;
    var was=getPref(key);
    var swas=null;
    try{swas=sessionStorage.getItem(skey)}catch(e){}
    if(was==='0'||swas==='0')d.open=false;
    else if(shut&&(swas==='1'||(board&&was==='1@'+board)))d.open=true;
    d.addEventListener('toggle',function(){
      setPref(key,!d.open?'0':shut?'1@'+board:'1');
      try{sessionStorage.setItem(skey,d.open?'1':'0')}catch(e){}
    });
  });

  // The rest of the card's folds are not worth remembering forever, but they must
  // survive the reload an answer or background sweep triggers: a section the owner
  // opened should still be open when the update lands, not snap back to its default.
  var FOLDS='details.sub:not([data-remember]),details.qa-earlier,details.act-draft,details.act-prep,details.job';
  var positions=new Map();
  [].forEach.call(root.querySelectorAll(FOLDS),function(d){
    var card=d.closest('[id]');
    if(!card)return;
    // Query each card at most once, even when it contains hundreds of folds.
    if(!d.id&&!positions.has(card)){
      var ordinals=new Map();
      card.querySelectorAll(FOLDS).forEach(function(f,i){ordinals.set(f,i)});
      positions.set(card,ordinals);
    }
    var key='open-'+card.id+'-'+(d.id||positions.get(card).get(d));
    try{var was=sessionStorage.getItem(key);if(was!==null)d.open=was==='1';}catch(e){}
    d.addEventListener('toggle',function(){
      try{sessionStorage.setItem(key,d.open?'1':'0')}catch(e){}
    });
  });
  }
  window.deskRememberFolds=rememberFolds;
  rememberFolds(document);

  // Keep the owner's exact reading line across every reload and live update, with
  // zero visible glide. Browser auto scrollRestoration is disabled so it cannot
  // jump a second time after fonts/folds settle, and stale URL hashes are ignored
  // on programmatic reloads so an old jump-chip hash never pulls the screen away.
  if(typeof history!=='undefined'&&'scrollRestoration' in history){
    try{history.scrollRestoration='manual'}catch(e){}
  }
  var READ_Y=96;
  function placeKey(el){
    if(!el)return '';
    if(el.id)return '#'+el.id;
    if(el.dataset&&/^\d+$/.test(el.dataset.job)){
      return (el.classList.contains('act')?'act:':'row:')+el.dataset.job;
    }
    var a=el.querySelector&&el.querySelector('.ask[data-ask]');
    return a?'@'+a.dataset.ask:'';
  }
  function takePlace(){
    var y=window.scrollY||window.pageYOffset||0;
    if(y<8)return {key:'TOP',top:0,y:0};
    var sel='details.act-draft[id],.act,.tr[data-job],details.job[id],article.tk[id],article.st-tk[id],#brief,#week,#todo';
    // Hit-test the reading line instead of measuring every job on both tabs.
    // A second sample handles a gap between cards or a taller sticky header.
    var el=null;
    if(document.elementFromPoint){
      for(var i=0;i<2&&!el;i++){
        var hit=document.elementFromPoint(window.innerWidth/2,READ_Y+64*i);
        el=hit&&hit.closest(sel);
      }
    }
    var key=el&&placeKey(el);
    return key?{key:key,top:Math.round(el.getBoundingClientRect().top),y:Math.round(y)}:{key:'',top:0,y:Math.round(y)};
  }
  function instantScrollTo(y){
    if(Math.abs((window.scrollY||0)-y)<1)return;
    var root=document.documentElement;
    var prev=root?root.style.scrollBehavior:'';
    if(root)root.style.scrollBehavior='auto';
    window.scrollTo(0,Math.max(0,Math.round(y)));
    if(root)root.style.scrollBehavior=prev;
  }
  function putPlace(p){
    if(!p)return;
    if(p.key==='TOP'){instantScrollTo(0);return}
    var el=null;
    if(p.key&&p.key.charAt(0)==='#')el=document.getElementById(p.key.slice(1));
    else if(/^(act|row):\d+$/.test(p.key)){
      el=document.querySelector((p.key.startsWith('act:')?'.act':'.tr')+'[data-job="'+p.key.slice(4)+'"]');
    }else if(p.key&&p.key.charAt(0)==='@'){
      var a=document.querySelector('.ask[data-ask="'+p.key.slice(1).replace(/"/g,'')+'"]');
      el=a&&a.closest('.act');
    }
    if(el&&el.offsetParent){
      var curY=window.scrollY||window.pageYOffset||0;
      var delta=el.getBoundingClientRect().top-p.top;
      if(Math.abs(delta)>0.5)instantScrollTo(curY+delta);
    }else if(typeof p.y==='number'){
      instantScrollTo(p.y);
    }
  }
  var scrollTimer=null;
  function saveBeforeReload(){
    if(scrollTimer){clearTimeout(scrollTimer);scrollTimer=null}
    try{
      sessionStorage.setItem('desk-place',JSON.stringify(takePlace()));
      sessionStorage.setItem('desk-auto-reload','1');
      if(location.hash&&history.replaceState){
        history.replaceState(null,'',location.pathname+location.search);
      }
    }catch(e){}
  }
  // Keep the network active during a gesture. Batch a live update in the first
  // quiet frame, even if a trackpad flick lasts longer than the poll interval.
  var lastScroll=0;
  function scrolling(){return Date.now()-lastScroll<125}
  function whenStill(){
    return new Promise(function(resolve){
      function check(){
        if(document.hidden||typeof requestAnimationFrame!=='function'){resolve();return}
        if(scrolling()){setTimeout(check,Math.max(1,125-(Date.now()-lastScroll)));return}
        requestAnimationFrame(function(){if(scrolling())check();else resolve()});
      }
      check();
    });
  }
  window.deskPlace={take:takePlace,put:putPlace,saveBeforeReload:saveBeforeReload,
                    whenStill:whenStill,scrolling:scrolling};
  try{
    var wasAutoReload=sessionStorage.getItem('desk-auto-reload')==='1';
    sessionStorage.removeItem('desk-auto-reload');
    var sp=sessionStorage.getItem('desk-place');
    if((wasAutoReload||!location.hash)&&sp){
      var parsedPlace=JSON.parse(sp);
      putPlace(parsedPlace);
      if(typeof requestAnimationFrame==='function'){
        requestAnimationFrame(function(){putPlace(parsedPlace)});
      }
    }
  }catch(e){}
  window.addEventListener('scroll',function(){
    lastScroll=Date.now();
    clearTimeout(scrollTimer);
    scrollTimer=setTimeout(function(){
      scrollTimer=null;
      try{sessionStorage.setItem('desk-place',JSON.stringify(takePlace()))}catch(e){}
    },200);
  },{passive:true});
  window.addEventListener('beforeunload',function(){
    if(scrollTimer){clearTimeout(scrollTimer);scrollTimer=null}
    try{sessionStorage.setItem('desk-place',JSON.stringify(takePlace()))}catch(e){}
  });

  // The ask box: the chat for one job. Opening it, and the way out for when the
  // page is a file on disk with no server behind it, which is the same words
  // with the job named, on the clipboard.
  function grow(t){
    // A line that grows with what the owner writes, up to a point, the way every chat
    // composer does. A fixed four-row box is either too big or too small.
    if(!t||t.tagName!=='TEXTAREA'||!t.closest('.ask'))return;
    t.style.height='auto';
    t.style.height=Math.min(t.scrollHeight+2,260)+'px';
  }
  document.addEventListener('input',function(e){grow(e.target)});
  function openAsk(box,seed){
    var panel=box.querySelector('.ask-box');
    var field=panel.querySelector('textarea');
    panel.hidden=false;
    box.querySelector('.ask-bar').hidden=true;
    if(seed&&!field.value)field.value=seed;
    grow(field);
    field.focus();
    field.selectionStart=field.selectionEnd=field.value.length;
    // Say which of the two this box is. A page with no server behind it can
    // only hand the words to a chat, and a copy button that looks like the
    // whole feature is worse than one that admits what it is.
    var send=panel.querySelector('.ask-send');
    var keys=panel.querySelector('.ask-keys');
    if(keys)keys.innerHTML=(send&&!send.hidden)
      ?'Enter sends · Shift+Enter for a new line · Esc closes'
      :'No desk server behind this page, so Enter copies it for a chat instead';
    return field;
  }
  function closeAsk(box){
    box.querySelector('.ask-box').hidden=true;
    box.querySelector('.ask-bar').hidden=false;
    box.querySelector('.ask-hint').textContent='';
  }
  document.addEventListener('click',function(e){
    // Rewrite this draft, from the draft. The box that does it is at the foot of
    // the card, so the button up here opens it with the sentence started.
    var here=e.target.closest('.ask-here');
    if(here){
      // The nearest of the three, so a button in a draft header opens that
      // job's box and one in a Say this header opens the speaking card's.
      var within=here.closest('.act-body,.tk,.st-tk');
      var target=within&&within.querySelector('.ask');
      if(target){
        var f=openAsk(target,here.dataset.askSeed||'');
        target.scrollIntoView({behavior:'smooth',block:'center'});
        f.focus();
      }
      return;
    }
    var box=e.target.closest('.ask');
    if(!box)return;
    // Two composers can be in one block: the box at the foot of the card, and
    // the reply line inside whichever answer the owner is pulling on. Every button
    // works on the one it is inside.
    var here=e.target.closest('.fu')||box.querySelector('.ask-box');
    // The side panel's conversation is an .ask with no box of its own: its
    // composer sits under it, and desk.js runs that one.
    if(!here)return;
    var field=here.querySelector('textarea');
    if(e.target.closest('.ask-open')){
      openAsk(box,'');
    }else if(e.target.closest('.ask-cancel')){
      closeAsk(box);
    }else if(e.target.closest('.ask-copy')){
      var ac=e.target.closest('.ask-copy');
      if(ac.dataset.liveCursor)return;
      var q=(field.value||'').trim();
      // Following up in a chat means handing over what it is a follow-up to,
      // otherwise "why?" arrives on its own and means nothing.
      var lead=box.dataset.askLead||'';
      var about=e.target.closest('.qa');
      if(about){
        var asked=about.querySelector('.qa-q');
        var got=about.querySelector('.qa-a');
        lead+='\n\nThe owner is following up on this exchange.\n\nQ: '
          +(asked?asked.textContent.trim():'')+'\n\nA: '
          +(got?got.textContent.trim():'');
      }
      putPlain(lead+(q?'\n\n'+q:''));
      var hint=here.querySelector('.ask-hint')||box.querySelector('.ask-hint');
      hint.textContent=q?'Copied. Paste it into a chat on this folder.'
        :'Copied the job. Paste it into a chat and type what you want.';
    }
  });
  // Enter sends, the way it does in every chat. Shift-Enter is a new line, and
  // escape puts the box away, or lets go of the reply line.
  document.addEventListener('keydown',function(e){
    var panel=e.target.closest&&(e.target.closest('.ask-box')||e.target.closest('.fu'));
    if(!panel||e.target!==panel.querySelector('textarea'))return;
    var box=panel.closest('.ask');
    if(e.key==='Escape'){
      if(panel.classList.contains('fu')){
        e.target.value='';grow(e.target);e.target.blur();
      }else{closeAsk(box)}
      return;
    }
    if(e.key!=='Enter'||e.shiftKey||e.altKey||e.isComposing)return;
    e.preventDefault();
    var send=panel.querySelector('.ask-send');
    // No server behind the page, so the only thing Enter can honestly do is
    // hand the words over for a chat.
    (send&&!send.hidden?send:panel.querySelector('.ask-copy')).click();
  });

  var help=document.getElementById('help');
  function openHelp(){if(help&&!help.open)help.showModal()}
  if(help){
    [].forEach.call(document.querySelectorAll('[data-help]'),function(b){
      b.addEventListener('click',openHelp);
    });
    help.addEventListener('click',function(e){if(e.target===help)help.close()});
    var x=help.querySelector('.help-close');
    if(x)x.addEventListener('click',function(){help.close()});
  }

  // Settings: the theme and whether anything moves. Both are kept with the
  // prefs (see getPref at the top) and neither goes near the board. The theme is already on the body by now (set by the inline script in
  // the head, so the page never paints one theme and then another); this only
  // has to keep the buttons in step and write the choice down.
  var settings=document.getElementById('settings');
  if(settings){
    var categories=[].slice.call(settings.querySelectorAll('.set-nav [role=tab]'));
    function selectCategory(tab,focus){
      categories.forEach(function(button){
        var active=button===tab;
        button.tabIndex=active?0:-1;
        button.setAttribute('aria-selected',String(active));
        document.getElementById(button.getAttribute('aria-controls')).hidden=!active;
      });
      if(focus)tab.focus();
      if(settings.scrollTo)settings.scrollTo(0,0);
    }
    categories.forEach(function(button,i){
      button.addEventListener('click',function(){selectCategory(button,true)});
      button.addEventListener('keydown',function(e){
        var n=categories.length;
        var next={ArrowLeft:(i+n-1)%n,ArrowRight:(i+1)%n,Home:0,End:n-1}[e.key];
        if(typeof next!=='number')return;
        e.preventDefault();
        selectCategory(categories[next],true);
      });
    });
    window.deskConnections=function(){
      if(categories.length)selectCategory(categories[0],true);
    };
    settings.addEventListener('close',function(){
      if(categories.length)selectCategory(categories[0],false);
    });
    [].forEach.call(document.querySelectorAll('[data-settings]'),function(b){
      b.addEventListener('click',function(){if(!settings.open)settings.showModal()});
    });
    settings.addEventListener('click',function(e){
      if(e.target===settings)settings.close();
    });
    var sx=settings.querySelector('.help-close');
    if(sx)sx.addEventListener('click',function(){settings.close()});

    var themeBtns=[].slice.call(settings.querySelectorAll('[data-theme-set]'));
    var motionBtns=[].slice.call(settings.querySelectorAll('[data-motion-set]'));
    var openBtns=[].slice.call(settings.querySelectorAll('[data-open-set]'));
    var autoBtns=[].slice.call(settings.querySelectorAll('[data-auto-set]'));
    var alertBtns=[].slice.call(settings.querySelectorAll('[data-alerts-set]'));
    alertBtns.forEach(function(b){
      b.addEventListener('click',function(){setPref('desk-sync-alerts',b.dataset.alertsSet);mark()});
    });
    var astatusBtns=[].slice.call(settings.querySelectorAll('[data-astatus-set]'));
    var aiBtns=[].slice.call(settings.querySelectorAll('[data-ai-set]'));
    function stored(key,fallback){return getPref(key)||fallback}
    function mark(){
      var now=document.body.dataset.theme||'plain';
      var moving=document.body.dataset.motion!=='off';
      var opening=stored('desk-open','auto');
      var autoMode=stored('desk-auto','15');
      var astatusMode=stored('desk-auto-status','on');
      var aiMode=stored('desk-ai-target','cursor');
      themeBtns.forEach(function(b){
        b.setAttribute('aria-pressed',b.dataset.themeSet===now);
      });
      motionBtns.forEach(function(b){
        b.setAttribute('aria-pressed',(b.dataset.motionSet==='on')===moving);
      });
      openBtns.forEach(function(b){
        b.setAttribute('aria-pressed',b.dataset.openSet===opening);
      });
      autoBtns.forEach(function(b){
        b.setAttribute('aria-pressed',b.dataset.autoSet===autoMode);
      });
      alertBtns.forEach(function(b){
        b.setAttribute('aria-pressed',b.dataset.alertsSet===stored('desk-sync-alerts','on'));
      });
      astatusBtns.forEach(function(b){
        b.setAttribute('aria-pressed',b.dataset.astatusSet===astatusMode);
      });
      aiBtns.forEach(function(b){
        b.setAttribute('aria-pressed',b.dataset.aiSet===aiMode);
      });
    }
    openBtns.forEach(function(b){
      b.addEventListener('click',function(){
        setPref('desk-open',b.dataset.openSet);
        mark();
      });
    });
    autoBtns.forEach(function(b){
      b.addEventListener('click',function(){
        setPref('desk-auto',b.dataset.autoSet);
        mark();
      });
    });
    astatusBtns.forEach(function(b){
      b.addEventListener('click',function(){
        setPref('desk-auto-status',b.dataset.astatusSet);
        mark();
      });
    });
    aiBtns.forEach(function(b){
      b.addEventListener('click',function(){
        setPref('desk-ai-target',b.dataset.aiSet);
        if(window.deskSyncAiButtons)window.deskSyncAiButtons(b.dataset.aiSet);
        mark();
      });
    });
    window.deskMarkSettings=mark;

    // Forget the folds, the remembered tab and the scroll positions. Every one
    // of them is this browser's memory of how the owner left the page, so throwing
    // them away is a local act: it cannot touch the board.
    var forget=settings.querySelector('[data-forget-ui]');
    var forgetSaid=settings.querySelector('[data-forget-said]');
    if(forget)forget.addEventListener('click',function(){
      try{
        var keep={'desk-theme':1,'desk-motion':1,'desk-open':1,'desk-auto':1,'desk-auto-status':1,
          'desk-sync-alerts':1,'desk-ai-target':1,'desk-ask-model':1};
        var drop=Object.keys(P);
        for(var i=0;i<localStorage.length;i++)drop.push(localStorage.key(i));
        drop.forEach(function(k){
          if(k&&!keep[k]&&(k.indexOf('desk-')===0||k.indexOf('fold-')===0))setPref(k,null);
        });
        sessionStorage.removeItem('desk-view');
        if(forgetSaid)forgetSaid.textContent='Forgotten. Reload to see it.';
      }catch(e){
        if(forgetSaid)forgetSaid.textContent='This browser will not let me.';
      }
    });
    themeBtns.forEach(function(b){
      b.addEventListener('click',function(){
        document.body.dataset.theme=b.dataset.themeSet;
        // The installed app's title bar follows the bar on the page.
        var tc=document.querySelector('meta[name=theme-color]');
        if(tc)tc.content=b.dataset.themeSet==='kraken'?'#29162f':'#0d1524';
        setPref('desk-theme',b.dataset.themeSet);
        mark();
      });
    });
    motionBtns.forEach(function(b){
      b.addEventListener('click',function(){
        var off=b.dataset.motionSet==='off';
        if(off)document.body.dataset.motion='off';
        else delete document.body.dataset.motion;
        setPref('desk-motion',off?'off':'on');
        mark();
      });
    });
    mark();
    document.addEventListener('keydown',function(e){
      if(e.key!==','||e.metaKey||e.ctrlKey||e.altKey)return;
      var t=e.target.tagName;
      if(t==='INPUT'||t==='TEXTAREA'||e.target.isContentEditable)return;
      e.preventDefault();
      if(!settings.open)settings.showModal();
    });
  }

  document.addEventListener('keydown',function(e){
    if((e.metaKey||e.ctrlKey)&&e.key==='k'){openPal();e.preventDefault();return}
    if(e.metaKey||e.ctrlKey||e.altKey)return;
    var tag=(e.target.tagName||'').toLowerCase();
    if(tag==='input'||tag==='textarea')return;
    if(e.key==='1')show('desk');
    if(e.key==='2')show('standup');
    if(e.key==='s'&&t)t.click();
    if(e.key==='/'){openPal();e.preventDefault()}
    if(e.key==='?')openHelp();
    if(e.key==='Escape')closePal();
  });
  if(tabs.length){
    // Which half to open on. The server decided by the clock; a preference in
    // Settings overrides that, and the tab the owner was last on overrides both,
    // because coming back to this page inside one session should not move them.
    var start=document.body.dataset.view;
    try{
      var pref=getPref('desk-open');
      if(pref==='desk'||pref==='standup')start=pref;
      var saved=sessionStorage.getItem('desk-view');
      if(saved)start=saved;
    }catch(e){}
    if(location.hash.indexOf('#s-')===0)start='standup';
    if(/^#job-\d+-draft-\d+$/.test(location.hash)){
      start='desk';
      var draftTarget=document.getElementById(location.hash.slice(1));
      if(draftTarget)requestAnimationFrame(function(){reveal(draftTarget)});
    }
    show(start,false);
  }
  // The jump rail scrolls horizontally using the browser's native gestures.
  // Vertical wheel input must continue scrolling the page, even over the rail.
  var removeSpy, invalidateSpy;
  function bindSpy(){
    if(removeSpy)removeSpy();
    removeSpy=null;
    invalidateSpy=null;
    var view=document.getElementById('view-'+document.body.dataset.view);
    var nav=view&&view.querySelector('nav.jump');
    if(!nav)return;
    var map=new Map(), positions=[], active=null, frame=0, dirty=true;
    nav.querySelectorAll('a[href^="#"]').forEach(function(link){
      var id=decodeURIComponent(link.getAttribute('href').slice(1));
      if(!map.has(id))map.set(id,[]);
      map.get(id).push(link);
      link.classList.remove('on');
    });
    function paint(){
      frame=0;
      var y=window.scrollY||0;
      if(dirty){
        dirty=false;
        positions=[];
        map.forEach(function(links,id){
          var target=document.getElementById(id);
          if(target&&target.offsetParent)positions.push({links:links,top:target.getBoundingClientRect().top+y});
        });
        // Chip order is priority order, not document order.
        positions.sort(function(a,b){return a.top-b.top});
      }
      var i=0;
      while(i+1<positions.length&&positions[i+1].top<=y+140)i++;
      var next=positions[i]&&positions[i].links;
      if(next===active)return;
      if(active)active.forEach(function(a){a.classList.remove('on')});
      if(next)next.forEach(function(a){a.classList.add('on')});
      active=next;
    }
    function schedule(){if(!frame)frame=requestAnimationFrame(paint)}
    function invalidate(){dirty=true;schedule()}
    invalidateSpy=invalidate;
    var observer=typeof ResizeObserver==='function'?new ResizeObserver(invalidate):null;
    if(observer)observer.observe(view);
    window.addEventListener('scroll',schedule,{passive:true});
    window.addEventListener('resize',invalidate,{passive:true});
    view.addEventListener('toggle',invalidate,true);
    view.addEventListener('animationend',settled);
    function settled(e){if(e.target===view)invalidate()}
    removeSpy=function(){
      if(frame)cancelAnimationFrame(frame);
      if(observer)observer.disconnect();
      window.removeEventListener('scroll',schedule);
      window.removeEventListener('resize',invalidate);
      view.removeEventListener('toggle',invalidate,true);
      view.removeEventListener('animationend',settled);
    };
    schedule();
  }
  bindSpy();
  window.deskUpdated=function(parts){
    if(!parts||parts.jump||parts.track)paintChoices();
    board=document.body.dataset.board;
    if(!parts||parts.index){
      index=JSON.parse(document.getElementById('desk-index').textContent);
      if(pal&&!pal.hidden)filter(palIn.value);
    }
    updateMeeting();
    // Keep the current highlight on an unchanged jump rail. A moved card
    // still needs new positions, never a cycle of removing and adding classes.
    if(!parts||parts.jump||parts.speaking||!invalidateSpy)bindSpy();
    else if(Object.keys(parts).length)invalidateSpy();
  };

  // The earlier half of a timeline, fetched when the owner asks for it.
  //
  // A card carries the last few days and a button for the rest, because 323
  // events was a quarter of a one-megabyte page and every one of them was
  // inside a fold that loads shut. This swaps the button for what comes back.
  //
  // Delegated from the document, so it works for every card without binding
  // ten handlers, and so it survives the reload that follows an ask.
  document.addEventListener('click',function(e){
    var b=e.target.closest('[data-events]');
    if(!b)return;
    var label=b.textContent;
    b.disabled=true;b.textContent='Loading…';
    fetch('/api/events?ref='+encodeURIComponent(b.dataset.events),hasKey?{headers:keyHeaders()}:undefined)
      .then(function(r){
        if(!r.ok)throw new Error(r.status);
        return r.text();
      })
      .then(function(html){
        if(!html){b.textContent='Nothing earlier';return}
        var box=document.createElement('div');
        box.innerHTML=html;
        // In front of the days already there, because the list reads forward.
        while(box.firstChild)b.parentNode.insertBefore(box.firstChild,b);
        b.remove();
      })
      .catch(function(){
        b.disabled=false;
        b.textContent=label;
        var say=document.createElement('span');
        say.className='ev-failed';
        say.textContent='Could not load those. They are in output/desk.md.';
        b.parentNode.insertBefore(say,b.nextSibling);
      });
  });

  // 波 — closing a job.
  //
  // Finishing something is the one moment on this desk with nothing to show for
  // it: `./tick.py 45` in a terminal reloads the page and the row just goes
  // quiet. So the page notices which number fell and marks it the way the work
  // itself is marked: a Hokusai wave crest with its claw of foam, and a 判子
  // seal pressed over it. Two and a bit seconds, once, then gone.
  //
  // It fires on a reload because that is when the board moves, and the set of
  // closed ids is compared against the one the last page carried. So it works
  // whether the item was closed in a terminal, by an ask, or by a sweep.
  (function(){
    var now=(document.body.dataset.closed||'').split(',').filter(Boolean);
    var KEY='desk-closed';
    var before=[];
    try{
      var raw=sessionStorage.getItem(KEY);
      if(raw!==null)before=raw.split(',').filter(Boolean);
      sessionStorage.setItem(KEY,now.join(','));
    }catch(e){return}
    // A close pressed on this page no longer reloads it, so desk.js plays the
    // wave itself and writes the close into the same record, or the next
    // reload would find it "new" and play it again an hour late.
    window.deskWave=function(id,on){
      id=String(id);
      var i=now.indexOf(id);
      if(on&&i<0)now.push(id);
      if(!on&&i>-1)now.splice(i,1);
      try{sessionStorage.setItem(KEY,now.join(','))}catch(e){}
      if(on)play([id]);
    };
    window.deskWave.sent=function(id,who){
      var txt='Job '+id+' posted'+(who?' \u00b7 with '+who:'');
      play([String(id)],{seal:'\u9001',said:txt,sent:true});
    };
    // Nothing to compare against on a first visit, so nothing is "new".
    if(!before.length)return;
    play(now.filter(function(id){return before.indexOf(id)<0}));
  })();
  function play(fresh,opts){
    if(!fresh.length)return;
    if(matchMedia('(prefers-reduced-motion: reduce)').matches)return;
    if(document.body.dataset.motion==='off')return;
    var old=document.querySelector('.nami');
    if(old)old.remove();
    opts=opts||{};
    var sealChar=opts.seal||'\u6e08';
    var caption=opts.said||(fresh.length>1
      ? fresh.length+' jobs complete'
      : 'Job '+fresh[0]+' complete');

    var wrap=document.createElement('div');
    wrap.className='nami'+(opts.sent?' is-sent':'');
    wrap.setAttribute('aria-hidden','true');
    wrap.innerHTML=
      '<div class="nami-stage">'
      +'<span class="nami-ring"></span>'
      +'<svg viewBox="0 0 320 200" class="nami-w">'
      +'<path class="nami-s" d="M14 166c46 0 74-20 104-52 28-30 58-72 110-72 34 0 58 16 78 38"/>'
      +'<path class="nami-b" d="M10 158c44 0 70-22 98-52 30-32 62-72 114-72 36 0 62 18 82 40"/>'
      +'<path class="nami-c" d="M222 34c-34 6-54 26-70 50 22-8 42-13 64-8-10 8-18 19-21 32 18-13 40-21 62-16-8-16-21-44-35-58z"/>'
      +'<path class="nami-hi" d="M52 146c34-10 60-34 86-64 22-26 48-48 84-48"/>'
      +'<g class="nami-f">'
      +'<circle cx="196" cy="54" r="7.5"/><circle cx="232" cy="42" r="5.5"/>'
      +'<circle cx="164" cy="78" r="5"/><circle cx="264" cy="58" r="4.5"/>'
      +'<circle cx="140" cy="102" r="4"/><circle cx="282" cy="78" r="3.5"/>'
      +'<circle class="gold" cx="116" cy="54" r="4.5"/><circle class="gold" cx="246" cy="26" r="4"/>'
      +'<circle class="gold" cx="92" cy="86" r="3.5"/><circle class="gold" cx="276" cy="40" r="3.5"/>'
      +'</g></svg>'
      +'<span class="nami-seal">'+sealChar+'</span>'
      +'<span class="nami-said"></span>'
      +'</div>';
    wrap.querySelector('.nami-said').textContent=caption;
    document.body.appendChild(wrap);
    // Taken off the page rather than left hidden, so nothing it drew can ever
    // sit in front of a click.
    setTimeout(function(){wrap.remove()},2500);
  }
})();
