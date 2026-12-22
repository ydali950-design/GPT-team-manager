const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

// Reuse only the existing harness prefix; do not register or alter healer tests.
// It runs the complete app.js and api.js against the actual index.html DOM.
const healerTest = fs.readFileSync(path.join(__dirname, "test_healer_frontend.cjs"), "utf8");
const harnessEnd = healerTest.indexOf("\ntest(");
assert.ok(harnessEnd > 0, "existing frontend harness prefix is available");
const harness = vm.runInNewContext(healerTest.slice(0, harnessEnd) + "\nharness;", {
  require, __dirname, setImmediate, URLSearchParams,
});
const tick = () => new Promise((resolve) => setImmediate(resolve));
const actionUrl = "/api/proxy-chain/action";
const legacyFirstHop = "http://legacy-first-hop.example.test:7897";

function settings({ legacy = false, basePort = 31400, running = true, proxies = [],
  upstreams = ["http://upstream-a.example.test:8000", "http://upstream-b.example.test:8001"] } = {}) {
  const localProxies = running ? upstreams.map((_, index) => `http://127.0.0.1:${basePort + index}`) : [];
  return {
    ok: true,
    settings: { PROXY_POOL: localProxies.join("\n") },
    proxy_chain: {
      config: { enabled: running, base_port: basePort, upstreams,
        ...(legacy ? { first_hop: legacyFirstHop } : {}) },
      status: { enabled: running, running, base_port: basePort, upstreams,
        masked_upstreams: upstreams, local_proxies: localProxies, active_count: localProxies.length, error: "" },
    },
    proxies,
  };
}

async function respondSettings(h, data = settings()) {
  h.respond("/api/settings", data);
  await tick();
}

test("proxy settings describe direct upstream forwarding and remove the first-hop input", () => {
  const h = harness();
  assert.ok(h.document.querySelector("#cfgChainFirstHop") === null, "first-hop input is removed");
  const card = h.get("#cfgChainBasePort").closest(".settings-card");
  assert.match(card.textContent, /智能代理路由与上游代理/);
  assert.match(card.textContent, /本机直接连接上游代理/);
  assert.doesNotMatch(card.textContent, /多口代理链|启动链|停止链|First Hop/);
  assert.equal(h.get("#btnChainStart").textContent, "保存并启动转发");
  assert.equal(h.get("#btnChainStop").textContent, "停止转发");
  assert.ok(h.get("#cfgChainUpstreams"));
  assert.ok(h.get("#cfgProxyPool"));
  assert.ok(h.get('[src="/static/app.js?v=direct_upstream1"]'));
});

for (const legacy of [false, true]) {
  test(`real loadSettings hydrates startup and settings tab without first-hop access (legacy=${legacy})`, async () => {
    const h = harness();
    const queries = [];
    const querySelector = h.document.querySelector.bind(h.document);
    h.document.querySelector = (selector) => { queries.push(selector); return querySelector(selector); };
    const initial = settings({ legacy });
    assert.equal(h.requests("/api/settings")[0].init.method, "GET");
    await respondSettings(h, initial);
    assert.equal(Number(h.get("#cfgChainBasePort").value), 31400);
    assert.equal(h.get("#cfgChainUpstreams").value, initial.proxy_chain.config.upstreams.join("\n"));
    assert.equal(h.get("#cfgProxyPool").value, initial.settings.PROXY_POOL);
    assert.equal(h.get("#proxyBadge").textContent, "代理转发 2口");

    await h.fire('[data-tab="settings"]');
    const reloaded = settings({ legacy, basePort: 31500, proxies: [
      { proxy: "http://127.0.0.1:31500", healthy: true, successes: 2, latency_ms: 42 },
    ] });
    await respondSettings(h, reloaded);
    assert.equal(Number(h.get("#cfgChainBasePort").value), 31500);
    assert.equal(h.get("#cfgProxyPool").value, reloaded.settings.PROXY_POOL);
    assert.match(h.get("#proxyHealthBadge").textContent, /智能路由 1\/1 健康/);
    assert.match(h.get("#proxyNodesGrid").textContent, /127\.0\.0\.1:31500/);
    assert.match(h.get("#proxyNodesGrid").textContent, /42ms/);
    assert.equal(queries.includes("#cfgChainFirstHop"), false, "loadSettings never looks up the removed input");
    assert.equal(h.document.querySelector("#cfgChainFirstHop"), null);
    for (const input of h.document.querySelectorAll("input, textarea")) {
      assert.notEqual(input.value, legacyFirstHop, "legacy first_hop is never restored into any input");
    }
    assert.doesNotMatch(h.get("#tab-settings").textContent, /legacy-first-hop/);
    assert.equal(h.get("#toast").hidden, true, "settings loads without a missing-input error");
    assert.equal(h.requests(actionUrl).length, 0);
  });

  test(`save click sends only action/base_port/upstreams_text and reloads status without first_hop (legacy=${legacy})`, async () => {
    const h = harness();
    await respondSettings(h, settings({ legacy }));
    const portValue = legacy ? "" : "31600";
    const basePort = legacy ? 31300 : 31600;
    const upstreamsText = "http://upstream-a.example.test:8100\nupstream-b.example.test:8101:user:pass";
    h.get("#cfgChainBasePort").value = portValue;
    h.get("#cfgChainUpstreams").value = upstreamsText;
    const save = h.fire("#btnChainStart");
    const request = h.requests(actionUrl)[0];
    assert.ok(request, "actual save click reaches the API without the removed input");
    assert.equal(request.init.method, "POST");
    const body = JSON.parse(request.init.body);
    assert.deepEqual(body, { action: "save_and_start", base_port: basePort, upstreams_text: upstreamsText });
    assert.equal(Object.hasOwn(body, "first_hop"), false);
    assert.doesNotMatch(request.init.body, /legacy-first-hop/);
    const saved = settings({ basePort, upstreams: [
      "http://upstream-a.example.test:8100", "http://user:pass@upstream-b.example.test:8101",
    ] });
    h.respond(actionUrl, { ok: true, status: saved.proxy_chain.status });
    await tick();
    assert.equal(h.get("#toast").textContent, "代理转发已启动，本地端口 2 个");
    assert.equal(h.requests("/api/settings").length, 2, "save reloads the actual settings");
    await respondSettings(h, saved);
    await save;
    assert.equal(Number(h.get("#cfgChainBasePort").value), basePort);
    assert.equal(h.get("#cfgChainUpstreams").value, saved.proxy_chain.config.upstreams.join("\n"));
    assert.equal(h.get("#cfgProxyPool").value, saved.settings.PROXY_POOL);
    assert.equal(h.get("#proxyBadge").textContent, "代理转发 2口");
    assert.equal(h.document.querySelector("#cfgChainFirstHop"), null);
    assert.equal(h.requests(actionUrl).length, 1);
  });
}

test("stop keeps the existing route and reloads forwarding status without first_hop", async () => {
  const h = harness();
  await respondSettings(h);
  const stop = h.fire("#btnChainStop");
  const request = h.requests(actionUrl)[0];
  assert.equal(request.init.method, "POST");
  assert.deepEqual(JSON.parse(request.init.body), { action: "stop" });
  const stopped = settings({ running: false });
  h.respond(actionUrl, { ok: true, status: stopped.proxy_chain.status });
  await tick();
  await respondSettings(h, stopped);
  await stop;
  assert.equal(h.get("#toast").textContent, "代理转发已停止");
  assert.equal(h.get("#proxyBadge").textContent, "直连模式");
  assert.equal(h.get("#cfgProxyPool").value, "");
});

test("probe and cooldown reset keep their routes, health rendering and button state", async () => {
  const h = harness();
  await respondSettings(h);
  await h.fire('[data-tab="settings"]');
  await respondSettings(h);
  const probe = h.fire("#btnChainProbe");
  assert.deepEqual(JSON.parse(h.requests(actionUrl)[0].init.body), { action: "probe" });
  assert.equal(h.get("#btnChainProbe").disabled, true);
  const proxy = "http://127.0.0.1:31400";
  h.respond(actionUrl, { ok: true, results: [{ proxy, ok: true, status: 200, latency_ms: 42 }],
    proxies: [{ proxy, healthy: true, latency_ms: 42 }] });
  await probe;
  assert.equal(h.get("#btnChainProbe").disabled, false);
  assert.equal(h.get("#proxyProbeBox").hidden, false);
  assert.match(h.get("#proxyProbeBox").textContent, /健康 1 \/ 总计 1/);
  assert.match(h.get("#proxyProbeBox").textContent, /HTTP 200 \(42ms\)/);
  assert.match(h.get("#proxyHealthBadge").textContent, /智能路由 1\/1 健康/);
  const reset = h.fire("#btnChainReset");
  assert.deepEqual(JSON.parse(h.requests(actionUrl)[1].init.body), { action: "reset_router" });
  h.respond(actionUrl, { ok: true, proxies: [{ proxy, healthy: true, cooldown_remaining: 0 }] });
  await reset;
  assert.equal(h.get("#toast").textContent, "已清零全部代理节点冷却状态");
  assert.match(h.get("#proxyNodesGrid").textContent, /127\.0\.0\.1:31400/);
});
