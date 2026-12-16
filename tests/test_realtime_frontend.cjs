const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../static/app.js"), "utf8");
const start = source.includes("  function stateQuery()") ? "  function stateQuery()" : "  async function fetchState()";
const realtimeSource = source.slice(source.indexOf(start), source.indexOf("  function updateSelectionUI()"));

function harness() {
  const streams = [], pending = [], applied = [], timeouts = new Map(), intervals = new Map();
  const badge = {};
  let nextId = 1;
  const state = { filter: "all", search: "", workspaceFilter: "", sse: null, reconnectTimer: null,
    reconnectDelay: 1000, fallbackTimer: null, stateRequestId: 0 };
  class EventSource {
    constructor(url) { this.url = url; this.listeners = {}; streams.push(this); }
    addEventListener(name, listener) { this.listeners[name] = listener; }
    close() { this.closed = true; }
    emit(name, value) { this.listeners[name]({ data: JSON.stringify(value) }); }
  }
  const context = vm.createContext({ state, URLSearchParams, EventSource, $: () => badge,
    api: (url) => new Promise((resolve, reject) => pending.push({ url, resolve, reject })),
    applyStatePayload: (data) => applied.push(data),
    setTimeout: (fn, ms) => { const id = nextId++; timeouts.set(id, { fn, ms }); return id; },
    clearTimeout: (id) => timeouts.delete(id),
    setInterval: (fn, ms) => { const id = nextId++; intervals.set(id, { fn, ms }); return id; },
    clearInterval: (id) => intervals.delete(id),
  });
  const renderHelpers = source.slice(source.indexOf("  const renderedHtml ="), source.indexOf("  function fmtTs("));
  vm.runInContext(renderHelpers + realtimeSource, context);
  return { ...context, streams, pending, applied, timeouts, intervals, badge };
}

test("old streams cannot overwrite filters or schedule reconnects", () => {
  const h = harness();
  h.connectSSE();
  const old = h.streams[0];
  h.state.workspaceFilter = "workspace-b";
  h.connectSSE();
  old.emit("state", { workspace: "workspace-a" });
  old.onerror();
  assert.equal(old.closed, true);
  assert.equal(h.applied.length, 0);
  assert.equal(h.timeouts.size, 0);
  assert.equal(h.state.sse, h.streams[1]);
});

test("disconnect polls state, backs off reconnects, and stops polling on recovery", async () => {
  const h = harness();
  h.connectSSE();
  for (const delay of [1000, 2000, 4000, 8000, 10000, 10000]) {
    h.state.sse.onerror();
    assert.equal(h.intervals.size, 1);
    assert.equal([...h.intervals.values()][0].ms, 5000);
    const [id, timer] = [...h.timeouts.entries()][0];
    assert.equal(timer.ms, delay);
    h.timeouts.delete(id);
    timer.fn();
  }
  assert.equal(h.pending.length, 6);
  assert.match(h.badge.innerHTML, /定时刷新/);
  const fallback = [...h.intervals.values()][0].fn();
  h.pending.at(-1).resolve({ version: 3 });
  await fallback;
  assert.equal(h.applied.at(-1).version, 3);
  h.state.sse.emit("state", { version: 4 });
  assert.equal(h.intervals.size, 0);
  assert.equal(h.state.reconnectDelay, 1000);
  assert.match(h.badge.innerHTML, /实时连接/);
});

test("late REST responses cannot overwrite a new filter or newer SSE state", async () => {
  const h = harness();
  const first = h.fetchState();
  h.state.search = "updated";
  h.pending[0].resolve({ stale: true });
  await first;
  assert.equal(h.applied.length, 0);
  const second = h.fetchState();
  h.connectSSE();
  h.state.sse.emit("state", { version: 2 });
  h.pending[1].resolve({ version: 1 });
  await second;
  assert.equal(h.applied.length, 1);
  assert.equal(h.applied[0].version, 2);
});
