const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const read = (file) => fs.readFileSync(path.join(__dirname, "..", file), "utf8");
const markup = read("templates/index.html");
const domSource = read("tests/test_render_frontend.cjs");
const domStart = domSource.indexOf("const escapeHtml =");
const domEnd = domSource.indexOf("function harness(");
assert.ok(domStart >= 0 && domEnd > domStart);
// Reuse the existing DOM model and run the real template, API wrapper and scripts.
const Element = vm.runInNewContext(domSource.slice(domStart, domEnd) + "\nElement;", { assert });
Element.prototype.focus = function () { this.document.activeElement = this; };
Element.prototype.removeEventListener = function (name, fn) {
  this.listeners[name] = (this.listeners[name] || []).filter((listener) => listener !== fn);
};
const tick = () => new Promise((resolve) => setImmediate(resolve));
const status = (fields = {}) => ({ active: false, phase: "idle", total: 0, processed: 0,
  succeeded: 0, failed: 0, skipped: 0, last_error: "", ...fields });
const account = (id, fields = {}) => ({ id, email: `${id}@example.test`, status: "pending",
  heal_state: "", message: "", heal_message: "", has_password: true, has_totp: true,
  has_oauth: false, revision: 0, quota_json: "{}", note: "", sub2_account_id: "", ...fields });
const snapshot = (accounts = [], healer = status()) => ({ ok: true, accounts, healer });
const listUrl = "/api/plus/accounts";

function harness() {
  const document = new Element("document");
  document.document = document;
  document.hidden = false;
  document.writes = document.parses = 0;
  document.createElement = (tag) => new Element(tag, document);
  document.getElementById = (id) => document.querySelector(`#${id}`);
  document.innerHTML = markup;
  const pending = [], timers = new Map(), frames = new Map(), intervals = new Map(), streams = [], storage = new Map();
  let nextId = 1;
  class EventSource {
    constructor(url) { this.url = url; this.listeners = {}; streams.push(this); }
    addEventListener(name, fn) { this.listeners[name] = fn; }
    close() {}
  }
  const window = { location: {}, localStorage: {
    getItem: (key) => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value),
  } };
  const context = vm.createContext({ document, window, EventSource, URLSearchParams,
    requestAnimationFrame: (fn) => { const id = nextId++; frames.set(id, fn); return id; },
    cancelAnimationFrame: (id) => frames.delete(id),
    setTimeout: (fn, ms) => { const id = nextId++; timers.set(id, { fn, ms }); return id; },
    clearTimeout: (id) => timers.delete(id),
    setInterval: (fn, ms) => { const id = nextId++; intervals.set(id, { fn, ms }); return id; },
    clearInterval: (id) => intervals.delete(id),
    fetch: (url, init) => new Promise((resolve, reject) => pending.push({ url, init, resolve, reject, done: false })),
  });
  const scripts = [...markup.matchAll(/<script src="(\/static\/[^?]+)\?[^\"]+"><\/script>/g)].map((match) => match[1]);
  assert.deepEqual(scripts, ["/static/api.js", "/static/plus.js", "/static/app.js"]);
  for (const script of scripts) vm.runInContext(read(script.slice(1)), context, { filename: script });
  const get = (selector) => {
    const element = document.querySelector(selector);
    assert.ok(element, `missing element in actual template: ${selector}`);
    return element;
  };
  const fire = (selector, name = "click", properties = {}, extra = {}) => {
    const target = typeof selector === "string" ? get(selector) : selector;
    Object.assign(target, properties);
    const event = { target, preventDefault() {}, stopPropagation() { this.stopped = true; }, ...extra };
    const route = [];
    for (let node = target; node; node = node.parentNode) route.push(node);
    const results = [];
    for (const node of route) {
      event.currentTarget = node;
      for (const fn of node.listeners[name] || []) results.push(fn(event));
      if (event.stopped) break;
    }
    return Promise.all(results);
  };
  const requests = (url) => pending.filter((request) => request.url === url);
  const respond = (url, value, code = 200) => {
    const request = requests(url).find((item) => !item.done);
    assert.ok(request, `pending request: ${url}`);
    request.done = true;
    request.resolve({ status: code, ok: code >= 200 && code < 300, text: async () => JSON.stringify(value) });
    return request;
  };
  const pollers = () => [...timers].filter(([, timer]) => timer.ms === 5000);
  return { document, window, get, fire, requests, respond, pending, timers, intervals, storage, pollers,
    body(url, index = -1) { return JSON.parse(requests(url).at(index).init.body); },
    async open(accounts = [], healer = status()) {
      await fire('[data-tab="plus"]');
      respond(listUrl, snapshot(accounts, healer));
      await tick();
    },
    async refresh(accounts, healer = status()) {
      const action = fire("#btnPlusRefresh");
      respond(listUrl, snapshot(accounts, healer));
      await action;
    },
    async poll() {
      const timersNow = pollers();
      assert.equal(timersNow.length, 1, "one Plus poll timer");
      const [id, timer] = timersNow[0];
      timers.delete(id);
      timer.fn();
      await tick();
    },
  };
}

test("Plus initializes before app tab wiring, loads lazily and leaves other controls unchanged", async () => {
  const h = harness();
  assert.equal(h.requests(listUrl).length, 0);
  assert.equal(h.pollers().length, 0);
  assert.equal(h.get("#btnPlusImport").disabled, true);
  const workbench = h.get("#tab-workbench").innerHTML;
  const healer = h.get("#tab-healer").innerHTML;
  await h.fire('[data-tab="plus"]');
  assert.equal(h.requests(listUrl).length, 1);
  assert.match(h.get("#plusTbody").textContent, /正在加载/);
  h.respond(listUrl, snapshot());
  await tick();
  assert.equal(h.get("#tab-plus").classList.contains("active"), true);
  assert.equal(h.get("#tab-workbench").classList.contains("active"), false);
  assert.match(h.get("#plusTbody").textContent, /暂无 Plus 账号/);
  assert.equal(h.get("#btnPlusImport").disabled, false);
  assert.equal(h.get("#tab-workbench").innerHTML, workbench);
  assert.equal(h.get("#tab-healer").innerHTML, healer);
  assert.equal(h.intervals.size, 0);
  assert.equal(h.storage.size, 0);
  assert.doesNotMatch(h.get("#tab-plus").textContent, /查席位|拉人|Owner|Team/);
});

test("safe rendering uses boolean material flags, escaped text, exact quota paths and Chinese known states", async () => {
  const h = harness();
  const known = ["pending", "ready", "pushed", "healthy", "pending_apply", "pending_verification", "needs_relogin",
    "identity_mismatch", "missing_material", "missing_local", "locally_deleted", "duplicate_remote", "ambiguous",
    "multi_workspace", "remote_deleted", "rate_limited", "deactivated", "error"];
  const rows = known.map((state) => account(`plus-${state}`, { status: state, heal_state: state === "pending" ? "" : state }));
  rows[0] = account("plus-safe", { email: '<img src=x onerror="bad()">@example.test',
    note: '<script>alert("note")</script>', message: "<b>msg</b>", heal_message: "<b>heal</b>",
    password: "PASSWORD_SENTINEL", totp_secret: "TOTP_SENTINEL", access_token: "ACCESS_SENTINEL",
    refresh_token: "REFRESH_SENTINEL", id_token: "ID_SENTINEL", has_oauth: true,
    quota_json: JSON.stringify({ primary: { remaining_percent: 0 }, secondary: { remaining_percent: 73.5 } }) });
  rows[1].quota_json = JSON.stringify({ primary: { remaining_percent: 80 }, secondary: null });
  rows[2].quota_json = "bad json";
  rows[3].quota_json = '{"primary":{"remaining_percent":"<img>"}}';
  await h.open(rows);
  const body = h.get("#plusTbody");
  assert.match(body.textContent, /5h：0%7d：73.5%/);
  assert.match(body.textContent, /5h：80%7d：未提供/);
  assert.match(body.textContent, /额度数据无效/);
  assert.match(body.textContent, /5h：未提供/);
  assert.match(body.textContent, /密码：已保存2FA：已保存OAuth：已保存/);
  assert.equal(body.querySelectorAll("img,script,b").length, 0);
  assert.doesNotMatch(body.textContent, /PASSWORD_SENTINEL|TOTP_SENTINEL|ACCESS_SENTINEL|REFRESH_SENTINEL|ID_SENTINEL/);
  for (const key of known) {
    assert.ok(h.get("#plusStatusFilter").options.some((option) => option.value === key));
    assert.ok(!h.get("#plusStatusFilter").textContent.includes(key), key);
  }
  for (const key of ["healthy", "pending_apply", "pending_verification", "needs_relogin"]) {
    assert.ok(!h.get("#plusHealFilter").textContent.includes(key), key);
    assert.ok(!body.children.find((row) => row.querySelector(`[data-plus-id="plus-${key}"]`))
      .children.slice(4, 6).some((cell) => cell.textContent.includes(key)), key);
  }
});

test("search, status and heal filters preserve hidden choices but select-all and actions use only visible IDs", async () => {
  const h = harness();
  const rows = [account("plus-A", { status: "ready", heal_state: "healthy", note: "首批" }),
    account("plus-a", { status: "ready", heal_state: "needs_relogin", note: "首批" }), account("plus-b")];
  await h.open(rows);
  await h.fire("#plusSelectAll", "change", { checked: true });
  await h.fire("#plusSearch", "input", { value: "首批" });
  assert.match(h.get("#plusSelection").textContent, /可执行已选 2 个.*隐藏已选 1 个/);
  await h.fire("#plusSelectAll", "change", { checked: false });
  assert.match(h.get("#plusSelection").textContent, /可执行已选 0 个.*隐藏已选 1 个/);
  await h.fire("#plusSelectAll", "change", { checked: true });
  await h.fire("#plusStatusFilter", "change", { value: "ready" });
  await h.fire("#plusHealFilter", "change", { value: "needs_relogin" });
  assert.match(h.get("#plusSelection").textContent, /当前显示 1 \/ 3 个 · 可执行已选 1 个.*隐藏已选 2 个/);
  await h.fire('[data-tab="mothers"]');
  assert.equal(h.pollers().length, 0);
  await h.fire('[data-tab="plus"]');
  h.respond(listUrl, snapshot(rows.toReversed()));
  await tick();
  assert.equal(h.get("#plusSearch").value, "首批");
  assert.equal(h.get("#plusStatusFilter").value, "ready");
  assert.equal(h.get("#plusHealFilter").value, "needs_relogin");
  assert.equal(h.get('[data-plus-id="plus-a"]').checked, true);
  const run = h.fire('[data-plus-mode="oauth"]');
  assert.deepEqual(h.body("/api/plus/run"), { mode: "oauth", account_ids: ["plus-a"] });
  h.respond("/api/plus/run", { ok: true, healer: status({ active: true, phase: "plus_oauth", total: 1 }) });
  await run;
  h.respond(listUrl, snapshot(rows, status({ active: true, phase: "plus_oauth", total: 1 })));
  await tick();
  await h.fire("#btnPlusResetFilters");
  assert.equal(h.get('[data-plus-id="plus-A"]').checked, true);
  assert.equal(h.get('[data-plus-id="plus-b"]').checked, true);
});

test("empty and hidden-only selections never execute or delete accounts", async () => {
  const h = harness();
  await h.open([account("plus-a")]);
  await h.fire('[data-plus-mode="heal"]');
  assert.match(h.get("#plusError").textContent, /空选择不会执行全部/);
  await h.fire("#plusSelectAll", "change", { checked: true });
  await h.fire("#plusSearch", "input", { value: "no-match" });
  assert.match(h.get("#plusTbody").textContent, /没有符合/);
  await h.fire('[data-plus-mode="quota"]');
  await h.fire("#btnPlusDelete");
  assert.equal(h.requests("/api/plus/run").length, 0);
  assert.equal(h.requests("/api/plus/accounts/delete").length, 0);
  assert.equal(h.get("#uiDialogModal").hidden, true);
  await h.fire("#btnPlusResetFilters");
  await h.fire("#btnPlusClearSelection");
  assert.equal(h.get("#plusSelectAll").checked, false);
});

for (const mode of ["oauth", "quota", "push", "heal"]) {
  test(`${mode} sends the exact endpoint/body once and disables writes while shared tasks are active`, async () => {
    const h = harness(), rows = [account("plus-a")];
    await h.open(rows);
    await h.fire("#plusSelectAll", "change", { checked: true });
    const run = h.fire(`[data-plus-mode="${mode}"]`);
    await h.fire(`[data-plus-mode="${mode}"]`);
    assert.equal(h.requests("/api/plus/run").length, 1);
    assert.equal(h.requests("/api/plus/run")[0].init.method, "POST");
    assert.deepEqual(h.body("/api/plus/run"), { mode, account_ids: ["plus-a"] });
    const running = status({ active: true, phase: mode === "heal" ? "healing" : `plus_${mode}`, total: 1 });
    h.respond("/api/plus/run", { ok: true, healer: running });
    await run;
    h.respond(listUrl, snapshot(rows, running));
    await tick();
    for (const button of h.document.querySelectorAll("[data-plus-write], [data-plus-edit]")) assert.equal(button.disabled, true);
    assert.equal(h.get("#btnPlusStop").disabled, false);
    await h.fire("#btnPlusImport");
    await h.fire('[data-plus-edit="plus-a"]');
    assert.equal(h.get("#plusImportModal").hidden, true);
    assert.equal(h.get("#plusEditModal").hidden, true);
    const stop = h.fire("#btnPlusStop");
    await h.fire("#btnPlusStop");
    assert.equal(h.requests("/api/sub2/healer/stop").length, 1);
    assert.equal(h.requests("/api/sub2/healer/stop")[0].init.method, "POST");
    h.respond("/api/sub2/healer/stop", { ok: true, healer: { ...running, phase: "stopping" } });
    await stop;
    assert.match(h.get("#btnPlusStop").textContent, /正在停止/);
    h.respond(listUrl, snapshot(rows, status({ phase: "stopped" })));
    await tick();
    assert.equal(h.get(`[data-plus-mode="${mode}"]`).disabled, false);
    assert.equal(h.get("#btnPlusStop").disabled, true);
  });
}

test("import submits original material text, reports only counts/line numbers and clears closed forms", async () => {
  const h = harness();
  await h.open();
  await h.fire("#btnPlusImport");
  const material = " # comment\nplus@example.test----secret----JBSWY3DPEHPK3PXP\ninvalid";
  h.get("#plusImportText").value = material;
  const action = h.fire("#plusImportForm", "submit");
  assert.deepEqual(h.body("/api/plus/accounts/import"), { text: material });
  assert.equal(h.requests("/api/plus/accounts/import")[0].init.method, "POST");
  await h.fire("#plusImportForm", "submit");
  assert.equal(h.requests("/api/plus/accounts/import").length, 1);
  h.respond("/api/plus/accounts/import", { ok: true, added: 1, updated: 2, invalid_lines: [3] });
  await action;
  h.respond(listUrl, snapshot([account("plus-a")]));
  await tick();
  assert.equal(h.get("#plusImportModal").hidden, true);
  assert.equal(h.get("#plusImportText").value, "");
  assert.match(h.get("#plusNotice").textContent, /新增 1 个，更新 2 个.*无效行：3/);
  assert.doesNotMatch(h.get("#plusNotice").textContent, /secret|JBSWY/);
  await h.fire("#btnPlusImport");
  await h.fire("#plusImportForm", "submit");
  assert.match(h.get("#plusImportError").textContent, /请粘贴/);
  h.get("#plusImportText").value = material;
  await h.fire(h.document, "keydown", {}, { key: "Escape" });
  assert.equal(h.get("#plusImportText").value, "");
  assert.equal(h.storage.size, 0);
});

test("edit retains the opening revision, omits empty credentials and requires reopening after a 409 conflict", async () => {
  const h = harness();
  const row = account("plus-A/a", { revision: 7, note: "old" });
  await h.open([row]);
  await h.fire('[data-plus-edit="plus-A/a"]');
  assert.equal(h.get("#plusEditPassword").value, "");
  assert.equal(h.get("#plusEditTotp").value, "");
  assert.equal(h.get("#plusEditPassword").getAttribute("type"), "password");
  assert.equal(h.get("#plusEditTotp").getAttribute("type"), "password");
  h.get("#plusEditNote").value = "";
  await h.refresh([{ ...row, revision: 8 }]);
  assert.equal(h.get("#plusEditNote").value, "");
  const edit = h.fire("#plusEditForm", "submit");
  const url = "/api/plus/accounts/plus-A%2Fa";
  assert.equal(h.requests(url)[0].init.method, "PATCH");
  assert.deepEqual(h.body(url), { revision: 7, note: "" });
  h.respond(url, { ok: false, error: "账号已变更或已删除，请刷新后重试" }, 409);
  await edit;
  h.respond(listUrl, snapshot([{ ...row, revision: 8 }]));
  await tick();
  assert.match(h.get("#plusEditError").textContent, /状态冲突.*账号已变更/);
  assert.equal(h.get("#btnPlusEditSave").disabled, true);
  await h.fire("#plusEditForm", "submit");
  assert.equal(h.requests(url).length, 1);
  await h.fire('[data-plus-close="plusEditModal"]');
  await h.fire('[data-plus-edit="plus-A/a"]');
  h.get("#plusEditPassword").value = " exact password ";
  h.get("#plusEditTotp").value = "JBSWY3DPEHPK3PXP";
  h.get("#plusEditNote").value = "new";
  const save = h.fire("#plusEditForm", "submit");
  assert.deepEqual(h.body(url), { revision: 8, note: "new", password: " exact password ", totp_secret: "JBSWY3DPEHPK3PXP" });
  h.respond(url, { ok: true });
  await save;
  h.respond(listUrl, snapshot([{ ...row, revision: 9, note: "new" }]));
  await tick();
  assert.equal(h.get("#plusEditModal").hidden, true);
  assert.equal(h.get("#plusEditPassword").value, "");
  assert.equal(h.get("#plusEditTotp").value, "");
});

test("delete confirms local-only removal, rechecks changed filters, and never includes hidden selections", async () => {
  const h = harness(), rows = [account("plus-a"), account("plus-b")];
  await h.open(rows);
  await h.fire("#plusSelectAll", "change", { checked: true });
  const canceled = h.fire("#btnPlusDelete");
  assert.match(h.get("#uiDialogMsg").textContent, /仅从本地删除.*停止这些账号的自愈.*不会删除 Sub2 远端账号/);
  await h.fire("#uiDialogCancel");
  await canceled;
  assert.equal(h.requests("/api/plus/accounts/delete").length, 0);
  const changed = h.fire("#btnPlusDelete");
  await h.fire("#plusSearch", "input", { value: "plus-a" });
  await h.fire("#uiDialogOk");
  await changed;
  assert.equal(h.requests("/api/plus/accounts/delete").length, 0);
  assert.match(h.get("#plusError").textContent, /筛选或勾选已变化/);
  const action = h.fire("#btnPlusDelete");
  await h.fire("#uiDialogOk");
  await tick();
  assert.deepEqual(h.body("/api/plus/accounts/delete"), { account_ids: ["plus-a"] });
  h.respond("/api/plus/accounts/delete", { ok: true, deleted: 1 });
  await action;
  h.respond(listUrl, snapshot([rows[1]]));
  await tick();
  assert.match(h.get("#plusNotice").textContent, /停止其自愈.*远端账号未删除/);
  await h.fire("#btnPlusResetFilters");
  assert.equal(h.get('[data-plus-id="plus-b"]').checked, true);
});

test("polling stays single-flight, discards tab-stale responses and stops while the tab or document is hidden", async () => {
  const h = harness();
  await h.open([account("plus-a")]);
  await h.poll();
  const duplicate = h.fire("#btnPlusRefresh");
  assert.equal(h.requests(listUrl).length, 2);
  assert.equal(h.pollers().length, 0);
  await h.fire('[data-tab="mothers"]');
  await h.fire('[data-tab="plus"]');
  assert.equal(h.requests(listUrl).length, 2);
  h.respond(listUrl, snapshot([account("plus-stale")]));
  await duplicate;
  await tick();
  assert.equal(h.document.querySelector('[data-plus-id="plus-stale"]'), null);
  assert.equal(h.requests(listUrl).length, 3);
  h.respond(listUrl, snapshot([account("plus-new")]));
  await tick();
  assert.ok(h.get('[data-plus-id="plus-new"]'));
  h.document.hidden = true;
  await h.fire(h.document, "visibilitychange");
  assert.equal(h.pollers().length, 0);
  await h.fire("#btnPlusRefresh");
  assert.equal(h.requests(listUrl).length, 3);
  h.document.hidden = false;
  await h.fire(h.document, "visibilitychange");
  assert.equal(h.requests(listUrl).length, 4);
  await h.fire('[data-tab="mothers"]');
  const body = h.get("#plusTbody").innerHTML;
  h.respond(listUrl, snapshot([account("plus-hidden")]));
  await tick();
  assert.equal(h.get("#plusTbody").innerHTML, body);
  assert.equal(h.pollers().length, 0);
});

test("a stale poll cannot overwrite a stop response or reopen task controls", async () => {
  const h = harness(), rows = [account("plus-a")];
  const running = status({ active: true, phase: "plus_quota", total: 1 });
  await h.open(rows, running);
  await h.poll();
  const stop = h.fire("#btnPlusStop");
  h.respond("/api/sub2/healer/stop", { ok: true, healer: { ...running, phase: "stopping" } });
  await stop;
  h.respond(listUrl, snapshot(rows, status()));
  await tick();
  assert.equal(h.get("#btnPlusImport").disabled, true);
  assert.match(h.get("#btnPlusStop").textContent, /正在停止/);
  h.respond(listUrl, snapshot(rows, { ...running, phase: "stopping" }));
  await tick();
  assert.equal(h.get("#btnPlusImport").disabled, true);
});

test("load errors block writes, are recoverable, and business conflicts retain feedback and choices", async () => {
  const h = harness();
  await h.fire('[data-tab="plus"]');
  h.respond(listUrl, { ok: false, error: "读取失败" }, 500);
  await tick();
  assert.match(h.get("#plusError").textContent, /读取失败/);
  assert.match(h.get("#plusTbody").textContent, /加载失败/);
  assert.equal(h.get("#btnPlusImport").disabled, true);
  const rows = [account("plus-a")];
  await h.refresh(rows);
  await h.fire("#plusSelectAll", "change", { checked: true });
  const action = h.fire('[data-plus-mode="push"]');
  h.respond("/api/plus/run", { ok: false, busy: true, error: "有其他业务任务运行，请稍后再试" }, 409);
  await action;
  h.respond(listUrl, snapshot(rows));
  await tick();
  assert.match(h.get("#plusError").textContent, /状态冲突或任务忙.*有其他业务任务/);
  assert.equal(h.get('[data-plus-id="plus-a"]').checked, true);
  assert.equal(h.get('[data-plus-mode="push"]').disabled, false);
  await h.refresh([]);
  assert.match(h.get("#plusSelection").textContent, /可执行已选 0 个/);
  assert.equal(h.get("#plusSelectAll").checked, false);
});
