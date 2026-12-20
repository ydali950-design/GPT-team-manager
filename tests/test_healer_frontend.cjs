const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../static/app.js"), "utf8");
const apiSource = fs.readFileSync(path.join(__dirname, "../static/api.js"), "utf8");
const markup = fs.readFileSync(path.join(__dirname, "../templates/index.html"), "utf8");
// Reuse the repository's DOM model, without registering its tests. Execute the
// complete application, shared API wrapper and actual template below.
const renderTest = fs.readFileSync(path.join(__dirname, "test_render_frontend.cjs"), "utf8");
const domStart = renderTest.indexOf("const escapeHtml =");
const domEnd = renderTest.indexOf("function harness(");
assert.ok(domStart >= 0 && domEnd > domStart, "existing DOM test harness is available");
const Element = vm.runInNewContext(renderTest.slice(domStart, domEnd) + "\nElement;", { assert });
const tick = () => new Promise((resolve) => setImmediate(resolve));

function status(overrides = {}) {
  return { active: false, phase: "idle", total: 0, processed: 0, succeeded: 0, failed: 0, skipped: 0,
    last_error: "", last_run_at: "", enabled: false, enable_scheduling: false, interval_seconds: 300, concurrency: 3, ...overrides };
}

function record(remote_id, overrides = {}) {
  return { remote_id, email: `account${remote_id}@example.test`, workspace_id: "space-a", cred_id: `seat-${remote_id}`,
    state: "needs_relogin", message: "登录失效", schedulable: true, next_attempt_at: 0,
    last_healed_at: "", updated_at: "2030-03-17T12:00:00Z", can_heal: true, ...overrides };
}

function snapshot(records = [], healer = status(), missing = {}) {
  const counts = {};
  for (const row of records) counts[row.state] = (counts[row.state] || 0) + 1;
  return { ok: true, healer, records, counts, missing_records: [], missing_ready: false,
    missing_error: "请先同步诊断，确认远端完整列表", ...missing };
}

function harness() {
  const document = new Element("document");
  document.document = document;
  document.writes = document.parses = 0;
  document.hidden = false;
  document.createElement = (tag) => new Element(tag, document);
  document.getElementById = (id) => document.querySelector(`#${id}`);
  document.innerHTML = markup;
  const frames = new Map(), timers = new Map(), intervals = new Map(), pending = [], streams = [], storage = new Map();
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
  const window = { location: {}, localStorage: {
    getItem: (key) => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value),
  } };
  const context = vm.createContext({ document, window, Date: Clock, URLSearchParams, EventSource,
    requestAnimationFrame: (fn) => { const id = nextId++; frames.set(id, fn); return id; },
    cancelAnimationFrame: (id) => frames.delete(id),
    setTimeout: (fn, ms) => { const id = nextId++; timers.set(id, { fn, ms }); return id; },
    clearTimeout: (id) => timers.delete(id),
    setInterval: (fn, ms) => { const id = nextId++; intervals.set(id, { fn, ms }); return id; },
    clearInterval: (id) => intervals.delete(id),
    fetch: (url, init) => new Promise((resolve, reject) => pending.push({ url, init, resolve, reject, done: false })),
  });
  vm.runInContext(apiSource, context);
  vm.runInContext(source, context);
  const get = (selector) => {
    const el = document.querySelector(selector);
    assert.ok(el, `missing element in actual template: ${selector}`);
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
    const event = { target, preventDefault() {}, stopPropagation() { this.stopped = true; } };
    const results = [];
    for (let node = target; node; node = node.parentNode) {
      event.currentTarget = node;
      for (const fn of node.listeners[name] || []) results.push(fn(event));
      if (event.stopped) break;
    }
    return Promise.all(results);
  };
  const requests = (url) => pending.filter((r) => r.url === url);
  const respond = (url, data, code = 200) => {
    const request = requests(url).find((r) => !r.done);
    assert.ok(request, `pending ${url}`);
    request.done = true;
    request.resolve({ status: code, ok: code >= 200 && code < 300, text: async () => JSON.stringify(data) });
    return request;
  };
  const push = (healer, extra = {}) => {
    streams.at(-1).emit({ sub2_healer: healer, ...extra });
    flush();
  };
  return { document, get, fire, requests, respond, push, timers, intervals, storage,
    advance(ms) { now += ms; },
    async open(records = [], healer = status(), missing = {}) {
      push(healer);
      await fire('[data-tab="healer"]');
      respond("/api/sub2/healer", snapshot(records, healer, missing));
      await tick();
    },
  };
}

test("healer tab is lazy, patrol and scheduling default off, and workbench options are preserved", async () => {
  const h = harness();
  assert.equal(h.get("#healerEnabled").checked, false);
  assert.equal(h.get("#healerEnableScheduling").checked, false);
  assert.equal(h.get("#healerEnableScheduling").disabled, true);
  assert.equal(h.get("#healerEnableScheduling").parentNode.textContent.trim(), "自愈成功后启用调度");
  assert.equal(h.get("#chkAllowCrossJoin").checked, false);
  assert.equal(h.get("#chkAutoSub2").checked, true);
  h.push(status());
  h.push(status({ active: true, phase: "syncing" }));
  assert.equal(h.requests("/api/sub2/healer").length, 0);
  await h.open();
  assert.equal(h.get("#healerEnableScheduling").checked, false);
  assert.equal(h.get("#healerEnableScheduling").disabled, false);
  assert.match(h.get("#healerConfigHint").textContent, /默认关闭.*保存后生效/);
  assert.match(h.get("#tab-healer").textContent, /仅在.*自愈测试成功后启用调度/);
  assert.match(h.get("#tab-healer").textContent, /正常、跳过或失败的账号不会启用/);
  assert.equal(h.get("#tab-healer").classList.contains("active"), true);
  assert.equal(h.get("#tab-workbench").classList.contains("active"), false);
  assert.match(h.get("#healerTbody").textContent, /暂无诊断记录/);
  assert.equal(h.get("#btnHealerRun").disabled, true);
  assert.equal(h.requests("/api/sub2/healer/config").length, 0);
  assert.equal(h.storage.size, 0);
  assert.equal(h.get("#chkAllowCrossJoin").checked, false);
  assert.equal(h.get("#chkAutoSub2").checked, true);
});

test("record eligibility blocks healthy, cooldown, invalid IDs and every row of a multi-space email", async () => {
  const h = harness();
  const blockedStates = ["healthy", "multi_workspace", "rate_limited", "deactivated", "missing_local", "locally_deleted",
    "identity_mismatch", "ambiguous", "missing_material", "remote_deleted", "error"];
  const rows = blockedStates.map((state, i) => record(String(i + 1), { state, can_heal: true }));
  rows.push(record("12", { email: rows[1].email }), record("13", { next_attempt_at: 1900000900 }),
    record("14", { can_heal: false }), record("15", { state: "pending_apply" }),
    record("16", { state: "pending_verification", schedulable: false }), record("17"),
    record("0"), record("01"), record("1e3"), record(" 18"));
  await h.open(rows);
  for (const row of rows) {
    assert.equal(h.get(`[data-healer-id="${row.remote_id}"]`).disabled, !["15", "16", "17"].includes(row.remote_id), row.remote_id);
  }
  assert.match(h.get("#healerTbody").textContent, /同邮箱多空间，跳过自愈/);
  assert.match(h.get("#healerTbody").textContent, /冷却至/);
  assert.match(h.get("#healerTbody").textContent, /已停用/);
  assert.doesNotMatch(h.get("#tab-healer").textContent, /保持停用|远端停用状态保持不变/);
  assert.match(h.get("#healerSelection").textContent, /可自愈 3 条 · 已选 0 条/);
  await h.fire("#healerSelectAll", "change", { checked: true });
  assert.match(h.get("#healerSelection").textContent, /已选 3 条/);
  assert.equal(h.get("#btnHealerRun").disabled, false);
  await h.fire("#btnHealerClear");
  assert.match(h.get("#healerSelection").textContent, /已选 0 条/);
  assert.equal(h.get("#btnHealerRun").disabled, true);
});

test("empty selection never sends heal, even when the handler is invoked directly", async () => {
  const h = harness();
  await h.open([record("1")]);
  await h.fire("#btnHealerRun");
  assert.equal(h.requests("/api/sub2/healer/run").length, 0);
  assert.match(h.get("#healerError").textContent, /空选择不会执行全量自愈/);
  await h.fire('[data-healer-id="1"]', "change", { checked: true });
  await h.fire("#btnHealerClear");
  await h.fire("#btnHealerRun");
  assert.equal(h.requests("/api/sub2/healer/run").length, 0);
});

test("heals exact selected string IDs, preserves large IDs, and blocks repeated submission", async () => {
  const h = harness();
  const rows = [record("9007199254740993"), record("9007199254740992"), record("7", { state: "healthy", can_heal: false })];
  await h.open(rows);
  await h.fire('[data-healer-id="9007199254740993"]', "change", { checked: true });
  assert.equal(h.get("#healerSelectAll").indeterminate, true);
  const action = h.fire("#btnHealerRun");
  await h.fire("#btnHealerRun");
  await h.fire("#btnHealerSync");
  assert.equal(h.requests("/api/sub2/healer/run").length, 1);
  const req = h.requests("/api/sub2/healer/run")[0];
  assert.equal(req.init.method, "POST");
  assert.deepEqual(JSON.parse(req.init.body), { mode: "heal", remote_ids: ["9007199254740993"] });
  assert.equal(h.get("#btnHealerRun").disabled, true);
  const running = status({ active: true, phase: "healing", total: 1 });
  h.respond(req.url, { ok: true, started: true, healer: running });
  await action;
  h.respond("/api/sub2/healer", snapshot(rows, running));
  await tick();
  assert.match(h.get("#healerSelection").textContent, /已选 0 条/);
  assert.equal(h.get("#btnHealerStop").disabled, false);
});

test("selection survives row reordering by exact ID and is removed after eligibility changes", async () => {
  const h = harness();
  const rows = [record("1", { email: "same@example.test" }), record("2", { email: "same@example.test" })];
  await h.open(rows);
  await h.fire('[data-healer-id="2"]', "change", { checked: true });
  let refresh = h.fire("#btnHealerRefresh");
  h.respond("/api/sub2/healer", snapshot(rows.toReversed()));
  await refresh;
  assert.equal(h.get('[data-healer-id="2"]').checked, true);
  assert.equal(h.get('[data-healer-id="1"]').checked, false);
  refresh = h.fire("#btnHealerRefresh");
  h.respond("/api/sub2/healer", snapshot([rows[0], { ...rows[1], state: "healthy", can_heal: false }]));
  await refresh;
  assert.match(h.get("#healerSelection").textContent, /已选 0 条/);
  await h.fire("#btnHealerRun");
  assert.equal(h.requests("/api/sub2/healer/run").length, 0);
});

test("only visible relevant SSE changes refresh rows; in-flight reads coalesce and stale results lose", async () => {
  const h = harness();
  await h.open([record("1")]);
  const row = h.get("#healerTbody").children[0];
  const parses = h.document.parses;
  h.push(status(), { stats: { total: 80 } });
  assert.equal(h.requests("/api/sub2/healer").length, 1);
  assert.equal(h.document.parses, parses);
  assert.equal(h.get("#healerTbody").children[0], row);
  const running = status({ active: true, phase: "healing", total: 2 });
  h.push(running);
  h.push({ ...running, processed: 1 });
  h.push({ ...running, processed: 2, active: false, phase: "idle" });
  assert.equal(h.requests("/api/sub2/healer").length, 2);
  h.respond("/api/sub2/healer", snapshot([record("88")], running));
  await tick();
  assert.equal(h.document.querySelector('[data-healer-id="88"]'), null);
  assert.equal(h.requests("/api/sub2/healer").length, 3);
  h.respond("/api/sub2/healer", snapshot([record("99")], { ...running, processed: 2, active: false, phase: "idle" }));
  await tick();
  assert.ok(h.get('[data-healer-id="99"]'));
  await h.fire('[data-tab="mothers"]');
  h.push(status({ last_run_at: "2030-03-17T12:01:00Z" }));
  assert.equal(h.requests("/api/sub2/healer").length, 3);
  await h.fire('[data-tab="healer"]');
  assert.equal(h.requests("/api/sub2/healer").length, 4);
  assert.equal(h.intervals.size, 0, "no additional repeating poller");
});

test("dirty patrol form survives SSE, refresh and tab switches; save uses only the exact config schema", async () => {
  const h = harness();
  await h.open();
  await h.fire("#healerEnabled", "change", { checked: true });
  await h.fire("#healerEnableScheduling", "change", { checked: true });
  await h.fire("#healerInterval", "input", { value: "600" });
  await h.fire("#healerConcurrency", "input", { value: "8" });
  const changed = status({ processed: 1 });
  h.push(changed);
  h.respond("/api/sub2/healer", snapshot([], changed));
  await tick();
  await h.fire('[data-tab="mothers"]');
  await h.fire('[data-tab="healer"]');
  h.respond("/api/sub2/healer", snapshot([], changed));
  await tick();
  assert.equal(h.get("#healerEnabled").checked, true);
  assert.equal(h.get("#healerEnableScheduling").checked, true);
  assert.equal(h.get("#healerInterval").value, "600");
  assert.equal(h.get("#healerConcurrency").value, "8");
  assert.match(h.get("#healerConfigHint").textContent, /未保存/);
  const save = h.fire("#healerConfigForm", "submit");
  const req = h.requests("/api/sub2/healer/config")[0];
  assert.deepEqual(JSON.parse(req.init.body), { enabled: true, enable_scheduling: true, interval_seconds: 600, concurrency: 8 });
  assert.equal(h.get("#healerInterval").disabled, true);
  assert.equal(h.get("#healerEnableScheduling").disabled, true);
  const saved = status({ enabled: true, enable_scheduling: true, interval_seconds: 600, concurrency: 8 });
  h.respond(req.url, { ok: true, healer: saved });
  await save;
  h.respond("/api/sub2/healer", snapshot([], saved));
  await tick();
  assert.doesNotMatch(h.get("#healerConfigHint").textContent, /未保存/);
  assert.equal(h.get("#healerInterval").disabled, false);
  assert.equal(h.get("#healerEnableScheduling").disabled, false);
  assert.equal(h.get("#chkAllowCrossJoin").checked, false);
  assert.equal(h.get("#chkAutoSub2").checked, true);
  assert.equal(h.requests("/api/settings").length, 1, "no settings mutation");
  assert.equal(h.storage.size, 0);
});

test("scheduling hydrates from GET status and follows clean SSE settings without a config write", async () => {
  const h = harness();
  await h.fire('[data-tab="healer"]');
  const saved = status({ enable_scheduling: true });
  h.respond("/api/sub2/healer", snapshot([], saved));
  await tick();
  assert.equal(h.get("#healerEnableScheduling").checked, true);
  for (const enable_scheduling of [false, true]) {
    const changed = status({ enable_scheduling });
    h.push(changed);
    assert.equal(h.get("#healerEnableScheduling").checked, enable_scheduling);
    h.respond("/api/sub2/healer", snapshot([], changed));
    await tick();
    assert.equal(h.get("#healerEnableScheduling").checked, enable_scheduling);
    assert.equal(h.get("#btnHealerSave").disabled, true);
    assert.doesNotMatch(h.get("#healerConfigHint").textContent, /未保存/);
  }
  assert.equal(h.requests("/api/sub2/healer/config").length, 0);
  assert.equal(h.requests("/api/sub2/healer/run").length, 0);
});

for (const enable_scheduling of [true, false]) {
  test(`scheduling-only draft ${enable_scheduling} survives SSE, submits a boolean and reloads saved settings`, async () => {
    const h = harness();
    await h.open([], status({ enable_scheduling: !enable_scheduling }));
    await h.fire("#healerEnableScheduling", "change", { checked: enable_scheduling });
    assert.equal(h.get("#btnHealerSave").disabled, false);
    assert.match(h.get("#healerConfigHint").textContent, /未保存/);
    const changed = status({ enable_scheduling: !enable_scheduling, processed: 1 });
    h.push(changed);
    assert.equal(h.get("#healerEnableScheduling").checked, enable_scheduling);
    h.respond("/api/sub2/healer", snapshot([], changed));
    await tick();
    assert.equal(h.get("#healerEnableScheduling").checked, enable_scheduling);
    const save = h.fire("#healerConfigForm", "submit");
    const request = h.requests("/api/sub2/healer/config")[0];
    assert.equal(request.init.method, "POST");
    assert.deepEqual(JSON.parse(request.init.body), { enabled: false, enable_scheduling, interval_seconds: 300, concurrency: 3 });
    assert.equal(h.get("#healerEnableScheduling").disabled, true);
    await h.fire("#healerConfigForm", "submit");
    assert.equal(h.requests("/api/sub2/healer/config").length, 1);
    const saved = status({ enable_scheduling });
    h.respond(request.url, { ok: true, healer: saved });
    await save;
    h.respond("/api/sub2/healer", snapshot([], saved));
    await tick();
    assert.equal(h.get("#healerEnableScheduling").checked, enable_scheduling);
    assert.equal(h.get("#healerEnableScheduling").disabled, false);
    assert.equal(h.get("#btnHealerSave").disabled, true);
    assert.doesNotMatch(h.get("#healerConfigHint").textContent, /未保存/);
    assert.equal(h.requests("/api/sub2/healer/run").length, 0);
    const reloaded = harness();
    await reloaded.open([], saved);
    assert.equal(reloaded.get("#healerEnableScheduling").checked, enable_scheduling);
    assert.equal(reloaded.get("#btnHealerSave").disabled, true);
    assert.equal(reloaded.requests("/api/sub2/healer/config").length, 0);
    assert.equal(h.storage.size, 0);
    assert.equal(reloaded.storage.size, 0);
  });

  test(`failed scheduling save retains the ${enable_scheduling} draft through refresh and SSE for retry`, async () => {
    const h = harness();
    const saved = status({ enable_scheduling: !enable_scheduling });
    await h.open([], saved);
    await h.fire("#healerEnableScheduling", "input", { checked: enable_scheduling });
    const save = h.fire("#healerConfigForm", "submit");
    h.respond("/api/sub2/healer/config", { ok: false, error: "保存失败，请重试" }, 500);
    await save;
    h.respond("/api/sub2/healer", snapshot([], saved));
    await tick();
    const changed = { ...saved, processed: 1 };
    h.push(changed);
    h.respond("/api/sub2/healer", snapshot([], changed));
    await tick();
    assert.equal(h.get("#healerEnableScheduling").checked, enable_scheduling);
    assert.equal(h.get("#healerEnableScheduling").disabled, false);
    assert.equal(h.get("#btnHealerSave").disabled, false);
    assert.match(h.get("#healerConfigHint").textContent, /未保存/);
    assert.match(h.get("#healerError").textContent, /保存失败/);
    const retry = h.fire("#healerConfigForm", "submit");
    assert.equal(JSON.parse(h.requests("/api/sub2/healer/config").at(-1).init.body).enable_scheduling, enable_scheduling);
    const retried = status({ enable_scheduling });
    h.respond("/api/sub2/healer/config", { ok: true, healer: retried });
    await retry;
    h.respond("/api/sub2/healer", snapshot([], retried));
    await tick();
    assert.equal(h.get("#healerEnableScheduling").checked, enable_scheduling);
    assert.equal(h.get("#btnHealerSave").disabled, true);
    assert.doesNotMatch(h.get("#healerConfigHint").textContent, /未保存/);
  });
}

test("config rejects empty, fractional and out-of-range integers without sending requests", async () => {
  const h = harness();
  await h.open();
  for (const [interval, concurrency] of [["", "3"], ["59", "3"], ["3601", "3"], ["60.5", "3"],
    ["300", "0"], ["300", "9"], ["300", "1.5"], ["300", ""], ["abc", "3"]]) {
    await h.fire("#healerInterval", "input", { value: interval });
    await h.fire("#healerConcurrency", "input", { value: concurrency });
    await h.fire("#healerConfigForm", "submit");
    assert.equal(h.requests("/api/sub2/healer/config").length, 0);
    assert.match(h.get("#healerError").textContent, /60–3600.*1–8/);
  }
});

test("config accepts both integer boundaries and a failed save keeps the editable draft", async () => {
  const h = harness();
  await h.open();
  for (const [interval_seconds, concurrency] of [[60, 1], [3600, 8]]) {
    await h.fire("#healerInterval", "input", { value: String(interval_seconds) });
    await h.fire("#healerConcurrency", "input", { value: String(concurrency) });
    const save = h.fire("#healerConfigForm", "submit");
    const request = h.requests("/api/sub2/healer/config").at(-1);
    assert.deepEqual(JSON.parse(request.init.body), { enabled: false, enable_scheduling: false, interval_seconds, concurrency });
    h.respond(request.url, { ok: false, error: "保存失败，请重试" }, 500);
    await save;
    h.respond("/api/sub2/healer", snapshot());
    await tick();
    assert.equal(h.get("#healerInterval").value, String(interval_seconds));
    assert.equal(h.get("#healerConcurrency").value, String(concurrency));
    assert.equal(h.get("#healerInterval").disabled, false);
    assert.equal(h.get("#btnHealerSave").disabled, false);
    assert.match(h.get("#healerConfigHint").textContent, /未保存/);
    assert.match(h.get("#healerError").textContent, /保存失败/);
  }
});

test("sync and stop use the exact API and display busy feedback without losing the selection", async () => {
  const h = harness();
  await h.open([record("1")]);
  await h.fire('[data-healer-id="1"]', "change", { checked: true });
  let action = h.fire("#btnHealerSync");
  assert.deepEqual(JSON.parse(h.requests("/api/sub2/healer/run")[0].init.body), { mode: "sync" });
  h.respond("/api/sub2/healer/run", { ok: false, busy: true, error: "有其他业务任务运行" }, 409);
  await action;
  h.respond("/api/sub2/healer", snapshot([record("1")]));
  await tick();
  assert.match(h.get("#healerError").textContent, /任务忙.*有其他业务任务运行/);
  assert.equal(h.get('[data-healer-id="1"]').checked, true);
  assert.equal(h.get("#btnHealerSync").disabled, false);
  const running = status({ active: true, phase: "syncing" });
  h.push(running);
  h.respond("/api/sub2/healer", snapshot([record("1")], running));
  await tick();
  action = h.fire("#btnHealerStop");
  assert.deepEqual(JSON.parse(h.requests("/api/sub2/healer/stop")[0].init.body), {});
  const stopping = { ...running, phase: "stopping" };
  h.respond("/api/sub2/healer/stop", { ok: true, healer: stopping });
  await action;
  h.respond("/api/sub2/healer", snapshot([record("1")], stopping));
  await tick();
  assert.equal(h.get("#btnHealerStop").disabled, true);
  assert.match(h.get("#healerStatus").textContent, /正在停止/);
  assert.match(h.get("#healerNotice").textContent, /已请求停止/);
});

test("a newer SSE completion beats an older start response", async () => {
  const h = harness();
  await h.open();
  const action = h.fire("#btnHealerSync");
  const finished = status({ last_run_at: "2030-03-17T12:00:00Z" });
  h.push(finished);
  h.respond("/api/sub2/healer/run", { ok: true, healer: status({ active: true, phase: "syncing" }) });
  await action;
  assert.match(h.get("#healerStatus").textContent, /空闲/);
  h.respond("/api/sub2/healer", snapshot([], finished));
  await tick();
  assert.equal(h.get("#btnHealerSync").disabled, false);
});

test("untrusted record, count and error text is escaped; extra secret fields never render", async () => {
  const h = harness();
  const attack = '<img src=x onerror="alert(1)">';
  await h.open([record("1", { email: attack, workspace_id: attack, message: attack,
    access_token: "never-render-access", refresh_token: "never-render-refresh", password: "never-render-password" })],
    status({ last_error: attack }));
  assert.equal(h.get("#tab-healer").querySelector("img"), null);
  assert.ok(h.get("#healerTbody").textContent.includes(attack));
  assert.ok(h.get("#healerTbody").innerHTML.includes("&lt;img"));
  assert.equal(h.get("#healerError").textContent, attack);
  assert.doesNotMatch(h.get("#tab-healer").textContent, /never-render/);
  const refresh = h.fire("#btnHealerRefresh");
  h.respond("/api/sub2/healer", { ...snapshot(), counts: { [attack]: 1 } });
  await refresh;
  assert.ok(h.get("#healerCounts").textContent.includes(attack));
  assert.equal(h.get("#healerCounts").querySelector("img"), null);
});

test("GET failure ends loading with a retry path, without an automatic retry loop", async () => {
  const h = harness();
  h.push(status());
  await h.fire('[data-tab="healer"]');
  h.respond("/api/sub2/healer", { ok: false, error: "诊断暂不可用" }, 503);
  await tick();
  assert.match(h.get("#healerError").textContent, /诊断暂不可用/);
  assert.equal(h.get("#btnHealerRefresh").disabled, false);
  assert.equal(h.requests("/api/sub2/healer").length, 1);
  const refresh = h.fire("#btnHealerRefresh");
  h.respond("/api/sub2/healer", snapshot());
  await refresh;
  assert.equal(h.get("#healerError").hidden, true);
  assert.match(h.get("#healerTbody").textContent, /暂无诊断记录/);
});

test("cooldown expiry refreshes once when visible and hidden tabs cancel their timers", async () => {
  const h = harness();
  const cooling = record("1", { can_heal: false, next_attempt_at: 1900000002 });
  await h.open([cooling]);
  assert.equal(h.get('[data-healer-id="1"]').disabled, true);
  assert.equal(h.timers.size, 1);
  const [timerId, timer] = [...h.timers][0];
  assert.equal(timer.ms, 2000);
  h.timers.delete(timerId);
  h.advance(2001);
  const refresh = timer.fn();
  h.respond("/api/sub2/healer", snapshot([{ ...cooling, can_heal: true }]));
  await refresh;
  assert.equal(h.get('[data-healer-id="1"]').disabled, false);
  assert.equal(h.timers.size, 0);
  const next = h.fire("#btnHealerRefresh");
  h.respond("/api/sub2/healer", snapshot([record("1", { can_heal: false, next_attempt_at: 1900000900 })]));
  await next;
  assert.equal(h.timers.size, 1);
  await h.fire('[data-tab="mothers"]');
  assert.equal(h.timers.size, 0);
});

test("document visibility prevents background reads and resumes a single fresh snapshot", async () => {
  const h = harness();
  await h.open([record("1")]);
  h.document.hidden = true;
  await h.fire(h.document, "visibilitychange");
  h.push(status({ processed: 1 }));
  assert.equal(h.requests("/api/sub2/healer").length, 1);
  h.document.hidden = false;
  await h.fire(h.document, "visibilitychange");
  assert.equal(h.requests("/api/sub2/healer").length, 2);
});

const visibleHealerIds = (h) => Array.from(h.get("#healerTbody").querySelectorAll("[data-healer-id]"),
  (input) => input.getAttribute("data-healer-id"));

test("status dropdown includes every diagnosis and filters login failures without changing the snapshot", async () => {
  const h = harness();
  const states = ["healthy", "needs_relogin", "pending_apply", "pending_verification", "multi_workspace", "missing_local",
    "locally_deleted", "identity_mismatch", "ambiguous", "missing_material", "remote_deleted", "deactivated", "rate_limited", "error"];
  const rows = states.map((state, i) => record(String(i + 1), { state }));
  await h.open(rows);
  const options = Array.from(h.get("#healerFilter").options);
  assert.deepEqual(options.map((option) => option.value), ["all", "can_heal", ...states]);
  assert.equal(options[0].textContent, "全部状态");
  assert.equal(options[1].textContent, "仅可自愈");
  assert.equal(options.find((option) => option.value === "needs_relogin").textContent, "登录失效");
  for (const [i, state] of states.entries()) {
    await h.fire("#healerFilter", "change", { value: state });
    assert.deepEqual(visibleHealerIds(h), [String(i + 1)]);
    assert.match(h.get("#healerSelection").textContent, /显示 1 \/ 总 14 条/);
  }
  await h.fire("#healerFilter", "change", { value: "all" });
  assert.deepEqual(visibleHealerIds(h), rows.map((row) => row.remote_id));
  assert.equal(h.requests("/api/sub2/healer").length, 1, "filtering is local");
  assert.equal(h.requests("/api/sub2/healer/run").length, 0);
});

test("search combines with status across email, exact remote ID text and workspace; reset restores all rows", async () => {
  const h = harness();
  const rows = [record("9007199254740993", { email: "Alpha@example.test", workspace_id: "workspace-east" }),
    record("9007199254740992", { email: "beta@example.test", workspace_id: "workspace-west", state: "pending_apply" }),
    record("3", { email: "Alpha2@example.test", workspace_id: "workspace-east", state: "healthy", can_heal: false })];
  await h.open(rows);
  await h.fire("#healerSearch", "input", { value: "  ALPHA  " });
  assert.deepEqual(visibleHealerIds(h), [rows[0].remote_id, "3"]);
  await h.fire("#healerFilter", "change", { value: "needs_relogin" });
  assert.deepEqual(visibleHealerIds(h), [rows[0].remote_id]);
  await h.fire("#healerSearch", "input", { value: "workspace-west" });
  assert.deepEqual(visibleHealerIds(h), []);
  assert.match(h.get("#healerTbody").textContent, /没有匹配的账号.*清除筛选/);
  assert.match(h.get("#healerSelection").textContent, /显示 0 \/ 总 3 条 · 当前可自愈 0 条 · 已选 0 条/);
  assert.equal(h.get("#healerSelectAll").disabled, true);
  assert.equal(h.get("#btnHealerRun").disabled, true);
  await h.fire("#healerFilter", "change", { value: "all" });
  assert.deepEqual(visibleHealerIds(h), [rows[1].remote_id]);
  await h.fire("#healerSearch", "input", { value: "9007199254740993" });
  assert.deepEqual(visibleHealerIds(h), [rows[0].remote_id]);
  await h.fire("#healerSearch", "input", { value: '<img src=x onerror="alert(1)">' });
  assert.deepEqual(visibleHealerIds(h), []);
  assert.equal(h.get("#tab-healer").querySelector("img"), null);
  await h.fire("#btnHealerResetFilters");
  assert.equal(h.get("#healerFilter").value, "all");
  assert.equal(h.get("#healerSearch").value, "");
  assert.deepEqual(visibleHealerIds(h), rows.map((row) => row.remote_id));
  assert.equal(h.get("#btnHealerResetFilters").disabled, true);
  assert.equal(h.requests("/api/sub2/healer").length, 1);
});

test("filter and search prune hidden selections, preserve visible selections, and never restore cleared choices", async () => {
  const h = harness();
  await h.open([record("1"), record("2", { state: "pending_apply" }), record("3")]);
  await h.fire("#healerSelectAll", "change", { checked: true });
  assert.match(h.get("#healerSelection").textContent, /已选 3 条/);
  await h.fire("#healerFilter", "change", { value: "needs_relogin" });
  assert.deepEqual(visibleHealerIds(h), ["1", "3"]);
  assert.match(h.get("#healerSelection").textContent, /当前可自愈 2 条 · 已选 2 条/);
  assert.equal(h.get("#healerSelectAll").checked, true);
  await h.fire("#healerSearch", "input", { value: "account3@" });
  assert.match(h.get("#healerSelection").textContent, /当前可自愈 1 条 · 已选 1 条/);
  await h.fire("#btnHealerResetFilters");
  assert.equal(h.get('[data-healer-id="1"]').checked, false);
  assert.equal(h.get('[data-healer-id="2"]').checked, false);
  assert.equal(h.get('[data-healer-id="3"]').checked, true);
  assert.equal(h.get("#healerSelectAll").indeterminate, true);
  await h.fire("#healerSearch", "input", { value: "no-matching-account" });
  await h.fire("#btnHealerRun");
  assert.equal(h.requests("/api/sub2/healer/run").length, 0);
  await h.fire("#btnHealerResetFilters");
  assert.match(h.get("#healerSelection").textContent, /已选 0 条/);
});

test("select all and heal only include visible eligible records, excluding cooled login failures", async () => {
  const h = harness();
  const rows = [record("1"), record("2", { state: "pending_verification" }),
    record("3", { next_attempt_at: 1900000900 }), record("4", { email: "different@example.test" }),
    record("5", { can_heal: false }), record("6", { state: "healthy" })];
  await h.open(rows);
  await h.fire("#healerFilter", "change", { value: "needs_relogin" });
  await h.fire("#healerSearch", "input", { value: "account" });
  assert.deepEqual(visibleHealerIds(h), ["1", "3", "5"]);
  await h.fire("#healerSelectAll", "change", { checked: true });
  assert.match(h.get("#healerSelection").textContent, /显示 3 \/ 总 6 条 · 当前可自愈 1 条 · 已选 1 条/);
  assert.equal(h.get('[data-healer-id="3"]').checked, false);
  assert.equal(h.get('[data-healer-id="5"]').checked, false);
  const action = h.fire("#btnHealerRun");
  const request = h.requests("/api/sub2/healer/run")[0];
  assert.deepEqual(JSON.parse(request.init.body), { mode: "heal", remote_ids: ["1"] });
  h.respond(request.url, { ok: true, healer: status() });
  await action;
  h.respond("/api/sub2/healer", snapshot(rows));
  await tick();
  assert.equal(h.get("#healerFilter").value, "needs_relogin");
  assert.equal(h.get("#healerSearch").value, "account");
  assert.match(h.get("#healerSelection").textContent, /已选 0 条/);
});

test("heal revalidates visibility even if selection pruning was deferred while the document was hidden", async () => {
  const h = harness();
  const rows = [record("1"), record("2", { state: "pending_apply" })];
  await h.open(rows);
  await h.fire("#healerSelectAll", "change", { checked: true });
  h.document.hidden = true;
  await h.fire("#healerFilter", "change", { value: "pending_apply" });
  assert.match(h.get("#healerSelection").textContent, /已选 2 条/, "rendering and pruning have not run");
  h.document.hidden = false;
  const action = h.fire("#btnHealerRun");
  const request = h.requests("/api/sub2/healer/run")[0];
  assert.deepEqual(JSON.parse(request.init.body), { mode: "heal", remote_ids: ["2"] });
  h.respond(request.url, { ok: true, healer: status() });
  await action;
  h.respond("/api/sub2/healer", snapshot(rows));
  await tick();
});

test("hidden multi-workspace rows still block their email in status, search and only-healable views", async () => {
  const h = harness();
  const rows = [record("1", { email: "shared@example.test", state: "multi_workspace", workspace_id: "hidden-space" }),
    record("2", { email: "shared@example.test", workspace_id: "visible-space" }),
    record("3", { state: "pending_apply" }), record("4", { state: "pending_verification", schedulable: false }),
    record("5", { next_attempt_at: 1900000900 })];
  await h.open(rows);
  await h.fire("#healerFilter", "change", { value: "needs_relogin" });
  await h.fire("#healerSearch", "input", { value: "visible-space" });
  assert.deepEqual(visibleHealerIds(h), ["2"]);
  assert.equal(h.get('[data-healer-id="2"]').disabled, true);
  assert.equal(h.get("#healerSelectAll").disabled, true);
  await h.fire("#btnHealerRun");
  assert.equal(h.requests("/api/sub2/healer/run").length, 0);
  await h.fire("#healerFilter", "change", { value: "can_heal" });
  assert.deepEqual(visibleHealerIds(h), []);
  await h.fire("#healerSearch", "input", { value: "" });
  assert.deepEqual(visibleHealerIds(h), ["3", "4"]);
  assert.match(h.get("#healerTbody").textContent, /已停用/);
  assert.doesNotMatch(h.get("#healerTbody").textContent, /保持停用/);
  await h.fire("#healerSelectAll", "change", { checked: true });
  assert.match(h.get("#healerSelection").textContent, /显示 2 \/ 总 5 条 · 当前可自愈 2 条 · 已选 2 条/);
});

test("SSE snapshots, manual refresh and tab changes preserve filters while pruning newly hidden selections", async () => {
  const h = harness();
  const rows = [record("1", { email: "wanted@example.test" }), record("2", { state: "healthy", can_heal: false })];
  await h.open(rows);
  await h.fire("#healerFilter", "change", { value: "needs_relogin" });
  await h.fire("#healerSearch", "input", { value: "wanted" });
  await h.fire("#healerSelectAll", "change", { checked: true });
  const changed = status({ processed: 1 });
  h.push(changed);
  const nextRows = [{ ...rows[0], state: "healthy", can_heal: false }, record("3", { email: "wanted3@example.test" }), rows[1]];
  h.respond("/api/sub2/healer", snapshot(nextRows, changed));
  await tick();
  assert.deepEqual(visibleHealerIds(h), ["3"]);
  assert.match(h.get("#healerSelection").textContent, /显示 1 \/ 总 3 条 · 当前可自愈 1 条 · 已选 0 条/);
  assert.equal(h.get("#healerFilter").value, "needs_relogin");
  assert.equal(h.get("#healerSearch").value, "wanted");
  await h.fire('[data-tab="mothers"]');
  await h.fire('[data-tab="healer"]');
  h.respond("/api/sub2/healer", snapshot(nextRows, changed));
  await tick();
  const refresh = h.fire("#btnHealerRefresh");
  h.respond("/api/sub2/healer", snapshot(nextRows, changed));
  await refresh;
  assert.equal(h.get("#healerFilter").value, "needs_relogin");
  assert.equal(h.get("#healerSearch").value, "wanted");
  assert.deepEqual(visibleHealerIds(h), ["3"]);
  const row = h.get("#healerTbody").children[0];
  const parses = h.document.parses;
  h.push(changed, { stats: { total: 999 } });
  assert.equal(h.document.parses, parses);
  assert.equal(h.get("#healerTbody").children[0], row);
  assert.equal(h.requests("/api/sub2/healer").length, 4);
});

function missingRecord(cred_id, overrides = {}) {
  return { cred_id, email: `${cred_id}@example.test`, workspace_id: "workspace-a",
    can_push: true, message: "远端无此邮箱，可手动推送", ...overrides };
}

function missingData(records, overrides = {}) {
  return { missing_records: records, missing_ready: true, missing_error: "", ...overrides };
}

const visibleMissingIds = (h) => Array.from(h.get("#healerMissingTbody").querySelectorAll("[data-healer-cred-id]"),
  (input) => input.getAttribute("data-healer-cred-id"));

test("missing view requires a confirmed inventory, exposes the sync entry and distinguishes unready from empty", async () => {
  const h = harness();
  await h.open();
  await h.fire("#btnHealerMissingView");
  assert.equal(h.get("#healerRemoteTableWrap").hidden, true);
  assert.equal(h.get("#healerMissingTableWrap").hidden, false);
  assert.equal(h.get("#healerFilterField").hidden, true);
  assert.equal(h.get("#btnHealerRun").hidden, true);
  assert.equal(h.get("#btnHealerPushMissing").hidden, false);
  assert.equal(h.get("#btnHealerPushMissing").disabled, true);
  assert.equal(h.get("#healerMissingSelectAll").disabled, true);
  assert.match(h.get("#healerMissingStatus").textContent, /请先同步诊断，确认远端完整列表/);
  assert.match(h.get("#healerMissingTbody").textContent, /缺失尚未确认/);
  assert.doesNotMatch(h.get("#healerMissingTbody").textContent, /没有本地未推送账号/);
  await h.fire("#btnHealerPushMissing");
  assert.equal(h.requests("/api/sub2/healer/push-missing").length, 0);
  assert.equal(h.get("#btnHealerSync").disabled, false);
  const action = h.fire("#btnHealerSync");
  assert.deepEqual(JSON.parse(h.requests("/api/sub2/healer/run")[0].init.body), { mode: "sync" });
  const running = status({ active: true, phase: "syncing" });
  h.respond("/api/sub2/healer/run", { ok: true, started: true, healer: running });
  await action;
  h.respond("/api/sub2/healer", snapshot([], running));
  await tick();
  h.push(status());
  h.respond("/api/sub2/healer", snapshot([], status(), missingData([])));
  await tick();
  assert.equal(h.get("#healerMissingStatus").hidden, true);
  assert.match(h.get("#healerMissingTbody").textContent, /没有本地未推送账号/);
  assert.match(h.get("#healerSelection").textContent, /显示 0 \/ 总 0 条 · 当前可推送 0 条 · 已选 0 条/);
});

test("missing rows use backend can_push, local credential labels and escaped reasons without displaying secrets", async () => {
  const h = harness();
  const attack = '<img src=x onerror="alert(1)">';
  const rows = [missingRecord('cred-"A', { email: attack, workspace_id: attack, message: attack,
    access_token: "do-not-display-access", refresh_token: "do-not-display-refresh", password: "do-not-display-password" }),
    missingRecord("blocked-material", { can_push: false, message: "缺少完整 OAuth 凭证，请先获取凭证" }),
    missingRecord("blocked-multi", { can_push: false, message: "同邮箱多空间，跳过补推" }),
    missingRecord("blocked-running", { can_push: false, message: "本地账号有任务运行，请稍后重试" })];
  await h.open([], status(), missingData(rows));
  await h.fire("#btnHealerMissingView");
  assert.match(h.get("#healerMissingTableWrap").textContent, /本地凭证/);
  assert.doesNotMatch(h.get("#healerMissingTableWrap").textContent, /远端 ID|do-not-display/);
  assert.equal(h.get("#healerMissingTableWrap").querySelector("img"), null);
  assert.ok(h.get("#healerMissingTbody").innerHTML.includes("&lt;img"));
  assert.ok(h.get("#healerMissingTbody").innerHTML.includes("&quot;A"));
  assert.match(h.get("#healerMissingTbody").textContent, /缺少完整 OAuth.*同邮箱多空间，跳过补推/s);
  const checkboxes = Array.from(h.get("#healerMissingTbody").querySelectorAll("[data-healer-cred-id]"));
  assert.deepEqual(checkboxes.map((input) => input.disabled), [false, true, true, true]);
  await h.fire("#healerMissingSelectAll", "change", { checked: true });
  assert.match(h.get("#healerSelection").textContent, /当前可推送 1 条 · 已选 1 条/);
  await h.fire("#btnHealerClear");
  await h.fire("#btnHealerPushMissing");
  assert.equal(h.requests("/api/sub2/healer/push-missing").length, 0);
  assert.match(h.get("#healerError").textContent, /空选择不会执行全量推送/);
});

test("missing search covers email, workspace and credential ID, prunes hidden choices and resets locally", async () => {
  const h = harness();
  const rows = [missingRecord("cred-alpha", { email: "Alpha@example.test", workspace_id: "space-east" }),
    missingRecord("cred-beta", { workspace_id: "space-west" }), missingRecord("cred-blocked", { can_push: false })];
  await h.open([], status(), missingData(rows));
  await h.fire("#btnHealerMissingView");
  await h.fire("#healerMissingSelectAll", "change", { checked: true });
  await h.fire("#healerSearch", "input", { value: "  ALPHA@  " });
  assert.deepEqual(visibleMissingIds(h), ["cred-alpha"]);
  assert.match(h.get("#healerSelection").textContent, /显示 1 \/ 总 3 条 · 当前可推送 1 条 · 已选 1 条/);
  await h.fire("#healerSearch", "input", { value: "space-west" });
  assert.deepEqual(visibleMissingIds(h), ["cred-beta"]);
  assert.match(h.get("#healerSelection").textContent, /已选 0 条/);
  await h.fire("#healerSearch", "input", { value: "cred-alpha" });
  assert.deepEqual(visibleMissingIds(h), ["cred-alpha"]);
  assert.equal(h.get('[data-healer-cred-id="cred-alpha"]').checked, false);
  await h.fire("#healerSearch", "input", { value: "not-a-match" });
  assert.match(h.get("#healerMissingTbody").textContent, /没有匹配的本地凭证.*清除筛选/);
  await h.fire("#btnHealerPushMissing");
  assert.equal(h.requests("/api/sub2/healer/push-missing").length, 0);
  await h.fire("#btnHealerResetFilters");
  assert.equal(h.get("#healerSearch").value, "");
  assert.deepEqual(visibleMissingIds(h), rows.map((row) => row.cred_id));
  assert.match(h.get("#healerSelection").textContent, /已选 0 条/);
  assert.equal(h.requests("/api/sub2/healer").length, 1);
});

test("view switches isolate same-looking remote and credential IDs, clear choices and preserve each view's filters", async () => {
  const h = harness();
  const rows = [missingRecord("1", { email: "same@example.test" })];
  // The backend owns missing-email diagnosis; the frontend must not infer it from remote rows.
  await h.open([record("1", { email: "same@example.test" })], status(), missingData(rows));
  await h.fire("#healerFilter", "change", { value: "needs_relogin" });
  await h.fire("#healerSearch", "input", { value: "same" });
  await h.fire("#healerSelectAll", "change", { checked: true });
  await h.fire("#btnHealerPushMissing");
  assert.equal(h.requests("/api/sub2/healer/push-missing").length, 0);
  await h.fire("#btnHealerMissingView");
  assert.equal(h.get("#healerSearch").value, "");
  assert.equal(h.get('[data-healer-cred-id="1"]').checked, false);
  assert.equal(h.get('[data-healer-cred-id="1"]').disabled, false);
  await h.fire("#btnHealerRun");
  assert.equal(h.requests("/api/sub2/healer/run").length, 0);
  await h.fire("#healerSearch", "input", { value: "workspace-a" });
  await h.fire("#healerMissingSelectAll", "change", { checked: true });
  assert.match(h.get("#healerSelection").textContent, /已选 1 条/);
  await h.fire("#btnHealerRemoteView");
  assert.equal(h.get("#healerFilter").value, "needs_relogin");
  assert.equal(h.get("#healerSearch").value, "same");
  assert.equal(h.get('[data-healer-id="1"]').checked, false);
  await h.fire("#btnHealerMissingView");
  assert.equal(h.get("#healerSearch").value, "workspace-a");
  assert.equal(h.get('[data-healer-cred-id="1"]').checked, false);
  await h.fire("#btnHealerResetFilters");
  await h.fire("#btnHealerRemoteView");
  assert.equal(h.get("#healerFilter").value, "needs_relogin");
  assert.equal(h.get("#healerSearch").value, "same");
});

test("push sends only visible selected credential strings and suppresses duplicate and cross-mode actions", async () => {
  const h = harness();
  const rows = [missingRecord("cred-A:9007199254740993", { workspace_id: "east" }),
    missingRecord("cred-B", { workspace_id: "west" }), missingRecord("cred-C", { workspace_id: "east", can_push: false })];
  await h.open([], status(), missingData(rows));
  await h.fire("#btnHealerMissingView");
  await h.fire("#healerSearch", "input", { value: "east" });
  await h.fire("#healerMissingSelectAll", "change", { checked: true });
  const action = h.fire("#btnHealerPushMissing");
  await h.fire("#btnHealerPushMissing");
  await h.fire("#btnHealerSync");
  await h.fire("#btnHealerRun");
  assert.equal(h.requests("/api/sub2/healer/push-missing").length, 1);
  assert.equal(h.requests("/api/sub2/healer/run").length, 0);
  const request = h.requests("/api/sub2/healer/push-missing")[0];
  assert.equal(request.init.method, "POST");
  assert.deepEqual(JSON.parse(request.init.body), { credential_ids: ["cred-A:9007199254740993"] });
  assert.equal(h.get("#healerMissingSelectAll").disabled, true);
  assert.equal(h.get('[data-healer-cred-id="cred-A:9007199254740993"]').disabled, true);
  assert.equal(h.get("#btnHealerPushMissing").disabled, true);
  const running = status({ active: true, phase: "pushing", total: 1 });
  h.respond(request.url, { ok: true, started: true, healer: running });
  await action;
  h.respond("/api/sub2/healer", snapshot([], running, missingData(rows)));
  await tick();
  assert.match(h.get("#healerStatus").textContent, /补推中/);
  assert.match(h.get("#healerProgress").textContent, /进度 0\/1/);
  assert.match(h.get("#healerSelection").textContent, /已选 0 条/);
  assert.match(h.get("#healerNotice").textContent, /补推已启动/);
  assert.equal(h.get("#btnHealerStop").disabled, false);
  const stop = h.fire("#btnHealerStop");
  const stopping = { ...running, phase: "stopping" };
  h.respond("/api/sub2/healer/stop", { ok: true, healer: stopping });
  await stop;
  h.respond("/api/sub2/healer", snapshot([], stopping, missingData(rows)));
  await tick();
  assert.match(h.get("#healerStatus").textContent, /正在停止/);
  assert.equal(h.get("#btnHealerStop").disabled, true);
});

test("missing loading and running jobs block row selection, select-all and push even through direct handlers", async () => {
  const h = harness();
  const rows = [missingRecord("cred-a")];
  await h.open([], status(), missingData(rows));
  await h.fire("#btnHealerMissingView");
  const refresh = h.fire("#btnHealerRefresh");
  assert.equal(h.get('[data-healer-cred-id="cred-a"]').disabled, true);
  assert.equal(h.get("#healerMissingSelectAll").disabled, true);
  assert.equal(h.get("#btnHealerPushMissing").disabled, true);
  await h.fire('[data-healer-cred-id="cred-a"]', "change", { checked: true });
  await h.fire("#healerMissingSelectAll", "change", { checked: true });
  await h.fire("#btnHealerPushMissing");
  assert.equal(h.requests("/api/sub2/healer/push-missing").length, 0);
  h.respond("/api/sub2/healer", snapshot([], status(), missingData(rows)));
  await refresh;
  assert.match(h.get("#healerSelection").textContent, /已选 0 条/);
  const running = status({ active: true, phase: "pushing", total: 1 });
  h.push(running);
  h.respond("/api/sub2/healer", snapshot([], running, missingData(rows)));
  await tick();
  assert.equal(h.get('[data-healer-cred-id="cred-a"]').disabled, true);
  await h.fire('[data-healer-cred-id="cred-a"]', "change", { checked: true });
  await h.fire("#healerMissingSelectAll", "change", { checked: true });
  await h.fire("#btnHealerPushMissing");
  assert.equal(h.requests("/api/sub2/healer/push-missing").length, 0);
  assert.match(h.get("#healerSelection").textContent, /已选 0 条/);
});

test("mapping view selects only backend-approved rows and posts the exact repair scope", async () => {
  const h = harness();
  const rows = [
    record("101", { bound_remote_id: "99", can_repair_mapping: true, mapping_message: "旧 ID 已消失，可核验" }),
    record("102", { bound_remote_id: "98", can_repair_mapping: false, mapping_message: "未确认当前空间成员，跳过" }),
  ];
  await h.open(rows);
  await h.fire("#btnHealerMappingView");
  assert.equal(h.get("#btnHealerMappingView").classList.contains("active"), true);
  assert.equal(h.get('[data-healer-id="101"]').disabled, false);
  assert.equal(h.get('[data-healer-id="102"]').disabled, true);
  assert.equal(h.get("#btnHealerRepair").hidden, false);
  await h.fire('[data-healer-id="101"]', "change", { checked: true });
  const action = h.fire("#btnHealerRepair");
  const request = h.requests("/api/sub2/healer/repair-mappings")[0];
  assert.ok(request);
  assert.deepEqual(JSON.parse(request.init.body), { remote_ids: ["101"] });
  const running = status({ active: true, phase: "repairing_mappings", total: 1, mapping_run_id: "run-1" });
  h.respond(request.url, { ok: true, started: true, healer: running });
  await action;
  assert.match(h.get("#healerProgress").textContent, /审计批次 run-1/);
  assert.equal(h.requests("/api/sub2/healer/run").length, 0);
});

test("identity mismatch stays out of ordinary healing and mapping requires explicit approval", async () => {
  const h = harness();
  await h.open([record("201", { state: "identity_mismatch", can_heal: true, can_repair_mapping: false,
    mapping_message: "同邮箱多空间，跳过" })]);
  assert.equal(h.get('[data-healer-id="201"]').disabled, true);
  assert.equal(h.get("#btnHealerRun").disabled, true);
  await h.fire("#btnHealerMappingView");
  assert.equal(h.get("#btnHealerRepair").disabled, true);
  await h.fire("#btnHealerRepair");
  assert.equal(h.requests("/api/sub2/healer/repair-mappings").length, 0);
});

test("missing readiness loss and GET failures invalidate stale choices and show the backend reason safely", async () => {
  const h = harness();
  const rows = [missingRecord("cred-a")];
  const error = '远端账号缺少邮箱，无法确认缺失 <img src=x onerror="alert(1)">';
  await h.open([], status(), missingData(rows));
  await h.fire("#btnHealerMissingView");
  await h.fire("#healerMissingSelectAll", "change", { checked: true });
  let refresh = h.fire("#btnHealerRefresh");
  h.respond("/api/sub2/healer", snapshot([], status(), missingData(rows, { missing_ready: false, missing_error: error })));
  await refresh;
  assert.equal(h.get("#healerMissingStatus").textContent, error);
  assert.equal(h.get("#healerMissingStatus").querySelector("img"), null);
  assert.equal(h.get('[data-healer-cred-id="cred-a"]').disabled, true);
  assert.match(h.get("#healerSelection").textContent, /当前可推送 0 条 · 已选 0 条/);
  await h.fire("#btnHealerPushMissing");
  assert.equal(h.requests("/api/sub2/healer/push-missing").length, 0);
  refresh = h.fire("#btnHealerRefresh");
  h.respond("/api/sub2/healer", snapshot([], status(), missingData(rows)));
  await refresh;
  await h.fire("#healerMissingSelectAll", "change", { checked: true });
  refresh = h.fire("#btnHealerRefresh");
  h.respond("/api/sub2/healer", { ok: false, error: "读取失败" }, 503);
  await refresh;
  assert.equal(h.get("#btnHealerPushMissing").disabled, true);
  assert.match(h.get("#healerSelection").textContent, /当前可推送 0 条 · 已选 0 条/);
  assert.match(h.get("#healerError").textContent, /读取失败/);
  assert.match(h.get("#healerMissingStatus").textContent, /缺失列表刷新失败/);
  assert.equal(h.get("#btnHealerRefresh").disabled, false);
});

test("SSE removes pushed or newly blocked missing selections while preserving search and a config draft", async () => {
  const h = harness();
  const rows = [missingRecord("cred-a"), missingRecord("cred-b"), missingRecord("other")];
  await h.open([], status(), missingData(rows));
  await h.fire("#btnHealerMissingView");
  await h.fire("#healerSearch", "input", { value: "cred-" });
  await h.fire("#healerMissingSelectAll", "change", { checked: true });
  await h.fire("#healerInterval", "input", { value: "600" });
  const finished = status({ processed: 2, total: 2, succeeded: 1, skipped: 1 });
  h.push(finished);
  h.respond("/api/sub2/healer", snapshot([record("22")], finished,
    missingData([{ ...rows[1], can_push: false, message: "同邮箱多空间，跳过补推" }, rows[2]])));
  await tick();
  assert.deepEqual(visibleMissingIds(h), ["cred-b"]);
  assert.equal(h.get('[data-healer-cred-id="cred-b"]').disabled, true);
  assert.match(h.get("#healerSelection").textContent, /显示 1 \/ 总 2 条 · 当前可推送 0 条 · 已选 0 条/);
  assert.equal(h.get("#healerSearch").value, "cred-");
  assert.equal(h.get("#healerInterval").value, "600");
  assert.match(h.get("#healerConfigHint").textContent, /未保存/);
  await h.fire("#btnHealerPushMissing");
  assert.equal(h.requests("/api/sub2/healer/push-missing").length, 0);
  const row = h.get("#healerMissingTbody").children[0];
  const parses = h.document.parses;
  h.push(finished, { stats: { total: 999 } });
  assert.equal(h.get("#healerMissingTbody").children[0], row);
  assert.equal(h.document.parses, parses);
  assert.equal(h.requests("/api/sub2/healer").length, 2);
});

test("push rechecks visible credential IDs even when hidden-document rendering left an older selection", async () => {
  const h = harness();
  const rows = [missingRecord("cred-a"), missingRecord("cred-b")];
  await h.open([], status(), missingData(rows));
  await h.fire("#btnHealerMissingView");
  await h.fire("#healerMissingSelectAll", "change", { checked: true });
  h.document.hidden = true;
  await h.fire("#healerSearch", "input", { value: "cred-b" });
  assert.match(h.get("#healerSelection").textContent, /已选 2 条/, "rendering has not pruned the selection yet");
  h.document.hidden = false;
  const action = h.fire("#btnHealerPushMissing");
  const request = h.requests("/api/sub2/healer/push-missing")[0];
  assert.deepEqual(JSON.parse(request.init.body), { credential_ids: ["cred-b"] });
  // An in-flight response must not restore a selection after switching modes.
  await h.fire("#btnHealerRemoteView");
  h.respond(request.url, { ok: true, started: true, healer: status({ active: true, phase: "pushing" }) });
  await action;
  h.respond("/api/sub2/healer", snapshot([], status(), missingData(rows)));
  await tick();
  assert.equal(h.get("#healerMissingTableWrap").hidden, true);
  await h.fire("#btnHealerMissingView");
  assert.equal(h.get("#healerSearch").value, "cred-b");
  assert.match(h.get("#healerSelection").textContent, /已选 0 条/);
});

test("busy push responses retain concrete feedback and preserve visible choices for a retry", async () => {
  const h = harness();
  const rows = [missingRecord("cred-a")];
  await h.open([], status(), missingData(rows));
  await h.fire("#btnHealerMissingView");
  await h.fire("#healerMissingSelectAll", "change", { checked: true });
  const action = h.fire("#btnHealerPushMissing");
  h.respond("/api/sub2/healer/push-missing", { ok: false, busy: true, error: "有其他业务任务运行，请稍后再试" }, 409);
  await action;
  h.respond("/api/sub2/healer", snapshot([], status(), missingData(rows)));
  await tick();
  assert.match(h.get("#healerError").textContent, /任务忙.*有其他业务任务运行/);
  assert.equal(h.get('[data-healer-cred-id="cred-a"]').checked, true);
  assert.equal(h.get("#btnHealerPushMissing").disabled, false);
  assert.equal(h.get("#btnHealerPushMissing").textContent, "推送已选缺失");
});

test("missing eligibility uses strict readiness and can_push booleans and never normalizes credential IDs", async () => {
  const h = harness();
  const rows = [missingRecord("cred-a"), missingRecord(" cred-b"), missingRecord("cred-c "),
    missingRecord(""), missingRecord(12), missingRecord("cred-d", { can_push: "true" })];
  await h.open([], status(), missingData(rows, { missing_ready: "true" }));
  await h.fire("#btnHealerMissingView");
  assert.match(h.get("#healerSelection").textContent, /当前可推送 0 条/);
  const refresh = h.fire("#btnHealerRefresh");
  h.respond("/api/sub2/healer", snapshot([], status(), missingData(rows)));
  await refresh;
  const inputs = Array.from(h.get("#healerMissingTbody").querySelectorAll("[data-healer-cred-id]"));
  assert.deepEqual(inputs.map((input) => input.disabled), [false, true, true, true, true, true]);
  assert.deepEqual(visibleMissingIds(h), ["cred-a", " cred-b", "cred-c ", "", "12", "cred-d"]);
  await h.fire("#healerMissingSelectAll", "change", { checked: true });
  assert.match(h.get("#healerSelection").textContent, /当前可推送 1 条 · 已选 1 条/);
});
