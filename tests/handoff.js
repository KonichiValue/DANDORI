// Exercise the real desk.js handlers without opening an app or using the clipboard.
// Run with node tests/handoff.js or ./core/check.py.
"use strict";

const assert = require("assert").strict;
const { makePage, element, settle } = require("./reload");
const brief = '</textarea><img src=x onerror="boom()"> private notes';
const portable = { opened: false, portable: true, brief };
const targets = ["chatgpt", "codex", "copy-brief"];
let trials = 0;

async function handoff(target, { mode = "default", clipboard = true, legacy = false,
                                 altKey = false, reply = portable, ok = true } = {}) {
  const { sandbox, ids, checkEls } = makePage({ withCheck: true });
  const writes = [], opens = [], requests = [];
  checkEls["[data-sync-upgrade]"] = element();
  if (!legacy) Object.assign(sandbox.reply, {ai_targets: targets, service_api: 4});
  await settle();
  assert.equal(checkEls["[data-sync-upgrade]"].hidden, !legacy);
  sandbox.window.deskPref = { get: () => target };
  sandbox.window.open = (...args) => opens.push(args);
  for (const name of ["brief", "status", "title", "info", "link", "cancel", "open", "copy", "preview"]) {
    ids["handoff-" + name] = element();
  }
  const dlg = ids["handoff-preview"], field = ids["handoff-brief"];
  dlg.showModal = () => { dlg.open = true; };
  dlg.close = () => { dlg.open = false; dlg.onclose(); };
  field.select = () => { field.selected = true; };
  sandbox.navigator.clipboard = {
    async writeText(text) {
      writes.push(text);
      if (!clipboard) throw new Error("Clipboard unavailable");
    },
  };
  sandbox.fetch = async (url, init) => {
    requests.push({ url, init });
    return { ok, json: async () => reply };
  };

  const ref = mode === "script" ? "ticket:REF" : "item:5";
  const draft = mode === "default" ? 2 : 0;
  const button = element({ dataset: { ctxRef: ref, ctxMode: mode, ctxDraft: String(draft) } });
  const click = { altKey, target: element({ closest: s => s.startsWith("[data-ctx-ref]") ? button : null }) };
  // Two presses before the response must produce at most one request.
  for (let i = 0; i < 2; i++) sandbox.document.clicks.forEach(fn => fn(click));
  await settle();
  trials++;
  const gated = legacy && targets.includes(target) && !altKey;
  assert.equal(requests.length, gated ? 0 : 1);
  if (!gated) {
    const { url, init } = requests[0];
    assert.equal(init.headers["X-Desk-Key"], "test-key-not-a-real-one");
    if (altKey) {
      assert.equal(url, "/api/context?ref=" + encodeURIComponent(ref) + (draft ? "&draft=" + draft : ""));
    } else {
      assert.equal(url, "/api/open-ai");
      assert.equal(init.method, "POST");
      assert.deepEqual(JSON.parse(init.body), {
        ref, mode, target, draft, question: "", follow_up: "", images: [],
      });
    }
  }
  assert.deepEqual(opens, []);
  return { ids, dlg, field, writes, opens, button };
}

async function keyboardMenu() {
  const { sandbox: { document, window } } = makePage({});
  await settle();
  window.innerWidth = 320;
  window.innerHeight = 240;
  let focused;
  const choices = [0, 1, 2].map(i => element({ focus() { focused = i; } }));
  const menu = element({
    style: {}, offsetWidth: 304, offsetHeight: 224,
    querySelector: () => choices[1], querySelectorAll: () => choices,
  });
  document.createElement = () => menu;
  const split = element({
    querySelector: () => element({ dataset: { ctxRef: "item:5" } }),
    getBoundingClientRect: () => ({ top: 90, bottom: 130, right: 300 }),
  });
  const picker = element({
    closest: sel => sel === ".ai-split" ? split : null,
    focus() { focused = "picker"; },
    setAttribute(name, value) { this[name] = value; },
  });
  const click = { target: element({ closest: sel => sel === ".ai-pick" ? picker : null }),
    preventDefault() {}, stopPropagation() {} };
  document.clicks.forEach(fn => fn(click));
  assert.equal(picker["aria-expanded"], "true");
  assert.equal(focused, 1);
  assert.equal(menu.style.top, "8px");
  assert.equal(menu.style.left, "8px");
  for (const [key, expected] of [["End", 2], ["ArrowDown", 0], ["ArrowUp", 2],
                                  ["Home", 0], ["s", 0], ["Escape", "picker"]]) {
    let stopped = false;
    menu.listeners.keydown({ target: choices[focused], key, preventDefault() {},
      stopPropagation() { stopped = true; } });
    assert(stopped, "Desk shortcuts must stay inactive while the menu is open");
    assert.equal(focused, expected);
  }
  assert.equal(picker["aria-expanded"], "false");
  trials++;
}

async function run() {
  await keyboardMenu();
  for (const target of targets) {
    const old = await handoff(target, { legacy: true });
    assert.deepEqual(old.writes, []);
    assert(!old.dlg.open);
    for (const mode of ["default", "script", "work", "catchup"]) {
      for (const clipboard of [true, false]) {
        const native = target === "codex";
        const web = target === "chatgpt";
        const reply = native ? { opened: false, fallback_copy: brief } : portable;
        const { dlg, ids, field, writes, opens } = await handoff(target, { mode, clipboard, reply });
        if (native) {
          assert.deepEqual(writes, [brief]);
          assert.equal(dlg.open, !clipboard);
          if (!clipboard) assert(field.selected && field.value === brief);
          continue;
        }
        assert(dlg.open);
        assert.equal(field.value, brief);
        assert.deepEqual(writes, []);
        assert.equal(ids["handoff-open"].hidden, !web);
        let stopped = false;
        dlg.onkeydown({ stopPropagation() { stopped = true; } });
        assert(stopped, "Typing in the preview must not trigger desk shortcuts");
        field.value = "edited locally";
        const choice = ids[web ? "handoff-open" : "handoff-copy"];
        choice.onclick();
        choice.onclick();
        await settle();
        assert.deepEqual(writes, ["edited locally"]);
        if (!clipboard) {
          assert(field.selected);
          assert.equal(ids["handoff-link"].hidden, !web);
        }
        assert.deepEqual(opens, clipboard && web ? [["https://chatgpt.com/", "_blank", "noopener,noreferrer"]] : []);
        ids["handoff-cancel"].onclick();
        assert(!dlg.open);
        assert.equal(field.value, "");
      }
    }
  }
  const cancelled = await handoff("chatgpt");
  cancelled.ids["handoff-cancel"].onclick();
  assert.deepEqual(cancelled.writes, []);
  assert.deepEqual(cancelled.opens, []);
  const copyOnly = await handoff("chatgpt");
  copyOnly.ids["handoff-copy"].onclick();
  await settle();
  assert.deepEqual(copyOnly.writes, [brief]);
  assert.deepEqual(copyOnly.opens, []);
  for (const reply of [{ opened: true, fallback_copy: brief }, {}, { ...portable, brief: "" }]) {
    const invalid = await handoff("chatgpt", { reply });
    assert.deepEqual(invalid.writes, []);
    assert(!invalid.dlg.open);
  }
  for (const target of ["cursor", "claude-code", "claude-desktop"]) {
    const existing = await handoff(target, { legacy: true, reply: { opened: true } });
    assert.deepEqual(existing.writes, []);
    assert(!existing.dlg.open);
  }
  for (const clipboard of [true, false]) {
    const context = await handoff("chatgpt", { legacy: true, altKey: true, clipboard, reply: { markdown: brief } });
    assert.deepEqual(context.writes, [brief]);
    assert.equal(context.dlg.open, !clipboard);
    if (!clipboard) assert(context.field.selected && context.field.value === brief);
  }
  const denied = await handoff("chatgpt", { altKey: true, ok: false, reply: { error: "bad key" } });
  assert.deepEqual(denied.writes, []);
  assert(!denied.dlg.open);
  console.log("All " + trials + " handoff cases passed.");
}

run().catch(err => { console.error("FAIL", err); process.exitCode = 1; });
