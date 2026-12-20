(() => {
  "use strict";

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  const state = {
    activeTab: "workbench",
    filter: "all",
    search: "",
    workspaceFilter: "",
    childView: "accounts",
    motherView: "grouped",
    motherFilter: "all",
    motherSearch: "",
    accounts: [],
    proxies: [],
    proxyChainStatus: {},
    matrix: {},
    matrixStats: {},
    matrixCredentials: [],
    mothers: [],
    workspaces: [],
    workspaceStats: {},
    stats: {},
    batch: {},
    autoManage: {},
    selectedIds: new Set(),
    selectedMatrixIds: new Set(),
    selectedMothers: new Set(),
    openMoreId: null,
    revealId: null,
    revealData: null,
    revealTimer: null,
    logsId: null,
    currentMotherProfile: null,
    exportBundle: null,
    sse: null,
    reconnectTimer: null,
    reconnectDelay: 1000,
    fallbackTimer: null,
    stateRequestId: 0,
    mothersSyncing: false,
    motherSyncRequest: null,
    motherKicking: false,
    sub2Healer: null,
    healerRecords: [],
    healerCounts: {},
    healerSelectedIds: new Set(),
    healerFilter: "all",
    healerSearch: "",
    healerView: "remote",
    healerMissingRecords: [],
    healerMissingReady: false,
    healerMissingError: "",
    healerMissingSearch: "",
    healerMissingSelectedIds: new Set(),
    healerLoaded: false,
    healerLoading: false,
    healerNeedsRefresh: true,
    healerRevision: 0,
    healerAction: "",
    healerConfigDirty: false,
    healerError: "",
    healerNotice: "",
    healerCooldownTimer: null,
  };

  const { esc, showToast, copyText, api, uiConfirm, uiPrompt } = window.TeamUI;

  const workbenchOptionsKey = "gptteam.workbenchOptions.v1";
  const workbenchOptionIds = ["chkAutoRebind2fa", "chkAllowCrossJoin", "chkAutoSub2", "batchConcurrency", "batchRetry"];
  const workbenchOptions = {};
  let optionsSaveWarningShown = false;

  function validWorkbenchOption(el, value) {
    if (el.getAttribute("type") === "checkbox") return typeof value === "boolean";
    return Number.isInteger(value)
      && value >= Number(el.getAttribute("min")) && value <= Number(el.getAttribute("max"));
  }

  function initWorkbenchOptions() {
    let saved = {};
    try {
      const parsed = JSON.parse(window.localStorage.getItem(workbenchOptionsKey) || "{}");
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) saved = parsed;
    } catch (_) {
      // Storage can be unavailable or contain malformed data; keep the page usable.
    }
    for (const id of workbenchOptionIds) {
      const el = $(`#${id}`);
      if (!el) continue;
      const checkbox = el.getAttribute("type") === "checkbox";
      if (Object.prototype.hasOwnProperty.call(saved, id) && validWorkbenchOption(el, saved[id])) {
        workbenchOptions[id] = saved[id];
        el[checkbox ? "checked" : "value"] = checkbox ? saved[id] : String(saved[id]);
      }
      const save = () => {
        if (!checkbox && el.value.trim() === "") return;
        const value = checkbox ? el.checked : Number(el.value);
        if (!validWorkbenchOption(el, value)) return;
        workbenchOptions[id] = value;
        try {
          window.localStorage.setItem(workbenchOptionsKey, JSON.stringify(workbenchOptions));
        } catch (_) {
          if (!optionsSaveWarningShown) {
            optionsSaveWarningShown = true;
            showToast("浏览器无法保存操作选项，刷新后将无法保留本次修改", "err");
          }
        }
      };
      el.addEventListener("change", save);
      if (!checkbox) el.addEventListener("input", save);
    }
  }

  const renderedHtml = new WeakMap();
  const renderedRows = new WeakMap();

  function setProperty(el, name, value) {
    if (el && el[name] !== value) el[name] = value;
  }

  function setHtml(el, html) {
    if (el && renderedHtml.get(el) !== html) {
      el.innerHTML = html;
      renderedHtml.set(el, html);
    }
  }

  // Compare rendered output, including local selection, menus and quota countdowns.
  // Keep unchanged nodes (and their in-flight button state) attached to the DOM.
  function renderKeyedHtml(container, rows, emptyHtml = "") {
    if (!rows.length) {
      setHtml(container, emptyHtml);
      renderedRows.delete(container);
      return;
    }
    let previous = renderedRows.get(container);
    if (!previous) {
      container.textContent = "";
      renderedHtml.delete(container);
      previous = new Map();
    }
    const keys = new Set(rows.map(([key]) => key));
    for (const [key, row] of previous) {
      if (!keys.has(key)) row.node.remove();
    }
    const next = new Map();
    rows.forEach(([key, html], index) => {
      let row = previous.get(key);
      if (!row || row.html !== html) {
        const template = document.createElement("template");
        template.innerHTML = html;
        const node = template.content.firstElementChild;
        if (row) container.replaceChild(node, row.node);
        row = { html, node };
      }
      const current = container.children[index] || null;
      if (row.node !== current) container.insertBefore(row.node, current);
      next.set(key, row);
    });
    renderedRows.set(container, next);
  }

  function fmtTs(ts) {
    if (!ts) return "-";
    try {
      const d = new Date(ts);
      if (Number.isNaN(d.getTime())) return String(ts).slice(0, 19).replace("T", " ");
      const pad = (n) => String(n).padStart(2, "0");
      return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
    } catch (_) {
      return String(ts).slice(0, 19);
    }
  }

  function formatResetTs(ts) {
    if (!ts) return "";
    const diff = Number(ts) - Math.floor(Date.now() / 1000);
    if (diff <= 0) return "即将重置";
    const h = Math.floor(diff / 3600);
    const m = Math.floor((diff % 3600) / 60);
    return h > 0 ? `${h}h${m}m后重置` : `${m}m后重置`;
  }

  function quotaBarColor(pct) {
    if (pct === null || pct === undefined) return "";
    if (pct <= 15) return "low";
    if (pct <= 45) return "mid";
    return "";
  }

  function updateMotherSyncButtons() {
    const request = state.motherSyncRequest;
    const targets = request?.account_id
      ? ((state.workspaces || []).find((w) => w.account_id === request.account_id)?.profiles || [])
      : request?.profiles || (request?.profile ? [request.profile] : null);
    for (const btn of $$('#btnSyncMothers, [data-m-act="sync"], [data-mrow-act="sync"], [data-mbatch="sync"]')) {
      if (state.mothersSyncing) {
        if (btn.dataset.syncLabel === undefined) {
          btn.dataset.syncLabel = btn.textContent;
          btn.dataset.syncDisabled = btn.disabled ? "1" : "0";
        }
        setProperty(btn, "disabled", true);
        const isTarget = !targets || targets.includes(btn.getAttribute("data-m-prof"))
          || (request?.account_id && btn.getAttribute("data-m-ws") === request.account_id)
          || (request?.profiles && btn.getAttribute("data-mbatch") === "sync");
        setProperty(btn, "textContent", isTarget ? "同步中..." : btn.dataset.syncLabel);
      } else if (btn.dataset.syncLabel !== undefined) {
        setProperty(btn, "textContent", btn.dataset.syncLabel);
        setProperty(btn, "disabled", btn.dataset.syncDisabled === "1");
        delete btn.dataset.syncLabel;
        delete btn.dataset.syncDisabled;
      }
    }
  }

  async function syncMothers(body, successMessage, url = "/api/mothers/sync") {
    if (state.mothersSyncing) return;
    state.mothersSyncing = true;
    state.motherSyncRequest = body;
    updateMotherSyncButtons();
    showToast(body.account_id ? `正在同步空间 ${body.account_id} 内的全部入口...`
      : body.profile ? `正在同步 ${body.profile} 的空间席位...`
      : body.profiles ? `正在同步 ${body.profiles.length} 个指定入口的空间席位...`
      : "正在同步全部工作空间席位...");
    try {
      let syncError = null;
      try {
        await api(url, { method: "POST", body });
      } catch (err) {
        syncError = err;
      }
      try {
        // Partial failures can still update some spaces. Always read fresh state.
        await fetchState();
      } catch (err) {
        showToast([syncError?.message, `状态刷新失败: ${err.message}`].filter(Boolean).join("; "), "err");
        return;
      }
      showToast(syncError ? syncError.message : successMessage, syncError ? "err" : "ok");
    } finally {
      state.mothersSyncing = false;
      state.motherSyncRequest = null;
      updateMotherSyncButtons();
    }
  }

  function syncMotherSelectOptions() {
    const mothers = state.mothers || [];
    const workspaces = state.workspaces || [];
    const targets = [$("#targetMotherSelect"), $("#importTargetMother")].filter(Boolean);
    for (const sel of targets) {
      const cur = sel.value || "auto";
      const opts = [`<option value="auto">${sel.id === "targetMotherSelect" ? "自动 / 沿用子号分配" : "自动选空位空间"}</option>`];
      for (const w of workspaces) {
        if (!w.account_id) continue;
        const name = w.alias ? `${w.alias} (${w.short_id})` : w.short_id;
        const cap = w.seats_entitled > 0 ? ` ${w.seats_used}/${w.seats_entitled} · 余${w.seats_free}` : ` 已用${w.seats_used}`;
        opts.push(`<option value="ws:${esc(w.account_id)}">📁 空间 ${esc(name)} ·${esc(cap)} (${w.mother_count}母号)</option>`);
      }
      for (const m of mothers) {
        opts.push(`<option value="${esc(m.profile)}">🔑 ${esc(m.profile)} · ${esc(m.email || "未绑定邮箱")}</option>`);
      }
      setHtml(sel, opts.join(""));
      if (Array.from(sel.options).some((o) => o.value === cur)) {
        setProperty(sel, "value", cur);
      }
    }

    const wsSel = $("#workspaceFilterSelect");
    if (wsSel) {
      const curWs = state.workspaceFilter || "";
      const wsOpts = [`<option value="">全部工作空间</option>`, `<option value="__none__">尚未入 Team 的子号</option>`];
      for (const w of workspaces) {
        if (!w.account_id) continue;
        const name = w.alias ? `${w.alias} (${w.short_id})` : w.short_id;
        wsOpts.push(`<option value="${esc(w.account_id)}">📁 ${esc(name)} · ${w.seats_used}/${w.seats_entitled || "?"}</option>`);
      }
      setHtml(wsSel, wsOpts.join(""));
      setProperty(wsSel, "value", Array.from(wsSel.options).some((o) => o.value === curWs) ? curWs : "");
    }
  }

  function renderMothers() {
    if (state.activeTab !== "workbench") return;
    const grid = $("#mothersGrid");
    if (!grid) return;
    const mothers = state.mothers || [];
    const workspaces = state.workspaces || [];
    const wsStats = state.workspaceStats || {};
    syncMotherSelectOptions();

    const summaryEl = $("#wsStripSummary");
    if (summaryEl) {
      const wCnt = Number(wsStats.workspace_count || 0);
      const mCnt = mothers.length;
      const free = Number(wsStats.seats_free || 0);
      const ent = Number(wsStats.seats_entitled || 0);
      setProperty(summaryEl, "textContent", `工作空间 ${wCnt} 个 · 登录入口 ${mCnt} 个 · 真实空余席位 ${free}${ent ? ` / ${ent}` : ""}（点击下方空间卡片可筛选该空间账号）`);
    }

    if (!workspaces.length && !mothers.length) {
      renderKeyedHtml(grid, [], `<div class="muted-note">尚未配置工作空间入口，请点击右上角「+ 添加空间入口」或到「工作空间池」批量导入</div>`);
      return;
    }

    renderKeyedHtml(grid, workspaces
      .map((w) => {
        const used = Number(w.seats_used || 0);
        const ent = Number(w.seats_entitled || 0);
        const free = Number(w.seats_free || 0);
        const pend = Number(w.pending_invites || 0);
        const pct = ent > 0 ? Math.min(100, Math.round((used / ent) * 100)) : 0;
        const isActive = Boolean(w.account_id) && state.workspaceFilter === w.account_id;
        const hasErr = Number(w.error_count || 0) > 0 && Number(w.online_count || 0) === 0;
        const pillCls = hasErr ? "err" : Number(w.online_count || 0) > 0 ? "ok" : "warn";
        const pillTxt = `入口 ${w.online_count || 0}/${w.mother_count || 0} 在线`;
        const titleHtml = w.alias
          ? `<span class="ws-alias-tag">${esc(w.alias)}</span><span class="ws-id-mono">${esc(w.short_id)}</span>`
          : `<span class="ws-id-mono">${esc(w.account_id ? w.short_id : w.primary_profile)}</span>`;
        const seatTxt = ent > 0 ? `<b>${used}</b> / ${ent} (余 <b class="${free > 0 ? "good" : ""}">${free}</b>)` : `已用 <b>${used}</b> / ?`;
        return [w.group_key, `
        <div class="ws-chip ${isActive ? "active" : ""}" data-ws-pick="${esc(w.account_id || "")}" title="点击筛选 Workspace ${esc(w.account_id || w.primary_profile)} 下的账号">
          <div class="ws-chip-top">
            <div class="ws-chip-title">${titleHtml}</div>
            <span class="pill ${pillCls}" style="padding:2px 7px;font-size:11px"><span class="dot"></span>${esc(pillTxt)}</span>
          </div>
          <div class="ws-chip-meta">
            <span>🟢 <b>${w.worker_seat_count || 0}</b> 产能 · 席位 ${seatTxt}${pend ? ` · 待接 ${pend}` : ""}</span>
            <span>入口: ${esc((w.profiles || []).join(", "))}</span>
          </div>
          <div class="seat-bar-wrap"><div class="seat-bar-fill" style="width:${pct}%"></div></div>
          <div class="ws-chip-actions">
            ${w.primary_profile ? `<button class="btn xs cyan" data-m-act="sync" data-m-prof="${esc(w.primary_profile)}" ${w.account_id ? `data-m-ws="${esc(w.account_id)}" title="同步此空间内全部账号的凭证与席位"` : ""}>🔄 同步</button>` : ""}
            ${w.primary_profile ? `<button class="btn xs" data-m-act="promote-all" data-m-prof="${esc(w.primary_profile)}">👑 升Owner</button>` : ""}
            ${w.primary_profile ? `<button class="btn xs" data-m-act="members" data-m-prof="${esc(w.primary_profile)}">👥 成员 (${w.member_count || 0})</button>` : ""}
            ${w.account_id ? `<button class="btn xs ghost" data-ws-alias-edit="${esc(w.account_id)}">✏ 备注</button>` : ""}
          </div>
        </div>`];
      }));
    updateMotherSyncButtons();
  }

  function renderStats() {
    const s = state.stats || {};
    const mStats = state.matrixStats || {};
    const map = {
      cntAll: s.total || 0,
      cntRebindDone: s.rebind_done || 0,
      cntHasOAuthSub: s.has_oauth || 0,
      cntNeedsLogin: s.needs_login || 0,
      cntLoginDone: s.login_done || 0,
      cntNeedsRebind: s.needs_rebind || 0,
      cntNeedsSms: s.needs_sms || 0,
      cntNeedsTeam: s.needs_team || 0,
      cntReadyOwner: s.ready_owner || 0,
      cntQuotaDone: mStats.quota_available ?? s.quota_checked ?? 0,
      cntSub2Done: mStats.sub2_uploaded ?? s.sub2_uploaded ?? 0,
      cntHasOAuth: mStats.with_oauth ?? s.has_oauth ?? 0,
      cntQuotaChecked: mStats.quota_checked ?? s.quota_checked ?? 0,
      cntQuotaAvailable: mStats.quota_available ?? 0,
      cntQuotaTotalSeats: mStats.active_paid ?? mStats.active ?? 0,
      cntSub2Uploaded: mStats.sub2_uploaded ?? s.sub2_uploaded ?? 0,
      cntUnexported: mStats.unexported ?? s.unexported ?? 0,
      cntFailed: s.failed || 0,
      cntHealthyPool: s.healthy_count || 0,
      cntAbnormalPool: s.abnormal_count || 0,
      cntWorkerPool: s.worker_count || 0,
      cntDonorPool: s.donor_count || 0,
      cntPendingPool: s.pending_count || 0,
      cntDeadPool: s.dead_count || 0,
    };
    for (const [id, val] of Object.entries(map)) {
      const el = document.getElementById(id);
      setProperty(el, "textContent", String(val));
    }

    const b = state.batch || {};
    const active = Boolean(b.active);
    const stopBtn = $("#btnStopBatch");
    const banner = $("#batchBanner");
    setProperty(stopBtn, "hidden", !active);
    setProperty(banner, "hidden", !active);
    if (active) {
      const prog = `${b.completed || 0}/${b.total || 0}`;
      setProperty($("#batchProgress"), "textContent", prog);
      setProperty($("#batchBannerText"), "textContent", `批量 [${b.mode}] 执行中: ${prog} (成功 ${b.succeeded || 0} / 失败 ${b.failed || 0})`);
    }
  }

  function renderQuotaCellHtml(a, emptyText = "未测额度") {
    const p5 = a.quota_5h_pct;
    const p7 = a.quota_7d_pct;
    if (!(a.quota_ok || (p5 !== null && p5 !== undefined) || (p7 !== null && p7 !== undefined))) {
      return `<span class="muted-note">${a.plan_type ? esc(a.plan_type.toUpperCase()) + " · " : ""}${esc(emptyText)}</span>`;
    }
    return `<div class="quota-box">
      <div style="display:flex;justify-content:space-between;font-size:11px;color:var(--muted)">
        <span>${esc((a.plan_type || "team").toUpperCase())}</span>
        <span>${a.quota_allowed === 0 ? "⚠ 限额" : "✓ 可用"}</span>
      </div>
      <div class="quota-line" title="${esc(formatResetTs(a.quota_5h_reset))}">
        <span class="quota-lbl">5h</span>
        <div class="quota-bar"><i class="${quotaBarColor(p5)}" style="width:${p5 ?? 0}%"></i></div>
        <span class="quota-val">${p5 !== null && p5 !== undefined ? `${p5}%` : "-"}</span>
      </div>
      ${p7 !== null && p7 !== undefined || p5 === null || p5 === undefined ? `<div class="quota-line" title="${esc(formatResetTs(a.quota_7d_reset))}">
        <span class="quota-lbl">7d</span>
        <div class="quota-bar"><i class="${quotaBarColor(p7)}" style="width:${p7 ?? 0}%"></i></div>
        <span class="quota-val">${p7 !== null && p7 !== undefined ? `${p7}%` : "-"}</span>
      </div>` : ""}
    </div>`;
  }

  function renderAccountMultiQuotaHtml(a) {
    const creds = (a.seat_creds || []).filter((c) => c.seat_status !== "kicked");
    if (!creds.length) {
      return renderQuotaCellHtml(a, "未测额度");
    }
    const isSeatProbed = (c) => Boolean(c.quota_ok || (c.quota_5h_pct !== null && c.quota_5h_pct !== undefined));
    const wsMap = new Map((state.workspaces || []).map((w) => [w.account_id, w]));
    return `<div class="multi-quota-list">${creds
      .map((c) => {
        const ws = wsMap.get(c.workspace_id) || {};
        const fallbackName = c.plan_type ? String(c.plan_type).toUpperCase() : "Team";
        const baseName = String(ws.alias || fallbackName).trim();
        const wid8 = String(c.workspace_id || "").slice(0, 8);
        const label = wid8 && !baseName.includes(wid8) ? `${baseName} (${wid8})` : baseName || wid8;
        const p5 = c.quota_5h_pct;
        const p7 = c.quota_7d_pct;
        const probed = isSeatProbed(c);
        const headRight =
          c.seat_status === "abnormal"
            ? `<span style="color:var(--bad)">⚠ 异常</span>`
            : probed
            ? c.quota_allowed === 0
              ? "⚠ 限额"
              : "✓ 可用"
            : `<span style="color:var(--muted)">待测</span>`;
        const body = probed
          ? `<div class="quota-line">
              <span class="quota-lbl">${c.plan_type === "free" ? "主" : "5h"}</span>
              <div class="quota-bar"><i class="${quotaBarColor(p5)}" style="width:${p5 ?? 0}%"></i></div>
              <span class="quota-val">${p5 !== null && p5 !== undefined ? `${p5}%` : "-"}</span>
            </div>
            ${p7 !== null && p7 !== undefined ? `<div class="quota-line">
              <span class="quota-lbl">7d</span>
              <div class="quota-bar"><i class="${quotaBarColor(p7)}" style="width:${p7 ?? 0}%"></i></div>
              <span class="quota-val">${p7}%</span>
            </div>` : ""}`
          : `<button class="mini-copy" style="margin-top:2px" data-act="quota-cred" data-cred-id="${esc(c.id)}" title="单测此空间 5h/7d Codex 额度">📊 点击单测此空间额度</button>`;
        return `<div class="multi-quota-item" title="Workspace ${esc(c.workspace_id)} · ${esc(formatResetTs(c.quota_5h_reset))}">
          <div class="multi-quota-head">
            <span class="multi-quota-ws">${esc(label)}</span>
            <span style="display:inline-flex;align-items:center;gap:5px;white-space:nowrap;flex-shrink:0">
              <span>${headRight}</span>
              <button class="mini-copy" data-act="quota-cred" data-cred-id="${esc(c.id)}" title="单测此空间 5h/7d Codex 额度">测</button>
            </span>
          </div>
          ${body}
        </div>`;
      })
      .join("")}</div>`;
  }

  function renderMatrix() {
    if (state.activeTab !== "workbench") return;
    const mx = state.matrix || {};
    const mStats = state.matrixStats || {};
    const rows = state.matrixCredentials || [];

    const cntBadge = $("#cntMatrixBadge");
    setProperty(cntBadge, "textContent", String(mStats.active ?? rows.length));

    const mxPill = $("#matrixStatusPill");
    setProperty($("#btnSub2Details"), "hidden", !mx.sub2_result);
    const stopMxBtn = $("#btnStopMatrix");
    setProperty(stopMxBtn, "hidden", !mx.active);
    if (mxPill) {
      const cls = mx.active || mx.phase === "stopped" ? "warn" : mx.last_error ? "err" : mx.last_summary ? "ok" : "muted";
      setProperty(mxPill, "className", `pill ${cls}`);
      const txt = mx.active ? mx.message || "矩阵执行中..." : mx.last_error || mx.last_summary || "矩阵空闲";
      setHtml(mxPill, `<span class="dot"></span>${esc(txt)}`);
    }

    const isMatrix = state.childView === "matrix";
    const accWrap = $("#accountsTableWrap");
    const mxWrap = $("#matrixTableWrap");
    const mxTools = $("#matrixToolbarBtns");
    setProperty(accWrap, "hidden", isMatrix);
    setProperty(mxWrap, "hidden", !isMatrix);
    setProperty(mxTools, "hidden", !isMatrix);

    if (!isMatrix) return;
    setProperty($("#tableCountText"), "textContent", `共 ${rows.length} 条矩阵凭证（已拿 OAuth ${mStats.with_oauth || 0} · 异常 ${mStats.abnormal || 0}）`);

    const chkAllMx = $("#chkSelectAllMatrix");
    if (chkAllMx) {
      setProperty(chkAllMx, "checked", rows.length > 0 && rows.every((r) => state.selectedMatrixIds.has(r.id)));
    }

    const tbody = $("#matrixTbody");
    if (!tbody) return;
    if (!rows.length) {
      renderKeyedHtml(tbody, [], `<tr><td colspan="6" class="empty-cell">暂无矩阵凭证，可先导入账号并点击「🚀 一键最大化凭证」</td></tr>`);
      return;
    }

    const wsMap = new Map((state.workspaces || []).map((w) => [w.account_id, w]));
    renderKeyedHtml(tbody, rows
      .map((r) => {
        const checked = state.selectedMatrixIds.has(r.id) ? "checked" : "";
        const ws = wsMap.get(r.workspace_id) || {};
        const sst = r.seat_status || "active";
        const stCls = sst === "active" && r.has_oauth ? "ok" : sst === "abnormal" ? "err" : sst === "kicked" ? "muted" : "warn";
        const stTxt = sst === "kicked" ? "已踢出" : sst === "abnormal" ? "异常待踢" : r.has_oauth ? "已取凭证" : "待拿OAuth";
        const s2Tag = r.sub2_account_id
          ? `<span class="tag good">Sub2 #${esc(r.sub2_account_id)}</span>`
          : r.sub2_error
          ? `<span class="tag warn" title="${esc(r.sub2_error)}">Sub2 失败</span>`
          : "";
        return [r.id, `
        <tr data-mx-id="${esc(r.id)}">
          <td><input class="row-mx-chk" type="checkbox" value="${esc(r.id)}" ${checked}></td>
          <td>
            <div class="email-main">${esc(r.email)}</div>
            <div class="sub-tags" style="margin-top:4px">
              <span class="tag">${esc(r.team_role || "account-owner")}</span>
              ${r.export_count > 0 ? `<span class="tag good">已导×${r.export_count}</span>` : ""}
              ${s2Tag}
            </div>
          </td>
          <td>
            ${ws.alias ? `<div><span class="ws-alias-tag">${esc(ws.alias)}</span></div>` : ""}
            <div class="ws-id-mono">${esc(r.workspace_id)}</div>
            ${r.invited_by ? `<div class="muted-note">邀请母号：${esc(r.invited_by)}</div>` : ""}
          </td>
          <td>${renderQuotaCellHtml(r, "待测额度")}</td>
          <td>
            <span class="pill ${stCls}"><span class="dot"></span>${esc(stTxt)}</span>
            ${r.last_error ? `<div class="cell-err" title="${esc(r.last_error)}">${esc(r.last_error)}</div>` : ""}
          </td>
          <td style="text-align:right">
            <div class="row-actions">
              <button class="btn xs" data-mx-act="quota-one" data-mx-id="${esc(r.id)}" title="刷新该工作空间 5h / 7d Codex 额度">测额度</button>
              <button class="btn xs cyan" data-mx-act="harvest-one" data-mx-id="${esc(r.id)}">取凭证</button>
              <button class="btn xs amber" data-mx-act="push-one" data-mx-id="${esc(r.id)}" ${r.has_oauth ? "" : "disabled"}>推Sub2</button>
              <button class="btn xs" data-mx-act="export-one" data-mx-id="${esc(r.id)}" ${r.has_oauth ? "" : "disabled"}>导出</button>
            </div>
          </td>
        </tr>`];
      }));
  }

  function renderAccounts() {
    if (state.activeTab !== "workbench") return;
    // Matrix status/stop controls also belong to the account view.
    renderMatrix();
    updateSelectionUI();
    if (state.childView === "matrix") return;
    const tbody = $("#accountsTbody");
    if (!tbody) return;
    const rows = state.accounts || [];
    setProperty($("#tableCountText"), "textContent", `共 ${rows.length} 个账号`);

    if (!rows.length) {
      renderKeyedHtml(tbody, [], `<tr><td colspan="6" class="empty-cell">当前筛选下暂无账号，可点击左上角「+ 导入账号 (账密2FA)」导入</td></tr>`);
      return;
    }

    const wsMap = new Map((state.workspaces || []).map((w) => [w.account_id, w]));

    renderKeyedHtml(tbody, rows
      .map((a) => {
        const checked = state.selectedIds.has(a.id) ? "checked" : "";
        const st = a.status || "pending";
        const pillCls = st === "success" ? "ok" : st === "running" ? "warn" : st === "failed" ? "err" : "muted";
        const stLabel = st === "success" ? "完成" : st === "running" ? "运行中" : st === "failed" ? "失败" : "待执行";
        const isProt = Number(a.is_protected || 0) === 1;
        const kind = a.account_kind || (a.account_health === "oauth_blocked" ? "donor" : a.sms_ok || a.has_oauth ? "worker" : "pending");
        const kindBadge =
          kind === "worker"
            ? `<span class="tag good" title="Web 与 Codex OAuth 均正常，主力产能号">🟢 产能号</span>`
            : kind === "donor"
            ? `<span class="tag warn" title="Web可登录带空间，但Codex OAuth触发email_otp，适合拉产能号接管后退位">🟠 空间中转号</span>`
            : kind === "dead"
            ? `<span class="tag bad" title="无法登录或已被风控清理">🔴 废号</span>`
            : `<span class="tag" title="尚未探测或临时限流待重试">🟡 待探测</span>`;

        const tags = [
          isProt ? `<span class="shield-badge">🛡️ 防踢保护</span>` : "",
          kindBadge,
          a.rebind_ok ? `<span class="tag good">已换2FA</span>` : `<span class="tag">待换2FA</span>`,
          a.sms_ok ? `<span class="tag purple">已接码</span>` : a.phone_required ? `<span class="tag warn">需接码</span>` : `<span class="tag">待接码</span>`,
          a.has_oauth ? `<span class="tag cyan">OAuth</span>` : "",
          a.export_count > 0 ? `<span class="tag good">已导×${a.export_count}</span>` : a.has_oauth ? `<span class="tag warn">未导出</span>` : "",
          a.sub2_account_id ? `<span class="tag good">Sub2 #${esc(a.sub2_account_id)}</span>` : "",
          `<button class="tag note-btn" data-act="note" data-id="${esc(a.id)}">${a.note ? esc(a.note) : "+备注"}</button>`,
        ]
          .filter(Boolean)
          .join("");

        const seatCreds = (a.seat_creds || []).filter((c) => c.seat_status !== "kicked");
        const motherCell = seatCreds.length
          ? `<div style="display:flex;flex-direction:column;gap:4px">${seatCreds
              .map((c) => {
                const ws = wsMap.get(c.workspace_id) || {};
                const wName = ws.alias ? `${ws.alias} (${String(c.workspace_id).slice(0, 8)})` : String(c.workspace_id).slice(0, 12);
                const roleTag =
                  c.team_role === "account-owner"
                    ? `<span class="tag good">👑 Owner</span>`
                    : `<span class="tag warn">${esc(c.team_role || "member")}</span>`;
                return `<div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap"><span class="ws-id-mono">${esc(wName)}</span>${roleTag}${c.has_oauth ? `<span class="tag cyan">OAuth</span>` : ""}</div>`;
              })
              .join("")}</div>`
          : a.team_account_id || a.team_profile
          ? `<div><b>${esc(a.team_account_id ? a.team_account_id.slice(0, 12) : a.team_profile)}</b></div>
             <div style="margin-top:4px">${
               a.owner_ok
                 ? `<span class="tag good">👑 account-owner</span>`
                 : a.joined_ok
                 ? `<span class="tag warn">${esc(a.team_role || "member")}</span>`
                 : `<span class="tag">邀请中</span>`
             }</div>`
          : a.team_status === "handed_over"
          ? `<span class="tag warn">🔄 已交接退位 · 不占位</span>`
          : a.team_status === "kicked"
          ? `<span class="tag bad">🚫 风控已踢出 · 不占位</span>`
          : `<span class="muted-note">待加入空间 (${esc(a.target_mother || "auto")})</span>`;

        const quotaCell = renderAccountMultiQuotaHtml(a);

        return [a.id, `
        <tr data-id="${esc(a.id)}">
          <td><input type="checkbox" class="row-chk" data-id="${esc(a.id)}" ${checked}></td>
          <td>
            <div class="email-cell">
              <div class="email-top">
                <span class="email-text">${esc(a.email)}</span>
                <button class="mini-copy" data-act="copy-email" data-email="${esc(a.email)}" title="复制邮箱">复制</button>
              </div>
              <div class="tag-row">${tags}</div>
            </div>
          </td>
          <td>${motherCell}</td>
          <td>${quotaCell}</td>
          <td>
            <div class="status-cell">
              <div style="display:flex;gap:6px;align-items:center">
                <span class="pill ${pillCls}" style="padding:2px 8px;font-size:11px"><span class="dot"></span>${stLabel}</span>
                <span style="font-size:12px;color:#cbd5e1">${esc(a.stage || "")}</span>
              </div>
              <div class="status-msg" title="${esc(a.message || "")}">${esc(a.message || "")}</div>
            </div>
          </td>
          <td>
            <div class="row-actions">
              <button class="btn xs primary" data-act="single-pipeline" data-id="${esc(a.id)}" title="执行单号全流程（默认不换2FA）：探活查席位→入空间升Owner→接码→测额度">▶ 全流程</button>
              <button class="btn xs cyan" data-act="reveal" data-id="${esc(a.id)}" title="查看账密、2FA 素材、实时验证码与各空间 OAuth 凭证">🔑 素材/凭证</button>
              <button class="btn xs" data-act="single-quota" data-id="${esc(a.id)}" title="实时检测该账号所有空间的 Codex 5h/7d 额度">📊 额度</button>
              <button class="btn xs" data-act="logs" data-id="${esc(a.id)}" title="查看该账号实时执行日志">📜 日志</button>
              <button class="btn xs amber" data-act="single-sub2" data-id="${esc(a.id)}" title="上传当前账号 OAuth 凭证到 Sub2API">🚀 推Sub2</button>
              <button class="btn xs" data-act="single-sms" data-id="${esc(a.id)}" title="仅接码获取 Codex OAuth 凭证">📱 接码</button>
              <button class="btn xs ${isProt ? "ok" : "ghost"}" data-act="toggle-protect" data-id="${esc(a.id)}" data-prot="${isProt ? "0" : "1"}" title="${isProt ? "点击解除防踢保护" : "点击锁定防踢保护（不会自动踢出）"}">${isProt ? "🔓 解保" : "🔒 防踢"}</button>
              ${isProt ? "" : `<button class="btn xs danger" data-act="kick-seats" data-id="${esc(a.id)}" title="将该账号从所有所属 Team 工作空间踢出">🚫 踢席</button>`}
              <button class="btn xs ghost" data-act="more" data-id="${esc(a.id)}" title="更多操作">⋯</button>
              ${
                state.openMoreId === a.id
                  ? `<div class="more-menu">
                      <button data-act="single-rebind" data-id="${esc(a.id)}">🔒 仅换绑 2FA</button>
                      <button data-act="single-join" data-id="${esc(a.id)}">👑 仅入 Team 升 Owner</button>
                      <button data-act="set-mother" data-id="${esc(a.id)}">🎯 指定目标空间</button>
                      <button data-act="delete-one" data-id="${esc(a.id)}" class="danger-item">🗑 删除账号</button>
                    </div>`
                  : ""
              }
            </div>
          </td>
        </tr>`];
      }));
  }

  function filterMothersList(mothers) {
    const f = state.motherFilter || "all";
    const q = (state.motherSearch || "").trim().toLowerCase();
    return (mothers || []).filter((m) => {
      const ent = Number(m.seats_entitled || 0);
      const used = Number(m.seats_used || 0);
      const pend = Number(m.pending_invites || 0);
      const free = ent > 0 ? Math.max(0, ent - used - pend) : 0;
      if (f === "has_free" && free <= 0) return false;
      if (f === "full" && (ent <= 0 || free > 0)) return false;
      if (f === "protected" && m.protected === false) return false;
      if (f === "token_error" && !(m.token_status === "error" || m.token_expired)) return false;
      if (q) {
        const hay = `${m.profile || ""} ${m.email || ""} ${m.account_id || ""} ${m.workspace_alias || ""} ${m.plan_type || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }

  function renderMotherRowsHtml(items, compactInGroup = false) {
    return (items || [])
      .map((m) => {
        const checked = state.selectedMothers.has(m.profile) ? "checked" : "";
        const used = Number(m.seats_used || 0);
        const ent = Number(m.seats_entitled || 0);
        const pend = Number(m.pending_invites || 0);
        const free = ent > 0 ? Math.max(0, ent - used - pend) : 0;
        const pct = ent > 0 ? Math.min(100, Math.round((used / ent) * 100)) : 0;
        const members = m.members || [];
        const nonOwners = members.filter((x) => (x.role || "") !== "account-owner").length;
        const ownerHtml =
          members.length === 0
            ? `<span class="tag muted">未拉取成员</span>`
            : nonOwners === 0
            ? `<span class="tag ok">👑 全员 Owner (${members.length})</span>`
            : `<span class="tag warn">${nonOwners} 人待升 Owner (共 ${members.length})</span>`;

        const protTag =
          m.protected !== false
            ? `<span class="shield-badge">🛡️ 受保护</span>`
            : `<span class="tag">🔓 未锁定</span>`;
        const enTag = m.enabled === false ? `<span class="tag muted">已停用</span>` : `<span class="tag ok">启用中</span>`;
        const credTag = m.has_credentials ? `<span class="tag cyan">账密2FA</span>` : "";

        const tokClass = m.token_status === "error" || m.token_expired ? "err" : m.synced_at ? "ok" : "warn";
        const tokLabel =
          m.token_status === "error" ? "Token 异常" : m.token_expired ? "Token 已过期" : m.synced_at ? "在线正常" : "待同步";

        const wsCol = compactInGroup
          ? ""
          : `<td>
              ${m.workspace_alias ? `<div style="margin-bottom:2px"><span class="ws-alias-tag">${esc(m.workspace_alias)}</span></div>` : ""}
              <div style="font-family:monospace;font-size:12px">${esc(m.account_id || "(待自动发现)")}</div>
              <div class="muted-note">套餐：${esc(m.plan_type || "team")}</div>
            </td>
            <td>
              <div style="display:flex;align-items:center;gap:8px">
                <span>已用 <b>${used}</b> / ${ent || "?"} · 空位 <b class="${free > 0 ? "good" : ""}">${free}</b> · 待接 <b>${pend}</b></span>
              </div>
              <div class="seat-bar-wrap" style="max-width:180px;margin-top:5px"><div class="seat-bar-fill" style="width:${pct}%"></div></div>
            </td>
            <td>${ownerHtml}</td>`;

        return `
        <tr data-m-profile="${esc(m.profile)}">
          <td><input class="row-m-chk" type="checkbox" value="${esc(m.profile)}" ${checked}></td>
          <td>
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              <span class="mother-profile-tag">${esc(m.profile)}</span>
              <span class="email-main">${esc(m.email || "(待登录/同步邮箱)")}</span>
            </div>
            <div class="sub-tags" style="margin-top:4px">${protTag}${enTag}${credTag}</div>
          </td>
          ${wsCol}
          <td>
            <span class="pill ${tokClass}"><span class="dot"></span>${esc(tokLabel)}</span>
            <div class="muted-note" style="margin-top:3px">${esc(fmtTs(m.synced_at))}</div>
            ${m.last_error ? `<div class="cell-err" title="${esc(m.last_error)}">${esc(m.last_error)}</div>` : ""}
          </td>
          <td style="text-align:right">
            <div class="row-actions">
              <button class="btn xs cyan" data-mrow-act="sync" data-m-prof="${esc(m.profile)}">同步</button>
              <button class="btn xs amber" data-mrow-act="refresh" data-m-prof="${esc(m.profile)}">登录/续期</button>
              ${compactInGroup ? "" : `<button class="btn xs" data-mrow-act="promote-all" data-m-prof="${esc(m.profile)}">升Owner</button><button class="btn xs" data-mrow-act="members" data-m-prof="${esc(m.profile)}">成员</button>`}
              <button class="btn xs ghost" data-mrow-act="edit" data-m-prof="${esc(m.profile)}">编辑</button>
              ${m.protected === false ? `<button class="btn xs danger" data-mrow-act="delete" data-m-prof="${esc(m.profile)}">删</button>` : ""}
            </div>
          </td>
        </tr>`;
      })
      .join("");
  }

  function renderMotherList() {
    const mothers = state.mothers || [];
    const workspaces = state.workspaces || [];
    const wsStats = state.workspaceStats || {};

    const tabCnt = $("#tabMotherCnt");
    setProperty(tabCnt, "textContent", String(wsStats.workspace_count || mothers.length));
    if (state.activeTab !== "mothers") return;

    const statMap = {
      mStatTotal: wsStats.workspace_count ?? workspaces.length,
      mStatMothers: wsStats.mother_count ?? mothers.length,
      mStatProtected: wsStats.protected_mothers ?? mothers.filter((m) => m.protected !== false).length,
      mStatEnabled: wsStats.enabled_mothers ?? mothers.filter((m) => m.enabled !== false).length,
      mStatFree: wsStats.seats_free ?? 0,
      mStatEntitled: wsStats.seats_entitled ?? 0,
      mStatUsed: wsStats.seats_used ?? 0,
      mStatPending: wsStats.pending_invites ?? 0,
      mStatNonOwner: wsStats.non_owner_members ?? 0,
      mStatErr: wsStats.error_mothers ?? mothers.filter((m) => m.token_status === "error" || m.token_expired).length,
    };
    for (const [id, v] of Object.entries(statMap)) {
      const el = document.getElementById(id);
      setProperty(el, "textContent", String(v));
    }

    const filtered = filterMothersList(mothers);
    const filteredSet = new Set(filtered.map((m) => m.profile));
    const selHint = $("#motherSelectedHint");
    const selCntEl = $("#mSelCount");
    if (selHint && selCntEl) {
      setProperty(selCntEl, "textContent", String(state.selectedMothers.size));
      setProperty(selHint, "hidden", state.selectedMothers.size === 0);
    }

    const isGrouped = (state.motherView || "grouped") === "grouped";
    const groupWrap = $("#workspacesGroupWrap");
    const flatWrap = $("#mothersFlatWrap");
    setProperty(groupWrap, "hidden", !isGrouped);
    setProperty(flatWrap, "hidden", isGrouped);

    if (isGrouped && groupWrap) {
      const matchedWs = workspaces
        .map((w) => ({ ...w, mothers: (w.mothers || []).filter((m) => filteredSet.has(m.profile)) }))
        .filter((w) => w.mothers.length > 0);
      if (!matchedWs.length) {
        renderKeyedHtml(groupWrap, [], `<div class="card empty-cell">暂无匹配的工作空间或母号，点击「+ 批量导入母号」或「+ 添加单个母号」</div>`);
      } else {
        renderKeyedHtml(groupWrap, matchedWs
          .map((w) => {
            const profs = w.mothers.map((m) => m.profile);
            const allChecked = profs.length > 0 && profs.every((p) => state.selectedMothers.has(p));
            const used = Number(w.seats_used || 0);
            const ent = Number(w.seats_entitled || 0);
            const free = Number(w.seats_free || 0);
            const pend = Number(w.pending_invites || 0);
            const pct = ent > 0 ? Math.min(100, Math.round((used / ent) * 100)) : 0;
            const nonOwn = Number(w.non_owner_count || 0);
            const memCnt = Number(w.member_count || 0);
            const ownerBadge =
              memCnt === 0
                ? `<span class="tag muted">未拉取成员</span>`
                : nonOwn === 0
                ? `<span class="tag ok">👑 全员 Owner (${memCnt})</span>`
                : `<span class="tag warn">${nonOwn} 人待升 Owner (${memCnt})</span>`;
            const wsTitle = w.account_id
              ? `${w.alias ? `<span class="ws-alias-tag">${esc(w.alias)}</span>` : ""}<span class="ws-id-mono">${esc(w.account_id)}</span>`
              : `<span class="tag warn">待发现 Workspace ID</span>`;

            return [w.group_key, `
            <div class="ws-group-card" data-ws-group="${esc(w.group_key)}">
              <div class="ws-group-head">
                <div class="ws-group-left">
                  <input class="ws-group-chk" type="checkbox" data-ws-profs="${esc(profs.join(","))}" ${allChecked ? "checked" : ""} title="全选此空间下全部母号">
                  ${wsTitle}
                  <span class="tag">${esc(w.plan_type || "team")}</span>
                  <div class="ws-seat-pill">
                    <span>席位 <b>${used}</b> / ${ent || "?"} · 空余 <b class="${free > 0 ? "good" : ""}">${free}</b> · 待接 <b>${pend}</b></span>
                    <div class="seat-bar-wrap" style="width:90px"><div class="seat-bar-fill" style="width:${pct}%"></div></div>
                  </div>
                  ${ownerBadge}
                </div>
                <div class="ws-group-right">
                  ${w.account_id ? `<button class="btn xs ghost" data-ws-alias-edit="${esc(w.account_id)}">✏ 空间备注</button>` : ""}
                  ${w.account_id ? `<button class="btn xs" data-ws-filter-btn="${esc(w.account_id)}">🔍 看此空间子号</button>` : ""}
                  ${w.primary_profile ? `<button class="btn xs cyan" data-mrow-act="sync" data-m-prof="${esc(w.primary_profile)}" ${w.account_id ? `data-m-ws="${esc(w.account_id)}" title="同步此空间内全部账号的凭证与席位"` : ""}>🔄 同步空间</button>` : ""}
                  ${w.primary_profile ? `<button class="btn xs purple-btn" data-mrow-act="promote-all" data-m-prof="${esc(w.primary_profile)}">👑 全员升Owner</button>` : ""}
                  ${w.primary_profile ? `<button class="btn xs" data-mrow-act="members" data-m-prof="${esc(w.primary_profile)}">👥 成员 (${memCnt})</button>` : ""}
                </div>
              </div>
              <div class="table-wrap">
                <table class="data-table compact" style="table-layout:fixed">
                  <thead>
                    <tr>
                      <th style="width:36px"></th>
                      <th>母号标识 / 邮箱 / 保护锁</th>
                      <th style="width:200px">凭证 / 同步状态</th>
                      <th style="width:240px;text-align:right">母号操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    ${renderMotherRowsHtml(w.mothers, true)}
                  </tbody>
                </table>
              </div>
            </div>`];
          }));
      }
      updateMotherSyncButtons();
      return;
    }

    const metaCnt = $("#motherTableCount");
    setProperty(metaCnt, "textContent", `共 ${filtered.length} 个母号（总计 ${mothers.length} 个 · ${wsStats.workspace_count || 0} 个工作空间）`);
    const chkAllM = $("#chkSelectAllMothers");
    if (chkAllM) {
      setProperty(chkAllM, "checked", filtered.length > 0 && filtered.every((m) => state.selectedMothers.has(m.profile)));
    }
    const tbody = $("#mothersTbody");
    if (!tbody) return;
    if (!filtered.length) {
      renderKeyedHtml(tbody, [], `<tr><td colspan="7" class="empty-cell">暂无匹配的母号，点击「+ 批量导入母号」或「+ 添加单个母号」</td></tr>`);
      return;
    }
    renderKeyedHtml(tbody, filtered.map((m) => [m.profile, renderMotherRowsHtml([m], false)]));
    updateMotherSyncButtons();
  }

  function renderAutoManage() {
    const am = state.autoManage || {};
    const enabled = Boolean(am.enabled);
    const running = Boolean(am.running_cycle);
    const badge = $("#autoManageBadge");
    if (badge) {
      setProperty(badge, "className", `pill ${enabled ? (running ? "warn" : "ok") : running ? "warn" : "muted"}`);
      const lbl = enabled
        ? running
          ? "自动巡检中"
          : `自动管理: 开 (${am.interval_seconds || 120}s)`
        : running
        ? "自动管理: 关 (收尾中)"
        : "自动管理: 关";
      setHtml(badge, `<span class="dot"></span>${lbl}`);
    }
    if (state.activeTab !== "settings") return;
    const pill = $("#autoManageSummaryPill");
    if (pill) {
      setProperty(pill, "className", `pill ${enabled ? (running ? "warn" : "ok") : running ? "warn" : "muted"}`);
      const tail = am.last_summary ? ` · ${am.last_summary}` : "";
      const when = am.last_run_at ? ` · ${fmtTs(am.last_run_at)}` : "";
      const ptxt = enabled
        ? running
          ? "正在执行巡检..."
          : `运行中${esc(when)}${esc(tail)}`
        : running
        ? "已暂停（当前轮收尾中...）"
        : `已关闭${esc(when)}${esc(tail)}`;
      setHtml(pill, `<span class="dot"></span>${ptxt}`);
    }
    const pre = $("#autoManageEventsPre");
    if (pre) {
      const ev = am.events || [];
      if (ev.length && pre.textContent !== ev.join("\n")) {
        pre.textContent = ev.join("\n");
        pre.scrollTop = pre.scrollHeight;
      }
    }
  }

  function renderProxies() {
    const proxies = Array.isArray(state.proxies) ? state.proxies : [];
    const healthy = proxies.filter((p) => p.healthy).length;
    const badge = $("#proxyBadge");
    if (badge) {
      if (proxies.length) {
        setProperty(badge, "className", `pill ${healthy > 0 ? "ok" : "err"}`);
        setHtml(badge, `<span class="dot"></span>智能路由 ${healthy}/${proxies.length}`);
      } else {
        const st = state.proxyChainStatus || {};
        setProperty(badge, "className", `pill ${st.running ? "ok" : "muted"}`);
        setHtml(badge, `<span class="dot"></span>${st.running ? `代理链 ${st.active_count || 0}口` : "直连模式"}`);
      }
    }
    if (state.activeTab !== "settings") return;
    const pBadge = $("#proxyHealthBadge");
    if (pBadge) {
      setProperty(pBadge, "className", `pill ${proxies.length ? (healthy > 0 ? "ok" : "err") : "muted"}`);
      setHtml(pBadge, `<span class="dot"></span>${proxies.length ? `智能路由 ${healthy}/${proxies.length} 健康` : "直连模式（未配代理）"}`);
    }
    const grid = $("#proxyNodesGrid");
    if (grid) {
      setHtml(grid, proxies.length
        ? proxies
            .map(
              (p) => `
          <div class="proxy-node ${p.healthy ? "" : "dirty"}">
            <div class="proxy-node-head">
              <span>${esc(p.masked || p.proxy)}</span>
              <span class="pill ${p.healthy ? "ok" : "err"}" style="padding:1px 7px;font-size:11px"><span class="dot"></span>${p.healthy ? "健康" : `冷却 ${p.cooldown_remaining}s`}</span>
            </div>
            <div class="muted-note">成功 ${p.successes || 0} · 失败 ${p.failures || 0}${p.latency_ms ? ` · ${p.latency_ms}ms` : ""}${p.last_error ? ` · ${esc(String(p.last_error).slice(0, 44))}` : ""}</div>
          </div>`
            )
            .join("")
        : `<div class="muted-note">尚未配置代理池，当前使用直连网络</div>`);
    }
  }

  const healerStates = new Map([
    ["healthy", "正常，无需自愈"], ["needs_relogin", "登录失效"],
    ["pending_apply", "待回写，可继续"], ["pending_verification", "待验证，可继续"],
    ["multi_workspace", "同邮箱多空间，跳过自愈"], ["missing_local", "缺少本地账号或席位"],
    ["locally_deleted", "本地已删除或踢出"], ["identity_mismatch", "身份不一致"],
    ["ambiguous", "重复身份，需人工核对"], ["missing_material", "缺少本地材料"],
    ["remote_deleted", "远端已删除"], ["deactivated", "账号已封禁或注销"],
    ["rate_limited", "限流，跳过自愈"], ["error", "异常，需人工核对"],
  ]);
  const healerRepairStates = new Set(["needs_relogin", "pending_apply", "pending_verification"]);

  function healerVisible() {
    return state.activeTab === "healer" && !document.hidden;
  }

  function healerSelectableRecords() {
    const blockedEmails = new Set(state.healerRecords.filter((r) => r.state === "multi_workspace").map((r) => r.email));
    return state.healerRecords.filter((r) => typeof r.remote_id === "string" && /^[1-9][0-9]*$/.test(r.remote_id)
      && r.can_heal === true && healerRepairStates.has(r.state) && !blockedEmails.has(r.email)
      && Number.isFinite(r.next_attempt_at) && r.next_attempt_at <= Date.now() / 1000);
  }

  function healerRecordView() {
    // Eligibility must use the complete snapshot, including hidden multi-space rows.
    const eligible = new Set(healerSelectableRecords().map((r) => r.remote_id));
    const query = state.healerSearch.trim().toLowerCase();
    const records = state.healerRecords.filter((r) =>
      (state.healerFilter === "all" || (state.healerFilter === "can_heal"
        ? eligible.has(r.remote_id) : r.state === state.healerFilter))
      && (!query || [r.email, r.remote_id, r.workspace_id].some((value) => String(value ?? "").toLowerCase().includes(query))));
    return { records, selectable: new Set(records.filter((r) => eligible.has(r.remote_id)).map((r) => r.remote_id)) };
  }

  function healerMappingRecordView() {
    const query = state.healerSearch.trim().toLowerCase();
    const records = state.healerRecords.filter((r) =>
      (!query || [r.email, r.remote_id, r.workspace_id, r.bound_remote_id]
        .some((value) => String(value ?? "").toLowerCase().includes(query))));
    const selectable = new Set(records.filter((r) => typeof r.remote_id === "string"
      && /^[1-9][0-9]*$/.test(r.remote_id) && r.can_repair_mapping === true).map((r) => r.remote_id));
    return { records, selectable };
  }

  function updateHealerStatus(status) {
    if (!status || JSON.stringify(status) === JSON.stringify(state.sub2Healer)) return;
    state.sub2Healer = status;
    state.healerRevision++;
    state.healerNeedsRefresh = true;
  }

  function healerMissingRecordView() {
    const query = state.healerMissingSearch.trim().toLowerCase();
    const records = state.healerMissingRecords.filter((r) => !query
      || [r.email, r.workspace_id, r.cred_id].some((value) => String(value ?? "").toLowerCase().includes(query)));
    // Missing-account eligibility is supplied by the backend's complete inventory.
    const selectable = new Set(records.filter((r) => state.healerMissingReady && r.can_push === true
      && typeof r.cred_id === "string" && r.cred_id.length > 0 && r.cred_id === r.cred_id.trim()).map((r) => r.cred_id));
    return { records, selectable };
  }

  function renderSub2Healer() {
    clearTimeout(state.healerCooldownTimer);
    state.healerCooldownTimer = null;
    if (!healerVisible()) return;
    const h = state.sub2Healer;
    const busy = Boolean(state.healerAction || h?.active);
    const missing = state.healerView === "missing";
    const mapping = state.healerView === "mapping";
    const { records, selectable } = missing ? healerMissingRecordView()
      : mapping ? healerMappingRecordView() : healerRecordView();
    const selected = missing ? state.healerMissingSelectedIds : state.healerSelectedIds;
    for (const id of selected) {
      if (!selectable.has(id)) selected.delete(id);
    }
    setProperty($("#btnHealerRemoteView"), "className", `pill filter${missing || mapping ? "" : " active"}`);
    setProperty($("#btnHealerMissingView"), "className", `pill filter${missing ? " active" : ""}`);
    setProperty($("#btnHealerMappingView"), "className", `pill filter${mapping ? " active" : ""}`);
    setProperty($("#btnHealerRemoteView"), "ariaPressed", String(!missing && !mapping));
    setProperty($("#btnHealerMissingView"), "ariaPressed", String(missing));
    setProperty($("#btnHealerMappingView"), "ariaPressed", String(mapping));
    setProperty($("#healerFilterField"), "hidden", missing || mapping);
    setProperty($("#healerSearch"), "placeholder", missing ? "邮箱 / 工作空间 / 本地凭证 ID" : "邮箱 / 远端 ID / 工作空间");
    setProperty($("#healerFilterHint"), "textContent", missing
      ? "全选仅勾选当前可见且可推送的本地凭证；隐藏项自动取消勾选。"
      : mapping ? "只显示映射核验结果；可修复项需要旧 ID 已消失、空间成员已实时确认。"
      : "全选仅勾选当前可见且可自愈的账号；隐藏项自动取消勾选。");
    setProperty($("#healerRemoteTableWrap"), "hidden", missing);
    setProperty($("#healerMissingTableWrap"), "hidden", !missing);
    setProperty($("#healerMissingStatus"), "hidden", !missing || state.healerMissingReady);
    setProperty($("#healerMissingStatus"), "textContent", state.healerMissingError || "请先同步诊断，确认远端完整列表后才能判断本地账号是否缺失。");
    const phases = { idle: "空闲", syncing: "同步诊断中", healing: "自愈中", pushing: "补推中", repairing_mappings: "映射核验与修复中", stopping: "正在停止", stopped: "已停止" };
    setProperty($("#healerStatus"), "textContent", h
      ? `${phases[h.phase] || h.phase} · 自动巡检${h.enabled ? "已开启" : "已关闭"}` : "正在读取状态");
    setProperty($("#healerStatus"), "className", `pill ${h?.active ? "warn" : "muted"}`);
    setProperty($("#healerProgress"), "textContent", h
      ? `进度 ${h.processed}/${h.total} · 成功 ${h.succeeded} · 失败 ${h.failed} · 跳过 ${h.skipped}${h.mapping_run_id ? ` · 审计批次 ${h.mapping_run_id}` : ""} · 上次运行 ${fmtTs(h.last_run_at)}` : "");
    const error = [state.healerError, h?.last_error].filter(Boolean).join("；");
    setProperty($("#healerError"), "textContent", error);
    setProperty($("#healerError"), "hidden", !error);
    const mappingSummary = h?.mapping_results?.length
      ? h.mapping_results.map((r) => `${r.remote_id}: ${r.message || r.outcome}${r.audit_id ? `（审计 ${r.audit_id}）` : ""}`).join("；") : "";
    setProperty($("#healerNotice"), "textContent", state.healerLoading ? "正在刷新诊断记录…" : mappingSummary || state.healerNotice);
    setProperty($("#healerNotice"), "hidden", !state.healerLoading && !mappingSummary && !state.healerNotice);
    if (h && !state.healerConfigDirty && state.healerAction !== "config") {
      setProperty($("#healerEnabled"), "checked", h.enabled === true);
      setProperty($("#healerEnableScheduling"), "checked", h.enable_scheduling === true);
      setProperty($("#healerInterval"), "value", String(h.interval_seconds));
      setProperty($("#healerConcurrency"), "value", String(h.concurrency));
    }
    for (const id of ["healerEnabled", "healerEnableScheduling", "healerInterval", "healerConcurrency"]) {
      setProperty($(`#${id}`), "disabled", !h || state.healerAction === "config");
    }
    setProperty($("#healerConfigHint"), "textContent", state.healerConfigDirty ? "配置未保存" : "自动巡检与自愈后启用调度均默认关闭，保存后生效");
    setProperty($("#btnHealerSave"), "disabled", !h || !state.healerConfigDirty || Boolean(state.healerAction));
    setProperty($("#btnHealerSave"), "textContent", state.healerAction === "config" ? "保存中…" : "保存自愈配置");
    setProperty($("#btnHealerRefresh"), "disabled", state.healerLoading || Boolean(state.healerAction));
    setProperty($("#btnHealerSync"), "disabled", !h || busy || state.healerLoading);
    setProperty($("#btnHealerSync"), "textContent", state.healerAction === "sync" ? "提交中…" : "同步诊断");
    setProperty($("#btnHealerRun"), "hidden", missing || mapping);
    setProperty($("#btnHealerRun"), "disabled", missing || mapping || !h || busy || state.healerLoading || !state.healerSelectedIds.size);
    setProperty($("#btnHealerRun"), "textContent", state.healerAction === "heal" ? "提交中…" : "自愈已选");
    setProperty($("#btnHealerPushMissing"), "hidden", !missing);
    setProperty($("#btnHealerPushMissing"), "disabled", !missing || !h || busy || state.healerLoading || !state.healerMissingReady || !selected.size);
    setProperty($("#btnHealerPushMissing"), "textContent", state.healerAction === "push-missing" ? "提交中…" : "推送已选缺失");
    setProperty($("#btnHealerRepair"), "hidden", !mapping);
    setProperty($("#btnHealerRepair"), "disabled", !mapping || !h || busy || state.healerLoading || !state.healerSelectedIds.size);
    setProperty($("#btnHealerRepair"), "textContent", state.healerAction === "repair-mappings" ? "提交中…" : "校验并修复映射");
    setProperty($("#btnHealerStop"), "disabled", !h?.active || Boolean(state.healerAction) || h.phase === "stopping");
    setProperty($("#btnHealerClear"), "disabled", !selected.size || Boolean(state.healerAction));
    setProperty($("#healerSelection"), "textContent", `显示 ${records.length} / 总 ${missing ? state.healerMissingRecords.length : state.healerRecords.length} 条 · 当前${missing ? "可推送" : mapping ? "可修复" : "可自愈"} ${selectable.size} 条 · 已选 ${selected.size} 条`);
    setProperty($("#btnHealerResetFilters"), "disabled", missing ? !state.healerMissingSearch : state.healerFilter === "all" && !state.healerSearch);
    const selectAll = $(missing ? "#healerMissingSelectAll" : "#healerSelectAll");
    setProperty(selectAll, "checked", selectable.size > 0 && selected.size === selectable.size);
    setProperty(selectAll, "indeterminate", selected.size > 0 && selected.size < selectable.size);
    setProperty(selectAll, "disabled", busy || state.healerLoading || !selectable.size);
    setProperty($(missing ? "#healerSelectAll" : "#healerMissingSelectAll"), "disabled", true);
    setProperty($("#healerCounts"), "textContent", missing ? (state.healerMissingReady ? "远端完整列表已确认" : "远端缺失尚未确认") : Object.entries(state.healerCounts)
      .map(([key, count]) => `${healerStates.get(key) || key} ${count}`).join(" · "));
    setProperty($("#healerTableHint"), "textContent", missing ? "仅手动补推勾选的本地凭证；禁推原因见列表"
      : mapping ? "仅修复勾选的映射；远端重复记录与无法实时确认的成员会跳过"
      : "仅处理勾选项；待回写 / 待验证可在冷却结束后继续");
    if (missing) {
      renderKeyedHtml($("#healerMissingTbody"), records.map((r) => {
        const allowed = selectable.has(r.cred_id);
        return [r.cred_id, `<tr>
          <td><input type="checkbox" data-healer-cred-id="${esc(r.cred_id)}" aria-label="选择本地凭证 ${esc(r.cred_id)}" ${selected.has(r.cred_id) ? "checked" : ""} ${!allowed || busy || state.healerLoading ? "disabled" : ""}></td>
          <td class="email-text">${esc(r.email || "未提供邮箱")}</td>
          <td class="healer-credential">${esc(r.cred_id)}</td>
          <td class="healer-workspace">${esc(r.workspace_id || "—")}</td>
          <td><span class="pill ${allowed ? "ok" : "muted"}">${!state.healerMissingReady ? "缺失未确认" : allowed ? "可推送" : "不可推送"}</span><div class="healer-reason">${esc(r.message || "—")}</div></td>
        </tr>`];
      }), `<tr><td colspan="5" class="empty-cell">${state.healerLoading ? "正在读取本地未推送记录…" : !state.healerMissingReady
        ? "缺失尚未确认，请先点击「同步诊断」" : state.healerMissingRecords.length
        ? "没有匹配的本地凭证，请调整搜索条件或点击「清除筛选」" : "没有本地未推送账号"}</td></tr>`);
      return;
    }
    const now = Date.now() / 1000;
    renderKeyedHtml($("#healerTbody"), records.map((r) => {
      const allowed = selectable.has(r.remote_id);
      const cooldown = r.next_attempt_at > now ? `冷却至 ${fmtTs(r.next_attempt_at * 1000)}` : "无冷却";
      const reason = mapping ? r.mapping_message || r.message || "—" : r.state === "multi_workspace" ? "同邮箱多空间，跳过自愈" : r.message || "—";
      return [r.remote_id, `<tr>
        <td><input type="checkbox" data-healer-id="${esc(r.remote_id)}" aria-label="选择远端账号 ${esc(r.remote_id)}" ${state.healerSelectedIds.has(r.remote_id) ? "checked" : ""} ${!allowed || busy || state.healerLoading ? "disabled" : ""}></td>
        <td><div class="email-text">${esc(r.email || "未提供邮箱")}</div><div class="muted-note">远端 ID ${esc(r.remote_id)}</div></td>
        <td class="healer-workspace">${esc(r.workspace_id || "—")}</td>
        <td><span class="pill ${mapping ? (allowed ? "warn" : "muted") : r.state === "healthy" ? "ok" : allowed ? "warn" : "muted"}">${esc(mapping ? (allowed ? "可修复映射" : "跳过") : healerStates.get(r.state) || r.state)}</span><div class="healer-reason">${esc(reason)}</div></td>
        <td><div>${r.schedulable ? "可调度" : "已停用"}</div><div class="muted-note">${esc(cooldown)}</div></td>
        <td class="muted-note">${esc(fmtTs(r.last_healed_at))}</td>
      </tr>`];
    }), `<tr><td colspan="6" class="empty-cell">${state.healerLoading ? "正在读取诊断记录…" : state.healerRecords.length
      ? "没有匹配的账号，请调整状态或搜索条件，或点击「清除筛选」" : state.healerLoaded
      ? "暂无诊断记录，请先点击「同步诊断」" : "尚未读取诊断记录，可点击「刷新列表」重试"}</td></tr>`);
    const deadlines = state.healerRecords.filter((r) => healerRepairStates.has(r.state) && r.next_attempt_at > now).map((r) => r.next_attempt_at);
    if (deadlines.length) {
      state.healerCooldownTimer = setTimeout(() => refreshSub2Healer(true),
        Math.min(2147483647, Math.max(1000, (Math.min(...deadlines) - now) * 1000)));
    }
  }

  async function refreshSub2Healer(force = false) {
    if (force) {
      state.healerRevision++;
      state.healerNeedsRefresh = true;
    }
    if (!healerVisible() || state.healerLoading || state.healerAction || !state.healerNeedsRefresh) return;
    state.healerLoading = true;
    state.healerNeedsRefresh = false;
    const revision = state.healerRevision;
    renderSub2Healer();
    try {
      const data = await api("/api/sub2/healer");
      // A newer SSE state or mutation wins over an older snapshot in flight.
      if (revision !== state.healerRevision) return;
      state.sub2Healer = data.healer;
      state.healerRecords = data.records;
      state.healerCounts = data.counts;
      state.healerMissingRecords = data.missing_records || [];
      state.healerMissingReady = data.missing_ready === true;
      state.healerMissingError = data.missing_error || "";
      state.healerLoaded = true;
    } catch (err) {
      state.healerError = `诊断记录刷新失败：${err.message}`;
      state.healerMissingReady = false;
      state.healerMissingError = "缺失列表刷新失败，请刷新列表或重新同步诊断后再推送。";
    } finally {
      state.healerLoading = false;
      renderSub2Healer();
      if (state.healerNeedsRefresh) refreshSub2Healer();
    }
  }

  async function submitHealerAction(action, body) {
    if (state.healerAction) return;
    if (["sync", "heal", "push-missing", "repair-mappings"].includes(action) && (state.sub2Healer?.active || state.healerLoading)) return;
    if (action === "heal") {
      if (state.healerView !== "remote") return;
      const ids = [...healerRecordView().selectable].filter((id) => state.healerSelectedIds.has(id));
      if (!ids.length) {
        state.healerError = "请先勾选可自愈账号，空选择不会执行全量自愈";
        renderSub2Healer();
        return;
      }
      body = { mode: "heal", remote_ids: ids };
    }
    if (action === "repair-mappings") {
      if (state.healerView !== "mapping") return;
      const ids = [...healerMappingRecordView().selectable].filter((id) => state.healerSelectedIds.has(id));
      if (!ids.length) {
        state.healerError = "请先勾选可修复映射，空选择不会执行全量修复";
        renderSub2Healer();
        return;
      }
      body = { remote_ids: ids };
    }
    if (action === "push-missing") {
      if (state.healerView !== "missing") return;
      const ids = [...healerMissingRecordView().selectable].filter((id) => state.healerMissingSelectedIds.has(id));
      if (!state.healerMissingReady || !ids.length) {
        state.healerError = state.healerMissingReady ? "请先勾选可推送的本地凭证，空选择不会执行全量推送"
          : state.healerMissingError || "请先同步诊断，确认远端完整列表";
        renderSub2Healer();
        return;
      }
      body = { credential_ids: ids };
    }
    state.healerAction = action;
    state.healerRevision++;
    const revision = state.healerRevision;
    state.healerError = "";
    state.healerNotice = "";
    renderSub2Healer();
    try {
      const endpoint = action === "heal" || action === "sync" ? "run" : action;
      const data = await api(`/api/sub2/healer/${endpoint}`, { method: "POST", body });
      if (revision === state.healerRevision) updateHealerStatus(data.healer);
      if (action === "heal") state.healerSelectedIds.clear();
      if (action === "repair-mappings") state.healerSelectedIds.clear();
      if (action === "push-missing") state.healerMissingSelectedIds.clear();
      if (action === "config") state.healerConfigDirty = false;
      state.healerNotice = action === "config" ? "自愈配置已保存" : action === "stop"
        ? "已请求停止；开启自动巡检时，后续仍会按间隔运行" : action === "sync" ? "同步诊断已启动"
        : action === "push-missing" ? "已选本地凭证补推已启动" : action === "repair-mappings" ? "已选映射开始实时核验" : "已选账号自愈已启动";
    } catch (err) {
      state.healerError = `${err.status === 409 ? "任务忙，请稍后重试：" : "操作失败："}${err.message}`;
    } finally {
      state.healerAction = "";
      renderSub2Healer();
      refreshSub2Healer(true);
    }
  }

  function bindHealerEvents() {
    function switchHealerView(view) {
      if (state.healerView === view) return;
      state.healerView = view;
      state.healerSelectedIds.clear();
      state.healerMissingSelectedIds.clear();
      setProperty($("#healerSearch"), "value", view === "missing" ? state.healerMissingSearch : state.healerSearch);
      renderSub2Healer();
    }
    $("#btnHealerRemoteView")?.addEventListener("click", () => switchHealerView("remote"));
    $("#btnHealerMissingView")?.addEventListener("click", () => switchHealerView("missing"));
    $("#btnHealerMappingView")?.addEventListener("click", () => switchHealerView("mapping"));
    setHtml($("#healerFilter"), '<option value="all">全部状态</option><option value="can_heal">仅可自愈</option>'
      + [...healerStates].map(([value, label]) => `<option value="${esc(value)}">${esc(label)}</option>`).join(""));
    $("#healerFilter")?.addEventListener("change", (e) => {
      if (state.healerView !== "remote") return;
      state.healerFilter = e.target.value;
      renderSub2Healer();
    });
    $("#healerSearch")?.addEventListener("input", (e) => {
      if (state.healerView === "missing") state.healerMissingSearch = e.target.value;
      else state.healerSearch = e.target.value;
      renderSub2Healer();
    });
    $("#btnHealerResetFilters")?.addEventListener("click", () => {
      if (state.healerView === "missing") state.healerMissingSearch = "";
      else {
        state.healerFilter = "all";
        state.healerSearch = "";
        setProperty($("#healerFilter"), "value", "all");
      }
      setProperty($("#healerSearch"), "value", "");
      renderSub2Healer();
    });
    $("#btnHealerRefresh")?.addEventListener("click", () => {
      state.healerError = "";
      return refreshSub2Healer(true);
    });
    $("#btnHealerSync")?.addEventListener("click", () => submitHealerAction("sync", { mode: "sync" }));
    $("#btnHealerRun")?.addEventListener("click", () => submitHealerAction("heal"));
    $("#btnHealerPushMissing")?.addEventListener("click", () => submitHealerAction("push-missing"));
    $("#btnHealerRepair")?.addEventListener("click", () => submitHealerAction("repair-mappings"));
    $("#btnHealerStop")?.addEventListener("click", () => submitHealerAction("stop", {}));
    $("#btnHealerClear")?.addEventListener("click", () => {
      state.healerSelectedIds.clear();
      state.healerMissingSelectedIds.clear();
      renderSub2Healer();
    });
    $("#healerTbody")?.addEventListener("change", (e) => {
      if (!["remote", "mapping"].includes(state.healerView) || state.healerLoading || state.healerAction || state.sub2Healer?.active) return;
      const input = e.target.closest("[data-healer-id]");
      if (!input || input.disabled) return;
      const id = input.getAttribute("data-healer-id");
      const selectable = state.healerView === "mapping" ? healerMappingRecordView().selectable : healerRecordView().selectable;
      if (!selectable.has(id)) return;
      if (input.checked) state.healerSelectedIds.add(id); else state.healerSelectedIds.delete(id);
      renderSub2Healer();
    });
    $("#healerSelectAll")?.addEventListener("change", (e) => {
      if (!["remote", "mapping"].includes(state.healerView) || e.target.disabled || state.healerLoading || state.healerAction || state.sub2Healer?.active) return;
      state.healerSelectedIds = e.target.checked ? (state.healerView === "mapping" ? healerMappingRecordView().selectable : healerRecordView().selectable) : new Set();
      renderSub2Healer();
    });
    $("#healerMissingTbody")?.addEventListener("change", (e) => {
      if (state.healerView !== "missing" || state.healerLoading || state.healerAction || state.sub2Healer?.active) return;
      const input = e.target.closest("[data-healer-cred-id]");
      if (!input || input.disabled) return;
      const id = input.getAttribute("data-healer-cred-id");
      if (!healerMissingRecordView().selectable.has(id)) return;
      if (input.checked) state.healerMissingSelectedIds.add(id); else state.healerMissingSelectedIds.delete(id);
      renderSub2Healer();
    });
    $("#healerMissingSelectAll")?.addEventListener("change", (e) => {
      if (state.healerView !== "missing" || e.target.disabled || state.healerLoading || state.healerAction || state.sub2Healer?.active) return;
      state.healerMissingSelectedIds = e.target.checked ? healerMissingRecordView().selectable : new Set();
      renderSub2Healer();
    });
    for (const id of ["healerEnabled", "healerEnableScheduling", "healerInterval", "healerConcurrency"]) {
      for (const event of ["input", "change"]) $(`#${id}`)?.addEventListener(event, () => {
        state.healerConfigDirty = true;
        renderSub2Healer();
      });
    }
    $("#healerConfigForm")?.addEventListener("submit", (e) => {
      e.preventDefault();
      const interval_seconds = Number($("#healerInterval").value);
      const concurrency = Number($("#healerConcurrency").value);
      if (!Number.isInteger(interval_seconds) || interval_seconds < 60 || interval_seconds > 3600
        || !Number.isInteger(concurrency) || concurrency < 1 || concurrency > 8) {
        state.healerError = "巡检间隔须为 60–3600 秒整数，并发须为 1–8 整数";
        renderSub2Healer();
        return;
      }
      return submitHealerAction("config", { enabled: $("#healerEnabled").checked,
        enable_scheduling: $("#healerEnableScheduling").checked, interval_seconds, concurrency });
    });
    document.addEventListener("visibilitychange", () => {
      renderSub2Healer();
      if (healerVisible()) refreshSub2Healer(true);
    });
  }

  function renderVisibleState() {
    // These renderers keep topbar badges current, but skip hidden panel bodies.
    renderMotherList();
    renderAutoManage();
    renderProxies();
    renderSub2Healer();
    refreshSub2Healer();
    if (state.activeTab === "workbench") {
      renderMothers();
      renderStats();
      renderAccounts();
    }
  }

  let _rafRenderId = 0;
  function applyStatePayload(data) {
    if (!data) return;
    updateHealerStatus(data.sub2_healer);
    state.mothers = data.mothers || [];
    if (Array.isArray(data.workspaces)) state.workspaces = data.workspaces;
    if (data.workspace_stats) state.workspaceStats = data.workspace_stats;
    state.stats = data.stats || {};
    state.batch = data.batch || {};
    if (data.auto_manage) state.autoManage = data.auto_manage;
    if (Array.isArray(data.proxies)) state.proxies = data.proxies;
    if (data.matrix) state.matrix = data.matrix;
    if (data.matrix_stats) state.matrixStats = data.matrix_stats;
    if (Array.isArray(data.matrix_credentials)) state.matrixCredentials = data.matrix_credentials;
    state.accounts = data.accounts || [];
    state.poolKinds = data.pool_kinds || {};

    const visibleIds = new Set(state.accounts.map((a) => a.id));
    for (const id of Array.from(state.selectedIds)) {
      if (!visibleIds.has(id)) state.selectedIds.delete(id);
    }
    const mxIds = new Set(state.matrixCredentials.map((r) => r.id));
    for (const id of Array.from(state.selectedMatrixIds)) {
      if (!mxIds.has(id)) state.selectedMatrixIds.delete(id);
    }
    const motherProfs = new Set(state.mothers.map((m) => m.profile));
    for (const p of Array.from(state.selectedMothers)) {
      if (!motherProfs.has(p)) state.selectedMothers.delete(p);
    }

    const smsBadge = $("#smsBadge");
    if (smsBadge) {
      setProperty(smsBadge, "className", `pill ${data.sms_configured ? "ok" : "muted"}`);
      setHtml(smsBadge, `<span class="dot"></span>${data.sms_configured ? "接码机已配" : "接码机未配"}`);
    }
    const sub2Badge = $("#sub2Badge");
    if (sub2Badge) {
      setProperty(sub2Badge, "className", `pill ${data.sub2_configured ? "ok" : "muted"}`);
      setHtml(sub2Badge, `<span class="dot"></span>${data.sub2_configured ? "Sub2API 已配" : "Sub2API 未配"}`);
    }
    if (!_rafRenderId) _rafRenderId = requestAnimationFrame(() => {
      _rafRenderId = 0;
      renderVisibleState();
    });

    if (state.logsId && $("#logsModal") && !$("#logsModal").hidden) {
      api(`/api/accounts/${encodeURIComponent(state.logsId)}/logs`)
        .then((res) => {
          const pre = $("#logsPre");
          if (pre && state.logsId && !$("#logsModal").hidden) {
            pre.textContent = (res.logs || []).join("\n") || "暂无日志记录";
            pre.scrollTop = pre.scrollHeight;
          }
        })
        .catch(() => {});
    }
  }

  function stateQuery() {
    return new URLSearchParams({
      filter: state.filter,
      search: state.search,
      workspace: state.workspaceFilter || "",
    }).toString();
  }

  async function fetchState() {
    const query = stateQuery();
    const requestId = ++state.stateRequestId;
    const data = await api(`/api/state?${query}`);
    if (requestId === state.stateRequestId && query === stateQuery()) {
      applyStatePayload(data);
    }
  }

  function connectSSE(retrying = false) {
    if (state.sse) {
      try {
        state.sse.close();
      } catch (_) {}
      state.sse = null;
    }
    clearTimeout(state.reconnectTimer);
    if (!retrying) state.reconnectDelay = 1000;
    const badge = $("#sseBadge");
    const es = new EventSource(`/api/events?${stateQuery()}`);
    state.sse = es;
    const markConnected = () => {
      state.reconnectDelay = 1000;
      clearInterval(state.fallbackTimer);
      state.fallbackTimer = null;
      if (badge) {
        setProperty(badge, "className", "pill ok");
        setHtml(badge, `<span class="dot"></span>实时连接`);
      }
    };
    es.addEventListener("state", (ev) => {
      if (state.sse !== es) return;
      try {
        const data = JSON.parse(ev.data);
        ++state.stateRequestId;
        applyStatePayload(data);
        markConnected();
      } catch (_) {}
    });
    es.addEventListener("ping", () => {
      if (state.sse === es) markConnected();
    });
    es.onerror = () => {
      if (state.sse !== es) return;
      try {
        es.close();
      } catch (_) {}
      state.sse = null;
      if (badge) {
        setProperty(badge, "className", "pill warn");
        setHtml(badge, `<span class="dot"></span>重连中 · 定时刷新`);
      }
      fetchState().catch(() => {});
      if (!state.fallbackTimer) {
        state.fallbackTimer = setInterval(() => fetchState().catch(() => {}), 5000);
      }
      state.reconnectTimer = setTimeout(() => connectSSE(true), state.reconnectDelay);
      state.reconnectDelay = Math.min(state.reconnectDelay * 2, 10000);
    };
  }

  function updateSelectionUI() {
    const cnt = state.selectedIds.size;
    const hint = $("#selectedHint");
    const delBtn = $("#btnDeleteSelected");
    const protBtn = $("#btnProtectSelected");
    const unprotBtn = $("#btnUnprotectSelected");
    setProperty(hint, "hidden", cnt === 0);
    setProperty($("#selCountText"), "textContent", String(cnt));
    setProperty($("#selectionActionBar"), "hidden", cnt === 0 || state.childView !== "accounts");
    setProperty($("#selBarCount"), "textContent", String(cnt));
    setProperty(delBtn, "hidden", cnt === 0);
    setProperty(protBtn, "hidden", cnt === 0);
    setProperty(unprotBtn, "hidden", cnt === 0);
    setProperty($("#selCountDel"), "textContent", String(cnt));
    const allChk = $("#chkSelectAll");
    if (allChk) {
      const visible = state.accounts || [];
      setProperty(allChk, "checked", visible.length > 0 && visible.every((a) => state.selectedIds.has(a.id)));
    }
  }

  function selectedOrFilteredIds() {
    if (state.selectedIds.size > 0) return Array.from(state.selectedIds);
    return [];
  }

  async function deleteAccountIds(ids) {
    if (!ids.length || !(await uiConfirm(
      `确认删除 ${ids.length} 个账户，并同步删除这些账户在工作空间池的全部入口？受保护和运行中账户将跳过。此操作不踢出远端空间成员。`,
      "删除账户", true,
    ))) return;
    const res = await api("/api/accounts/delete", { method: "POST", body: { ids } });
    for (const id of res.deleted_ids || []) state.selectedIds.delete(id);
    const skipped = [];
    if (res.skipped_running) skipped.push(`运行中 ${res.skipped_running} 个`);
    if (res.skipped_protected) skipped.push(`受保护 ${res.skipped_protected} 个`);
    const summary = `已删除 ${res.deleted || 0} 个账户，同步删除 ${res.deleted_profiles?.length || 0} 个工作空间入口`;
    showToast(summary + (skipped.length ? `；已跳过：${skipped.join("、")}` : ""), skipped.length ? "err" : "ok");
    await fetchState();
  }

  async function runBatch(mode) {
    const ids = selectedOrFilteredIds();
    const body = {
      mode,
      ids,
      filter: state.filter,
      target_mother: $("#targetMotherSelect")?.value || "auto",
      auto_sub2: Boolean($("#chkAutoSub2")?.checked),
      rebind_2fa: Boolean($("#chkAutoRebind2fa")?.checked),
      concurrency: Number($("#batchConcurrency")?.value || 3),
      retry_limit: Number($("#batchRetry")?.value ?? 2),
    };
    const res = await api("/api/tasks/start", { method: "POST", body });
    showToast(`已启动任务 [${mode}]，入队 ${res.queued ?? res.appended ?? 0} 个子号`);
    await fetchState();
  }

  async function openReveal(id) {
    state.revealId = id;
    const data = await api(`/api/accounts/${encodeURIComponent(id)}/reveal`, { method: "POST" });
    state.revealData = data;
    $("#revealTitle").textContent = `🔑 凭证素材与实时 2FA · ${data.email}`;
    $("#revealMaterialPre").textContent = [
      `邮箱: ${data.email}`,
      `密码: ${data.password || "-"}`,
      `当前 2FA: ${data.totp_secret || "-"}`,
      data.old_totp_secret ? `旧 2FA 备份: ${data.old_totp_secret}` : "",
      `Team 母号: ${data.team_profile || "-"} (${data.team_role || "-"})`,
      `Workspace ID: ${data.chatgpt_account_id || "-"}`,
      `账密2FA格式:\n${data.email}----${data.password}----${data.totp_secret}`,
    ]
      .filter(Boolean)
      .join("\n");
    $("#revealOAuthPre").textContent = data.auth_json
      ? JSON.stringify(data.auth_json, null, 2)
      : "暂无 Codex OAuth 凭证（可点击「拿 OAuth / 接码」）";
    updateTotpBox(data.totp_code, data.remaining_seconds);
    $("#revealModal").hidden = false;

    clearInterval(state.revealTimer);
    state.revealTimer = setInterval(async () => {
      if ($("#revealModal").hidden || !state.revealId) {
        clearInterval(state.revealTimer);
        return;
      }
      try {
        const t = await api(`/api/accounts/${encodeURIComponent(state.revealId)}/totp`, { method: "POST" });
        updateTotpBox(t.code, t.remaining_seconds);
      } catch (_) {}
    }, 1000);
  }

  function updateTotpBox(code, remain) {
    $("#revealTotpCode").textContent = code || "------";
    $("#revealTotpRemain").textContent = `剩余 ${remain || 0}s`;
    const pct = Math.max(0, Math.min(100, Math.round(((remain || 0) / 30) * 100)));
    $("#revealTotpBar").style.width = `${pct}%`;
  }

  function openMotherMembers(profile) {
    const m = (state.mothers || []).find((x) => x.profile === profile);
    if (!m) return;
    state.currentMotherProfile = profile;
    const protectedEmails = new Set([
      ...(state.mothers || []).filter((x) => x.protected).map((x) => (x.email || "").toLowerCase()),
      ...(state.accounts || []).filter((a) => a.is_protected).map((a) => (a.email || "").toLowerCase()),
    ].filter(Boolean));
    const wsShort = m.account_id ? String(m.account_id).slice(0, 8) : profile;
    $("#mMembersTitle").textContent = `👥 工作空间 ${wsShort} (${profile}) 成员与踢拉`;
    $("#mMembersSummary").textContent = `已用席位 ${m.seats_used || 0}/${m.seats_entitled || "?"} · 待接受邀请 ${m.pending_invites || 0}`;
    const members = m.members || [];
    const memberEmails = new Set(members.map((mem) => String(mem.email || "").toLowerCase()).filter(Boolean));
    const invSel = $("#mInvitePoolSelect");
    if (invSel) {
      const avail = (state.accounts || []).filter(
        (a) => a.email && !memberEmails.has(a.email.toLowerCase()) && (a.account_health || "healthy") === "healthy"
      );
      invSel.innerHTML =
        `<option value="">选择池内账号快速拉入 (${avail.length} 可选)...</option>` +
        avail.map((a) => `<option value="${esc(a.email)}">${esc(a.email)}</option>`).join("");
    }
    if ($("#mInviteEmailInput")) $("#mInviteEmailInput").value = "";

    const tbody = $("#mMembersTbody");
    const poolKinds = state.poolKinds || {};
    if (!members.length) {
      tbody.innerHTML = `<tr><td colspan="5" class="empty-cell">暂无成员数据，请先点击「同步」拉取在线席位</td></tr>`;
    } else {
      tbody.innerHTML = members
        .map((mem) => {
          const email = (mem.email || "").toLowerCase();
          const isProtected = protectedEmails.has(email);
          const role = mem.role || "";
          const pKind = poolKinds[email];
          const poolBadge =
            pKind === "worker"
              ? `<span class="tag good">🟢 在号池 · 产能号</span>`
              : pKind === "donor"
              ? `<span class="tag warn">🟠 在号池 · 中转号</span>`
              : pKind === "dead"
              ? `<span class="tag bad">🔴 在号池 · 废号</span>`
              : pKind
              ? `<span class="tag cyan">🟡 在号池 · 待探测</span>`
              : `<span class="tag" style="opacity:0.75">⚪ 不在号池 (外部)</span>`;
          return `
          <tr>
            <td><b>${esc(mem.email || mem.user_id)}</b><br><span class="muted-note">${esc(mem.name || mem.user_id || "")}</span></td>
            <td>${poolBadge}</td>
            <td>${role === "account-owner" ? `<span class="tag good">👑 account-owner</span>` : `<span class="tag warn">${esc(role)}</span>`}</td>
            <td>${isProtected ? `<span class="shield-badge">🛡️ 防踢保护</span>` : `<span class="tag">可踢出</span>`}</td>
            <td style="text-align:right">
              ${
                isProtected
                  ? `<button class="btn xs" disabled title="防踢保护锁定，禁止移除">已锁定</button>`
                  : `<button class="btn xs danger" data-kick-uid="${esc(mem.user_id || mem.id || mem.email)}">踢出空间</button>`
              }
            </td>
          </tr>`;
        })
        .join("");
    }
    const invites = m.invites || [];
    const pendBox = $("#mPendingInvitesBox");
    const pendList = $("#mPendingInvitesList");
    if (pendBox && pendList) {
      pendBox.hidden = invites.length === 0;
      pendList.innerHTML = invites
        .map((inv) => `<span class="tag warn">✉ ${esc(inv.email || inv.id || "")}</span>`)
        .join("");
    }
    $("#motherMembersModal").hidden = false;
  }

  async function openLogs(id) {
    const acc = (state.accounts || []).find((x) => x.id === id);
    if (!acc) return;
    state.logsId = id;
    $("#logsTitle").textContent = `📜 执行日志 · ${acc.email}`;
    $("#logsPre").textContent = "加载日志中...";
    $("#logsModal").hidden = false;
    try {
      const res = await api(`/api/accounts/${encodeURIComponent(id)}/logs`);
      if (state.logsId === id) {
        const pre = $("#logsPre");
        pre.textContent = (res.logs || []).join("\n") || "暂无日志记录";
        pre.scrollTop = pre.scrollHeight;
      }
    } catch (e) {
      $("#logsPre").textContent = `加载日志失败: ${e.message}`;
    }
  }

  async function generateExport() {
    const fmt = $("#expFormat").value;
    const scope = $("#expScope").value;
    let ids = [];
    let flt = "all";
    if (scope === "selected") {
      ids = Array.from(state.selectedIds);
      if (!ids.length) {
        showToast("尚未勾选任何子号，已自动切换为导出当前筛选", "err");
        flt = state.filter;
      }
    } else if (scope === "current") {
      flt = state.filter;
    } else {
      flt = scope;
    }
    const res = await api("/api/export/bundle", {
      method: "POST",
      body: { format: fmt, ids, filter: flt, mark_exported: false },
    });
    res._marked = false;
    state.exportBundle = res;
    $("#exportPreviewPre").textContent = res.content || "(无匹配的可导出数据)";
    $("#exportMetaInfo").textContent = `已生成 ${res.count} 条 · ${res.filename}`;
  }

  async function markExportBundleOnce() {
    const b = state.exportBundle;
    if (!b || b._marked || !$("#expMarkCount")?.checked) return;
    const ids = b.exported_ids || [];
    if (!ids.length) return;
    b._marked = true;
    await api("/api/export/mark", { method: "POST", body: { ids } });
    await fetchState();
  }

  async function loadSettings() {
    const res = await api("/api/settings");
    const s = res.settings || {};
    $("#cfgSmsBase").value = s.SMS_API_BASE || "";
    $("#cfgSmsAuth").value = s.SMS_AUTH_CODE || "";
    $("#cfgSmsMode").value = s.SMS_MODE || "auto_on_phone";
    $("#cfgSmsTimeout").value = s.SMS_TIMEOUT || 180;
    $("#cfgSub2Base").value = s.SUB2API_API_BASE || "";
    $("#cfgSub2Key").value = s.SUB2API_API_KEY || "";
    $("#cfgSub2Groups").value = s.SUB2_GROUP_IDS || "";
    $("#cfgSub2Conc").value = s.SUB2_CONCURRENCY || 3;
    $("#cfgSub2Prio").value = s.SUB2_PRIORITY || 50;
    $("#cfgSub2ProxyKey").value = s.SUB2API_PROXY_KEY || "";
    $("#cfgMotherProfiles").value = s.MOTHER_PROFILES || "";
    $("#cfgMaxConc").value = s.MAX_CONCURRENCY || 3;
    $("#cfgRetryLimit").value = s.RETRY_LIMIT ?? 2;
    $("#cfgApiToken").value = s.API_TOKEN || "";
    $("#cfgProxyPool").value = s.PROXY_POOL || "";

    if ($("#cfgAutoInterval")) $("#cfgAutoInterval").value = s.AUTO_MANAGE_INTERVAL || 120;
    if ($("#cfgAutoBatchLimit")) $("#cfgAutoBatchLimit").value = s.AUTO_CHILD_BATCH_LIMIT || 10;
    if ($("#cfgAutoEnabled")) $("#cfgAutoEnabled").checked = Boolean(s.AUTO_MANAGE_ENABLED);
    if ($("#cfgAutoMotherSync")) $("#cfgAutoMotherSync").checked = s.AUTO_MOTHER_SYNC !== false;
    if ($("#cfgAutoPromote")) $("#cfgAutoPromote").checked = s.AUTO_PROMOTE_OWNERS !== false;
    if ($("#cfgAutoChildren")) $("#cfgAutoChildren").checked = s.AUTO_PROCESS_CHILDREN !== false;
    if ($("#cfgAutoSub2")) $("#cfgAutoSub2").checked = Boolean(s.AUTO_PUSH_SUB2);
    if ($("#cfgAutoMatrixMode")) $("#cfgAutoMatrixMode").checked = Boolean(s.AUTO_MATRIX_MODE);
    if ($("#cfgAutoCrossJoin")) $("#cfgAutoCrossJoin").checked = s.AUTO_CROSS_JOIN !== false;
    if ($("#cfgAutoRebind2fa")) $("#cfgAutoRebind2fa").checked = Boolean(s.AUTO_REBIND_2FA);
    if ($("#chkAutoRebind2fa") && !Object.prototype.hasOwnProperty.call(workbenchOptions, "chkAutoRebind2fa")) {
      $("#chkAutoRebind2fa").checked = Boolean(s.AUTO_REBIND_2FA);
    }
    if ($("#cfgAutoKickQuota")) $("#cfgAutoKickQuota").checked = Boolean(s.AUTO_KICK_QUOTA);
    if (res.auto_manage) {
      state.autoManage = res.auto_manage;
      renderAutoManage();
    }

    const pc = res.proxy_chain || {};
    const cfg = pc.config || {};
    const st = pc.status || {};
    state.proxyChainStatus = st;
    if (Array.isArray(res.proxies)) state.proxies = res.proxies;
    $("#cfgChainFirstHop").value = cfg.first_hop || "http://127.0.0.1:7897";
    $("#cfgChainBasePort").value = cfg.base_port || 31300;
    $("#cfgChainUpstreams").value = (cfg.upstreams || []).join("\n");
    renderProxies();
  }

  function bindEvents() {
    bindHealerEvents();
    // Tabs
    function switchTab(target) {
      state.activeTab = target;
      window.PlusPool?.setVisible(target === "plus");
      if (target === "healer") state.healerNeedsRefresh = true;
      $$(".tab").forEach((b) => b.classList.toggle("active", b.getAttribute("data-tab") === target));
      $$(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${target}`));
      renderVisibleState();
      if (target === "settings") loadSettings().catch((e) => showToast(e.message, "err"));
    }
    $$(".tab").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.getAttribute("data-tab")));
    });
    $("#btnGoMothersTab")?.addEventListener("click", () => switchTab("mothers"));
    $("#proxyBadge")?.addEventListener("click", () => switchTab("settings"));

    // Auto-manage topbar pill & manual trigger
    $("#autoManageBadge")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/auto-manage/toggle", { method: "POST", body: {} });
        state.autoManage = res.auto_manage || {};
        renderAutoManage();
        if ($("#cfgAutoEnabled")) $("#cfgAutoEnabled").checked = Boolean(state.autoManage.enabled);
        showToast(state.autoManage.enabled ? "已开启后台自动管理巡检" : "已关闭后台自动管理巡检");
      } catch (e) {
        showToast(e.message, "err");
      }
    });
    $("#btnRunAutoOnce")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/auto-manage/run", { method: "POST", body: {} });
        state.autoManage = res.auto_manage || {};
        renderAutoManage();
        showToast(res.busy ? "自动巡检正在运行中" : "已触发一次后台巡检");
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    // Modals close & Escape shortcut
    function closeModalById(id) {
      const m = id ? $(`#${id}`) : null;
      if (!m) return;
      m.hidden = true;
      if (id === "revealModal") {
        clearInterval(state.revealTimer);
        state.revealId = null;
        state.revealData = null;
      } else if (id === "logsModal") {
        state.logsId = null;
      }
    }
    $$(".modal-close").forEach((btn) => {
      btn.addEventListener("click", () => closeModalById(btn.getAttribute("data-close")));
    });
    $$(".modal").forEach((m) => {
      m.addEventListener("click", (e) => {
        if (e.target === m) closeModalById(m.id);
      });
    });
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape") return;
      const open = $$(".modal").filter((m) => !m.hidden);
      if (open.length) closeModalById(open[open.length - 1].id);
    });

    // Filter cards & pills
    $$(".stage-card, .stage-side-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        $$(".stage-card, .stage-side-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.filter = btn.getAttribute("data-filter") || "all";
        state.childView = "accounts";
        $$(".cview-btn").forEach((b) => {
          b.classList.toggle("active", b.getAttribute("data-cview") === "accounts");
        });
        $$(".cat-btn").forEach((b) => {
          b.classList.toggle("active", (b.getAttribute("data-pool-filter") || "all") === state.filter);
        });
        if ($("#accountCategoryBar")) $("#accountCategoryBar").hidden = false;
        state.selectedIds.clear();
        renderAccounts();
        connectSSE();
        fetchState().catch(() => {});
      });
    });

    // Search & Workspace Filter
    let searchTimer = null;
    $("#searchInput")?.addEventListener("input", (e) => {
      state.search = e.target.value || "";
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        connectSSE();
        fetchState().catch(() => {});
      }, 220);
    });
    $("#workspaceFilterSelect")?.addEventListener("change", (e) => {
      state.workspaceFilter = e.target.value || "";
      state.selectedIds.clear();
      connectSSE();
      fetchState().catch(() => {});
    });

    async function editWorkspaceAlias(wid) {
      const w = (state.workspaces || []).find((x) => x.account_id === wid) || {};
      const next = await uiPrompt(`设置工作空间 (${wid}) 的备注名（留空可清除）:`, w.alias || "", "工作空间备注");
      if (next === null) return;
      await api("/api/workspaces/meta", {
        method: "POST",
        body: { account_id: wid, alias: next.trim() },
      });
      showToast("空间备注已更新");
      await fetchState();
    }

    // Mothers / Workspaces sync & buttons
    $("#btnSyncMothers")?.addEventListener("click", async () => {
      await syncMothers({ dedup_workspaces: true }, "全部工作空间席位已同步");
    });

    function openEmptyMotherModal() {
      $("#mCfgProfile").value = "";
      $("#mCfgEmail").value = "";
      $("#mCfgAccountId").value = "";
      if ($("#mCfgWsAlias")) $("#mCfgWsAlias").value = "";
      $("#mCfgAuth").value = "";
      $("#mCfgSess").value = "";
      $("#motherConfigModal").hidden = false;
    }
    $("#btnOpenMotherModal")?.addEventListener("click", openEmptyMotherModal);
    $("#btnOpenMotherModal2")?.addEventListener("click", openEmptyMotherModal);

    $("#btnOpenMotherBatchImport")?.addEventListener("click", () => {
      $("#motherImportTextarea").value = "";
      $("#motherBatchImportModal").hidden = false;
    });

    $("#btnDoImportMothers")?.addEventListener("click", async () => {
      const text = ($("#motherImportTextarea").value || "").trim();
      if (!text) return showToast("请粘贴母号列表", "err");
      try {
        const res = await api("/api/mothers/import", {
          method: "POST",
          body: {
            text,
            protected: Boolean($("#mImportProtected")?.checked),
            enabled: true,
          },
        });
        $("#motherBatchImportModal").hidden = true;
        showToast(`母号导入完成：新增 ${res.added || 0} · 更新 ${res.updated || 0} · 跳过 ${res.skipped || 0}`);
        await fetchState();
        if ($("#mImportAutoLogin")?.checked && (res.profiles || []).length > 0) {
          showToast(`正在登录/同步刚导入的 ${res.profiles.length} 个母号...`);
          const br = await api("/api/mothers/batch", {
            method: "POST",
            body: { action: "login_or_refresh", profiles: res.profiles },
          });
          showToast(`母号登录/同步完成 (${br.processed || 0})`, (br.errors || []).length ? "err" : "ok");
          await fetchState();
        }
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnSaveMother")?.addEventListener("click", async () => {
      try {
        await api("/api/mothers/save", {
          method: "POST",
          body: {
            profile: $("#mCfgProfile").value.trim(),
            email: $("#mCfgEmail").value.trim(),
            account_id: $("#mCfgAccountId").value.trim(),
            workspace_alias: $("#mCfgWsAlias") ? $("#mCfgWsAlias").value.trim() : undefined,
            authorization: $("#mCfgAuth").value.trim(),
            session_token: $("#mCfgSess").value.trim(),
            enabled: true,
          },
        });
        $("#motherConfigModal").hidden = true;
        showToast("母号与空间配置已保存");
        await fetchState();
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    async function handleMotherRowAction(act, prof, workspaceId = null) {
      if (act === "sync") {
        if (workspaceId !== null) {
          if (!workspaceId.trim()) return showToast("缺少工作空间，请刷新页面后重试", "err");
          await syncMothers({ account_id: workspaceId, dedup_workspaces: false }, "此工作空间的全部入口已同步");
          return;
        }
        if (!prof || !prof.trim()) return showToast("缺少同步入口，请刷新页面后重试", "err");
        await syncMothers({ profile: prof }, `母号 ${prof} 席位已同步`);
      } else if (act === "promote-all") {
        const r = await api(`/api/mothers/${encodeURIComponent(prof)}/promote-all`, { method: "POST" });
        showToast(`母号 ${prof} 已全员升为 Owner (本次提升 ${r.promoted || 0} 人)`);
        await fetchState();
      } else if (act === "refresh") {
        const r = await api(`/api/mothers/${encodeURIComponent(prof)}/refresh-token`, { method: "POST" });
        showToast(`母号 ${prof} Token 已通过 ${r.method || "session"} 刷新`);
        await fetchState();
      } else if (act === "members") {
        openMotherMembers(prof);
      } else if (act === "edit") {
        const m = (state.mothers || []).find((x) => x.profile === prof) || {};
        $("#mCfgProfile").value = prof || "";
        $("#mCfgEmail").value = m.email || "";
        $("#mCfgAccountId").value = m.account_id || "";
        if ($("#mCfgWsAlias")) $("#mCfgWsAlias").value = m.workspace_alias || "";
        $("#mCfgAuth").value = "";
        $("#mCfgSess").value = "";
        $("#motherConfigModal").hidden = false;
      } else if (act === "delete") {
        if (!(await uiConfirm(`确认删除空间入口 ${prof} 对应的账号吗？将同时删除工作空间池与全员账号池中的同邮箱账号、本地席位凭证及同邮箱全部空间入口，删除后不会自动恢复。受保护或运行中的账号会自动跳过。`, "删除账号", true))) return;
        const r = await api("/api/mothers/batch", {
          method: "POST",
          body: { action: "delete", profiles: [prof] },
        });
        if ((r.deleted || []).length) showToast(`已删除 ${prof} 对应的两池同邮箱账号、本地席位凭证及同邮箱全部空间入口`);
        else showToast(`入口 ${prof} 对应的账号未删除，请检查保护锁或运行状态`, "err");
        await fetchState();
      }
    }

    $("#mothersGrid")?.addEventListener("click", async (e) => {
      const aliasBtn = e.target.closest("[data-ws-alias-edit]");
      if (aliasBtn) {
        e.stopPropagation();
        try {
          await editWorkspaceAlias(aliasBtn.getAttribute("data-ws-alias-edit"));
        } catch (err) {
          showToast(err.message, "err");
        }
        return;
      }
      const btn = e.target.closest("[data-m-act]");
      if (btn) {
        e.stopPropagation();
        try {
          await handleMotherRowAction(btn.getAttribute("data-m-act"), btn.getAttribute("data-m-prof"), btn.getAttribute("data-m-ws"));
        } catch (err) {
          showToast(err.message, "err");
        }
        return;
      }
      const card = e.target.closest("[data-ws-pick]");
      if (card) {
        const wid = card.getAttribute("data-ws-pick") || "";
        if (!wid) return;
        state.workspaceFilter = state.workspaceFilter === wid ? "" : wid;
        state.selectedIds.clear();
        connectSSE();
        fetchState().catch(() => {});
      }
    });

    // Mother / Workspace view toggle, filters, search, selection & batch actions
    $$(".mview-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        $$(".mview-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.motherView = btn.getAttribute("data-mview") || "grouped";
        renderMotherList();
      });
    });

    $("#workspacesGroupWrap")?.addEventListener("change", (e) => {
      const grpChk = e.target.closest(".ws-group-chk");
      if (grpChk) {
        const profs = (grpChk.getAttribute("data-ws-profs") || "").split(",").filter(Boolean);
        for (const p of profs) {
          if (grpChk.checked) state.selectedMothers.add(p);
          else state.selectedMothers.delete(p);
        }
        renderMotherList();
        return;
      }
      const rowChk = e.target.closest(".row-m-chk");
      if (rowChk) {
        if (rowChk.checked) state.selectedMothers.add(rowChk.value);
        else state.selectedMothers.delete(rowChk.value);
        renderMotherList();
      }
    });

    $("#workspacesGroupWrap")?.addEventListener("click", async (e) => {
      const aliasBtn = e.target.closest("[data-ws-alias-edit]");
      if (aliasBtn) {
        try {
          await editWorkspaceAlias(aliasBtn.getAttribute("data-ws-alias-edit"));
        } catch (err) {
          showToast(err.message, "err");
        }
        return;
      }
      const fltBtn = e.target.closest("[data-ws-filter-btn]");
      if (fltBtn) {
        state.workspaceFilter = fltBtn.getAttribute("data-ws-filter-btn") || "";
        state.selectedIds.clear();
        switchTab("workbench");
        connectSSE();
        fetchState().catch(() => {});
        return;
      }
      const btn = e.target.closest("[data-mrow-act]");
      if (!btn) return;
      try {
        await handleMotherRowAction(btn.getAttribute("data-mrow-act"), btn.getAttribute("data-m-prof"), btn.getAttribute("data-m-ws"));
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    // Mother List filters, search, selection & batch actions
    $$(".m-filter").forEach((btn) => {
      btn.addEventListener("click", () => {
        $$(".m-filter").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.motherFilter = btn.getAttribute("data-m-filter") || "all";
        renderMotherList();
      });
    });

    $("#motherSearchInput")?.addEventListener("input", (e) => {
      state.motherSearch = e.target.value || "";
      renderMotherList();
    });

    $("#chkSelectAllMothers")?.addEventListener("change", (e) => {
      const checked = e.target.checked;
      for (const m of filterMothersList(state.mothers)) {
        if (checked) state.selectedMothers.add(m.profile);
        else state.selectedMothers.delete(m.profile);
      }
      renderMotherList();
    });

    $("#mothersTbody")?.addEventListener("change", (e) => {
      const chk = e.target.closest(".row-m-chk");
      if (!chk) return;
      const prof = chk.value;
      if (chk.checked) state.selectedMothers.add(prof);
      else state.selectedMothers.delete(prof);
      renderMotherList();
    });

    $("#mothersTbody")?.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-mrow-act]");
      if (!btn) return;
      try {
        await handleMotherRowAction(btn.getAttribute("data-mrow-act"), btn.getAttribute("data-m-prof"));
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    $$("[data-mbatch]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const action = btn.getAttribute("data-mbatch");
        const selected = Array.from(state.selectedMothers);
        const filteredProfs = filterMothersList(state.mothers).map((m) => m.profile);
        const target = selected.length ? selected : filteredProfs;
        if (!target.length) return showToast("当前列表没有可操作的母号", "err");
        if (["enable", "disable", "protect", "unprotect", "delete"].includes(action) && !selected.length) {
          return showToast("请先勾选要操作的母号", "err");
        }
        if (
          action === "delete" &&
          !(await uiConfirm(`确认删除选中的 ${target.length} 个空间入口对应的账号吗？将同时删除工作空间池与全员账号池中的同邮箱账号、本地席位凭证及同邮箱全部空间入口，删除后不会自动恢复。受保护或运行中的账号会自动跳过。`, "批量删除账号", true))
        ) {
          return;
        }
        if (action === "sync") {
          await syncMothers({ action, profiles: target }, `母号批量同步完成 (${target.length})`, "/api/mothers/batch");
          return;
        }
        try {
          showToast(`正在批量执行母号操作 (${action}, ${target.length} 个)...`);
          const res = await api("/api/mothers/batch", {
            method: "POST",
            body: { action, profiles: target },
          });
          if (action === "delete") {
            const skipN = (res.skipped_protected || []).length;
            const errs = res.errors || [];
            showToast(`已删除 ${(res.deleted || []).length} 个空间入口${(res.deleted || []).length ? "，对应的两池同邮箱账号、本地席位凭证及同邮箱全部空间入口已一并删除" : ""}${skipN ? `；跳过受保护 ${skipN} 个入口` : ""}${errs.length ? `；${errs.join("；")}` : ""}`, errs.length ? "err" : "ok");
          } else {
            const errs = res.errors || [];
            showToast(`母号批量操作完成 (${res.processed || 0})${errs.length ? `，异常 ${errs.length} 个` : ""}`, errs.length ? "err" : "ok");
          }
          await fetchState();
        } catch (err) {
          showToast(err.message, "err");
        }
      });
    });

    $("#mMembersTbody")?.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-kick-uid]");
      const profile = state.currentMotherProfile;
      if (!btn || !profile || btn.disabled || state.motherKicking) return;
      const workspaceId = state.mothers.find((m) => m.profile === profile)?.account_id;
      const uid = btn.getAttribute("data-kick-uid");
      if (btn.dataset.confirming !== "1") {
        btn.dataset.confirming = "1";
        btn.textContent = "确认踢出?";
        showToast("请在 5 秒内再次点击「确认踢出?」执行移除");
        setTimeout(() => {
          if (btn.dataset.confirming === "1" && !btn.disabled) {
            btn.dataset.confirming = "";
            btn.textContent = "踢出空间";
          }
        }, 5000);
        return;
      }
      btn.dataset.confirming = "";
      state.motherKicking = true;
      btn.disabled = true;
      btn.textContent = "踢出中...";
      showToast(`正在从空间踢出成员...`);
      try {
        let result = null;
        let kickError = null;
        let refreshError = null;
        try {
          result = await api(`/api/mothers/${encodeURIComponent(profile)}/kick`, {
            method: "POST",
            body: { target: uid },
          });
        } catch (err) {
          kickError = err;
          result = err.data;
        }
        try {
          if (Array.isArray(result?.mothers)) {
            // Invalidate pending GETs and apply only the returned workspace state.
            ++state.stateRequestId;
            state.mothers = result.mothers;
            if (Array.isArray(result.workspaces)) state.workspaces = result.workspaces;
            if (result.workspace_stats) state.workspaceStats = result.workspace_stats;
            const motherProfs = new Set(state.mothers.map((m) => m.profile));
            for (const p of Array.from(state.selectedMothers)) {
              if (!motherProfs.has(p)) state.selectedMothers.delete(p);
            }
            renderMothers();
            renderMotherList();
          } else {
            await fetchState();
          }
          const modal = $("#motherMembersModal");
          if (state.currentMotherProfile === profile && !modal.hidden) {
            const nextProfile = state.mothers.some((m) => m.profile === profile) ? profile
              : workspaceId && state.workspaces.find((w) => w.account_id === workspaceId)?.primary_profile;
            if (nextProfile && state.mothers.some((m) => m.profile === nextProfile)) {
              openMotherMembers(nextProfile);
            } else {
              modal.hidden = true;
              state.currentMotherProfile = null;
            }
          }
        } catch (err) {
          refreshError = err;
        }
        const errorMessage = kickError?.message || [
          result?.error,
          Array.isArray(result?.errors) ? result.errors.join("; ") : "",
        ].filter(Boolean).join("; ");
        const message = [errorMessage, refreshError ? `状态刷新失败: ${refreshError.message}` : ""].filter(Boolean).join("; ");
        showToast(message || "已成功踢出该成员", message ? "err" : "ok");
      } finally {
        state.motherKicking = false;
        btn.disabled = false;
        btn.textContent = "踢出空间";
      }
    });

    $("#btnModalPromoteAll")?.addEventListener("click", async () => {
      if (!state.currentMotherProfile) return;
      try {
        const r = await api(`/api/mothers/${encodeURIComponent(state.currentMotherProfile)}/promote-all`, { method: "POST" });
        showToast(`已全员升为 Owner (本次提升 ${r.promoted || 0} 人)`);
        await fetchState();
        openMotherMembers(state.currentMotherProfile);
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    $("#mInvitePoolSelect")?.addEventListener("change", (e) => {
      if (e.target.value && $("#mInviteEmailInput")) {
        $("#mInviteEmailInput").value = e.target.value;
      }
    });

    $("#btnModalInviteMember")?.addEventListener("click", async (e) => {
      if (!state.currentMotherProfile) return;
      const email = ($("#mInviteEmailInput")?.value || $("#mInvitePoolSelect")?.value || "").trim();
      if (!email || !email.includes("@")) return showToast("请选择池内账号或输入有效邮箱", "err");
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        showToast(`正在拉入 ${email} 到空间...`);
        const r = await api(`/api/mothers/${encodeURIComponent(state.currentMotherProfile)}/invite`, {
          method: "POST",
          body: { email, auto_accept: true },
        });
        const modeTxt =
          r.mode === "joined_owner"
            ? `已自动接邀请并升为 Owner`
            : r.mode === "already_member"
            ? `该账号已在空间内`
            : `已发送邀请邮件（等待接受）`;
        showToast(`${email}: ${modeTxt}`);
        await fetchState();
        openMotherMembers(state.currentMotherProfile);
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        btn.disabled = false;
      }
    });

    $("#btnModalClearInvites")?.addEventListener("click", async (e) => {
      const profile = state.currentMotherProfile;
      const btn = e.currentTarget;
      if (!profile || btn.disabled) return;
      const label = btn.textContent;
      btn.disabled = true;
      try {
        if (!(await uiConfirm("确认撤销该工作空间内所有待接受邀请（Pending Invites）以释放空余席位？", "清理待接邀请", true))) return;
        btn.textContent = "清理中...";
        let result = null;
        let clearError = null;
        let refreshError = null;
        try {
          result = await api(`/api/mothers/${encodeURIComponent(profile)}/clear-invites`, {
            method: "POST",
            body: {},
          });
        } catch (err) {
          clearError = err;
          result = err.data;
        }
        try {
          await fetchState();
          if (state.currentMotherProfile === profile && !$("#motherMembersModal").hidden) {
            openMotherMembers(profile);
          }
        } catch (err) {
          refreshError = err;
        }
        const message = [
          result?.revoked !== undefined ? `已撤销 ${result.revoked} 条待接邀请` : "",
          clearError?.message,
          refreshError ? `状态刷新失败: ${refreshError.message}` : "",
        ].filter(Boolean).join("; ");
        showToast(message, clearError || refreshError ? "err" : "ok");
      } finally {
        btn.disabled = false;
        btn.textContent = label;
      }
    });

    // Import child accounts
    $("#btnOpenImportModal")?.addEventListener("click", () => {
      $("#importModal").hidden = false;
    });
    $("#btnDoImport")?.addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const res = await api("/api/accounts/import", {
          method: "POST",
          body: {
            text: $("#importTextarea").value,
            target_mother: $("#importTargetMother").value || "auto",
            overwrite_secrets: Boolean($("#importOverwrite").checked),
          },
        });
        $("#importModal").hidden = true;
        $("#importTextarea").value = "";
        showToast(`导入完成: 新增 ${res.added}, 更新 ${res.updated}, 跳过 ${res.skipped}`);
        await fetchState();
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        btn.disabled = false;
      }
    });

    // Batch actions
    $("#btnRunPipeline")?.addEventListener("click", () => runBatch("pipeline").catch((e) => showToast(e.message, "err")));
    $("#btnStepRebind")?.addEventListener("click", () => runBatch("rebind").catch((e) => showToast(e.message, "err")));
    $("#btnStepSms")?.addEventListener("click", () => runBatch("sms").catch((e) => showToast(e.message, "err")));
    $("#btnStepJoin")?.addEventListener("click", () => runBatch("join_team").catch((e) => showToast(e.message, "err")));
    $("#btnStepQuota")?.addEventListener("click", () => runBatch("quota").catch((e) => showToast(e.message, "err")));
    async function pushSub2(body) {
      const r = await api("/api/matrix/push-sub2", { method: "POST", body: { ...body, background: true } });
      showToast(`已开始后台推送 ${r.total || 0} 份凭证，可查看实时进度和推送明细`);
      await fetchState();
    }

    async function pushAccountIdsToSub2(accountIds = []) {
      await pushSub2({
        ...(accountIds.length ? { account_ids: accountIds } : {}),
        workspace_id: state.workspaceFilter || "",
      });
    }

    $("#btnSub2Details")?.addEventListener("click", () => {
      const r = state.matrix?.sub2_result;
      if (!r) return;
      const text = `凭证处理 ${r.processed}/${r.total} · 成功 ${r.pushed} · 失败 ${r.failed} · 跳过 ${r.skipped}`
        + `\n勾选账户 ${r.selected_accounts} · 无可推凭证账户 ${r.skipped_accounts} · 停止后未推送 ${r.cancelled}`
        + (r.errors?.length ? `\n\n失败明细：\n${r.errors.join("\n")}` : "")
        + (r.skipped_details?.length ? `\n\n跳过原因：\n${r.skipped_details.join("\n")}` : "");
      uiConfirm(text, "Sub2API 推送明细", false);
    });

    $("#btnStepSub2")?.addEventListener("click", () => {
      pushAccountIdsToSub2(Array.from(state.selectedIds)).catch((e) => showToast(e.message, "err"));
    });
    $("#btnStopBatch")?.addEventListener("click", async () => {
      await api("/api/tasks/stop", { method: "POST" });
      showToast("已发送停止信号");
    });

    $("#btnProtectSelected")?.addEventListener("click", async () => {
      const ids = Array.from(state.selectedIds);
      if (!ids.length) return;
      try {
        const res = await api("/api/accounts/protect", { method: "POST", body: { ids, protected: true } });
        showToast(`已锁定防踢保护 ${res.updated || 0} 个账号`);
        await fetchState();
      } catch (err) {
        showToast(err.message, "err");
      }
    });
    $("#btnUnprotectSelected")?.addEventListener("click", async () => {
      const ids = Array.from(state.selectedIds);
      if (!ids.length) return;
      try {
        const res = await api("/api/accounts/protect", { method: "POST", body: { ids, protected: false } });
        showToast(`已解除防踢锁定 ${res.updated || 0} 个账号`);
        await fetchState();
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    $("#btnDeleteSelected")?.addEventListener("click", async () => {
      const ids = Array.from(state.selectedIds);
      try {
        await deleteAccountIds(ids);
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    // Table select all & row clicks
    $("#chkSelectAll")?.addEventListener("change", (e) => {
      const on = Boolean(e.target.checked);
      (state.accounts || []).forEach((a) => {
        if (on) state.selectedIds.add(a.id);
        else state.selectedIds.delete(a.id);
      });
      renderAccounts();
    });

    $("#accountsTbody")?.addEventListener("change", (e) => {
      if (e.target.classList.contains("row-chk")) {
        const id = e.target.getAttribute("data-id");
        if (e.target.checked) state.selectedIds.add(id);
        else state.selectedIds.delete(id);
        renderAccounts();
      }
    });

    document.addEventListener("click", (e) => {
      if (!e.target.closest(".row-actions")) {
        if (state.openMoreId) {
          state.openMoreId = null;
          renderAccounts();
        }
      }
    });

    $("#accountsTbody")?.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-act]");
      if (!btn) return;
      const act = btn.getAttribute("data-act");
      const id = btn.getAttribute("data-id");
      try {
        if (act === "copy-email") {
          await copyText(btn.getAttribute("data-email"), "邮箱");
        } else if (act === "quota-cred") {
          const credId = btn.getAttribute("data-cred-id");
          if (!credId) return;
          btn.disabled = true;
          const oldTxt = btn.textContent;
          btn.textContent = "测中...";
          try {
            const r = await api("/api/matrix/run", {
              method: "POST",
              body: { mode: "quota", ids: [credId], concurrency: 1 },
            });
            if (r.busy) showToast("引擎正在运行中，请稍后再试", "err");
            else showToast("已启动该空间单测额度");
            await fetchState();
          } finally {
            btn.disabled = false;
            btn.textContent = oldTxt;
          }
        } else if (act === "more") {
          state.openMoreId = state.openMoreId === id ? null : id;
          renderAccounts();
        } else if (act === "reveal") {
          await openReveal(id);
        } else if (act === "logs") {
          openLogs(id);
        } else if (act === "note") {
          const cur = (state.accounts.find((x) => x.id === id) || {}).note || "";
          const next = await uiPrompt("输入子号备注（留空清除）:", cur, "编辑账号备注");
          if (next !== null) {
            await api(`/api/accounts/${encodeURIComponent(id)}/note`, { method: "POST", body: { note: next } });
            await fetchState();
          }
        } else if (act === "set-mother") {
          state.openMoreId = null;
          const acc = state.accounts.find((x) => x.id === id) || {};
          const choices = ["auto", ...(state.mothers || []).map((m) => m.profile)].join(" / ");
          const next = await uiPrompt(`指定目标母号 (${choices}):`, acc.target_mother || "auto", "指定目标入口");
          if (next !== null && next.trim()) {
            await api(`/api/accounts/${encodeURIComponent(id)}/mother`, { method: "POST", body: { target_mother: next.trim() } });
            showToast(`已指定目标母号: ${next.trim()}`);
            await fetchState();
          }
        } else if (act === "toggle-protect") {
          state.openMoreId = null;
          const prot = btn.getAttribute("data-prot") === "1";
          await api("/api/accounts/protect", { method: "POST", body: { ids: [id], protected: prot } });
          showToast(prot ? "已锁定防踢保护（不会自动踢出）" : "已解除防踢保护");
          await fetchState();
        } else if (act === "kick-seats") {
          state.openMoreId = null;
          if (!(await uiConfirm("确认将此账号从所有所属 Team 工作空间踢出？（不会移除受防踢保护账号）", "踢出空间席位", true))) return;
          const r = await api("/api/accounts/kick-abnormal", { method: "POST", body: { ids: [id] } });
          showToast(`已踢出 ${r.kicked || 0} 个席位${r.errors?.length ? `（部分失败: ${r.errors[0]}）` : ""}`);
          await fetchState();
        } else if (act === "delete-one") {
          state.openMoreId = null;
          await deleteAccountIds([id]);
        } else if (act === "single-sub2") {
          state.openMoreId = null;
          await pushAccountIdsToSub2([id]);
        } else if (act && act.startsWith("single-")) {
          state.openMoreId = null;
          const modeMap = {
            "single-pipeline": "pipeline",
            "single-rebind": "rebind",
            "single-sms": "sms",
            "single-join": "join_team",
            "single-quota": "quota",
            "single-sub2": "push_sub2",
          };
          const mode = modeMap[act];
          if (mode === "quota") {
            const acc = state.accounts.find((x) => x.id === id);
            const credIds = ((acc && acc.seat_creds) || []).filter((c) => c.seat_status !== "kicked").map((c) => c.id);
            if (credIds.length > 0) {
              await api("/api/matrix/run", { method: "POST", body: { mode: "quota", ids: credIds } });
              showToast(`已启动多空间额度检测 (${credIds.length} 个席位)`);
              await fetchState();
              return;
            }
          }
          if (mode) {
            await api(`/api/tasks/single/${encodeURIComponent(id)}`, {
              method: "POST",
              body: {
                mode,
                target_mother: $("#targetMotherSelect")?.value || "",
                auto_sub2: Boolean($("#chkAutoSub2")?.checked),
                rebind_2fa: Boolean($("#chkAutoRebind2fa")?.checked),
              },
            });
            showToast(`已启动单号任务 [${mode}]`);
            await fetchState();
          }
        }
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    // Reveal modal copy buttons
    $("#btnCopyTotpCode")?.addEventListener("click", () => copyText($("#revealTotpCode").textContent, "2FA 验证码"));
    $("#btnCopyLine")?.addEventListener("click", () => {
      const d = state.revealData;
      if (d) copyText(`${d.email}----${d.password}----${d.totp_secret}`, "账密2FA");
    });
    $("#btnCopyAuthJson")?.addEventListener("click", () => {
      const d = state.revealData;
      if (d?.auth_json) copyText(JSON.stringify(d.auth_json, null, 2), "Codex auth.json");
      else showToast("该子号尚无 Codex OAuth 凭证", "err");
    });
    $("#btnCopySub2Json")?.addEventListener("click", () => {
      const d = state.revealData;
      if (d?.sub2api_json) copyText(JSON.stringify(d.sub2api_json, null, 2), "Sub2API JSON");
      else showToast("需要同时具备 access_token 与 refresh_token", "err");
    });
    $("#btnCopyRt")?.addEventListener("click", () => {
      const d = state.revealData;
      if (d?.refresh_token) copyText(d.refresh_token, "refresh_token");
      else showToast("暂无 refresh_token", "err");
    });
    $("#btnDownloadSingleAuth")?.addEventListener("click", () => {
      const d = state.revealData;
      if (!d?.auth_json) return showToast("暂无 auth.json 可下载", "err");
      const blob = new Blob([JSON.stringify(d.auth_json, null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `${d.email}-auth.json`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
    });

    // Export modal
    let matPanelItems = [];

    function filteredMatItems() {
      const q = String($("#matPanelSearch")?.value || "").trim().toLowerCase();
      if (!q) return matPanelItems;
      return matPanelItems.filter(
        (it) =>
          String(it.email || "").toLowerCase().includes(q) ||
          String(it.team_account_id || "").toLowerCase().includes(q) ||
          String(it.account_kind || "").toLowerCase().includes(q)
      );
    }

    function renderMaterialsPanel() {
      const items = filteredMatItems();
      const tbody = $("#matPanelTbody");
      const ta = $("#matPanelTextarea");
      const cntEl = $("#matPanelCount");
      if (cntEl) cntEl.textContent = `共 ${items.length} 条素材（完整账密2FA ${items.filter((x) => x.has_material).length} 条）`;
      if (ta) ta.value = items.map((x) => x.line).join("\n");
      if (!tbody) return;
      if (!items.length) {
        tbody.innerHTML = `<tr><td colspan="4" class="empty-cell">当前条件下暂无账号素材</td></tr>`;
        return;
      }
      const kindMap = { worker: "🟢 产能号", donor: "🟠 中转号", pending: "🟡 待探测", dead: "🔴 废号" };
      tbody.innerHTML = items
        .map(
          (it, idx) => `
        <tr>
          <td>
            <div style="font-weight:600;font-size:12.5px">${esc(it.email)}</div>
            <div class="muted-note" style="font-size:11px">${kindMap[it.account_kind] || it.account_kind}${it.team_account_id ? ` · ${esc(it.team_account_id.slice(0, 8))}` : ""}</div>
          </td>
          <td><code style="font-size:11.5px;user-select:all">${esc(it.password || "-")}</code></td>
          <td><code style="font-size:11.5px;user-select:all">${esc(it.totp_secret || "-")}</code></td>
          <td style="text-align:right;white-space:nowrap">
            <button class="btn xs cyan" data-mat-copy="line" data-mat-idx="${idx}" title="复制 邮箱----密码----2FA">复制3段</button>
            <button class="btn xs ghost" data-mat-copy="pw" data-mat-idx="${idx}" title="复制密码">密码</button>
            <button class="btn xs ghost" data-mat-copy="totp" data-mat-idx="${idx}" title="复制 2FA 密钥">2FA</button>
          </td>
        </tr>`
        )
        .join("");
    }

    async function loadMaterialsPanel(scopeOverride = null) {
      const sel = $("#matPanelScope");
      if (scopeOverride && sel) sel.value = scopeOverride;
      const scope = sel ? sel.value : "all";
      const ids = scope === "selected" ? Array.from(state.selectedIds || []) : [];
      if (scope === "selected" && !ids.length) {
        matPanelItems = [];
        renderMaterialsPanel();
        return;
      }
      try {
        const res = await api("/api/accounts/materials", {
          method: "POST",
          body: {
            filter: scope === "selected" ? "all" : scope,
            workspace_id: scope === "selected" ? "" : state.workspaceFilter || "",
            ids,
          },
        });
        matPanelItems = res.items || [];
        renderMaterialsPanel();
      } catch (err) {
        showToast(err.message, "err");
      }
    }

    async function openMaterialsPreview(explicitIds = null) {
      const hasSel = (explicitIds !== null ? explicitIds : Array.from(state.selectedIds || [])).length > 0;
      const initScope = hasSel ? "selected" : ["worker", "donor", "pending", "dead"].includes(state.filter) ? state.filter : "all";
      if ($("#matPanelSearch")) $("#matPanelSearch").value = "";
      $("#materialsModal").hidden = false;
      await loadMaterialsPanel(initScope);
    }

    $("#matPanelScope")?.addEventListener("change", () => loadMaterialsPanel());
    $("#matPanelSearch")?.addEventListener("input", () => renderMaterialsPanel());
    $("#matPanelTbody")?.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-mat-copy]");
      if (!btn) return;
      const it = filteredMatItems()[Number(btn.getAttribute("data-mat-idx"))];
      if (!it) return;
      const kind = btn.getAttribute("data-mat-copy");
      if (kind === "line") await copyText(it.line, "账密2FA");
      else if (kind === "pw") await copyText(it.password || "", "密码");
      else if (kind === "totp") await copyText(it.totp_secret || "", "2FA 密钥");
    });

    $("#btnMatCopyAll")?.addEventListener("click", async () => {
      const txt = $("#matPanelTextarea")?.value || "";
      if (!txt.trim()) return showToast("当前没有可复制的素材", "err");
      await copyText(txt, `全部 ${filteredMatItems().length} 条账号素材`);
    });

    $("#btnMatDownloadTxt")?.addEventListener("click", () => {
      const items = filteredMatItems();
      const txt = items.map((x) => x.line).join("\n");
      if (!txt.trim()) return showToast("当前没有可导出的素材", "err");
      const blob = new Blob([txt], { type: "text/plain; charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `accounts-2fa-${items.length}.txt`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
      showToast(`已下载 ${items.length} 条素材 TXT`);
    });

    $("#btnMatDownloadCsv")?.addEventListener("click", () => {
      const items = filteredMatItems();
      if (!items.length) return showToast("当前没有可导出的素材", "err");
      const csvEsc = (v) => `"${String(v ?? "").replace(/"/g, '""')}"`;
      const lines = [
        "email,password,totp_secret,account_kind,workspace_id",
        ...items.map((x) => [x.email, x.password, x.totp_secret, x.account_kind, x.team_account_id].map(csvEsc).join(",")),
      ];
      const blob = new Blob(["\uFEFF" + lines.join("\n")], { type: "text/csv; charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `accounts-materials-${items.length}.csv`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
      showToast(`已导出 ${items.length} 条素材 CSV`);
    });

    async function quickExportMaterials(explicitIds = null) {
      const ids = explicitIds !== null ? explicitIds : Array.from(state.selectedIds || []);
      try {
        const res = await api("/api/export/bundle", {
          method: "POST",
          body: {
            format: "credentials",
            filter: state.filter || "all",
            workspace_id: state.workspaceFilter || "",
            ids,
            mark_exported: false,
          },
        });
        if (!res.content || !res.count) {
          return showToast("当前筛选下暂无可导出的账号素材", "err");
        }
        const blob = new Blob([res.content], { type: res.mime || "text/plain; charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = res.filename || `accounts-2fa-${res.count}.txt`;
        a.click();
        setTimeout(() => URL.revokeObjectURL(url), 5000);
        try {
          await navigator.clipboard.writeText(res.content);
          showToast(`已导出 ${res.count} 条账号素材（已下载文件并复制到剪贴板）`);
        } catch (_) {
          showToast(`已下载 ${res.count} 条账号素材文件 (${a.download})`);
        }
      } catch (err) {
        showToast(err.message, "err");
      }
    }

    $("#btnViewMaterials")?.addEventListener("click", () => openMaterialsPreview(null));
    $("#btnQuickExportMaterials")?.addEventListener("click", () => quickExportMaterials(null));
    $("#btnSelExportMaterials")?.addEventListener("click", () => {
      const ids = Array.from(state.selectedIds || []);
      if (!ids.length) return showToast("请先勾选账号", "err");
      quickExportMaterials(ids);
    });

    $("#btnOpenExportModal")?.addEventListener("click", () => {
      if (state.selectedIds.size > 0) $("#expScope").value = "selected";
      $("#exportModal").hidden = false;
      generateExport().catch((e) => showToast(e.message, "err"));
    });
    $("#btnGenerateExport")?.addEventListener("click", () => generateExport().catch((e) => showToast(e.message, "err")));
    $("#btnCopyExport")?.addEventListener("click", async () => {
      const b = state.exportBundle;
      if (!b || !b.content) return showToast("暂无可复制的导出内容", "err");
      const ok = await copyText(b.content, "导出内容");
      if (ok) {
        await markExportBundleOnce().catch(() => {});
      }
    });
    $("#btnDownloadExport")?.addEventListener("click", async () => {
      const b = state.exportBundle;
      if (!b || !b.content) return showToast("请先生成导出内容", "err");
      const blob = new Blob([b.content], { type: b.mime || "text/plain;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = b.filename || "export.txt";
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
      await markExportBundleOnce().catch(() => {});
    });

    // Logs clear
    $("#btnClearLogs")?.addEventListener("click", async () => {
      if (!state.logsId) return;
      await api(`/api/accounts/${encodeURIComponent(state.logsId)}/clear-logs`, { method: "POST" });
      $("#logsPre").textContent = "暂无日志记录";
      await fetchState();
    });

    // Matrix actions & view toggle
    function syncCategoryActive() {
      $$(".cat-btn").forEach((b) => {
        b.classList.toggle("active", (b.getAttribute("data-pool-filter") || "all") === state.filter);
      });
      if ($("#accountCategoryBar")) {
        $("#accountCategoryBar").hidden = state.childView !== "accounts";
      }
    }

    $$(".cview-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        $$(".cview-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.childView = btn.getAttribute("data-cview") || "accounts";
        syncCategoryActive();
        renderAccounts();
      });
    });

    $$(".cat-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.filter = btn.getAttribute("data-pool-filter") || "all";
        state.childView = "accounts";
        $$(".cview-btn").forEach((b) => b.classList.toggle("active", b.getAttribute("data-cview") === "accounts"));
        $$(".stage-card, .stage-side-btn").forEach((b) => {
          b.classList.toggle("active", (b.getAttribute("data-filter") || "all") === state.filter);
        });
        syncCategoryActive();
        state.selectedIds.clear();
        connectSSE();
        fetchState().catch(() => {});
        renderAccounts();
      });
    });

    async function runMatrixMode(mode, explicitIds = null) {
      let runIds = explicitIds !== null ? [...explicitIds] : Array.from(state.selectedIds);
      if (explicitIds === null && state.childView === "matrix") {
        runIds = Array.from(state.selectedMatrixIds);
      } else if ((mode === "quota" || mode === "harvest") && runIds.length > 0) {
        const picked = new Set(runIds);
        const credIds = [];
        for (const a of state.accounts || []) {
          if (!picked.has(a.id)) continue;
          for (const c of a.seat_creds || []) {
            if (c.seat_status !== "kicked") credIds.push(c.id);
          }
        }
        if (explicitIds !== null && credIds.length === 0) {
          return showToast("所选账号暂无所属工作空间席位，请先执行「探活查席位」或「拉入空位升Owner」", "err");
        }
        runIds = credIds;
      }
      try {
        const r = await api("/api/matrix/run", {
          method: "POST",
          body: {
            mode,
            workspace_id: state.workspaceFilter || "",
            allow_cross_join: Boolean($("#chkAllowCrossJoin")?.checked ?? true),
            rebind_2fa: Boolean($("#chkAutoRebind2fa")?.checked),
            auto_sub2: Boolean($("#chkAutoSub2")?.checked),
            concurrency: Number($("#batchConcurrency")?.value || 3),
            ids: runIds,
          },
        });
        if (r.busy) showToast("矩阵引擎正在执行中", "err");
        else showToast(`已启动任务 [${mode}]${runIds.length ? `（已选 ${runIds.length} 项）` : ""}`);
        await fetchState();
      } catch (e) {
        showToast(e.message, "err");
      }
    }

    $$("[data-matrix-mode]").forEach((btn) => {
      btn.addEventListener("click", () => runMatrixMode(btn.getAttribute("data-matrix-mode")));
    });

    $$("[data-sel-matrix]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const ids = Array.from(state.selectedIds);
        if (!ids.length) return showToast("请先勾选账号", "err");
        runMatrixMode(btn.getAttribute("data-sel-matrix"), ids);
      });
    });

    $$("[data-sel-batch]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (!state.selectedIds.size) return showToast("请先勾选账号", "err");
        const m = btn.getAttribute("data-sel-batch");
        if (m === "push_sub2") {
          pushAccountIdsToSub2(Array.from(state.selectedIds)).catch((e) => showToast(e.message, "err"));
          return;
        }
        runBatch(m);
      });
    });

    $("#btnSelClear")?.addEventListener("click", () => {
      state.selectedIds.clear();
      renderAccounts();
    });

    $("#btnSelKick")?.addEventListener("click", async () => {
      const selIds = Array.from(state.selectedIds);
      if (!selIds.length) return;
      if (!(await uiConfirm(`确认将已勾选的 ${selIds.length} 个非受保护账号从所属 Team 席位踢出？`, "踢出已选席位", true))) return;
      try {
        const r = await api("/api/accounts/kick-abnormal", {
          method: "POST",
          body: { ids: selIds, workspace_id: state.workspaceFilter || "" },
        });
        showToast(`踢出完成: ${r.kicked || 0} 席位${r.skipped_protected ? ` · 跳过保护 ${r.skipped_protected}` : ""}`);
        await fetchState();
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnReconcileFull")?.addEventListener("click", async () => {
      try {
        const r = await api("/api/reconcile/run", {
          method: "POST",
          body: {
            workspace_id: state.workspaceFilter || "",
            allow_cross_join: Boolean($("#chkAllowCrossJoin")?.checked ?? true),
            rebind_2fa: Boolean($("#chkAutoRebind2fa")?.checked),
            auto_sub2: Boolean($("#chkAutoSub2")?.checked),
            concurrency: Number($("#batchConcurrency")?.value || 3),
            ids: Array.from(state.selectedIds || []),
          },
        });
        if (r.busy) showToast("收敛引擎正在运行中", "err");
        else showToast("已启动 5 阶段全自动席位最大化收敛");
        await fetchState();
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnCleanDead")?.addEventListener("click", async () => {
      if (!(await uiConfirm("确认安全踢出并删除所有非受保护的 🔴 废号？（自动保留空间最后一个在线入口，不会删除产能号与中转号）", "安全清理废号", true))) return;
      try {
        const r = await api("/api/accounts/clean-dead", { method: "POST", body: {} });
        showToast(`清理废号完成: 踢出 ${r.kicked || 0} 席位 · 删除 ${r.deleted || 0} 个废号`);
        await fetchState();
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnStopMatrix")?.addEventListener("click", async () => {
      await api("/api/reconcile/stop", { method: "POST" });
      showToast("已发送收敛停止信号");
      await fetchState();
    });

    $("#btnKickAbnormal")?.addEventListener("click", async () => {
      const selIds = Array.from(state.selectedIds || []);
      const tip = selIds.length
        ? `确认将已勾选的 ${selIds.length} 个非受保护账号从所属 Team 席位踢出？`
        : "确认将所有风控（如 email_otp_required）/ 异常无法登录的非受保护账号从所属 Team 席位踢出？";
      if (!(await uiConfirm(tip, "踢出异常席位", true))) return;
      try {
        const r = await api("/api/accounts/kick-abnormal", {
          method: "POST",
          body: { ids: selIds, workspace_id: state.workspaceFilter || "" },
        });
        showToast(
          `踢出完成: ${r.kicked || 0} 席位${r.skipped_protected ? ` · 跳过保护 ${r.skipped_protected}` : ""}${
            r.errors?.length ? ` · 失败: ${r.errors[0]}` : ""
          }`
        );
        await fetchState();
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#chkSelectAllMatrix")?.addEventListener("change", (e) => {
      const checked = e.target.checked;
      for (const r of state.matrixCredentials || []) {
        if (checked) state.selectedMatrixIds.add(r.id);
        else state.selectedMatrixIds.delete(r.id);
      }
      renderMatrix();
    });

    $("#matrixTbody")?.addEventListener("change", (e) => {
      const chk = e.target.closest(".row-mx-chk");
      if (!chk) return;
      if (chk.checked) state.selectedMatrixIds.add(chk.value);
      else state.selectedMatrixIds.delete(chk.value);
      renderMatrix();
    });

    async function exportMatrixIds(ids) {
      const r = await api("/api/matrix/export", {
        method: "POST",
        body: { format: "codex_auth", ids, workspace_id: state.workspaceFilter || "", mark_exported: true },
      });
      await copyText(r.content, `矩阵 Codex 凭证 (${r.count} 条)`);
      await fetchState();
    }

    $("#btnExportMatrix")?.addEventListener("click", () => {
      exportMatrixIds(Array.from(state.selectedMatrixIds)).catch((e) => showToast(e.message, "err"));
    });

    $("#btnPushMatrixSub2")?.addEventListener("click", async () => {
      try {
        await pushSub2({ ids: Array.from(state.selectedMatrixIds), workspace_id: state.workspaceFilter || "" });
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#matrixTbody")?.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-mx-act]");
      if (!btn) return;
      const act = btn.getAttribute("data-mx-act");
      const cid = btn.getAttribute("data-mx-id");
      try {
        if (act === "quota-one") {
          await api("/api/matrix/run", { method: "POST", body: { mode: "quota", ids: [cid] } });
          showToast("已触发检测该工作空间 Codex 额度");
          await fetchState();
        } else if (act === "harvest-one") {
          await api("/api/matrix/run", { method: "POST", body: { mode: "harvest", ids: [cid], refresh_all: true } });
          showToast("已触发获取该空间 Codex 凭证");
          await fetchState();
        } else if (act === "push-one") {
          await pushSub2({ ids: [cid] });
        } else if (act === "export-one") {
          await exportMatrixIds([cid]);
        }
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    // Settings actions
    $("#btnSaveSettings")?.addEventListener("click", async () => {
      try {
        await api("/api/settings", {
          method: "POST",
          body: {
            SMS_API_BASE: $("#cfgSmsBase").value.trim(),
            SMS_AUTH_CODE: $("#cfgSmsAuth").value.trim(),
            SMS_MODE: $("#cfgSmsMode").value,
            SMS_TIMEOUT: $("#cfgSmsTimeout").value,
            SUB2API_API_BASE: $("#cfgSub2Base").value.trim(),
            SUB2API_API_KEY: $("#cfgSub2Key").value.trim(),
            SUB2_GROUP_IDS: $("#cfgSub2Groups").value.trim(),
            SUB2_CONCURRENCY: $("#cfgSub2Conc").value,
            SUB2_PRIORITY: $("#cfgSub2Prio").value,
            SUB2API_PROXY_KEY: $("#cfgSub2ProxyKey").value.trim(),
            MOTHER_PROFILES: $("#cfgMotherProfiles").value.trim(),
            MAX_CONCURRENCY: $("#cfgMaxConc").value,
            RETRY_LIMIT: $("#cfgRetryLimit").value,
            WEBUI_PASSWORD: $("#cfgWebuiPass").value,
            API_TOKEN: $("#cfgApiToken").value.trim(),
            PROXY_POOL: $("#cfgProxyPool").value,
            AUTO_MANAGE_ENABLED: Boolean($("#cfgAutoEnabled")?.checked),
            AUTO_MANAGE_INTERVAL: Number($("#cfgAutoInterval")?.value || 120),
            AUTO_CHILD_BATCH_LIMIT: Number($("#cfgAutoBatchLimit")?.value || 10),
            AUTO_MOTHER_SYNC: $("#cfgAutoMotherSync") ? Boolean($("#cfgAutoMotherSync").checked) : true,
            AUTO_PROMOTE_OWNERS: $("#cfgAutoPromote") ? Boolean($("#cfgAutoPromote").checked) : true,
            AUTO_PROCESS_CHILDREN: $("#cfgAutoChildren") ? Boolean($("#cfgAutoChildren").checked) : true,
            AUTO_PUSH_SUB2: Boolean($("#cfgAutoSub2")?.checked),
            AUTO_MATRIX_MODE: Boolean($("#cfgAutoMatrixMode")?.checked),
            AUTO_CROSS_JOIN: $("#cfgAutoCrossJoin") ? Boolean($("#cfgAutoCrossJoin").checked) : true,
            AUTO_REBIND_2FA: Boolean($("#cfgAutoRebind2fa")?.checked),
            AUTO_KICK_QUOTA: Boolean($("#cfgAutoKickQuota")?.checked),
          },
        });
        showToast("配置已保存到 .env 与 config");
        await fetchState();
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnProbeSms")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/sms/probe", {
          method: "POST",
          body: { api_base: $("#cfgSmsBase").value.trim(), auth_code: $("#cfgSmsAuth").value.trim() },
        });
        showToast(res.ok ? `接码机连通正常 (${res.url})` : `接码机不可达: ${res.error}`, res.ok ? "ok" : "err");
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnProbeSub2")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/sub2/probe", {
          method: "POST",
          body: { api_base: $("#cfgSub2Base").value.trim(), api_key: $("#cfgSub2Key").value.trim() },
        });
        showToast(`Sub2API 连通成功，当前池内 OAuth 账号 ${res.pool_total ?? 0} 个`);
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnLoadSub2Groups")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/sub2/groups");
        const box = $("#sub2GroupsPreview");
        box.innerHTML = (res.groups || [])
          .map((g) => `<span class="tag cyan">#${esc(g.id)} · ${esc(g.name || g.platform || "")}</span>`)
          .join("");
        showToast(`已加载 ${(res.groups || []).length} 个分组`);
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnChainStart")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/proxy-chain/action", {
          method: "POST",
          body: {
            action: "save_and_start",
            first_hop: $("#cfgChainFirstHop").value.trim(),
            base_port: Number($("#cfgChainBasePort").value || 31300),
            upstreams_text: $("#cfgChainUpstreams").value,
          },
        });
        showToast(`代理链已启动，本地端口 ${res.status?.active_count || 0} 个`);
        await loadSettings();
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnChainStop")?.addEventListener("click", async () => {
      await api("/api/proxy-chain/action", { method: "POST", body: { action: "stop" } });
      showToast("代理链已停止");
      await loadSettings();
    });

    $("#btnChainReset")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/proxy-chain/action", { method: "POST", body: { action: "reset_router" } });
        if (Array.isArray(res.proxies)) state.proxies = res.proxies;
        renderProxies();
        showToast("已清零全部代理节点冷却状态");
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnChainProbe")?.addEventListener("click", async () => {
      const btn = $("#btnChainProbe");
      const box = $("#proxyProbeBox");
      if (btn) btn.disabled = true;
      box.hidden = false;
      box.textContent = "正在并发探测 /auth/login 与 /oauth/authorize，识别 CF 403 脏节点...";
      try {
        const res = await api("/api/proxy-chain/action", { method: "POST", body: { action: "probe" } });
        const rows = Array.isArray(res.results) ? res.results : res.results?.results || [];
        if (Array.isArray(res.proxies)) state.proxies = res.proxies;
        renderProxies();
        const okCnt = rows.filter((r) => r.ok).length;
        box.innerHTML =
          `<div><b>智能路由探活完成: 健康 ${okCnt} / 总计 ${rows.length}（403 CF 脏出口已自动冷却 180s）</b></div>` +
          rows
            .map(
              (r) =>
                `<div>${r.ok ? "✅" : "❌"} ${esc(r.masked || r.proxy)} · ${
                  r.ok ? `HTTP ${r.status} (${r.latency_ms}ms)` : esc(r.reason || r.error || "失败")
                }</div>`
            )
            .join("");
        showToast(`探活完成：${okCnt}/${rows.length} 条代理可用（CF 脏 IP 已自动冷却）`, okCnt > 0 ? "ok" : "err");
      } catch (e) {
        box.textContent = `测活失败: ${e.message}`;
        showToast(e.message, "err");
      } finally {
        if (btn) btn.disabled = false;
      }
    });
  }

  initWorkbenchOptions();
  bindEvents();
  fetchState().catch(() => {});
  loadSettings().catch(() => {});
  connectSSE();
})();
