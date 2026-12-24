// The page reloads itself when the board moves under it. This is the test that
// it never does so while the owner is part-way through typing a question.
//
// Losing a half-written question to a helpful reload would be worse than the
// staleness the reload fixes, and it is the kind of fault you only find by doing
// it to yourself at the wrong moment. So the guard gets a test, run by
// ./check.py, with no browser and no packages: a stub DOM, a stub fetch, and the
// real static/desk.js evaluated against them.
//
//     node tests/reload.js

"use strict";

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const ROOT = path.join(__dirname, "..");

function element(extra) {
  return Object.assign(
    {
      dataset: {},
      hidden: false,
      disabled: false,
      open: false,
      value: "",
      textContent: "",
      className: "",
      classList: {
        add() {}, remove() {}, toggle() {}, contains() { return false; },
      },
      listeners: {},
      addEventListener(type, fn) { this.listeners[type] = fn; },
      removeEventListener() {},
      appendChild() {}, removeAttribute() {},
      querySelector() { return null; },
      querySelectorAll() { return []; },
      closest() { return null; },
      setAttribute() {}, getAttribute() { return null; },
      scrollIntoView() {}, focus() {}, remove() {},
      parentNode: null,
    },
    extra
  );
}

// One page, with the knobs the tests turn: what the page was drawn from, what is
// typed into the composer, and whether a composer is open at all.
function makePage(options) {
  const opts = Object.assign(
    { stamp: "AAA", typed: "", composerOpen: false, palOpen: false, helpOpen: false,
      targetsOpen: false, syncOpen: false, running: "" },
    options
  );

  const ids = {
    login: element(),
    "login-link": element(),
    "refresh-note": element(),
    "sync-btn": element({ hidden: true }),
    "sync-dot": element(),
    "sync-pop": element({ hidden: !opts.syncOpen }),
    "scout-now": element(),
    "sp-runs": element(),
    changed: element({ hidden: true }),
    pal: element({ hidden: !opts.palOpen }),
    help: element({ open: opts.helpOpen }),
    "targets-dlg": element({ open: opts.targetsOpen }),
    "tgt-body": element(),
  };
  const textarea = element({ value: opts.typed });

  const reloads = { count: 0 };
  const timers = [];

  const runners = [
    element({ textContent: "Refresh", dataset: { run: "/api/refresh", busy: "Refreshing" } }),
    element({ textContent: "Update prep", dataset: { run: "/api/prep", busy: "Writing" } }),
  ];

  const checkEls = opts.withCheck ? {
    "[data-check]": element({ textContent: "Test connections" }),
    ".chk-rows": element(),
    ".chk-when": element(),
    ".chk-note": element(),
  } : null;

  const document = {
    body: element({ dataset: { stamp: opts.stamp, board: "B1" } }),
    hidden: false,
    getElementById: (id) => (Object.hasOwn(ids, id) ? ids[id] : null),
    querySelectorAll: (sel) => {
      if (sel === "[data-run]") return runners;
      if (sel.indexOf(".ask textarea") === 0) return [textarea];
      // A question still out when the page was drawn: a bubble on one card.
      if (sel === ".qa[data-live]" && opts.running) {
        const box = element({ dataset: { ask: "item:1" } });
        return [element({ dataset: { qa: opts.running }, closest: () => box })];
      }
      return [];
    },
    querySelector: (sel) => {
      if (checkEls && Object.hasOwn(checkEls, sel)) return checkEls[sel];
      if (sel.indexOf(".ask-box") === 0) return (opts.composerOpen || opts.qeOpen) ? element() : null;
      if (sel === "dialog[open]") return (opts.helpOpen || opts.targetsOpen) ? element() : null;
      return null;
    },
    // Kept, so a test can press something the way a click would arrive.
    clicks: [],
    visListeners: [],
    addEventListener(type, fn) {
      if (type === "click") this.clicks.push(fn);
      if (type === "visibilitychange") this.visListeners.push(fn);
    },
    createElement: () => element(),
  };

  let nextIv = 1;
  const intervals = new Map();
  const winListeners = [];
  const sandbox = {
    document,
    window: {
      focusListeners: winListeners,
      addEventListener(type, fn) { if (type === "focus") winListeners.push(fn); },
    },
    location: { protocol: "http:", reload: () => { reloads.count += 1; } },
    navigator: {},
    console,
    JSON,
    Math,
    encodeURIComponent,
    setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; },
    clearTimeout: () => {},
    // Track active intervals so tests can verify polling intervals are cleaned up.
    setInterval: (fn, ms) => {
      const id = nextIv++;
      intervals.set(id, { fn, ms });
      return id;
    },
    clearInterval: (id) => { intervals.delete(id); },
    // Whatever the test wants the server to be saying this poll.
    fetch: (url, init) => {
      if (url === "/api/changes" && sandbox.patch) {
        sandbox.fetchCalls.push({ url, opts: init });
        return Promise.resolve({ok:true, json:() => Promise.resolve(sandbox.patch)});
      }
      sandbox.fetched.push(url);
      sandbox.fetchCalls.push({ url, opts: init || {} });
      if (sandbox.postStatus && url.indexOf("/api/prep") === 0) {
        return Promise.resolve({
          ok: sandbox.postStatus < 400,
          status: sandbox.postStatus,
          json: () => Promise.resolve(sandbox.postReply || sandbox.reply),
          text: () => Promise.resolve(""),
        });
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve(sandbox.reply),
        text: () => Promise.resolve("<ul class=\"qa-list\"></ul>"),
      });
    },
    fetched: [],
    fetchCalls: [],
    runners,
    Object,
    Date,
    reply: { state: "idle", message: "", asks: {}, stamp: opts.stamp },
  };

  const source = fs
    .readFileSync(path.join(ROOT, "core", "static", "desk.js"), "utf8")
    // serve.py does this as it serves. Without it the script returns at line 3,
    // which is the whole point of that line, and the test would pass on nothing.
    .replace("__DESK_KEY__", "test-key-not-a-real-one")
    .replace("__DESK_BOOT__", "boot1");

  vm.runInNewContext(source, sandbox, { filename: "core/static/desk.js" });
  return { sandbox, reloads, timers, ids, textarea, intervals, checkEls };
}

// The script polls on load and the reply is a promise, so let the microtasks run.
const settle = () => new Promise((r) => setImmediate(r));

const results = [];
function check(name, pass, detail) {
  results.push({ name, pass, detail });
}

async function run() {
  // 1. Nothing has changed. The page must sit quiet and keep watching.
  {
    const page = makePage({ stamp: "AAA" });
    page.sandbox.reply = { state: "idle", message: "", asks: {}, stamp: "AAA" };
    await settle();
    check("same stamp does not reload", page.reloads.count === 0,
      `reloaded ${page.reloads.count} times`);
    check("same stamp keeps watching", page.timers.length > 0,
      "no follow-up poll was scheduled, so the page went blind");
  }

  // A passive wake requests status without replacing anything directly.
  {
    const page = makePage({stamp: "AAA"});
    page.ids["view-desk"] = element();
    page.sandbox.reply = {state:"idle", asks:{}, stamp:"AAA", live_parts:true, desk_cursor:0};
    const fetch = page.sandbox.fetch;
    let wake, subscriptions=0;
    page.sandbox.fetch=(url,init)=>{
      if(url!=="/api/desk/watch") return fetch(url,init);
      subscriptions++;
      check("observer sends only a local cursor",JSON.parse(init.body).after===0 &&
        !!init.headers["X-Desk-Key"],"missing cursor or request key");
      return new Promise(resolve=>{wake=resolve;});
    };
    await settle();
    check("idle desk has one passive listener",subscriptions===1 && page.timers.at(-1).ms===8000);
    page.timers.at(-1).fn();
    await settle();
    check("heartbeat reuses the listener",subscriptions===1);
    wake({ok:true,json:()=>Promise.resolve({changed:true})});
    await settle();
    check("wake goes through status without reload",page.timers.at(-1).ms===40 && !page.reloads.count);
    page.timers.at(-1).fn();
    await settle();
    wake({ok:false});
    await settle();
    page.timers.at(-1).fn();
    await settle();
    check("unavailable observer falls back to periodic checks",subscriptions===2 && page.timers.at(-1).ms===2500);
  }

  // A live server changes two tickets while one is being edited. Only the
  // edited ticket waits. It catches up without another request or reload.
  {
    const page = makePage({typed: "keep my draft"});
    const doc = page.sandbox.document;
    let editing = true;
    const a = element({dataset: {part:"a", rev:"1"}, innerHTML:"old A",
      querySelector: () => editing ? page.textarea : null});
    const b = element({dataset: {part:"b", rev:"1"}, innerHTML:"old B"});
    a.nextElementSibling = b;
    page.ids["view-desk"] = element({firstElementChild:a});
    page.ids["view-standup"] = element();
    const all = doc.querySelectorAll;
    doc.querySelectorAll = sel => sel === "[data-part]" ? [a,b] : all(sel);
    page.sandbox.reply = {state:"idle", asks:{}, stamp:"B", live_parts:true};
    page.sandbox.patch = {stamp:"B", board:"B", order:["a","b"],
      parts:{a:["2","new A"],b:["2","new B"]}};
    await settle();
    check("other cards update while typing", b.innerHTML === "new B" &&
      a.innerHTML === "old A" && page.textarea.value === "keep my draft", b.innerHTML);
    editing = false;
    page.timers.pop().fn();
    await settle();
    const sent = page.sandbox.fetchCalls.filter(c => c.url === "/api/changes");
    check("edited card catches up automatically without a second fetch",
      a.innerHTML === "new A" && sent.length === 1 && page.reloads.count === 0, a.innerHTML);
    check("live update sends revisions only", sent.length && sent[0].opts.body === '{"a":"1","b":"1"}' &&
      !!sent[0].opts.headers["X-Desk-Key"], "missing revisions or key");
  }

  // Apply a delta during a gesture. Recheck editors after settling and
  // keep the untouched cards out of the hot path on a long board.
  {
    const page = makePage({});
    const {sandbox, ids} = page;
    const doc = sandbox.document;
    let resume, scans = 0, editing = false;
    const nodes = Array.from({length: 250}, (_, i) => element({
      dataset: {part:"p"+i, rev:"1"}, innerHTML:"original",
      querySelector: () => { if (i !== 10) scans++; return editing && i === 10 ? page.textarea : null; }
    }));
    nodes.forEach((n,i) => { n.nextElementSibling = nodes[i+1]; });
    ids["view-desk"] = element({firstElementChild:nodes[0]});
    ids["view-standup"] = element();
    ids.week = element({dataset:{offset:"2"}});
    const all = doc.querySelectorAll;
    doc.querySelectorAll = s => s === "[data-part]" ? nodes : all(s);
    sandbox.window.deskPlace = {
      take(){}, put(){}, whenStill: () => new Promise(done => {resume = done;})
    };
    sandbox.reply = {state:"idle", live_parts:true, stamp:"B", asks:{}};
    sandbox.patch = {stamp:"B", board:"B", order:nodes.map(n=>n.dataset.part),
      weekOffset:2, parts:{p10:["2","new"]}};
    await settle();
    check("delta waits while the page is scrolling", !!resume && nodes[10].innerHTML === "original");
    const sent = sandbox.fetchCalls.filter(c => c.url === "/api/changes");
    check("the visible week is compared", sent.length === 1 && JSON.parse(sent[0].opts.body)._weekOffset === 2);
    editing = true;
    resume();
    await settle();
    check("a new editor opened during momentum is preserved", nodes[10].innerHTML === "original");
    editing = false;
    page.timers.pop().fn();
    await settle();
    check("one changed card skips editor scans on 249 unchanged cards",
      !scans && nodes[10].innerHTML === "new" && !page.reloads.count, String(scans));
  }

  // A slow week response may arrive during a scroll. The user can change
  // their mind before the gesture stops, so check the request again then.
  {
    const page = makePage({});
    await settle();
    const {sandbox, ids} = page;
    const doc = sandbox.document;
    const frames = [], actions = [];
    sandbox.window.deskPlace = {
      whenStill: () => new Promise(done => frames.push(done)),
      take(){ actions.push("take"); return "position"; },
      put(p){ actions.push(p); }
    };
    ids.week = element({dataset:{offset:"0"},replaceWith:() => actions.push("replace")});
    doc.createElement = () => element({firstElementChild:element({id:"week"})});
    const navigate = week => {
      const btn = element({dataset:{week}});
      const event = {target:element({closest:s => s === "[data-week]" ? btn : null}), preventDefault(){}};
      doc.clicks.forEach(fn => fn(event));
    };
    navigate("1");
    await settle();
    navigate("2");
    await settle();
    check("week responses wait for the gesture", frames.length === 2 && !actions.length);
    frames.forEach(resolve => resolve());
    await settle();
    check("only the newest week swaps and restores the anchor", actions.join(",") === "take,replace,position");
  }

  // Speaking and work cards have independent order. A highlighted meeting
  // quote must survive while the adjacent speaking card updates in place.
  {
    const page = makePage({});
    const {sandbox, ids} = page;
    const doc = sandbox.document;
    const cards = ["t-a", "speaking", "speaking-s-a", "speaking-s-b"].map(part =>
      element({dataset:{part, rev:"1"}, innerHTML:"old"}));
    cards[1].nextElementSibling = cards[2];
    cards[2].nextElementSibling = cards[3];
    ids["view-desk"] = element({firstElementChild:cards[0]});
    ids["view-standup"] = element({firstElementChild:cards[1]});
    const all = doc.querySelectorAll;
    doc.querySelectorAll = s => s === "[data-part]" ? cards : all(s);
    sandbox.window.getSelection = () => ({isCollapsed:false, rangeCount:1,
      getRangeAt:() => ({intersectsNode:node => node===cards[2]})});
    sandbox.reply = {state:"idle", live_parts:true, stamp:"B", asks:{}};
    sandbox.patch = {stamp:"B", board:"B", order:cards.map(n=>n.dataset.part),
      parts:{"speaking-s-a":["2","quote"],"speaking-s-b":["2","other"]}};
    await settle();
    check("selection on one speaking card does not prevent another updating",
      cards[2].innerHTML==="old" && cards[3].innerHTML==="other");
    sandbox.window.getSelection = () => ({isCollapsed:true});
    page.timers.pop().fn();
    await settle();
    check("clearing selection lets the speaking card catch up",
      cards[2].innerHTML==="quote" && !page.reloads.count);
  }

  {
    const page = makePage({});
    await settle();
    const {sandbox, intervals} = page;
    const count = intervals.size, b = element(), doc = sandbox.document;
    const all = doc.querySelectorAll;
    doc.querySelectorAll = s => s === "[data-cal-sync]" ? [b] : all(s);
    const e = {target: element({closest:s => s === "[data-cal-sync]" ? b : null})};
    for (let i=0;i<2;i++) doc.clicks.forEach(fn => fn(e));
    await settle();
    check("calendar shares one heartbeat and coalesces concurrent clicks",
      count === intervals.size && sandbox.fetched.filter(u => u === "/api/calendar").length === 1);
    sandbox.reply.calendar = {state:"failed"};
    page.timers.pop().fn();
    await settle();
    check("a failed read never claims calendar is current", b.textContent.includes("behind"));
    sandbox.reply.calendar = {state:"done"};
    sandbox.reply.cal_ago = "9m ago";
    page.timers.pop().fn();
    await settle();
    check("calendar age comes from the server", b.textContent === "Calendar 9m ago");
  }

  // 2. The board moved and nothing is half-written. This is `./tick.py 26` in a
  //    terminal, and it should reload on its own.
  {
    const page = makePage({ stamp: "AAA" });
    page.sandbox.reply = { state: "idle", message: "", asks: {}, stamp: "BBB" };
    await settle();
    check("a moved board reloads a clean page", page.reloads.count === 1,
      `reloaded ${page.reloads.count} times, wanted once`);
  }

  // 3. The board moved while the owner is typing. Nothing may be taken from under them.
  {
    const page = makePage({ stamp: "AAA", typed: "why is this still with Alex" });
    page.sandbox.reply = { state: "idle", message: "", asks: {}, stamp: "BBB" };
    await settle();
    check("typing is never reloaded away", page.reloads.count === 0,
      "it reloaded and took their half-written question with it");
    check("it offers the reload instead", page.ids.changed.hidden === false,
      "no way back: it neither reloaded nor showed the button");
  }

  // 4. A composer open but empty still counts as theirs: reloading closes it.
  {
    const page = makePage({ stamp: "AAA", composerOpen: true });
    page.sandbox.reply = { state: "idle", message: "", asks: {}, stamp: "BBB" };
    await settle();
    check("an open composer is left alone", page.reloads.count === 0,
      "it closed a composer they had opened");
  }

  // 5. The finder open over the page is the same story.
  {
    const page = makePage({ stamp: "AAA", palOpen: true });
    page.sandbox.reply = { state: "idle", message: "", asks: {}, stamp: "BBB" };
    await settle();
    check("the finder is not reloaded away", page.reloads.count === 0,
      "it reloaded while the finder was open");
  }

  // 6. A server that never sends a stamp at all, which is an older serve.py
  //    still running behind a freshly rendered page.
  {
    const page = makePage({ stamp: "AAA" });
    page.sandbox.reply = { state: "idle", message: "", asks: {} };
    await settle();
    check("no stamp from the server is not a change", page.reloads.count === 0,
      "a server with no stamp put the page in a reload loop");
  }

  // 7. The server restarted under an unchanged board. Its key is new, so every
  //    button on this page would be refused until it reloads.
  {
    const page = makePage({ stamp: "AAA" });
    page.sandbox.reply = { state: "idle", message: "", asks: {}, stamp: "AAA", boot: "boot2" };
    await settle();
    check("a restarted server reloads a clean page", page.reloads.count === 1,
      `reloaded ${page.reloads.count} times, wanted once`);
  }

  // 8. The same server, same board: still quiet.
  {
    const page = makePage({ stamp: "AAA" });
    page.sandbox.reply = { state: "idle", message: "", asks: {}, stamp: "AAA", boot: "boot1" };
    await settle();
    check("the same server is not a restart", page.reloads.count === 0,
      "it reloaded with nothing changed");
  }

  // An automatic shell reload should not interrupt a trackpad gesture, a
  // selected quote or the first keystroke of a Japanese reply.
  for (const guard of ["scroll", "selection", "focus"]) {
    const page = makePage({});
    const {sandbox, timers, textarea, reloads} = page;
    let active = true;
    sandbox.window.deskPlace = { scrolling: () => guard === "scroll" && active };
    sandbox.window.getSelection = () => ({isCollapsed: guard !== "selection" || !active});
    if (guard === "focus") sandbox.document.activeElement = textarea;
    sandbox.reply.boot = "boot2";
    await settle();
    const held = reloads.count === 0;
    active = false;
    sandbox.document.activeElement = null;
    if (timers.length) timers.pop().fn();
    await settle();
    check("restart waits for " + guard + " before reloading once", held && reloads.count === 1);
  }

  // 9. Their question was answered and the answer touched nothing but the
  //    conversation. It goes into the card in place; a reload is what used to
  //    put them somewhere else on the board.
  {
    const page = makePage({ stamp: "AAA", running: "q1" });
    page.sandbox.reply = { state: "done", message: "", asks: {}, stamp: "BBB", board: "B1" };
    await settle();
    await settle();
    check("an answer lands without a reload", page.reloads.count === 0,
      `reloaded ${page.reloads.count} times, wanted none`);
    check("it redraws that card's thread", page.sandbox.fetched.some((u) => u.indexOf("/api/thread?ref=item%3A1") === 0),
      "never asked the server for the card's thread: " + page.sandbox.fetched.join(", "));
  }

  // Replies can arrive during a gesture while an image or a reply is in
  // progress. Live servers should send a single delta. Older servers retry
  // the thread only once the reply field is safe to update.
  for (const live of [true, false]) {
    const page = makePage({running:"q1"});
    const {sandbox, ids, timers, textarea} = page;
    const doc = sandbox.document;
    let resume, reads = 0, restores = 0;
    sandbox.window.deskPlace = {
      take(){ reads++; return "anchor"; },
      put(anchor){ if (anchor === "anchor") restores++; },
      whenStill: () => new Promise(done => { resume = done; })
    };
    const card = element({dataset:{part:"a",rev:"1"},innerHTML:"original",
      querySelectorAll:s => s === "textarea" ? [textarea] : []});
    const box = element({dataset:{ask:"item:1"},querySelector:s => s === ".ask-thread" ? card : null});
    ids["view-desk"] = element({firstElementChild:card});
    ids["view-standup"] = element();
    const all = doc.querySelectorAll;
    doc.querySelectorAll = s => s === "[data-part]" ? [card] : s === ".ask[data-ask]" ? [box] : all(s);
    sandbox.reply = {state:"idle", asks:{}, stamp:"BBB",board:"B1",live_parts:live};
    sandbox.patch = {stamp:"BBB",board:"B1",order:["a"],parts:{a:["2","answered"]}};
    const mode = live ? "live" : "legacy";
    await settle();
    check(mode + " answer waits for scroll to settle", !!resume && !reads && card.innerHTML === "original");
    doc.activeElement = textarea;
    sandbox.window.deskPlace.whenStill = () => Promise.resolve();
    if (resume) resume();
    await settle();
    check(mode + " answer preserves a newly focused empty reply", !reads && card.innerHTML === "original");
    doc.activeElement = null;
    timers.pop().fn();
    await settle();
    check(mode + " answer restores the reading line once", reads === 1 && restores === 1 &&
      card.innerHTML !== "original" && !page.reloads.count);
    const threads = sandbox.fetched.filter(url => url.startsWith("/api/thread"));
    const deltas = sandbox.fetchCalls.filter(call => call.url === "/api/changes");
    check(mode + " answer uses just one update path",
      live ? !threads.length && deltas.length === 1 : threads.length === 2 && !deltas.length);
  }

  // 10. The same answer, but it rewrote the board too (a draft, an item). That
  //     card must be redrawn from the board, so this one does reload.
  {
    const page = makePage({ stamp: "AAA", running: "q1" });
    page.sandbox.reply = { state: "done", message: "", asks: {}, stamp: "BBB", board: "B2" };
    await settle();
    await settle();
    check("an answer that moved the board reloads", page.reloads.count === 1,
      `reloaded ${page.reloads.count} times, wanted once`);
  }

  // 11. The owner ticks a step on the page. The page already shows it, so the
  //     stamp that move produced is adopted and the next poll does not reload.
  //     A reload after every press is the flash that looked like a fault.
  {
    const page = makePage({ stamp: "AAA" });
    await settle();
    const before = page.reloads.count;
    const on = new Set();
    const li = element({ classList: {
      add: (c) => on.add(c), remove: (c) => on.delete(c), contains: (c) => on.has(c),
      toggle: (c, f) => { if (f === undefined ? !on.has(c) : f) on.add(c); else on.delete(c); },
    } });
    let measurements = 0;
    Object.defineProperty(li, "offsetWidth", {get() { measurements++; return 42; }});
    const list = element({ querySelectorAll: () => [li] });
    const btn = element({ dataset: { stepJob: "59", step: "1" },
      closest: (s) => (s === "li.ds" ? li : s === "ol.steps" ? list : null) });
    page.sandbox.reply = { said: "Step 1 on 59 done", stamp: "CCC", board: "B2" };
    const ev = { target: { closest: (s) => (s === ".ds-n" ? btn : null) },
      preventDefault() {}, stopPropagation() {}, stopImmediatePropagation() {} };
    page.sandbox.document.clicks.forEach((fn) => fn(ev));
    await settle();
    check("step feedback avoids forcing synchronous layout", !measurements && on.has("pop"));
    check("a step press marks the step", on.has("done"), "the step was not struck through");
    check("a step press posts the tick", page.sandbox.fetched.some((u) => u.indexOf("/api/tick") === 0),
      "never told the server: " + page.sandbox.fetched.join(", "));
    page.sandbox.reply = { state: "idle", message: "", asks: {}, stamp: "CCC", board: "B2" };
    page.timers.splice(0).forEach((t) => t.fn());
    await settle();
    check("the page's own move does not reload it", page.reloads.count === before,
      `reloaded ${page.reloads.count - before} times, wanted none`);
  }

  // 12. Ticking the last step on a job with no unsent drafts closes the job on the
  //     server (`closed: true`), marks the card Done, and hides its row on the week strip.
  {
    const page = makePage({ stamp: "AAA" });
    await settle();
    const on = new Set();
    const li = element({ classList: {
      add: (c) => on.add(c), remove: (c) => on.delete(c), contains: (c) => on.has(c),
      toggle: (c, f) => { if (f === undefined ? !on.has(c) : f) on.add(c); else on.delete(c); },
    } });
    const list = element({ querySelectorAll: () => [li] });
    const btn = element({ dataset: { stepJob: "98", step: "1" },
      closest: (s) => (s === "li.ds" ? li : s === "ol.steps" ? list : null) });
    const badge = element({ textContent: "2", hidden: false });
    const weekRow = element({ hidden: false });
    const otherRow = element({ hidden: false });
    const weekCol = element({
      querySelector: (s) => (s === ".wd-c" ? badge : null),
      querySelectorAll: (s) => (s === "[data-week-job]" ? [weekRow, otherRow] : []),
    });
    weekRow.closest = (s) => (s === "li.wd" ? weekCol : null);
    const origQSA = page.sandbox.document.querySelectorAll;
    page.sandbox.document.querySelectorAll = (sel) => {
      if (sel === '[data-week-job="98"]') return [weekRow];
      return origQSA(sel);
    };
    page.sandbox.reply = { said: "All steps done. 98 closed", closed: true, stamp: "DDD", board: "B3" };
    const ev = { target: { closest: (s) => (s === ".ds-n" ? btn : null) },
      preventDefault() {}, stopPropagation() {}, stopImmediatePropagation() {} };
    page.sandbox.document.clicks.forEach((fn) => fn(ev));
    await settle();
    check("ticking the last step hides the job on the week strip", weekRow.hidden === true,
      "the job stayed visible on the week strip after closing");
    check("ticking the last step updates the week strip count", badge.textContent === "1",
      `badge read "${badge.textContent}", wanted "1"`);
  }

  // A post can move a job to a different day. Redraw from the saved
  // response, including the remaining draft buttons and the current week.
  for (const mode of ["ready", "editing", "focus", "scroll", "invalid", "selection"]) {
    const page = makePage({ stamp: "AAA" });
    await settle();
    const doc = page.sandbox.document;
    const swaps = [], anchors = [];
    const all = doc.querySelectorAll;
    let globalScans = 0;
    doc.querySelectorAll = s => {
      if (s === ".draft-foot" || s === "[data-ask-send]" || s === ".qa[data-live]") globalScans++;
      return all(s);
    };
    page.sandbox.window.deskPlace = {
      scrolling: () => mode === "scroll",
      take(){ anchors.push("take"); return 77; },
      put(p){ if (p === 77) anchors.push("put"); }
    };
    if (mode === "focus") doc.activeElement = page.textarea;
    if (mode === "selection") page.sandbox.window.getSelection = () => ({
      isCollapsed:false,rangeCount:1,getRangeAt:() => ({intersectsNode:el => el.id === "week"})
    });
    for (const id of ["week", "todo", "t-test"]) {
      page.ids[id] = element({
        id, dataset: { offset: "1" },
        querySelector: () => id === "t-test" && mode === "editing" ? element() : null,
        querySelectorAll: sel => id === "t-test" && sel === "textarea" ? [page.textarea] : [],
        replaceWith: (next) => swaps.push(next.id),
      });
    }
    doc.createElement = () => {
      const node = element();
      Object.defineProperty(node, "innerHTML", {
        set(value) { this.firstElementChild = element({ id: value }); },
      });
      return node;
    };
    const btn = element({ dataset: { posted: "59", draft: "2", after: "more" } });
    btn.classList.contains = (s) => s === "posted";
    page.sandbox.reply = {
      said: "Posted", stamp: "CCC", board: "B2", previous: "AAA",
      status: { state: "waiting", label: "Waiting", tone: "blue", closed: false },
      views: { id: "t-test", ticket: mode === "invalid" ? "wrong" : "t-test", todo: "todo", week: "week", mine: 0 },
    };
    const ev = { target: { closest: (s) => s === "button.posted,button.posted-more" ? btn : null },
      preventDefault() {}, stopPropagation() {}, stopImmediatePropagation() {} };
    doc.clicks.forEach((fn) => fn(ev));
    await settle();
    const sent = page.sandbox.fetchCalls.find((c) => c.url === "/api/tick");
    if (mode === "ready") check("Posted it sends the displayed week and board revision",
      sent && JSON.parse(sent.opts.body).week === 1 && JSON.parse(sent.opts.body).board === "B1",
      "lost the selected week or draft revision");
    const expected = mode === "ready" ? "week,todo,t-test" :
      mode === "editing" || mode === "focus" ? "week" : "";
    check("post refreshes only safe views during " + mode, swaps.join(",") === expected, swaps.join(","));
    check("post batches layout and limits scans during " + mode,
      anchors.join(",") === (expected ? "take,put" : "") && !globalScans, anchors.join(","));
    if (mode === "invalid") {
      page.sandbox.reply = {state:"idle",asks:{},stamp:"CCC",board:"B2",live_parts:true};
      page.ids["view-desk"] = element();
      page.ids["view-standup"] = element();
      page.sandbox.patch = {stamp:"CCC",board:"B2",order:[],parts:{}};
      page.timers.find(t => t.ms === 6000).fn();
      page.timers.pop().fn();
      await settle();
      check("skipped move catches up after Undo closes", !page.reloads.count &&
        page.sandbox.fetchCalls.filter(c => c.url === "/api/changes").length === 1);
    }
  }

  // A sign-in walk is progress, not a fault: the run buttons wait for it, the
  // Log in button says it is working, and the page keeps watching for its end.
  {
    const page = makePage({ stamp: "AAA" });
    page.sandbox.reply = { state: "signing_in", message: "Approve the Slack connection",
      url: "https://example.test/oauth", asks: {}, stamp: "AAA" };
    await settle();
    const note = page.ids["refresh-note"];
    check("a sign-in reads as progress", note.className.indexOf("run") > -1,
      `note class was "${note.className}"`);
    check("a sign-in keeps its link on screen", page.ids["login-link"].hidden === false,
      "the browser approval link was hidden");
    check("a sign-in keeps watching", page.timers.length > 0,
      "no follow-up poll, so the end of the sign-in would never arrive");
  }

  // 13. A quiet background scout check never disables buttons and never reloads.
  {
    const page = makePage({ stamp: "AAA" });
    page.sandbox.reply = {
      state: "idle", message: "Last refreshed 15:34", asks: {}, stamp: "AAA",
      scout: { state: "running", said: "Checking Asana and Slack…" }, auto_mins: 15,
    };
    await settle();
    check("a running scout does not reload", page.reloads.count === 0,
      `reloaded ${page.reloads.count} times`);
    check("a running scout shows the check chip",
      page.ids["refresh-note"].className.indexOf("run") > -1,
      `note class was "${page.ids["refresh-note"].className}"`);
    page.sandbox.reply = {
      state: "idle", message: "Up to date · checked 17:20", asks: {}, stamp: "AAA",
      scout: { state: "done", said: "Up to date" }, auto_mins: 15,
    };
    page.timers.splice(0).forEach((t) => t.fn());
    await settle();
    check("a quiet scout finish never reloads", page.reloads.count === 0,
      `reloaded ${page.reloads.count} times`);
    check("a quiet scout updates the header timestamp",
      page.ids["refresh-note"].textContent === "Up to date · checked 17:20",
      `header read "${page.ids["refresh-note"].textContent}"`);
  }

  // 14. Copying a draft and returning to the window triggers POST /api/scout,
  //     unless the owner already pressed Posted it on the page.
  {
    let fakeNow = 1000000;
    const page = makePage({ stamp: "AAA" });
    page.sandbox.Date = { now: () => fakeNow };
    await settle();
    const copyBtn = element({ closest: (s) => (s === ".act-draft" ? element() : null) });
    const copyEv = {
      target: {
        closest: (s) => (s.indexOf(".copy") > -1 ? copyBtn : null),
      },
      preventDefault() {}, stopPropagation() {}, stopImmediatePropagation() {},
    };
    page.sandbox.document.clicks.forEach((fn) => fn(copyEv));
    fakeNow += 25000;
    page.sandbox.window.focusListeners.forEach((fn) => fn());
    page.timers.splice(0).forEach((t) => t.fn());
    await settle();
    check("returning after copying a draft triggers /api/scout",
      page.sandbox.fetched.some((u) => u.indexOf("/api/scout") === 0),
      "fetched: " + page.sandbox.fetched.join(", "));
  }

  // 15. A background delta refresh finishing while the owner is typing never reloads.
  {
    const page = makePage({ stamp: "AAA", typed: "let me rewrite this first" });
    page.sandbox.reply = { state: "done", message: "Updated", asks: {}, stamp: "EEE", board: "B4" };
    await settle();
    check("a background delta refresh never reloads over typing", page.reloads.count === 0,
      `reloaded ${page.reloads.count} times`);
    check("a background delta refresh offers the reload button", page.ids.changed.hidden === false,
      "changed button stayed hidden");
  }

  // 16. Opening the Sync & Activity popover holds auto-reload back until closed,
  //     and pressing Check now triggers /api/scout?force=1.
  {
    const page = makePage({ stamp: "AAA", syncOpen: true });
    page.sandbox.reply = { state: "idle", message: "Updated", asks: {}, stamp: "FFF", board: "B5" };
    await settle();
    check("an open sync popover is not reloaded away", page.reloads.count === 0,
      `reloaded ${page.reloads.count} times while reading recent updates`);
    page.ids["scout-now"].listeners.click();
    await settle();
    check("Check now posts /api/scout?force=1",
      page.sandbox.fetched.some((u) => u.indexOf("/api/scout?force=1") === 0),
      "fetched: " + page.sandbox.fetched.join(", "));
  }

  // 17. A 10h+ stale board shows an amber warning dot (never green "Up to date")
  //     and automatically triggers /api/scout on first weekday morning open.
  {
    function FakeDate() {
      return { getDay: () => 4, getHours: () => 9 }; // Thursday 09:00
    }
    FakeDate.now = () => 1794442000000;
    const page = makePage({ stamp: "AAA" });
    page.sandbox.Date = FakeDate;
    page.sandbox.reply = {
      state: "idle",
      message: "Stale · checked 11 Nov 19:23",
      sync_tone: "warn",
      auto_mins: 15,
      checked_epoch: 1794392580,
      asks: {},
      stamp: "AAA",
    };
    await settle();
    check("a stale board wears an amber warning dot",
      page.ids["sync-dot"].className.indexOf("warn") > -1,
      `dot class was "${page.ids["sync-dot"].className}"`);
    check("opening a stale board on a weekday morning triggers /api/scout automatically",
      page.sandbox.fetched.some((u) => u.indexOf("/api/scout") === 0),
      "fetched: " + page.sandbox.fetched.join(", "));
  }

  // 16. An open inline Quick Revise tray (.qe-slot) holds back background reloads
  //     just like a composer, so a draft tweak is never wiped out mid-edit.
  {
    const page = makePage({ stamp: "AAA", qeOpen: true });
    page.sandbox.reply = { state: "idle", message: "", asks: {}, stamp: "BBB" };
    await settle();
    check("an open Quick Revise tray is not reloaded away", page.reloads.count === 0,
      `reloaded ${page.reloads.count} times while Quick Revise was open`);
  }

  // 18. An open Refresh Targets dialog holds back background reloads too.
  {
    const page = makePage({ stamp: "AAA", targetsOpen: true });
    page.sandbox.reply = { state: "idle", message: "", asks: {}, stamp: "BBB" };
    await settle();
    check("an open Targets inspector dialog is not reloaded away", page.reloads.count === 0,
      `reloaded ${page.reloads.count} times while Targets dialog was open`);
  }

  // 19. A rejected /api/prep click (HTTP 409) resets the button label immediately
  //     instead of leaving Update prep stuck on "Writing", and a background delta
  //     keeps Update prep clickable so the user can preempt it.
  {
    const page = makePage({ stamp: "AAA" });
    page.sandbox.reply = { state: "running", job: "delta", background: true, message: "Updating", asks: {}, stamp: "AAA" };
    await settle();
    const prepBtn = page.sandbox.runners[1];
    check("background delta keeps Update prep enabled", !prepBtn.disabled && prepBtn.textContent === "Update prep",
      `disabled=${prepBtn.disabled}, text=${prepBtn.textContent}`);

    page.sandbox.postStatus = 409;
    page.sandbox.postReply = { state: "running", message: "a refresh or prep is already running" };
    prepBtn.listeners.click();
    await settle();
    check("HTTP 409 on Update prep restores button label instead of staying on Writing",
      !prepBtn.disabled && prepBtn.textContent === "Update prep",
      `disabled=${prepBtn.disabled}, text=${prepBtn.textContent}`);

    // 20. API POST calls authenticate with X-Desk-Key header, never ?k= in URL.
    const postCalls = page.sandbox.fetchCalls.filter((c) => (c.opts.method || "GET") === "POST");
    check("desk.js POST calls send X-Desk-Key header",
      postCalls.length > 0 && postCalls.every((c) => c.opts.headers && c.opts.headers["X-Desk-Key"] === "test-key-not-a-real-one"),
      JSON.stringify(postCalls));
    check("desk.js API URLs do not leak key in query string",
      page.sandbox.fetchCalls.every((c) => !/[?&]k=/.test(c.url)),
      page.sandbox.fetched.join(", "));
  }

  // The activity panel can remain open throughout a delta.
  {
    const page = makePage({ syncOpen: true });
    page.sandbox.reply = {...page.sandbox.reply, state:"running", checked_epoch:1};
    await settle();
    const reply = page.sandbox.reply = {...page.sandbox.reply, state:"done", checked_epoch:2};
    reply.runs = [
      {kind:"Delta", when:"11:00", took:81, calls:7, lead:'{"board":{"checked":', bullets:["A new <note>"]},
      {kind:"Refresh", when:"09:00", took:9, calls:2, lead:"Reviewed all jobs"}
    ];
    page.timers.pop().fn();
    await settle();
    const html = page.ids["sp-runs"].innerHTML || "";
    check("open activity updates on completion and hides patch JSON", html.includes("Reviewed all jobs") &&
      html.includes("A new &lt;note&gt;") && !html.includes("checked"), html);
    page.timers.pop().fn();
    await settle();
    check("idle heartbeats leave the activity list alone",
      page.sandbox.fetched.filter(url=>url==="/api/activity").length === 1, page.sandbox.fetched.join(", "));
  }

  // Settings shares the desk heartbeat. A retest leaves the last row in place.
  {
    const page = makePage({ stamp: "AAA", withCheck: true });
    const rows = [{ name: "Slack", ok: true, said: "Connected." },
      { name: "Google", ok: false, target: "google",
      action: "Reconnect", said: "Approval required." }];
    const list = page.checkEls[".chk-rows"];
    let writes = 0, html = "";
    Object.defineProperty(list, "innerHTML", {
      get() { return html; }, set(value) { writes++; html = value; },
    });
    page.sandbox.reply = {
      state: "done", message: "Updated", asks: {}, stamp: "AAA",
      health: { state: "done", rows, note: "Check Google." },
    };
    await settle();
    check("Settings exposes Google reconnect after a completed run",
      html.includes('data-connect="google"') && html.includes("Reconnect"), html);
    check("Settings puts repairs before connected services", html.indexOf("Google") < html.indexOf("Slack"), html);
    const beforeCheck = page.intervals.size;
    const btn = page.checkEls["[data-check]"];
    btn.closest = (sel) => (sel === "[data-check]" ? btn : null);
    page.sandbox.document.clicks.forEach((fn) => fn({ target: btn }));
    await settle();
    check("Test connections uses one heartbeat", page.intervals.size === beforeCheck &&
      page.sandbox.fetched.includes("/api/check"), "extra interval or missing check");
    page.sandbox.reply.health.state = "running";
    page.timers.splice(0).forEach((t) => t.fn());
    await settle();
    check("a retest keeps the original row", writes === 1 && btn.disabled, String(writes));
    const google = element({dataset: {connect: "google"}});
    google.closest = (sel) => sel === "[data-connect]" ? google : null;
    page.sandbox.document.clicks.forEach((fn) => fn({target: google}));
    await settle();
    const req = page.sandbox.fetchCalls.find((r) => r.url === "/api/login?target=google");
    check("Reconnect targets only Google with the desk key",
      req && req.opts.method === "POST" && !!req.opts.headers["X-Desk-Key"], JSON.stringify(req));
    page.sandbox.reply.health = {state: "done", rows: [{name: "Google", ok: true, said: "Connected."}]};
    page.timers.splice(0).forEach((t) => t.fn());
    await settle();
    check("verified repair clears action without reloading", !btn.disabled && writes === 2 &&
      html.includes("Connected.") && !html.includes("data-connect") && !page.reloads.count, html);
  }

  // 22. base.js: X-Desk-Key header on /api/prefs, debounced scroll persistence,
  //     and capturing image error fallback replacing inline onerror.
  {
    const baseSrc = fs
      .readFileSync(path.join(ROOT, "core", "static", "base.js"), "utf8")
      .replace("__DESK_KEY__", "base-test-key");
    const docListeners = {};
    const winEv = {};
    const sessStore = {};
    const localStore = {};
    const baseFetchCalls = [];
    const baseTimers = new Map();
    let baseTimerId = 1;
    const baseSandbox = {
      window: {
        deskPrefs: {},
        scrollY: 120,
        innerHeight: 800,
        addEventListener(type, fn) { (winEv[type] = winEv[type] || []).push(fn); },
        scrollTo() {},
      },
      document: {
        body: element({ dataset: { meeting: "", meetingLabel: "standup", defaultView: "desk" } }),
        documentElement: { setAttribute() {}, dataset: {}, style: {} },
        getElementById: () => null,
        querySelector: () => null,
        querySelectorAll: () => [],
        addEventListener(type, fn, capture) {
          (docListeners[type] = docListeners[type] || []).push({ fn, capture: !!capture });
        },
        createElement: () => element(),
      },
      location: { protocol: "http:", hash: "", pathname: "/", search: "" },
      history: { replaceState() {} },
      sessionStorage: {
        getItem: (k) => (Object.hasOwn(sessStore, k) ? sessStore[k] : null),
        setItem: (k, v) => { sessStore[k] = String(v); },
        removeItem: (k) => { delete sessStore[k]; },
      },
      localStorage: {
        length: 0,
        key: () => null,
        getItem: (k) => (Object.hasOwn(localStore, k) ? localStore[k] : null),
        setItem: (k, v) => { localStore[k] = String(v); },
        removeItem: (k) => { delete localStore[k]; },
      },
      fetch: (url, init) => {
        baseFetchCalls.push({ url, opts: init || {} });
        return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve("") });
      },
      setTimeout: (fn, ms) => {
        const id = baseTimerId++;
        baseTimers.set(id, { fn, ms });
        return id;
      },
      clearTimeout: (id) => { baseTimers.delete(id); },
      setInterval: () => 0,
      clearInterval: () => {},
      console, JSON, Math, Date, Object, encodeURIComponent,
    };
    vm.runInNewContext(baseSrc, baseSandbox, { filename: "core/static/base.js" });

    let scrolls = 0, reads = 0, scans = 0;
    const anchor = element({id:"speaking-1",offsetParent:{},
      getBoundingClientRect(){reads++;return {top:60};}});
    const bw = baseSandbox.window, bd = baseSandbox.document;
    bw.scrollTo = () => {scrolls++;};
    bd.elementFromPoint = () => ({closest: sel => sel.includes(".st-tk") ? anchor : null});
    bd.getElementById = id => id === anchor.id ? anchor : null;
    bd.querySelectorAll = () => {scans++;return [];};
    const pos = bw.deskPlace.take();
    bw.deskPlace.put(pos);
    bw.deskPlace.put({key:"", y:bw.scrollY});
    check("speaking view anchors without a full document scan", pos.key === "#speaking-1" && !scans && reads === 2);
    check("an unchanged position never cancels momentum", !scrolls);
    anchor.getBoundingClientRect = () => ({top:90});
    bw.deskPlace.put(pos);
    check("a card that moved above the reader restores the reading line", scrolls === 1);

    // Prefs POST uses X-Desk-Key header and no ?k= query string.
    baseSandbox.window.deskPref.set("desk-theme", "dark");
    const prefTimer = [...baseTimers.values()].find((t) => t.ms === 400);
    if (prefTimer) prefTimer.fn();
    await settle();
    check("base.js /api/prefs sends X-Desk-Key header without ?k=",
      baseFetchCalls.length === 1
        && baseFetchCalls[0].url === "/api/prefs"
        && baseFetchCalls[0].opts.headers["X-Desk-Key"] === "base-test-key",
      JSON.stringify(baseFetchCalls));

    const send = baseSandbox.fetch;
    baseSandbox.fetch = () => Promise.resolve({ok: false, status: 503});
    baseSandbox.window.deskPref.set("desk-auto", "off");
    prefTimer.fn();
    await settle();
    const retry = [...baseTimers.values()].find((t) => t.ms === 1000);
    baseSandbox.window.deskPref.set("desk-auto", "30");
    baseSandbox.fetch = send;
    if (retry) retry.fn();
    await settle();
    check("settings retry preserves the most recent change", !!retry &&
      JSON.parse(baseFetchCalls[baseFetchCalls.length - 1].opts.body)["desk-auto"] === "30", "lost a setting");

    // Scroll persistence is debounced (200ms), not immediate.
    delete sessStore["desk-place"];
    (winEv.scroll || []).forEach((fn) => fn());
    const scrollTimers = [...baseTimers.values()].filter((t) => t.ms === 200);
    check("base.js scroll persistence is debounced at 200ms",
      !sessStore["desk-place"] && scrollTimers.length === 1,
      `stored=${!!sessStore["desk-place"]}, timers=${scrollTimers.length}`);
    scrollTimers[0].fn();
    check("base.js debounced scroll writes desk-place when timer fires",
      !!sessStore["desk-place"], "desk-place not written");

    // beforeunload captures immediately even with pending scroll timer.
    delete sessStore["desk-place"];
    (winEv.scroll || []).forEach((fn) => fn());
    (winEv.beforeunload || []).forEach((fn) => fn());
    check("base.js beforeunload captures desk-place immediately",
      !!sessStore["desk-place"], "desk-place not written on beforeunload");

    // Capturing error listener handles data-err-remove and safe data-fb only.
    const errListeners = (docListeners.error || []).filter((l) => l.capture);
    check("base.js registers capturing document error listener", errListeners.length > 0, "no capturing error listener");
    let removed = false;
    const remImg = { tagName: "IMG", dataset: { errRemove: "1" }, parentNode: {}, remove() { removed = true; } };
    errListeners.forEach((l) => l.fn({ target: remImg }));
    check("capturing error handler removes data-err-remove image", removed, "image not removed");

    const linkEl = { href: "/doc/a.png" };
    const fbImg = {
      tagName: "IMG",
      src: "/doc/a.png",
      dataset: { fb: "../docs/a.png" },
      getAttribute: () => "/doc/a.png",
      closest: () => linkEl,
    };
    errListeners.forEach((l) => l.fn({ target: fbImg }));
    check("capturing error handler applies safe data-fb and updates parent anchor",
      fbImg.src === "../docs/a.png" && linkEl.href === "../docs/a.png" && fbImg.dataset.fbApplied === "1",
      `src=${fbImg.src}, href=${linkEl.href}`);

    const badImg = {
      tagName: "IMG",
      src: "/doc/b.png",
      dataset: { fb: "javascript:alert(1)" },
      getAttribute: () => "/doc/b.png",
      closest: () => ({ href: "/doc/b.png" }),
    };
    errListeners.forEach((l) => l.fn({ target: badImg }));
    check("capturing error handler rejects javascript: data-fb",
      badImg.src === "/doc/b.png", `src changed to ${badImg.src}`);
  }

  const bad = results.filter((r) => !r.pass);
  for (const r of results) {
    console.log(`  ${r.pass ? "ok  " : "FAIL"}  ${r.name}${r.pass ? "" : "\n          " + r.detail}`);
  }
  if (bad.length) {
    console.log(`\n${bad.length} of ${results.length} failed.`);
    process.exit(1);
  }
  console.log(`\nAll ${results.length} hold.`);
}

module.exports = { makePage, element, settle };
if (require.main === module) {
  run().catch((e) => { console.error(e); process.exit(1); });
}
