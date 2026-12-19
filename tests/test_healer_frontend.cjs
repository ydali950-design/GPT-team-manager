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
    last_error: "", last_run_at: "", enabled: false, interval_seconds: 300, concurrency: 3, ...overrides };
}

function record(remote_id, overrides = {}) {
  return { remote_id, email: `account${remote_id}@example.test`, workspace_id: "space-a", cred_id: `seat-${remote_id}`,
    state: "needs_relogin", message: "登录失效", schedulable: true, next_attempt_at: 0,
    last_healed_at: "", updated_at: "2030-03-17T12:00:00Z", can_heal: true, ...overrides };
}

function snapshot(records = [], healer = status()) {
  const counts = {};
  for (const row of records) counts[row.state] = (counts[row.state] || 0) + 1;
  return { ok: true, healer, records, counts };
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
    async open(records = [], healer = status()) {
      push(healer);
      await fire('[data-tab="healer"]');
      respond("/api/sub2/healer", snapshot(records, healer));
      await tick();
    },
  };
}

test("healer tab is lazy, patrol defaults off, and workbench cross-space / auto-push options are preserved", async () => {
  const h = harness();
  assert.equal(h.get("#healerEnabled").checked, false);
  assert.equal(h.get("#chkAllowCrossJoin").checked, false);
  assert.equal(h.get("#chkAutoSub2").checked, true);
  h.push(status());
  h.push(status({ active: true, phase: "syncing" }));
  assert.equal(h.requests("/api/sub2/healer").length, 0);
  await h.open();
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
  assert.match(h.get("#healerTbody").textContent, /已停用 · 保持停用/);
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
  assert.equal(h.get("#healerInterval").value, "600");
  assert.equal(h.get("#healerConcurrency").value, "8");
  assert.match(h.get("#healerConfigHint").textContent, /未保存/);
  const save = h.fire("#healerConfigForm", "submit");
  const req = h.requests("/api/sub2/healer/config")[0];
  assert.deepEqual(JSON.parse(req.init.body), { enabled: true, interval_seconds: 600, concurrency: 8 });
  assert.equal(h.get("#healerInterval").disabled, true);
  const saved = status({ enabled: true, interval_seconds: 600, concurrency: 8 });
  h.respond(req.url, { ok: true, healer: saved });
  await save;
  h.respond("/api/sub2/healer", snapshot([], saved));
  await tick();
  assert.doesNotMatch(h.get("#healerConfigHint").textContent, /未保存/);
  assert.equal(h.get("#healerInterval").disabled, false);
  assert.equal(h.get("#chkAllowCrossJoin").checked, false);
  assert.equal(h.get("#chkAutoSub2").checked, true);
  assert.equal(h.requests("/api/settings").length, 1, "no settings mutation");
  assert.equal(h.storage.size, 0);
});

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
    assert.deepEqual(JSON.parse(request.init.body), { enabled: false, interval_seconds, concurrency });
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
