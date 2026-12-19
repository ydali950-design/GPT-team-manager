const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../static/app.js"), "utf8");
const markup = fs.readFileSync(path.join(__dirname, "../templates/index.html"), "utf8");
const escapeHtml = (value) => String(value ?? "").replace(/[&<>"']/g, (char) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);
const decodeHtml = (value) => value.replace(/&(amp|lt|gt|quot|#39);/g, (_, entity) =>
  ({ amp: "&", lt: "<", gt: ">", quot: '"', "#39": "'" })[entity]);
const voidTags = new Set(["input", "br", "hr", "img", "meta", "link"]);

// Minimal DOM for the actual template, renderers and delegated event handlers.
// Track node identity, HTML parses and writes; layout/timing belongs to browser benchmarks.
class Element {
  constructor(tag, document) {
    this.tag = tag;
    this.document = document;
    this.attributes = {};
    this.childNodes = [];
    this.parentNode = null;
    this.listeners = {};
    this.dataset = {};
    this.properties = {};
    if (tag === "template") this.content = new Element("fragment", document);
    this.classList = {
      contains: (name) => this.className.split(/\s+/).includes(name),
      toggle: (name, force = !this.classList.contains(name)) => {
        const names = new Set(this.className.split(/\s+/).filter(Boolean));
        if (force) names.add(name); else names.delete(name);
        const value = [...names].join(" ");
        if (value !== this.className) this.className = value;
      },
      add: (name) => this.classList.toggle(name, true),
      remove: (name) => this.classList.toggle(name, false),
    };
  }
  get id() { return this.attributes.id || ""; }
  get className() { return this.attributes.class || ""; }
  set className(value) { this.document.writes++; this.attributes.class = value; }
  get children() { return this.childNodes.filter((node) => node instanceof Element); }
  get firstElementChild() { return this.children[0] || null; }
  get options() { return this.querySelectorAll("option"); }
  get textContent() { return this.childNodes.map((node) => typeof node === "string" ? node : node.textContent).join(""); }
  set textContent(value) {
    this.document.writes++;
    this.clear();
    if (value) this.childNodes.push(String(value));
  }
  clear() {
    for (const node of this.children) node.parentNode = null;
    this.childNodes = [];
  }
  get innerHTML() {
    return this.childNodes.map((node) => typeof node === "string" ? escapeHtml(node) : node.outerHTML).join("");
  }
  get outerHTML() {
    const attrs = Object.entries(this.attributes).map(([key, value]) => ` ${key}="${escapeHtml(value)}"`).join("");
    return `<${this.tag}${attrs}>${voidTags.has(this.tag) ? "" : this.innerHTML + `</${this.tag}>`}`;
  }
  set innerHTML(html) {
    this.document.writes++;
    this.document.parses++;
    const root = this.content || this;
    root.clear();
    const stack = [root];
    const tokens = html.match(/<!--[\s\S]*?-->|<\/?[\w-]+\b(?:[^>"']|"[^"]*"|'[^']*')*>|[^<]+|</g) || [];
    for (const token of tokens) {
      if (token.startsWith("<!--")) continue;
      if (token.startsWith("</")) { stack.pop(); continue; }
      if (/^<[\w-]/.test(token)) {
        const tag = token.match(/^<([\w-]+)/)[1];
        const node = new Element(tag, this.document);
        const attrs = token.slice(tag.length + 1, -1);
        for (const [, name, double, single, bare] of attrs.matchAll(/([^\s=/>]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g)) {
          node.attributes[name] = decodeHtml(double ?? single ?? bare ?? "");
        }
        stack.at(-1).insertBefore(node, null);
        if (!voidTags.has(tag)) stack.push(node);
      } else {
        stack.at(-1).childNodes.push(decodeHtml(token));
      }
    }
  }
  insertBefore(node, reference) {
    this.document.writes++;
    node.remove();
    const index = reference === null ? this.childNodes.length : this.childNodes.indexOf(reference);
    assert.ok(index >= 0, "insertBefore reference must belong to parent");
    this.childNodes.splice(index, 0, node);
    node.parentNode = this;
  }
  replaceChild(node, old) {
    this.document.writes++;
    const index = this.childNodes.indexOf(old);
    assert.ok(index >= 0, "replaceChild target must belong to parent");
    node.remove();
    this.childNodes[index] = node;
    old.parentNode = null;
    node.parentNode = this;
  }
  remove() {
    if (!this.parentNode) return;
    this.document.writes++;
    const siblings = this.parentNode.childNodes;
    siblings.splice(siblings.indexOf(this), 1);
    this.parentNode = null;
  }
  getAttribute(name) { return this.attributes[name] ?? null; }
  matches(selector) {
    if (selector.startsWith("#")) return this.id === selector.slice(1);
    if (selector.startsWith(".")) return this.classList.contains(selector.slice(1));
    if (selector.startsWith("[")) {
      const [, name, value] = selector.match(/^\[([^=\]]+)(?:="([^"]*)")?\]$/);
      return value === undefined ? name in this.attributes : this.getAttribute(name) === value;
    }
    return this.tag === selector;
  }
  closest(selector) {
    for (let node = this; node; node = node.parentNode) if (node.matches(selector)) return node;
    return null;
  }
  querySelectorAll(selector) {
    const selectors = selector.split(",").map((part) => part.trim());
    const result = [];
    const walk = (parent) => {
      for (const node of parent.children) {
        if (selectors.some((part) => node.matches(part))) result.push(node);
        walk(node);
      }
    };
    walk(this);
    return result;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  addEventListener(name, fn) { (this.listeners[name] ||= []).push(fn); }
}
for (const name of ["checked", "disabled", "hidden", "value"]) {
  Object.defineProperty(Element.prototype, name, {
    get() {
      return this.properties[name] ?? (name === "value"
        ? this.attributes.value ?? (this.tag === "select" ? this.options[0]?.value : "") ?? ""
        : name in this.attributes);
    },
    set(value) { this.document.writes++; this.properties[name] = value; },
  });
}

function harness(storage = new Map()) {
  const document = new Element("document");
  document.document = document;
  document.writes = document.parses = 0;
  document.createElement = (tag) => new Element(tag, document);
  document.getElementById = (id) => document.querySelector(`#${id}`);
  document.innerHTML = markup;
  const frames = new Map(), pending = [], streams = [];
  let nextId = 1, now = 1900000000000;
  class Clock extends Date {
    constructor(...args) { super(...(args.length ? args : [now])); }
    static now() { return now; }
  }
  class EventSource {
    constructor(url) { this.url = url; this.listeners = {}; streams.push(this); }
    addEventListener(name, fn) { this.listeners[name] = fn; }
    close() {}
    emit(data) { this.listeners.state({ data: JSON.stringify(data) }); }
  }
  const toasts = [];
  const window = { matrixRenderCalls: 0, localStorage: {
    getItem: (key) => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
  }, TeamUI: {
    esc: escapeHtml, showToast: (...args) => toasts.push(args), copyText: async () => {}, uiConfirm: async () => true,
    uiPrompt: async () => null,
    api: (url, options) => new Promise((resolve, reject) => pending.push({ url, options, resolve, reject })),
  } };
  const context = vm.createContext({ document, window, Date: Clock, URLSearchParams, EventSource,
    requestAnimationFrame: (fn) => { const id = nextId++; frames.set(id, fn); return id; },
    cancelAnimationFrame: (id) => frames.delete(id),
    setTimeout: () => nextId++, clearTimeout() {}, setInterval: () => nextId++, clearInterval() {},
  });
  vm.runInContext(source.replace("  function renderMatrix() {",
    "  function renderMatrix() { window.matrixRenderCalls++;"), context);
  const get = (selector) => {
    const el = document.querySelector(selector);
    assert.ok(el, `missing element: ${selector}`);
    return el;
  };
  const flush = () => {
    const callbacks = [...frames.values()];
    frames.clear();
    callbacks.forEach((fn) => fn());
  };
  const fire = (selector, name = "click", properties = {}) => {
    const target = typeof selector === "string" ? get(selector) : selector;
    Object.assign(target, properties);
    const route = [];
    for (let node = target; node; node = node.parentNode) route.push(node);
    let stopped = false;
    const event = { target, stopPropagation() { stopped = true; } };
    const results = [];
    for (const node of route) {
      event.currentTarget = node;
      for (const fn of node.listeners[name] || []) results.push(fn(event));
      if (stopped) break;
    }
    return Promise.all(results);
  };
  return { document, window, get, fire, frames, pending, streams, flush, storage, toasts,
    push(data, render = true) { streams.at(-1).emit(data); if (render) flush(); },
    advance(ms) { now += ms; },
  };
}

function payload() {
  const mothers = ["a", "b"].map((suffix) => ({
    profile: `entry-${suffix}`, email: `${suffix}@example.test`, account_id: `workspace-${suffix}`,
    protected: false, seats_used: 1, seats_entitled: 5, pending_invites: 0,
    token_status: "valid", synced_at: "2030-03-17T12:00:00Z", members: [],
  }));
  const workspaces = mothers.map((mother) => ({
    account_id: mother.account_id, group_key: mother.account_id, primary_profile: mother.profile,
    profiles: [mother.profile], mothers: [mother], short_id: mother.account_id,
    mother_count: 1, online_count: 1, seats_used: 1, seats_free: 4, seats_entitled: 5,
  }));
  const matrix_credentials = mothers.map((mother, index) => ({
    id: `credential-${index}`, workspace_id: mother.account_id, email: mother.email,
    has_oauth: true, seat_status: "active", quota_ok: true, quota_5h_pct: 80,
    quota_5h_reset: 1900003600,
  }));
  return { mothers, workspaces, matrix_credentials,
    accounts: mothers.map((mother, index) => ({ id: `account-${index}`, email: mother.email,
      status: "success", message: "完成", seat_creds: [matrix_credentials[index]] })),
    workspace_stats: { workspace_count: 2 }, stats: { total: 2 }, batch: {}, matrix: {},
    matrix_stats: { active: 2, with_oauth: 2 }, auto_manage: { enabled: false, events: ["旧巡检"] },
    proxies: [{ proxy: "http://proxy.example.test:80", healthy: true }],
    sms_configured: true, sub2_configured: true,
  };
}
const tick = () => new Promise((resolve) => setImmediate(resolve));

for (const control of ["#btnStepSub2", '[data-sel-batch="push_sub2"]']) {
  test(`${control} sends every checked account even when browser seat data is absent`, async () => {
    const h = harness(), data = payload();
    data.accounts.forEach((account) => { account.seat_creds = []; });
    h.push(data);
    await h.fire("#chkSelectAll", "change", { checked: true });
    await h.fire(control);
    const request = h.pending.find((item) => item.url === "/api/matrix/push-sub2");
    assert.ok(request);
    assert.deepEqual(JSON.parse(JSON.stringify(request.options.body)), {
      account_ids: ["account-0", "account-1"], workspace_id: "", background: true,
    });
    request.resolve({ ok: true, started: true, total: 2 });
    await tick();
    const refresh = h.pending.filter((item) => item.url.startsWith("/api/state")).at(-1);
    refresh.resolve(data);
    await tick();
  });
}

test("Sub2 background progress and full result controls stay visible on the account view", () => {
  const h = harness(), data = payload();
  data.matrix = { active: true, phase: "push_sub2", message: "推Sub2 100/125 · 成功 95 · 失败 5",
    sub2_result: { total: 125, processed: 100, pushed: 95, failed: 5, errors: [] } };
  h.push(data);
  assert.equal(h.get("#btnSub2Details").hidden, false);
  assert.equal(h.get("#btnStopMatrix").hidden, false);
  assert.match(h.get("#matrixStatusPill").textContent, /100\/125/);
  data.matrix = {};
  h.push(data);
  assert.equal(h.get("#btnSub2Details").hidden, true);
});

test("identical SSE payloads reuse nodes without DOM writes or hidden panel parsing", () => {
  const h = harness(), data = payload();
  const hidden = ["#workspacesGroupWrap", "#mothersTbody", "#matrixTbody", "#proxyNodesGrid", "#autoManageEventsPre"];
  const before = hidden.map((selector) => h.get(selector).innerHTML);
  h.push(data);
  const rows = h.get("#accountsTbody").children;
  const cards = h.get("#mothersGrid").children;
  const options = h.get("#workspaceFilterSelect").children;
  const { writes, parses } = h.document;
  h.push(data);
  assert.equal(h.document.writes, writes);
  assert.equal(h.document.parses, parses);
  assert.deepEqual(h.get("#accountsTbody").children, rows);
  assert.deepEqual(h.get("#mothersGrid").children, cards);
  assert.deepEqual(h.get("#workspaceFilterSelect").children, options);
  hidden.forEach((selector, index) => assert.equal(h.get(selector).innerHTML, before[index]));
  assert.equal(h.get("#tabMotherCnt").textContent, "2");
});

test("only modified rows change, including workspace aliases and quota countdowns", () => {
  const h = harness(), data = payload();
  h.push(data);
  const [first, second] = h.get("#accountsTbody").children;
  data.accounts[0].message = "刷新完成";
  h.push(data);
  assert.notEqual(h.get("#accountsTbody").children[0], first);
  assert.equal(h.get("#accountsTbody").children[1], second);
  assert.match(h.get("#accountsTbody").textContent, /刷新完成/);
  data.workspaces[0].alias = "工作空间新名称";
  h.push(data);
  assert.match(h.get("#accountsTbody").children[0].textContent, /工作空间新名称/);
  assert.equal(h.get("#accountsTbody").children[1], second);
  const quota = h.get(".multi-quota-item");
  assert.match(quota.getAttribute("title"), /1h0m后重置/);
  h.advance(60000);
  h.push(data);
  assert.match(h.get(".multi-quota-item").getAttribute("title"), /59m后重置/);
});

test("bursts share one scheduled frame and render the newest payload", () => {
  const h = harness(), data = payload();
  h.push(data, false);
  const frameId = [...h.frames.keys()][0];
  data.accounts[0].message = "最新状态";
  h.push(data, false);
  assert.deepEqual([...h.frames.keys()], [frameId]);
  h.flush();
  assert.match(h.get("#accountsTbody").textContent, /最新状态/);
  assert.equal(h.window.matrixRenderCalls, 1);
});

test("tab changes render latest state immediately and leave hidden bodies untouched", async () => {
  const h = harness(), data = payload();
  h.push(data);
  const accounts = h.get("#accountsTbody").children;
  await h.fire('[data-tab="mothers"]');
  const groups = h.get("#workspacesGroupWrap").children;
  await h.fire('[data-tab="settings"]');
  data.accounts[0].message = "后台更新的账号";
  data.mothers[0].last_error = "后台更新的入口";
  data.proxies[0].healthy = false;
  data.auto_manage.events = ["新巡检"];
  h.push(data);
  assert.deepEqual(h.get("#accountsTbody").children, accounts);
  assert.deepEqual(h.get("#workspacesGroupWrap").children, groups);
  assert.match(h.get("#proxyNodesGrid").textContent, /冷却/);
  assert.equal(h.get("#autoManageEventsPre").textContent, "新巡检");
  const { writes, parses } = h.document;
  h.push(data);
  assert.equal(h.document.writes, writes);
  assert.equal(h.document.parses, parses);
  await h.fire('[data-tab="mothers"]');
  assert.match(h.get("#workspacesGroupWrap").textContent, /后台更新的入口/);
  await h.fire('[data-mview="flat"]');
  assert.match(h.get("#mothersTbody").textContent, /后台更新的入口/);
  assert.doesNotMatch(h.get("#mothersTbody").textContent, /加载中/);
  await h.fire('[data-tab="workbench"]');
  assert.match(h.get("#accountsTbody").textContent, /后台更新的账号/);
});

test("matrix runs once per update/view change and status controls remain on account view", async () => {
  const h = harness(), data = payload();
  data.matrix = { active: true, message: "取凭证 1/2" };
  h.push(data);
  assert.equal(h.window.matrixRenderCalls, 1);
  assert.equal(h.get("#btnStopMatrix").hidden, false);
  assert.match(h.get("#matrixStatusPill").textContent, /取凭证 1\/2/);
  const accounts = h.get("#accountsTbody").children;
  await h.fire('[data-cview="matrix"]');
  assert.equal(h.window.matrixRenderCalls, 2);
  const rows = h.get("#matrixTbody").children;
  h.push(data);
  assert.equal(h.window.matrixRenderCalls, 3);
  assert.deepEqual(h.get("#matrixTbody").children, rows);
  data.matrix_credentials[0].quota_5h_pct = 35;
  data.accounts[0].message = "隐藏账号有新状态";
  h.push(data);
  assert.match(h.get("#matrixTbody").children[0].textContent, /35%/);
  assert.equal(h.get("#matrixTbody").children[1], rows[1]);
  assert.deepEqual(h.get("#accountsTbody").children, accounts);
  await h.fire(".row-mx-chk", "change", { checked: true });
  assert.equal(h.get(".row-mx-chk").checked, true);
  h.push(data);
  assert.equal(h.get(".row-mx-chk").checked, true);
  await h.fire('[data-cview="accounts"]');
  assert.match(h.get("#accountsTbody").textContent, /隐藏账号有新状态/);
  data.matrix = { last_error: "任务失败" };
  h.push(data);
  assert.equal(h.get("#btnStopMatrix").hidden, true);
  assert.match(h.get("#matrixStatusPill").textContent, /任务失败/);
});

test("selection and more menus update locally while other account rows are reused", async () => {
  const h = harness(), data = payload();
  h.push(data);
  const second = h.get("#accountsTbody").children[1];
  await h.fire(".row-chk", "change", { checked: true });
  assert.equal(h.get("#selCountText").textContent, "1");
  assert.equal(h.get("#accountsTbody").children[1], second);
  await h.fire('[data-act="more"]');
  assert.ok(h.get(".more-menu"));
  assert.equal(h.get("#accountsTbody").children[1], second);
  h.push(data);
  assert.equal(h.get(".row-chk").checked, true);
  assert.ok(h.get(".more-menu"));
  await h.fire("#tableCountText");
  assert.equal(h.document.querySelector(".more-menu"), null);
  await h.fire("#chkSelectAll", "change", { checked: true });
  await h.fire(".row-chk", "change", { checked: false });
  await h.fire("#chkSelectAll", "change", { checked: true });
  assert.ok(h.get("#accountsTbody").querySelectorAll(".row-chk").every((node) => node.checked));
  await h.fire("#btnSelClear");
  assert.ok(h.get("#accountsTbody").querySelectorAll(".row-chk").every((node) => !node.checked));
});

test("group selection, flat selection and filters reuse unrelated space/entry nodes", async () => {
  const h = harness(), data = payload();
  h.push(data);
  await h.fire('[data-tab="mothers"]');
  const second = h.get("#workspacesGroupWrap").children[1];
  await h.fire(".ws-group-chk", "change", { checked: true });
  assert.equal(h.get(".row-m-chk").checked, true);
  assert.equal(h.get("#workspacesGroupWrap").children[1], second);
  const groups = h.get("#workspacesGroupWrap").children;
  h.push(data);
  assert.deepEqual(h.get("#workspacesGroupWrap").children, groups);
  await h.fire('[data-mview="flat"]');
  const flat = h.get("#mothersTbody").children;
  assert.equal(h.get("#mothersTbody").querySelector(".row-m-chk").checked, true);
  await h.fire(h.get("#mothersTbody").querySelector(".row-m-chk"), "change", { checked: false });
  assert.equal(h.get("#mothersTbody").children[1], flat[1]);
  data.mothers[0].token_status = "error";
  h.push(data);
  assert.match(h.get("#mothersTbody").children[0].textContent, /Token 异常/);
  assert.equal(h.get("#mothersTbody").children[1], flat[1]);
  assert.deepEqual(h.get("#workspacesGroupWrap").children, groups);
  await h.fire('[data-m-filter="token_error"]');
  assert.equal(h.get("#mothersTbody").children.length, 1);
  await h.fire("#motherSearchInput", "input", { value: "missing@example.test" });
  assert.match(h.get("#mothersTbody").textContent, /暂无匹配/);
  await h.fire("#motherSearchInput", "input", { value: "" });
  assert.match(h.get("#mothersTbody").textContent, /Token 异常/);
  await h.fire('[data-mview="grouped"]');
  assert.match(h.get("#workspacesGroupWrap").textContent, /Token 异常/);
});

test("insert, reorder, delete and empty transitions preserve remaining rows and prune selection", async () => {
  const h = harness(), data = payload();
  h.push(data);
  const [first, second] = h.get("#accountsTbody").children;
  data.accounts.reverse();
  h.push(data);
  assert.deepEqual(h.get("#accountsTbody").children, [second, first]);
  data.accounts.unshift({ id: "account-new", email: "new@example.test" });
  h.push(data);
  assert.deepEqual(h.get("#accountsTbody").children.slice(1), [second, first]);
  await h.fire(".row-chk", "change", { checked: true });
  data.accounts.shift();
  h.push(data);
  assert.deepEqual(h.get("#accountsTbody").children, [second, first]);
  assert.equal(h.get("#selCountText").textContent, "0");
  data.accounts = [];
  h.push(data);
  assert.match(h.get("#accountsTbody").textContent, /暂无账号/);
  const empty = h.get("#accountsTbody").firstElementChild;
  h.push(data);
  assert.equal(h.get("#accountsTbody").firstElementChild, empty);
  data.accounts = payload().accounts;
  h.push(data);
  assert.equal(h.get("#accountsTbody").children.length, 2);
  assert.doesNotMatch(h.get("#accountsTbody").textContent, /暂无账号|加载中/);
});

test("sync busy controls survive reuse, modified sections and tab/view changes, then restore", async () => {
  const h = harness(), data = payload();
  h.push(data);
  const operation = h.fire("#btnSyncMothers");
  const sync = h.pending.find((request) => request.url === "/api/mothers/sync");
  assert.ok(sync);
  await h.fire('[data-tab="mothers"]');
  const control = h.get('[data-mrow-act="sync"]');
  assert.equal(control.disabled, true);
  assert.equal(control.textContent, "同步中...");
  h.push(data);
  assert.equal(h.get('[data-mrow-act="sync"]'), control);
  data.mothers[0].synced_at = "2030-03-17T13:00:00Z";
  h.push(data);
  assert.notEqual(h.get('[data-mrow-act="sync"]'), control);
  assert.equal(h.get('[data-mrow-act="sync"]').textContent, "同步中...");
  await h.fire('[data-mview="flat"]');
  const flatControl = h.get("#mothersTbody").querySelector('[data-mrow-act="sync"]');
  assert.equal(flatControl.disabled, true);
  assert.equal(flatControl.textContent, "同步中...");
  sync.resolve({ ok: true });
  await tick();
  h.pending.at(-1).resolve(data);
  await operation;
  h.flush();
  assert.equal(flatControl.disabled, false);
  assert.equal(flatControl.textContent, "同步");
  assert.equal(h.get("#btnSyncMothers").disabled, false);
});

const optionsKey = 'gptteam.workbenchOptions.v1';

test('manual options override initial defaults and survive reload including zero retries', async () => {
  const h = harness();
  assert.equal(h.get('#chkAllowCrossJoin').checked, false);
  assert.equal(h.get('#chkAutoSub2').checked, true);
  await h.fire('#chkAllowCrossJoin', 'change', { checked: true });
  await h.fire('#chkAutoSub2', 'change', { checked: false });
  await h.fire('#chkAutoRebind2fa', 'change', { checked: true });
  await h.fire('#batchConcurrency', 'input', { value: '8' });
  await h.fire('#batchRetry', 'input', { value: '0' });
  const reloaded = harness(h.storage);
  assert.equal(reloaded.get('#chkAllowCrossJoin').checked, true);
  assert.equal(reloaded.get('#chkAutoSub2').checked, false);
  assert.equal(reloaded.get('#chkAutoRebind2fa').checked, true);
  assert.equal(reloaded.get('#batchConcurrency').value, '8');
  assert.equal(reloaded.get('#batchRetry').value, '0');
  reloaded.push(payload());
  assert.equal(reloaded.get('#chkAllowCrossJoin').checked, true);
  assert.equal(reloaded.get('#chkAutoSub2').checked, false);
  assert.deepEqual([...h.storage.keys()], [optionsKey]);
  assert.equal(h.pending.filter(r => r.options?.method === 'POST').length, 0);
});

test('late and repeated settings loads do not overwrite an explicit manual 2FA choice', async () => {
  const h = harness();
  await h.fire('#chkAutoRebind2fa', 'change', { checked: false });
  h.pending.find(r => r.url === '/api/settings').resolve({ settings: { AUTO_REBIND_2FA: true } });
  await tick();
  assert.equal(h.get('#cfgAutoRebind2fa').checked, true);
  assert.equal(h.get('#chkAutoRebind2fa').checked, false);
  await h.fire('[data-tab="settings"]');
  h.pending.filter(r => r.url === '/api/settings').at(-1).resolve({ settings: { AUTO_REBIND_2FA: true } });
  await tick();
  assert.equal(h.get('#chkAutoRebind2fa').checked, false);
  const reloaded = harness(h.storage);
  reloaded.pending.find(r => r.url === '/api/settings').resolve({ settings: { AUTO_REBIND_2FA: true } });
  await tick();
  assert.equal(reloaded.get('#chkAutoRebind2fa').checked, false);
});

test('without a manual 2FA choice the existing server default still applies', async () => {
  const h = harness();
  await h.fire('#batchConcurrency', 'input', { value: '5' });
  h.pending.find(r => r.url === '/api/settings').resolve({ settings: { AUTO_REBIND_2FA: true } });
  await tick();
  assert.equal(h.get('#chkAutoRebind2fa').checked, true);
  const reloaded = harness(h.storage);
  reloaded.pending.find(r => r.url === '/api/settings').resolve({ settings: { AUTO_REBIND_2FA: false } });
  await tick();
  assert.equal(reloaded.get('#chkAutoRebind2fa').checked, false);
  assert.equal(reloaded.get('#batchConcurrency').value, '5');
});

test('malformed storage and invalid option types/ranges preserve template defaults', () => {
  for (const raw of ['{', 'null', '[]', 'false', JSON.stringify({
    chkAllowCrossJoin: 'false', chkAutoSub2: 1, batchConcurrency: 65, batchRetry: -1,
  }), JSON.stringify({ batchConcurrency: 0, batchRetry: 6 }), JSON.stringify({ batchConcurrency: 1.5, batchRetry: '0' })]) {
    const h = harness(new Map([[optionsKey, raw]]));
    assert.equal(h.get('#chkAllowCrossJoin').checked, false);
    assert.equal(h.get('#chkAutoSub2').checked, true);
    assert.equal(h.get('#batchConcurrency').value, '3');
    assert.equal(h.get('#batchRetry').value, '2');
    assert.equal(h.streams.length, 1);
  }
});

test('partial numeric edits and invalid input do not replace the last valid saved value', async () => {
  const h = harness();
  await h.fire('#batchConcurrency', 'input', { value: '64' });
  await h.fire('#batchRetry', 'change', { value: '5' });
  for (const value of ['', '0', '65', '1.5', 'bad']) await h.fire('#batchConcurrency', 'input', { value });
  for (const value of ['', '-1', '6', '1.5', 'bad']) await h.fire('#batchRetry', 'input', { value });
  const reloaded = harness(h.storage);
  assert.equal(reloaded.get('#batchConcurrency').value, '64');
  assert.equal(reloaded.get('#batchRetry').value, '5');
});

test('unavailable browser storage leaves actions usable and reports persistence failure once', async () => {
  const h = harness({ get() { throw new Error('blocked'); }, set() { throw new Error('blocked'); } });
  await h.fire('#chkAutoRebind2fa', 'change', { checked: false });
  await h.fire('#chkAutoSub2', 'change', { checked: true });
  h.pending.find(r => r.url === '/api/settings').resolve({ settings: { AUTO_REBIND_2FA: true } });
  await tick();
  assert.equal(h.get('#chkAutoRebind2fa').checked, false);
  assert.equal(h.get('#chkAutoSub2').checked, true);
  assert.equal(h.toasts.length, 1);
  assert.match(h.toasts[0][0], /无法保存操作选项/);
  assert.equal(h.streams.length, 1);
});

test('restored manual options are used by task requests', async () => {
  const storage = new Map([[optionsKey, JSON.stringify({
    chkAllowCrossJoin: false, chkAutoSub2: true, chkAutoRebind2fa: false, batchConcurrency: 8, batchRetry: 0,
  })]]);
  const h = harness(storage);
  h.push(payload());
  const full = h.fire('#btnReconcileFull');
  const request = h.pending.find(r => r.url === '/api/reconcile/run');
  assert.equal(request.options.body.allow_cross_join, false);
  assert.equal(request.options.body.auto_sub2, true);
  assert.equal(request.options.body.rebind_2fa, false);
  assert.equal(request.options.body.concurrency, 8);
  request.resolve({ ok: true });
  await tick();
  h.pending.filter(r => r.url.startsWith('/api/state')).at(-1).resolve(payload());
  await full;
  const batch = h.fire('#btnStepRebind');
  const batchRequest = h.pending.find(r => r.url === '/api/tasks/start');
  assert.equal(batchRequest.options.body.auto_sub2, true);
  assert.equal(batchRequest.options.body.concurrency, 8);
  assert.equal(batchRequest.options.body.retry_limit, 0);
  batchRequest.resolve({ queued: 2 });
  await tick();
  h.pending.filter(r => r.url.startsWith('/api/state')).at(-1).resolve(payload());
  await batch;
});
