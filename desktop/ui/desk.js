"use strict";
const invoke = window.__TAURI__.core.invoke;
const get = (id) => document.getElementById(id);
const search = get('search');
const theme = get('theme');
const system = matchMedia('(prefers-color-scheme: dark)');
const list = get('list');
const tabs = [...document.querySelectorAll('nav button')];
const jobs = new Map();
const nodes = new Map();
const labels = { todo: 'To do', hold: 'On hold', waiting: 'Waiting', done: 'Done', sent: 'Sent', dropped: 'Dropped' };
let tab = 'open', revision = 0, selected, ticket = 0, polling = false;
let scrollTimer = 0, pollTimer = 0, scrolling = false, deferred = false;
function appearance() {
    document.documentElement.dataset.theme = theme.value === 'system' ? (system.matches ? 'dark' : 'light') : theme.value;
}
theme.value = (localStorage.getItem('theme') || 'system').toLowerCase();
if (theme.selectedIndex < 0)
    theme.value = 'system';
theme.onchange = () => { localStorage.setItem('theme', theme.value); appearance(); };
system.onchange = appearance;
appearance();
function text(tag, value) {
    const n = document.createElement(tag);
    n.textContent = value;
    return n;
}
function notice(message) {
    if (get('notice').textContent !== message)
        get('notice').textContent = message;
    get('notice').hidden = !message;
}
const label = (j) => ['#' + j.id, j.ticket, labels[j.state]].filter(Boolean).join(' · ');
async function inspect(id) {
    const request = ++ticket;
    const job = id === undefined ? undefined : jobs.get(id);
    const detail = get('detail');
    detail.replaceChildren();
    get('hint').hidden = false;
    get('hint').textContent = job ? 'Reading drafts…' : 'No matching jobs. Try another filter.';
    if (!job)
        return;
    detail.append(text('small', label(job)), text('h2', job.title), text('p', job.summary));
    if (!job.drafts) {
        get('hint').hidden = true;
        return;
    }
    try {
        const drafts = await invoke('drafts', { id, revision });
        if (request !== ticket)
            return;
        get('hint').hidden = true;
        detail.append(text('h3', drafts.length === 1 ? 'Draft' : 'Drafts · ' + drafts.length));
        for (const draft of drafts) {
            const section = document.createElement('section');
            section.className = 'draft';
            section.append(text('small', [draft.posted ? 'Posted' : 'For review', draft.target].filter(Boolean).join(' · ')));
            for (const body of [draft.japanese, draft.english])
                if (body)
                    section.append(text('p', body));
            if (!draft.japanese && !draft.english)
                section.append(text('p', 'Open the full desk for the original format.'));
            detail.append(section);
        }
    }
    catch {
        if (request === ticket)
            get('hint').textContent = 'Drafts unavailable. Select the job again after the next check.';
    }
}
function show(id) {
    if (selected !== undefined)
        nodes.get(selected)?.setAttribute('aria-pressed', 'false');
    selected = id;
    if (id !== undefined)
        nodes.get(id)?.setAttribute('aria-pressed', 'true');
    void inspect(id);
}
function render() {
    if (scrolling || window.getSelection()?.isCollapsed === false) {
        deferred = true;
        return;
    }
    deferred = false;
    const query = search.value.trim().toLowerCase();
    const visible = [...jobs.values()].filter(j => {
        const open = ['todo', 'waiting', 'hold'].includes(j.state);
        return (tab === 'open' ? open : tab === 'closed' ? !open : j.state === tab)
            && (!query || [j.title, j.summary, j.ticket, '#' + j.id].join(' ').toLowerCase().includes(query));
    }).sort((a, b) => b.id - a.id);
    const ids = new Set(visible.map(j => j.id));
    const anchor = [...nodes].find(([id, n]) => ids.has(id) && n.getBoundingClientRect().bottom > 0)?.[1];
    const top = anchor?.getBoundingClientRect().top;
    for (const [id, node] of nodes)
        if (!ids.has(id)) {
            node.remove();
            nodes.delete(id);
        }
    visible.forEach((job, index) => {
        let node = nodes.get(job.id);
        if (!node) {
            node = document.createElement('button');
            node.onclick = () => show(job.id);
            nodes.set(job.id, node);
        }
        const title = label(job);
        if (node.children[0]?.textContent !== title || node.children[1]?.textContent !== job.title) {
            node.replaceChildren(text('small', title), text('strong', job.title));
        }
        if (list.children[index] !== node)
            list.insertBefore(node, list.children[index] || null);
    });
    if (anchor && top !== undefined && window.scrollY > 0) {
        const shift = anchor.getBoundingClientRect().top - top;
        if (shift)
            window.scrollBy(0, shift);
    }
    if (selected === undefined || !ids.has(selected))
        show(visible[0]?.id);
    else if (detailDirty)
        show(selected);
    detailDirty = false;
}
let detailDirty = false;
for (const button of tabs)
    button.onclick = () => {
        tab = button.dataset.tab;
        for (const other of tabs)
            other.setAttribute('aria-pressed', String(other === button));
        render();
    };
search.oninput = render;
function settle() {
    scrolling = false;
    if (deferred)
        render();
}
document.addEventListener('scroll', () => {
    scrolling = true;
    clearTimeout(scrollTimer);
    scrollTimer = window.setTimeout(settle, 170);
}, { capture: true, passive: true });
document.addEventListener('selectionchange', () => { if (deferred && !scrolling)
    render(); });
async function poll() {
    if (polling)
        return;
    polling = true;
    clearTimeout(pollTimer);
    try {
        const [sample, d] = await invoke('changes', { after: revision });
        notice('');
        if (d.revision === revision)
            return;
        get('source').textContent = sample ? 'Sample · Read only' : 'Local file · Read only';
        const checked = new Date(d.checked);
        const when = Number.isNaN(checked.valueOf()) ? 'Unknown check time' :
            'Last checked ' + checked.toLocaleString([], { year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
        get('freshness').textContent = when + ' · Provider sync off';
        revision = d.revision;
        if (d.reset)
            jobs.clear();
        for (const id of d.removed)
            jobs.delete(id);
        for (const item of d.cards)
            jobs.set(item.id, item);
        detailDirty ||= d.reset || d.cards.some(j => j.id === selected);
        if (d.reset || d.removed.length || d.cards.length)
            render();
    }
    catch {
        notice('Cannot verify this board. Showing the last available version while DANDORI retries.');
    }
    finally {
        polling = false;
        pollTimer = window.setTimeout(poll, document.hidden ? 30000 : 2500);
    }
}
document.addEventListener('visibilitychange', () => { if (!document.hidden)
    void poll(); });
void poll();
