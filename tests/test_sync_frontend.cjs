const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const appSource = fs.readFileSync(path.join(__dirname, "../static/app.js"), "utf8");
const apiSource = fs.readFileSync(path.join(__dirname, "../static/api.js"), "utf8");
function section(start, end) {
  const from = appSource.indexOf(start);
  const to = appSource.indexOf(end, from + start.length);
  assert.ok(from >= 0 && to > from, `missing source section: ${start}`);
  return appSource.slice(from, to);
}

function button(label, attributes = {}) {
  return {
    textContent: label, disabled: false, dataset: {}, listeners: {},
    getAttribute(name) { return attributes[name] ?? null; },
    addEventListener(name, listener) { this.listeners[name] = listener; },
    click() { return this.listeners.click({ currentTarget: this }); },
  };
}

function harness() {
  const pending = [], applied = [], toasts = [], opened = [];
  const all = button("🔄 同步全部空间");
  const batch = button("🔄 批量同步", { "data-mbatch": "sync" });
  const clear = button("🧹 清理待接邀请");
  const modal = { hidden: false };
  const syncButtons = [all, batch];
  const elements = new Map([
    ["#btnSyncMothers", all], ["#btnModalClearInvites", clear], ["#motherMembersModal", modal],
  ]);
  const state = {
    filter: "all", search: "", workspaceFilter: "", stateRequestId: 0, mothersSyncing: false,
    currentMotherProfile: "entry-a", selectedMothers: new Set(["entry-a", "entry-b"]),
    mothers: [{ profile: "entry-a", invites: [{ email: "pending@example.test" }] }], workspaces: [],
  };
  const context = vm.createContext({
    window: { location: {} }, URLSearchParams, state,
    fetch: (url, init) => new Promise((resolve, reject) => pending.push({ url, init, resolve, reject })),
    $: (selector) => elements.get(selector) || null,
    $$: (selector) => selector === "[data-mbatch]" ? [batch] : syncButtons,
    showToast: (message, type = "ok") => toasts.push({ message, type }),
    uiConfirm: async () => true,
    filterMothersList: (mothers) => mothers,
    applyStatePayload: (data) => { applied.push(data); Object.assign(state, data); },
    openMotherMembers: (profile) => opened.push({ profile, mothers: state.mothers }),
    syncMotherSelectOptions: () => {},
  });
  vm.runInContext(apiSource, context);
  context.api = context.window.TeamUI.api;
  context.esc = context.window.TeamUI.esc;
  vm.runInContext([
    section("  function updateMotherSyncButtons()", "  function syncMotherSelectOptions()"),
    section("  function stateQuery()", "  function connectSSE("),
    section("  function renderMothers()", "  function renderStats()"),
    section("    // Mothers / Workspaces sync & buttons", "    function openEmptyMotherModal()"),
    section("    async function handleMotherRowAction(", '    $("#mothersGrid")?.addEventListener'),
    section('    $$("[data-mbatch]").forEach', '    $("#mMembersTbody")?.addEventListener'),
    section('    $("#btnModalClearInvites")?.addEventListener', "    // Import child accounts"),
  ].join("\n"), context);
  const reply = (index, data, status = 200) => pending[index].resolve({
    status, ok: status >= 200 && status < 300, text: async () => JSON.stringify(data),
  });
  return { context, state, all, batch, clear, modal, syncButtons, elements, pending, reply, applied, toasts, opened };
}

const tick = () => new Promise((resolve) => setImmediate(resolve));

test("API failures preserve concrete errors, HTTP status, and partial results", async () => {
  const h = harness();
  const result = h.context.api("/api/mothers/entry-a/clear-invites", { method: "POST", body: {} });
  const data = { ok: false, revoked: 1, errors: ["pending@example.test: HTTP 403", "另一个邀请撤销失败"] };
  h.reply(0, data);
  await assert.rejects(result, (err) => {
    assert.equal(err.message, data.errors.join("; "));
    assert.equal(err.status, 200);
    assert.deepEqual(JSON.parse(JSON.stringify(err.data)), data);
    return true;
  });

  const forbidden = h.context.api("/api/mothers/sync");
  h.reply(1, { ok: false, error: "入口不可用", errors: ["授权已过期"] }, 403);
  await assert.rejects(forbidden, (err) => err.status === 403 && err.message === "入口不可用; 授权已过期");
});

test("management GET and POST requests bypass browser cache and keep request bodies", async () => {
  const h = harness();
  const get = h.context.api("/api/state?filter=all");
  h.reply(0, { ok: true });
  await get;
  const post = h.context.api("/api/mothers/sync", {
    method: "POST", headers: { "X-Test": "preserved" }, body: { dedup_workspaces: true },
  });
  h.reply(1, { ok: true });
  await post;
  assert.equal(h.pending[0].init.cache, "no-store");
  assert.equal(h.pending[1].init.cache, "no-store");
  assert.equal(h.pending[1].init.headers["X-Test"], "preserved");
  assert.equal(h.pending[1].init.headers["Content-Type"], "application/json");
  assert.deepEqual(JSON.parse(h.pending[1].init.body), { dedup_workspaces: true });
});

test("sync all blocks overlapping sync actions through state refresh, including redrawn buttons", async () => {
  const h = harness();
  const operation = h.all.click();
  assert.equal(h.all.disabled, true);
  assert.equal(h.all.textContent, "同步中...");
  await h.all.click();
  await h.batch.click();
  await h.context.handleMotherRowAction("sync", "entry-a");
  assert.equal(h.pending.length, 1);
  assert.equal(h.pending[0].url, "/api/mothers/sync");
  assert.deepEqual(JSON.parse(h.pending[0].init.body), { dedup_workspaces: true });

  // SSE redraw replaces card buttons while the request is still in flight.
  const redrawn = button("🔄 同步");
  h.elements.set("#mothersGrid", { set innerHTML(value) { h.syncButtons.push(redrawn); } });
  h.state.workspaces = [{ primary_profile: "entry-a", account_id: "workspace-a" }];
  h.context.renderMothers();
  assert.equal(redrawn.disabled, true);
  assert.equal(redrawn.textContent, "同步中...");

  h.reply(0, { ok: true, mothers: [{ profile: "outdated-post-response" }] });
  await tick();
  assert.equal(h.pending.length, 2);
  assert.match(h.pending[1].url, /^\/api\/state\?/);
  assert.equal(h.all.disabled, true);
  assert.equal(h.applied.length, 0);
  await h.context.handleMotherRowAction("sync", "entry-b");
  assert.equal(h.pending.length, 2);
  h.reply(1, { mothers: [{ profile: "fresh-state" }] });
  await operation;
  assert.equal(h.applied.length, 1);
  assert.equal(h.state.mothers[0].profile, "fresh-state");
  assert.equal(h.all.disabled, false);
  assert.equal(h.all.textContent, "🔄 同步全部空间");
  assert.equal(redrawn.disabled, false);
  assert.equal(redrawn.textContent, "🔄 同步");
  assert.equal(h.state.mothersSyncing, false);
});

test("profile and selected batch sync keep their existing endpoint payloads", async (t) => {
  for (const mode of ["profile", "batch"]) {
    await t.test(mode, async () => {
      const h = harness();
      const operation = mode === "profile" ? h.context.handleMotherRowAction("sync", "entry-a") : h.batch.click();
      assert.equal(h.batch.disabled, true);
      assert.equal(h.pending[0].url, mode === "profile" ? "/api/mothers/sync" : "/api/mothers/batch");
      assert.deepEqual(JSON.parse(h.pending[0].init.body), mode === "profile"
        ? { profile: "entry-a" } : { action: "sync", profiles: ["entry-a", "entry-b"] });
      h.reply(0, { ok: true });
      await tick();
      h.reply(1, { mothers: [] });
      await operation;
      assert.equal(h.batch.disabled, false);
      assert.equal(h.toasts.at(-1).type, "ok");
    });
  }
});

test("single sync only marks its own controls busy, including after SSE redraw", async () => {
  const h = harness();
  const row = button("同步", { "data-mrow-act": "sync", "data-m-prof": "entry-a" });
  const workspace = button("🔄 同步空间", { "data-mrow-act": "sync", "data-m-prof": "entry-a" });
  const unrelated = button("同步", { "data-mrow-act": "sync", "data-m-prof": "entry-b" });
  h.syncButtons.push(row, workspace, unrelated);
  const operation = h.context.handleMotherRowAction("sync", "entry-a");
  assert.equal(row.textContent, "同步中...");
  assert.equal(workspace.textContent, "同步中...");
  assert.equal(unrelated.textContent, "同步");
  assert.equal(h.all.textContent, "🔄 同步全部空间");
  assert.equal(h.batch.textContent, "🔄 批量同步");
  assert.match(h.toasts[0].message, /entry-a/);
  assert.equal(unrelated.disabled, true);
  assert.deepEqual(JSON.parse(h.pending[0].init.body), { profile: "entry-a" });
  const redrawn = button("同步", { "data-mrow-act": "sync", "data-m-prof": "entry-b" });
  h.syncButtons.push(redrawn);
  h.context.updateMotherSyncButtons();
  assert.equal(redrawn.textContent, "同步");
  assert.equal(redrawn.disabled, true);
  h.reply(0, { ok: true });
  await tick();
  h.reply(1, { mothers: [] });
  await operation;
  for (const btn of [row, workspace, unrelated, redrawn, h.all, h.batch]) assert.equal(btn.disabled, false);
  assert.equal(row.textContent, "同步");
  assert.equal(workspace.textContent, "🔄 同步空间");
});

test("selected batch sync only marks selected profiles and the batch control", async () => {
  const h = harness();
  const selected = button("同步", { "data-mrow-act": "sync", "data-m-prof": "entry-b" });
  const unrelated = button("同步", { "data-mrow-act": "sync", "data-m-prof": "entry-c" });
  h.syncButtons.push(selected, unrelated);
  const operation = h.batch.click();
  assert.equal(selected.textContent, "同步中...");
  assert.equal(h.batch.textContent, "同步中...");
  assert.equal(unrelated.textContent, "同步");
  assert.equal(h.all.textContent, "🔄 同步全部空间");
  h.reply(0, { ok: true });
  await tick();
  h.reply(1, { mothers: [] });
  await operation;
});

test("missing single-sync profile never sends an unscoped request", async () => {
  const h = harness();
  for (const profile of [null, undefined, "", "   "]) {
    const operation = h.context.handleMotherRowAction("sync", profile);
    assert.equal(h.pending.length, 0);
    await operation;
  }
  assert.equal(h.pending.length, 0);
  assert.equal(h.toasts.at(-1).type, "err");
});

test("partial sync errors still refresh state and display the real error", async () => {
  const h = harness();
  const operation = h.all.click();
  h.reply(0, { ok: false, errors: ["entry-b: HTTP 401"] });
  await tick();
  h.reply(1, { mothers: [{ profile: "entry-a", seats_used: 2 }] });
  await operation;
  assert.equal(h.applied.length, 1);
  assert.deepEqual(h.toasts.at(-1), { message: "entry-b: HTTP 401", type: "err" });
  assert.equal(h.all.disabled, false);
});

test("network and refresh failures retain both errors and restore sync controls", async () => {
  const h = harness();
  h.batch.disabled = true;
  const operation = h.all.click();
  h.pending[0].reject(new Error("同步连接中断"));
  await tick();
  h.pending[1].reject(new Error("状态服务不可用"));
  await operation;
  assert.equal(h.all.disabled, false);
  assert.equal(h.all.textContent, "🔄 同步全部空间");
  assert.equal(h.batch.disabled, true);
  assert.equal(h.batch.textContent, "🔄 批量同步");
  assert.equal(h.state.mothersSyncing, false);
  assert.deepEqual(h.toasts.at(-1), { message: "同步连接中断; 状态刷新失败: 状态服务不可用", type: "err" });
});

test("partial invite cleanup refreshes state and modal, retaining successful count and actual error", async () => {
  const h = harness();
  const operation = h.clear.click();
  await tick();
  assert.equal(h.clear.disabled, true);
  assert.equal(h.clear.textContent, "清理中...");
  h.reply(0, { ok: false, revoked: 1, errors: ["pending@example.test: HTTP 403"] });
  await tick();
  h.reply(1, { mothers: [{ profile: "entry-a", invites: [{ email: "remaining@example.test" }] }] });
  await operation;
  assert.equal(h.applied.length, 1);
  assert.equal(h.opened.length, 1);
  assert.equal(h.opened[0].profile, "entry-a");
  assert.equal(h.opened[0].mothers[0].invites[0].email, "remaining@example.test");
  assert.deepEqual(h.toasts.at(-1), { message: "已撤销 1 条待接邀请; pending@example.test: HTTP 403", type: "err" });
  assert.equal(h.clear.disabled, false);
  assert.equal(h.clear.textContent, "🧹 清理待接邀请");
});

test("cleanup captures the original profile before confirmation and cannot replace another open modal", async () => {
  const h = harness();
  let confirm;
  let confirmations = 0;
  h.context.uiConfirm = () => { confirmations++; return new Promise((resolve) => { confirm = resolve; }); };
  const operation = h.clear.click();
  h.state.currentMotherProfile = "entry-b";
  await h.clear.click();
  assert.equal(confirmations, 1);
  confirm(true);
  await tick();
  assert.equal(h.pending[0].url, "/api/mothers/entry-a/clear-invites");
  h.reply(0, { ok: true, revoked: 1 });
  await tick();
  h.reply(1, { mothers: [{ profile: "entry-a", invites: [] }, { profile: "entry-b" }] });
  await operation;
  assert.equal(h.state.currentMotherProfile, "entry-b");
  assert.equal(h.opened.length, 0);
  assert.equal(h.clear.disabled, false);
});

test("finishing invite cleanup does not reopen a dismissed modal", async () => {
  const h = harness();
  const operation = h.clear.click();
  await tick();
  h.modal.hidden = true;
  h.reply(0, { ok: true, revoked: 1 });
  await tick();
  h.reply(1, { mothers: [{ profile: "entry-a", invites: [] }] });
  await operation;
  assert.equal(h.modal.hidden, true);
  assert.equal(h.opened.length, 0);
});

test("cancelled cleanup restores the button without issuing a mutation", async () => {
  const h = harness();
  h.context.uiConfirm = async () => false;
  await h.clear.click();
  assert.equal(h.pending.length, 0);
  assert.equal(h.clear.disabled, false);
  assert.equal(h.clear.textContent, "🧹 清理待接邀请");
});

test("cleanup refresh failures preserve the mutation error and restore the control", async () => {
  const h = harness();
  const operation = h.clear.click();
  await tick();
  h.reply(0, { ok: false, revoked: 2, errors: ["撤销被拒绝"] });
  await tick();
  h.pending[1].reject(new Error("连接中断"));
  await operation;
  assert.equal(h.opened.length, 0);
  assert.equal(h.clear.disabled, false);
  assert.deepEqual(h.toasts.at(-1), { message: "已撤销 2 条待接邀请; 撤销被拒绝; 状态刷新失败: 连接中断", type: "err" });
});
