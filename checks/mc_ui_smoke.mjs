import assert from 'node:assert/strict';
import { activate, CommandHistory, classifyLogLine } from '../web/index.js';

class MockElement {
  constructor(tagName) {
    this.tagName = tagName.toUpperCase();
    this.className = '';
    this.textContent = '';
    this.innerHTML = '';
    this.children = [];
    this.parentNode = null;
    this.dataset = {};
    this.attributes = {};
    this.hidden = false;
    this.disabled = false;
    this.value = '';
    this.checked = false;
    this.type = '';
    this.name = '';
    this.placeholder = '';
    this.autocomplete = '';
    this.title = '';
    this.tabIndex = 0;
    this.scrollTop = 0;
    this.scrollHeight = 100;
    this.clientHeight = 100;
    this.open = false;
    this._listeners = new Map();
  }

  get firstChild() {
    return this.children[0] || null;
  }

  append(...nodes) {
    for (const node of nodes) {
      if (node instanceof MockFragment) {
        for (const child of node.children) {
          child.parentNode = this;
          this.children.push(child);
        }
        node.children = [];
      } else if (node instanceof MockElement) {
        node.parentNode = this;
        this.children.push(node);
      } else if (typeof node === 'string') {
        this.textContent += node;
      }
    }
  }

  replaceChildren(...nodes) {
    for (const c of this.children) c.parentNode = null;
    this.children = [];
    this.append(...nodes);
  }

  remove() {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    if (idx >= 0) this.parentNode.children.splice(idx, 1);
    this.parentNode = null;
  }

  setAttribute(k, v) {
    this.attributes[k] = String(v);
  }

  getAttribute(k) {
    return this.attributes[k] ?? null;
  }

  addEventListener(type, fn) {
    if (!this._listeners.has(type)) this._listeners.set(type, []);
    this._listeners.get(type).push(fn);
  }

  removeEventListener(type, fn) {
    const list = this._listeners.get(type);
    if (!list) return;
    const idx = list.indexOf(fn);
    if (idx >= 0) list.splice(idx, 1);
  }

  close() {
    this.open = false;
    for (const fn of this._listeners.get('close') || []) fn();
  }

  findAll(predicate, out = []) {
    if (predicate(this)) out.push(this);
    for (const child of this.children) {
      if (child instanceof MockElement) child.findAll(predicate, out);
    }
    return out;
  }

  find(predicate) {
    return this.findAll(predicate)[0] || null;
  }
}

class MockFragment {
  constructor() {
    this.children = [];
  }
  append(...nodes) {
    for (const n of nodes) this.children.push(n);
  }
}

globalThis.document = {
  createElement: tag => new MockElement(tag),
  createDocumentFragment: () => new MockFragment(),
  createTextNode: text => String(text),
};

// 1. Unit-test CommandHistory & log classifier
const hist = new CommandHistory(50);
hist.push('list');
hist.push('say hi');
hist.push('say hi'); // consecutive duplicate collapsed
assert.deepEqual(hist.items, ['list', 'say hi']);
assert.equal(hist.previous('draft'), 'say hi');
assert.equal(hist.previous('say hi'), 'list');
assert.equal(hist.previous('list'), 'list');
assert.equal(hist.next('list'), 'say hi');
assert.equal(hist.next('say hi'), 'draft');
assert.equal(classifyLogLine('[12:00:00 ERROR]: Boom'), 'error');
assert.equal(classifyLogLine('[12:00:00 WARN]: Slow tick'), 'warn');
assert.equal(classifyLogLine('[12:00:00 INFO]: Done'), '');
console.log('PASS: CommandHistory & log classifier');

// 2. Test activate(api) registrations
const styles = [];
const panes = new Map();
const presets = new Map();
const openedPanes = [];

const api = {
  style(file = 'style.css') {
    styles.push(file);
  },
  icon(name) {
    return `<svg data-icon="${name}"></svg>`;
  },
  pane(def) {
    panes.set(def.type, def);
  },
  preset(key, title, icon, build, order) {
    presets.set(key, { key, title, icon, build, order });
  },
  leaf(type) {
    return { kind: 'leaf', type };
  },
  split(axis, ratio, a, b) {
    return { kind: 'split', axis, ratio, a, b };
  },
  openPane(type, opts) {
    openedPanes.push({ type, opts });
  },
  dialog(title, body) {
    const dlg = new MockElement('dialog');
    dlg.open = true;
    dlg.title = title;
    dlg.append(body);
    return dlg;
  },
};

activate(api);
assert.deepEqual(styles, ['style.css']);
assert.ok(panes.has('mc.manager'), 'mc.manager registered');
assert.ok(panes.has('mc.console'), 'mc.console registered');
assert.equal(panes.get('mc.manager').permission, 'mc.read');
assert.equal(panes.get('mc.console').permission, 'mc.read');
assert.ok(presets.has('mc'), 'mc preset registered');
const presetTree = presets.get('mc').build();
assert.equal(presetTree.a.type, 'mc.manager');
assert.equal(presetTree.b.type, 'mc.console');
console.log('PASS: activate(api) registers style, mc.manager, mc.console, and mc preset');

// 3. Test mounted mc.manager + two mc.console panes for strict instance log isolation & command history
const sampleInstances = [
  {
    id: 'alpha',
    name: 'Alpha',
    workdir: '/srv/mc/alpha',
    command: ['java', '-jar', 'server.jar', 'nogui'],
    commandText: 'java -jar server.jar nogui',
    port: 25565,
    autoRestart: true,
    restartDelaySeconds: 10,
    maxRestarts: 3,
    stableResetSeconds: 300,
    stopTimeoutSeconds: 30,
    session: 'fd-mc-alpha',
    status: 'running',
    pid: 1234,
    exitCode: null,
    restartCount: 0,
    lastError: null,
  },
  {
    id: 'beta',
    name: 'Beta',
    workdir: '/srv/mc/beta',
    command: ['java', '-jar', 'paper.jar', 'nogui'],
    commandText: 'java -jar paper.jar nogui',
    port: 25566,
    autoRestart: false,
    restartDelaySeconds: 10,
    maxRestarts: 3,
    stableResetSeconds: 300,
    stopTimeoutSeconds: 30,
    session: 'fd-mc-beta',
    status: 'stopped',
    pid: null,
    exitCode: 0,
    restartCount: 0,
    lastError: null,
  },
];

function makeCtx(id, params = {}, perms = ['mc.read', 'mc.control', 'mc.manage']) {
  const ac = new AbortController();
  const requests = [];
  const sent = [];
  const paramsHistory = [];
  const notes = [];
  return {
    id,
    hostId: 'local',
    params,
    signal: ac.signal,
    requests,
    sent,
    paramsHistory,
    notes,
    can: p => perms.includes(p),
    setParams: p => paramsHistory.push(p),
    setTopic: () => {},
    notify: msg => notes.push(msg),
    send: msg => {
      sent.push(msg);
      return true;
    },
    async request(op, fields = {}) {
      requests.push({ op, fields });
      if (op === 'mc.list') return { instances: structuredClone(sampleInstances) };
      if (op === 'mc.logs.subscribe') {
        return {
          instanceId: fields.instanceId,
          subId: fields.subId,
          lines: [`[INFO] boot ${fields.instanceId}`],
          instance: structuredClone(sampleInstances.find(i => i.id === fields.instanceId)),
        };
      }
      if (op === 'mc.command') return { ok: true, instanceId: fields.instanceId };
      return { ok: true };
    },
  };
}

// Mount manager
const mgrEl = new MockElement('div');
const mgrCtx = makeCtx('pane-mgr');
const mgrView = panes.get('mc.manager').mount(mgrEl, mgrCtx);
await new Promise(r => setTimeout(r, 10));

const alphaCard = mgrEl.find(n => n.dataset?.instanceId === 'alpha');
assert.ok(alphaCard, 'Alpha card rendered');
const consoleBtn = alphaCard.find(n => n.tagName === 'BUTTON' && n.textContent === '日志终端');
consoleBtn.onclick();
assert.equal(openedPanes.length, 1);
assert.equal(openedPanes[0].type, 'mc.console');
assert.equal(openedPanes[0].opts.params.instanceId, 'alpha');

// Live mc.status update reflects crashed error on card
mgrView.message({
  op: 'mc.status',
  instance: { ...sampleInstances[1], status: 'crashed', lastError: '进程异常退出（退出码 137）' },
});
const betaCard = mgrEl.find(n => n.dataset?.instanceId === 'beta');
assert.ok(betaCard.find(n => n.className === 'mc-card-error')?.textContent.includes('137'));
mgrView.destroy();

// Mount two consoles for alpha and beta
const elA = new MockElement('div');
const ctxA = makeCtx('pane-console-a', { instanceId: 'alpha' });
const viewA = panes.get('mc.console').mount(elA, ctxA);

const elB = new MockElement('div');
const ctxB = makeCtx('pane-console-b', { instanceId: 'beta' });
const viewB = panes.get('mc.console').mount(elB, ctxB);

await new Promise(r => setTimeout(r, 15));

// Verify subscribe requests used unique pane subIds
const subA = ctxA.requests.find(r => r.op === 'mc.logs.subscribe');
const subB = ctxB.requests.find(r => r.op === 'mc.logs.subscribe');
assert.equal(subA.fields.instanceId, 'alpha');
assert.equal(subA.fields.subId, 'pane-console-a');
assert.equal(subB.fields.instanceId, 'beta');
assert.equal(subB.fields.subId, 'pane-console-b');

// Deliver both alpha and beta logs to both views (simulating app.js broadcast)
const msgAlpha = { op: 'mc.log', instanceId: 'alpha', lines: ['alpha line 1', 'alpha line 2'] };
const msgBeta = { op: 'mc.log', instanceId: 'beta', lines: ['beta line 1'] };
viewA.message(msgAlpha);
viewA.message(msgBeta);
viewB.message(msgAlpha);
viewB.message(msgBeta);

const linesA = elA.find(n => n.className === 'mc-log-lines').children.map(n => n.textContent);
const linesB = elB.find(n => n.className === 'mc-log-lines').children.map(n => n.textContent);
assert.deepEqual(linesA, ['[INFO] boot alpha', 'alpha line 1', 'alpha line 2']);
assert.deepEqual(linesB, ['[INFO] boot beta', 'beta line 1']);

// Test command submit + ArrowUp / ArrowDown history in console A
const formA = elA.find(n => n.className === 'mc-cmd-bar');
const inputA = elA.find(n => n.className === 'mc-cmd-input');
inputA.value = 'list';
await formA.onsubmit({ preventDefault() {} });
inputA.value = 'say hello';
await formA.onsubmit({ preventDefault() {} });
const cmdReqs = ctxA.requests.filter(r => r.op === 'mc.command');
assert.deepEqual(cmdReqs.map(r => r.fields), [
  { instanceId: 'alpha', command: 'list' },
  { instanceId: 'alpha', command: 'say hello' },
]);
inputA.value = 'typing';
inputA.onkeydown({ key: 'ArrowUp', preventDefault() {} });
assert.equal(inputA.value, 'say hello');
inputA.onkeydown({ key: 'ArrowUp', preventDefault() {} });
assert.equal(inputA.value, 'list');
inputA.onkeydown({ key: 'ArrowDown', preventDefault() {} });
assert.equal(inputA.value, 'say hello');
inputA.onkeydown({ key: 'ArrowDown', preventDefault() {} });
assert.equal(inputA.value, 'typing');

// Destroy unsubscribes cleanly
viewA.destroy();
viewB.destroy();
assert.deepEqual(ctxA.sent.at(-1), { op: 'mc.logs.unsubscribe', instanceId: 'alpha', subId: 'pane-console-a' });
assert.deepEqual(ctxB.sent.at(-1), { op: 'mc.logs.unsubscribe', instanceId: 'beta', subId: 'pane-console-b' });

console.log('PASS: mc.manager live updates, mc.console instance isolation, command history, and unsubscribe cleanup');
console.log('ALL MC UI SMOKE CHECKS PASSED');
