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
    closest(selector) { return attributes[selector.slice(1, -1)] !== undefined ? this : null; },
    click(target = this) { return this.listeners.click({ currentTarget: this, target, stopPropagation() {} }); },
  };
}

function harness() {
  const pending = [], applied = [], toasts = [], opened = [], timers = [];
  const all = button("🔄 同步全部空间");
  const batch = button("🔄 批量同步", { "data-mbatch": "sync" });
  const clear = button("🧹 清理待接邀请");
  const modal = { hidden: false };
  const members = button("");
  const grid = button(""), groups = button("");
  const syncButtons = [all, batch];
  const elements = new Map([
    ["#btnSyncMothers", all], ["#btnModalClearInvites", clear], ["#motherMembersModal", modal],
    ["#mothersGrid", grid], ["#workspacesGroupWrap", groups],
    ["#mMembersTbody", members],
  ]);
  const state = {
    activeTab: "workbench",
    filter: "all", search: "", workspaceFilter: "", stateRequestId: 0, mothersSyncing: false, motherKicking: false,
    currentMotherProfile: "entry-a", selectedMothers: new Set(["entry-a", "entry-b"]),
    mothers: [{ profile: "entry-a", invites: [{ email: "pending@example.test" }] }], workspaces: [],
  };
  const context = vm.createContext({
    window: { location: {} }, URLSearchParams, state,
    document: { getElementById: (id) => elements.get(`#${id}`) || null },
    fetch: (url, init) => new Promise((resolve, reject) => pending.push({ url, init, resolve, reject })),
    $: (selector) => elements.get(selector) || null,
    $$: (selector) => selector === "[data-mbatch]" ? [batch] : syncButtons,
    showToast: (message, type = "ok") => toasts.push({ message, type }),
    setTimeout: (fn, ms) => timers.push({ fn, ms }),
    uiConfirm: async () => true,
    filterMothersList: (mothers) => mothers,
    applyStatePayload: (data) => { applied.push(data); Object.assign(state, data); },
    openMotherMembers: (profile) => opened.push({ profile, mothers: state.mothers }),
    syncMotherSelectOptions: () => {},
    fmtTs: (ts) => ts || "-",
  });
  vm.runInContext(apiSource, context);
  context.api = context.window.TeamUI.api;
  context.esc = context.window.TeamUI.esc;
  vm.runInContext([
    section("  const renderedHtml =", "  function fmtTs("),
    section("  function updateMotherSyncButtons()", "  function syncMotherSelectOptions()"),
    section("  function stateQuery()", "  function connectSSE("),
    section("  function renderMothers()", "  function renderStats()"),
    section("  function renderMotherRowsHtml(", "  function renderAutoManage()"),
    section("    // Mothers / Workspaces sync & buttons", "    function openEmptyMotherModal()"),
    section("    async function handleMotherRowAction(", '    $("#mothersGrid")?.addEventListener'),
    section('    $("#mothersGrid")?.addEventListener', "    // Mother / Workspace view toggle"),
    section('    $("#workspacesGroupWrap")?.addEventListener("click"', "    // Mother List filters"),
    section('    $$("[data-mbatch]").forEach', '    $("#mMembersTbody")?.addEventListener'),
    section('    $("#mMembersTbody")?.addEventListener', '    $("#btnModalPromoteAll")?.addEventListener'),
    section('    $("#btnModalClearInvites")?.addEventListener', "    // Import child accounts"),
  ].join("\n"), context);
  // These request tests use string-only containers. DOM identity is covered by
  // test_render_frontend.cjs with the actual keyed renderer and event handlers.
  context.renderKeyedHtml = (container, rows, emptyHtml = "") =>
    context.setHtml(container, rows.length ? rows.map(([, html]) => html).join("") : emptyHtml);
  const reply = (index, data, status = 200) => pending[index].resolve({
    status, ok: status >= 200 && status < 300, text: async () => JSON.stringify(data),
  });
  return { context, state, all, batch, clear, modal, members, grid, groups, syncButtons, elements, pending, reply, applied, toasts, opened, timers };
}

function kickHarness() {
  const h = harness();
  h.state.activeTab = "mothers";
  const mother = {
    profile: "entry-a", account_id: "workspace-a", seats_used: 2, seats_entitled: 5, seats_free: 3,
    members: [
      { user_id: "member-a", email: "removed@example.test", role: "member" },
      { user_id: "member-b", email: "remaining@example.test", role: "account-owner" },
    ],
  };
  const workspace = {
    account_id: "workspace-a", group_key: "workspace-a", primary_profile: "entry-a", profiles: ["entry-a"],
    mothers: [mother], seats_used: 2, seats_entitled: 5, seats_free: 3, member_count: 2,
  };
  h.state.mothers = [mother];
  h.state.workspaces = [workspace];
  h.state.workspaceStats = { workspace_count: 1, seats_used: 2, seats_free: 3 };
  h.state.accounts = [{ id: "pool-a", email: "pool@example.test" }];
  h.state.stats = { total: 1 };
  h.state.batch = { active: true };
  h.elements.set("#mMembersTitle", {});
  h.elements.set("#mMembersSummary", {});
  h.elements.set("#mStatUsed", {});
  vm.runInContext(section("  function openMotherMembers(", "  async function openLogs("), h.context);
  const open = h.context.openMotherMembers;
  h.context.openMotherMembers = (profile) => {
    h.opened.push({ profile, mothers: h.state.mothers });
    open(profile);
  };
  h.context.openMotherMembers("entry-a");
  h.opened.length = 0;
  const kick = renderedButtons(h.members).find(btn => btn.getAttribute("data-kick-uid") === "member-a");
  const freshMother = { ...mother, members: [mother.members[1]], seats_used: 1, seats_free: 4 };
  const result = {
    ok: true,
    mothers: [freshMother],
    workspaces: [{ ...workspace, mothers: [freshMother], seats_used: 1, seats_free: 4, member_count: 1 }],
    workspace_stats: { workspace_count: 1, seats_used: 1, seats_free: 4 },
  };
  return { ...h, kick, result };
}

function matrixHarness(matrix = {}) {
  const h = harness();
  const pill = { className: "", innerHTML: "" };
  const stop = button("⛔ 停止收敛");
  h.state.matrix = matrix;
  h.state.childView = "accounts";
  h.elements.set("#matrixStatusPill", pill);
  h.elements.set("#btnStopMatrix", stop);
  vm.runInContext(section("  function renderMatrix()", "  function renderAccounts()"), h.context);
  return { ...h, pill, stop };
}

function renderedButtons(container) {
  return Array.from(container.innerHTML.matchAll(/<button\b([^>]*)>([^<]*)<\/button>/g), ([, attrs, label]) =>
    button(label, Object.fromEntries(Array.from(attrs.matchAll(/([\w-]+)="([^"]*)"/g), ([, name, value]) => [name, value]))));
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

test("both workspace controls sync every entry in that space, including unseen entries", async (t) => {
  for (const surface of ["grouped", "overview"]) {
    await t.test(surface, async () => {
      const h = harness();
      const entries = Array.from({ length: 5 }, (_, i) => ({ profile: `entry-${i}`, account_id: "workspace-a", has_token: true }));
      h.state.mothers = [...entries, { profile: "unrelated", account_id: "workspace-b" }];
      h.state.workspaces = [
        { account_id: "workspace-a", group_key: "workspace-a", primary_profile: "entry-0", profiles: entries.map(m => m.profile), mothers: entries },
        { account_id: "workspace-b", group_key: "workspace-b", primary_profile: "unrelated", profiles: ["unrelated"], mothers: [h.state.mothers.at(-1)] },
      ];
      // The workspace action covers the whole space even when a search hides some rows.
      h.context.filterMothersList = mothers => mothers.filter(m => m.profile !== "entry-4");
      h.state.activeTab = "mothers";
      h.context.renderMotherList();
      h.state.activeTab = "workbench";
      h.context.renderMothers();
      const groupButtons = renderedButtons(h.groups), gridButtons = renderedButtons(h.grid);
      const rowButtons = groupButtons.filter(b => b.textContent === "同步");
      const groupButton = groupButtons.find(b => b.textContent === "🔄 同步空间" && b.getAttribute("data-m-prof") === "entry-0");
      const gridButton = gridButtons.find(b => b.textContent === "🔄 同步" && b.getAttribute("data-m-prof") === "entry-0");
      const unrelatedHeader = groupButtons.find(b => b.textContent === "🔄 同步空间" && b.getAttribute("data-m-prof") === "unrelated");
      h.syncButtons.push(groupButton, gridButton, unrelatedHeader, ...rowButtons);
      const operation = surface === "grouped" ? h.groups.click(groupButton) : h.grid.click(gridButton);
      assert.equal(h.pending.length, 1);
      assert.equal(h.pending[0].url, "/api/mothers/sync");
      assert.deepEqual(JSON.parse(h.pending[0].init.body), { account_id: "workspace-a", dedup_workspaces: false });
      assert.equal(groupButton.textContent, "同步中...");
      assert.equal(gridButton.textContent, "同步中...");
      for (const btn of rowButtons) assert.equal(btn.textContent, btn.getAttribute("data-m-prof") === "unrelated" ? "同步" : "同步中...");
      assert.equal(unrelatedHeader.textContent, "🔄 同步空间");
      assert.equal(h.all.textContent, "🔄 同步全部空间");
      assert.equal(h.batch.textContent, "🔄 批量同步");
      assert.match(h.toasts[0].message, /workspace-a.*全部/);
      const redrawn = button("同步", { "data-mrow-act": "sync", "data-m-prof": "entry-4" });
      h.syncButtons.push(redrawn);
      h.context.updateMotherSyncButtons();
      assert.equal(redrawn.textContent, "同步中...");
      h.reply(0, { ok: true });
      await tick();
      h.reply(1, { mothers: entries.map(m => ({ ...m, synced_at: "new", token_status: "valid" })) });
      await operation;
      assert.equal(h.state.mothers.filter(m => m.synced_at).length, 5);
      assert.equal(groupButton.textContent, "🔄 同步空间");
      assert.equal(redrawn.textContent, "同步");
      assert.equal(redrawn.disabled, false);
    });
  }
});

test("explicit empty workspace target cannot silently sync one entry or all spaces", async () => {
  const h = harness();
  for (const workspaceId of ["", "   "]) {
    const operation = h.context.handleMotherRowAction("sync", "entry-a", workspaceId);
    assert.equal(h.pending.length, 0);
    await operation;
  }
  assert.equal(h.toasts.at(-1).type, "err");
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

test("kick applies returned fresh state to the member list and workspace counts without a GET", async () => {
  const h = kickHarness();
  const { accounts, stats, batch } = h.state;
  await h.members.click(h.kick);
  assert.equal(h.pending.length, 0);
  assert.equal(h.kick.textContent, "确认踢出?");
  const operation = h.members.click(h.kick);
  assert.equal(h.kick.disabled, true);
  assert.equal(h.kick.textContent, "踢出中...");
  assert.equal(h.pending[0].url, "/api/mothers/entry-a/kick");
  assert.equal(h.pending[0].init.method, "POST");
  assert.deepEqual(JSON.parse(h.pending[0].init.body), { target: "member-a" });
  h.reply(0, h.result);
  await tick();
  assert.equal(h.pending.length, 1);
  await operation;
  assert.deepEqual(JSON.parse(JSON.stringify(h.state.mothers)), h.result.mothers);
  assert.deepEqual(JSON.parse(JSON.stringify(h.state.workspaces)), h.result.workspaces);
  assert.deepEqual(JSON.parse(JSON.stringify(h.state.workspaceStats)), h.result.workspace_stats);
  assert.doesNotMatch(h.members.innerHTML, /removed@example\.test|data-kick-uid="member-a"/);
  assert.match(h.members.innerHTML, /remaining@example\.test/);
  assert.match(h.elements.get("#mMembersSummary").textContent, /已用席位 1\/5/);
  assert.equal(h.elements.get("#mStatUsed").textContent, "1");
  assert.equal(h.grid.innerHTML, undefined, "hidden workbench is not rebuilt by kick completion");
  assert.match(h.groups.innerHTML, /成员 \(1\)/);
  h.state.activeTab = "workbench";
  h.context.renderMothers();
  assert.match(h.grid.innerHTML, /成员 \(1\)/);
  assert.equal(h.state.accounts, accounts);
  assert.equal(h.state.stats, stats);
  assert.equal(h.state.batch, batch);
  assert.deepEqual(h.toasts.at(-1), { message: "已成功踢出该成员", type: "ok" });
  assert.equal(h.kick.disabled, false);
  assert.equal(h.kick.textContent, "踢出空间");
});

test("kick partial failures apply error.data and retain concrete errors without false success", async (t) => {
  for (const status of [200, 400, 403]) {
    await t.test(`HTTP ${status}`, async () => {
      const h = kickHarness();
      await h.members.click(h.kick);
      const operation = h.members.click(h.kick);
      h.reply(0, { ...h.result, ok: false, error: "移除未完成", errors: ["成员删除被拒绝", "HTTP 403"] }, status);
      await operation;
      assert.equal(h.pending.length, 1);
      assert.doesNotMatch(h.members.innerHTML, /removed@example\.test/);
      assert.equal(h.state.workspaceStats.seats_used, 1);
      assert.deepEqual(h.toasts.at(-1), { message: "移除未完成; 成员删除被拒绝; HTTP 403", type: "err" });
      assert.equal(h.toasts.some(toast => toast.message === "已成功踢出该成员"), false);
      assert.equal(h.kick.disabled, false);
      assert.equal(h.kick.textContent, "踢出空间");
    });
  }
});

test("kick response errors are visible even when ok is true", async () => {
  const h = kickHarness();
  await h.members.click(h.kick);
  const operation = h.members.click(h.kick);
  h.reply(0, { ...h.result, errors: ["席位同步失败"] });
  await tick();
  assert.equal(h.pending.length, 1);
  await operation;
  assert.deepEqual(h.toasts.at(-1), { message: "席位同步失败", type: "err" });
  assert.equal(h.toasts.some(toast => toast.message === "已成功踢出该成员"), false);
});

test("kick responses invalidate GETs started before or during the mutation, including partial failures", async (t) => {
  for (const timing of ["before", "during"]) {
    for (const ok of [true, false]) {
      await t.test(`${timing}, ok=${ok}`, async () => {
        const h = kickHarness();
        const stale = { mothers: h.state.mothers, workspaces: h.state.workspaces, workspace_stats: h.state.workspaceStats };
        let get;
        if (timing === "before") get = h.context.fetchState();
        await h.members.click(h.kick);
        const operation = h.members.click(h.kick);
        if (timing === "during") get = h.context.fetchState();
        const postIndex = h.pending.findIndex(request => request.init.method === "POST");
        const getIndex = h.pending.findIndex(request => request.init.method === "GET");
        h.reply(postIndex, { ...h.result, ok, errors: ok ? [] : ["席位同步失败"] });
        await tick();
        assert.equal(h.pending.length, 2);
        await operation;
        h.reply(getIndex, stale);
        await get;
        assert.equal(h.applied.length, 0);
        assert.equal(h.state.mothers[0].members.length, 1);
        assert.equal(h.state.workspaces[0].member_count, 1);
        assert.equal(h.state.workspaceStats.seats_used, 1);
        assert.doesNotMatch(h.members.innerHTML, /removed@example\.test/);
        assert.equal(h.toasts.at(-1).type, ok ? "ok" : "err");
      });
    }
  }
});

test("kick completion preserves switched or closed member modals on success and error", async (t) => {
  for (const change of ["switched", "closed"]) {
    for (const ok of [true, false]) {
      await t.test(`${change}, ok=${ok}`, async () => {
        const h = kickHarness();
        await h.members.click(h.kick);
        const operation = h.members.click(h.kick);
        h.result.mothers[0] = { ...h.result.mothers[0], profile: "remaining-entry" };
        h.result.workspaces[0] = { ...h.result.workspaces[0], primary_profile: "remaining-entry", mothers: h.result.mothers };
        if (change === "switched") {
          const other = { profile: "entry-b", members: [{ user_id: "other-member", email: "other@example.test" }] };
          h.state.mothers.push(other);
          h.result.mothers.push(other);
          h.context.openMotherMembers("entry-b");
        } else {
          h.modal.hidden = true;
        }
        h.opened.length = 0;
        const contents = h.members.innerHTML;
        h.reply(0, { ...h.result, ok, errors: ok ? [] : ["席位同步失败"] });
        await tick();
        assert.equal(h.pending.length, 1);
        await operation;
        assert.equal(h.pending[0].url, "/api/mothers/entry-a/kick");
        assert.equal(h.state.currentMotherProfile, change === "switched" ? "entry-b" : "entry-a");
        assert.equal(h.modal.hidden, change === "closed");
        assert.equal(h.members.innerHTML, contents);
        assert.equal(h.opened.length, 0);
        assert.equal(h.state.mothers[0].members.length, 1);
        assert.equal(h.kick.disabled, false);
      });
    }
  }
});

test("kick switches a removed entrance to the returned primary profile in the captured workspace", async (t) => {
  for (const ok of [true, false]) {
    await t.test(`ok=${ok}`, async () => {
      const h = kickHarness();
      const stale = { mothers: h.state.mothers, workspaces: h.state.workspaces, workspace_stats: h.state.workspaceStats };
      const get = h.context.fetchState();
      await h.members.click(h.kick);
      const operation = h.members.click(h.kick);
      const remaining = { ...h.result.mothers[0], profile: "remaining-entry" };
      const unrelated = { profile: "other-entry", account_id: "workspace-b", members: [] };
      const result = {
        ...h.result, ok, mothers: [unrelated, remaining],
        ...(ok ? {} : { error: "已移除成员，但剩余入口刷新失败: HTTP 401", code: "member_refresh_failed" }),
        workspaces: [
          { account_id: "workspace-b", primary_profile: "other-entry", mothers: [unrelated] },
          { ...h.result.workspaces[0], primary_profile: "remaining-entry", profiles: ["remaining-entry"], mothers: [remaining] },
        ],
      };
      h.reply(1, result, ok ? 200 : 400);
      await tick();
      assert.equal(h.pending.length, 2);
      await operation;
      h.reply(0, stale);
      await get;
      assert.equal(h.state.currentMotherProfile, "remaining-entry");
      assert.equal(h.opened.length, 1);
      assert.equal(h.opened[0].profile, "remaining-entry");
      assert.equal(h.modal.hidden, false);
      assert.match(h.elements.get("#mMembersTitle").textContent, /remaining-entry/);
      assert.match(h.members.innerHTML, /remaining@example\.test/);
      assert.doesNotMatch(h.members.innerHTML, /removed@example\.test/);
      assert.equal(h.state.mothers.some(mother => mother.profile === "entry-a"), false);
      assert.equal(h.state.selectedMothers.has("entry-a"), false);
      assert.deepEqual(h.toasts.at(-1), {
        message: ok ? "已成功踢出该成员" : result.error, type: ok ? "ok" : "err",
      });
      assert.equal(h.toasts.some(toast => toast.message === "已成功踢出该成员"), ok);
    });
  }
});

test("kick closes the original modal when its workspace has no remaining entrance", async (t) => {
  for (const ok of [true, false]) {
    await t.test(`ok=${ok}`, async () => {
      const h = kickHarness();
      await h.members.click(h.kick);
      const operation = h.members.click(h.kick);
      const unrelated = { profile: "other-entry", account_id: "workspace-b" };
      h.reply(0, {
        ok, errors: ok ? [] : ["空间已无可用入口"], mothers: [unrelated],
        workspaces: [{ account_id: "workspace-b", primary_profile: "other-entry", mothers: [unrelated] }],
        workspace_stats: { workspace_count: 1 },
      });
      await tick();
      assert.equal(h.pending.length, 1);
      await operation;
      assert.equal(h.modal.hidden, true);
      assert.equal(h.state.currentMotherProfile, null);
      assert.equal(h.opened.length, 0);
      assert.equal(h.toasts.at(-1).type, ok ? "ok" : "err");
    });
  }
});

test("pending kicks block repeated clicks even after the member buttons are redrawn, then allow retry", async () => {
  const h = kickHarness();
  await h.members.click(h.kick);
  const operation = h.members.click(h.kick);
  await h.members.click(h.kick);
  h.context.openMotherMembers("entry-a");
  const redrawn = renderedButtons(h.members).find(btn => btn.getAttribute("data-kick-uid") === "member-a");
  await h.members.click(redrawn);
  const repeated = h.members.click(redrawn);
  assert.equal(h.pending.length, 1);
  await repeated;
  h.reply(0, { ...h.result, mothers: h.state.mothers, ok: false, error: "删除被拒绝" });
  await operation;
  const retry = renderedButtons(h.members).find(btn => btn.getAttribute("data-kick-uid") === "member-a");
  await h.members.click(retry);
  const retried = h.members.click(retry);
  assert.equal(h.pending.length, 2);
  h.reply(1, h.result);
  await tick();
  assert.equal(h.pending.length, 2);
  await retried;
  assert.doesNotMatch(h.members.innerHTML, /removed@example\.test/);
});

test("kick confirmation expires without sending a request", async () => {
  const h = kickHarness();
  await h.members.click(h.kick);
  assert.equal(h.timers[0].ms, 5000);
  h.timers[0].fn();
  assert.equal(h.kick.textContent, "踢出空间");
  await h.members.click(h.kick);
  assert.equal(h.kick.textContent, "确认踢出?");
  assert.equal(h.pending.length, 0);
});

test("kick state payloads preserve fields that were not returned", async () => {
  const h = kickHarness();
  const { workspaces, workspaceStats } = h.state;
  await h.members.click(h.kick);
  const operation = h.members.click(h.kick);
  h.reply(0, { ok: true, mothers: h.result.mothers });
  await tick();
  assert.equal(h.pending.length, 1);
  await operation;
  assert.equal(h.state.workspaces, workspaces);
  assert.equal(h.state.workspaceStats, workspaceStats);
  assert.doesNotMatch(h.members.innerHTML, /removed@example\.test/);
});

test("kick failures without state refresh the modal while preserving the actual error", async () => {
  const h = kickHarness();
  await h.members.click(h.kick);
  const operation = h.members.click(h.kick);
  h.reply(0, { ok: false, error: "禁止移除受保护账号" }, 403);
  await tick();
  assert.equal(h.pending.length, 2);
  assert.match(h.pending[1].url, /^\/api\/state\?/);
  assert.equal(h.kick.disabled, true);
  h.reply(1, { mothers: h.state.mothers });
  await operation;
  assert.match(h.members.innerHTML, /removed@example\.test/);
  assert.deepEqual(h.toasts.at(-1), { message: "禁止移除受保护账号", type: "err" });
  assert.equal(h.toasts.some(toast => toast.message === "已成功踢出该成员"), false);
  assert.equal(h.kick.disabled, false);
});

test("kick fallback refresh failures never report success and restore the control", async (t) => {
  for (const failure of ["network", "api", "refresh"]) {
    await t.test(failure, async () => {
      const h = kickHarness();
      await h.members.click(h.kick);
      const operation = h.members.click(h.kick);
      if (failure === "network") h.pending[0].reject(new Error("踢出连接中断"));
      else h.reply(0, failure === "api" ? { ok: false, errors: ["删除被拒绝"] } : { ok: true });
      await tick();
      assert.equal(h.pending.length, 2);
      h.pending[1].reject(new Error("状态服务不可用"));
      await operation;
      const prefix = failure === "network" ? "踢出连接中断; " : failure === "api" ? "删除被拒绝; " : "";
      assert.deepEqual(h.toasts.at(-1), { message: `${prefix}状态刷新失败: 状态服务不可用`, type: "err" });
      assert.equal(h.toasts.some(toast => toast.message === "已成功踢出该成员"), false);
      assert.equal(h.kick.disabled, false);
      assert.equal(h.kick.textContent, "踢出空间");
      assert.equal(h.state.motherKicking, false);
    });
  }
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

test("inactive matrix errors are visible and replace stale success summaries", async (t) => {
  for (const last_summary of ["", "上次成功填充 2 个席位"]) {
    await t.test(last_summary || "no previous summary", () => {
      const h = matrixHarness({ active: false, last_summary, last_error: '填充失败: <入口> & "授权已过期"' });
      h.context.renderMatrix();
      assert.equal(h.pill.className, "pill err");
      assert.equal(h.pill.innerHTML, '<span class="dot"></span>填充失败: &lt;入口&gt; &amp; &quot;授权已过期&quot;');
      assert.equal(h.stop.hidden, true);
    });
  }
});

test("stopped matrix tasks use warning styling with or without an error reason", async (t) => {
  for (const last_error of ["", "用户已停止任务"]) {
    await t.test(last_error || "summary only", () => {
      const h = matrixHarness({ active: false, phase: "stopped", last_error, last_summary: "任务已停止" });
      h.context.renderMatrix();
      assert.equal(h.pill.className, "pill warn");
      assert.equal(h.pill.innerHTML, `<span class="dot"></span>${last_error || "任务已停止"}`);
      assert.equal(h.stop.hidden, true);
    });
  }
});

test("active matrix tasks retain their escaped progress message and running fallback", async (t) => {
  for (const [message, expected] of [
    ['<阶段> & "执行中"', "&lt;阶段&gt; &amp; &quot;执行中&quot;"],
    ["", "矩阵执行中..."],
  ]) {
    await t.test(message || "running fallback", () => {
      const h = matrixHarness({ active: true, message, last_error: "旧错误", last_summary: "旧摘要" });
      h.context.renderMatrix();
      assert.equal(h.pill.className, "pill warn");
      assert.equal(h.pill.innerHTML, `<span class="dot"></span>${expected}`);
      assert.equal(h.stop.hidden, false);
    });
  }
});

test("successful matrix tasks keep their escaped summary and success styling", () => {
  const h = matrixHarness({ active: false, last_error: "", last_summary: '<完成> & "2 个席位"' });
  h.context.renderMatrix();
  assert.equal(h.pill.className, "pill ok");
  assert.equal(h.pill.innerHTML, '<span class="dot"></span>&lt;完成&gt; &amp; &quot;2 个席位&quot;');
  assert.equal(h.stop.hidden, true);
});

test("empty matrix state keeps its idle text and muted styling", () => {
  const h = matrixHarness();
  h.context.renderMatrix();
  assert.equal(h.pill.className, "pill muted");
  assert.equal(h.pill.innerHTML, '<span class="dot"></span>矩阵空闲');
  assert.equal(h.stop.hidden, true);
});

function accountDeleteHarness() {
  const h = harness();
  const batch = button("删除已选"), rows = button("");
  h.elements.set("#btnDeleteSelected", batch);
  h.elements.set("#accountsTbody", rows);
  h.state.selectedIds = new Set(["removed", "running", "protected"]);
  vm.runInContext([
    section("  async function deleteAccountIds(", "  async function runBatch("),
    section('    $("#btnDeleteSelected")?.addEventListener', "    // Table select all & row clicks"),
    section('    $("#accountsTbody")?.addEventListener("click"', "    // Reveal modal copy buttons"),
  ].join("\n"), h.context);
  return { ...h, deleteBatch: batch, accountRows: rows };
}

for (const action of ["single", "batch"]) {
  test(`${action} account deletion refreshes both pools and reports protected/running skips`, async () => {
    const h = accountDeleteHarness();
    const rowButton = button("删除", { "data-act": "delete-one", "data-id": "removed" });
    const operation = action === "single" ? h.accountRows.click(rowButton) : h.deleteBatch.click();
    await tick();
    assert.equal(h.pending[0].url, "/api/accounts/delete");
    assert.deepEqual(JSON.parse(h.pending[0].init.body).ids, action === "single" ? ["removed"] : ["removed", "running", "protected"]);
    h.reply(0, { ok: true, deleted: 1, deleted_ids: ["removed"], deleted_profiles: ["entry-a", "entry-b"], skipped_running: 1, skipped_protected: 1 });
    await tick();
    assert.deepEqual([...h.state.selectedIds], ["running", "protected"]);
    assert.match(h.toasts.at(-1).message, /同步删除 2 个工作空间入口/);
    assert.match(h.toasts.at(-1).message, /运行中 1 个、受保护 1 个/);
    assert.equal(h.toasts.at(-1).type, "err");
    h.reply(1, { accounts: [{ id: "running" }], mothers: [{ profile: "remaining" }], workspaces: [{ account_id: "space" }] });
    await operation;
    assert.equal(h.state.mothers[0].profile, "remaining");
    assert.equal(h.state.accounts[0].id, "running");
  });
}

test("account deletion cancellation or failure preserves the current selection and pools", async () => {
  const h = accountDeleteHarness();
  h.context.uiConfirm = async () => false;
  await h.deleteBatch.click();
  assert.equal(h.pending.length, 0);
  h.context.uiConfirm = async () => true;
  const operation = h.deleteBatch.click();
  await tick();
  h.reply(0, { ok: false, error: "删除失败" }, 500);
  await operation;
  assert.deepEqual([...h.state.selectedIds], ["removed", "running", "protected"]);
  assert.equal(h.applied.length, 0);
  assert.equal(h.toasts.at(-1).type, "err");
  assert.equal(h.pending.length, 1);
});
