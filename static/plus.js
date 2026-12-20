/* Independent Plus pool. Loaded after TeamUI and before the tab wiring. */
(() => {
  "use strict";

  const { api, esc, uiConfirm } = window.TeamUI;
  const $ = (id) => document.getElementById(id);
  const panel = $("tab-plus");
  const statusLabels = new Map([
    ["pending", "待获取凭证"], ["ready", "已就绪"], ["pushed", "已推送"],
    ["pending_apply", "待回写"], ["pending_verification", "待验证"], ["error", "执行异常"],
  ]);
  const healLabels = new Map([
    ["healthy", "正常"], ["needs_relogin", "需重新登录"], ["pending_apply", "待回写"],
    ["pending_verification", "待验证"], ["missing_material", "缺少材料"],
    ["missing_local", "缺少本地账号"], ["locally_deleted", "本地已删除"],
    ["identity_mismatch", "身份不一致"], ["duplicate_remote", "远端重复"],
    ["ambiguous", "身份重复，需核对"], ["multi_workspace", "身份关联不唯一"],
    ["remote_deleted", "远端已删除"], ["rate_limited", "限流"],
    ["deactivated", "已封禁或注销"], ["error", "自愈异常"],
  ]);
  for (const [value, label] of healLabels) if (!statusLabels.has(value)) statusLabels.set(value, label);
  const phaseLabels = new Map([
    ["idle", "空闲"], ["syncing", "同步中"], ["healing", "自愈中"], ["stopping", "正在停止"],
    ["plus_oauth", "获取 Plus 凭证"], ["plus_quota", "检测 Plus 额度"], ["plus_push", "推送 Plus 账号"],
    ["pushing", "推送中"], ["repairing_mappings", "修复映射中"],
  ]);
  const state = {
    visible: false, loaded: false, loading: false, request: null, timer: null, version: 0,
    accounts: [], healer: {}, selected: new Set(), search: "", status: "", heal: "",
    action: "", confirming: false, loadError: "", error: "", notice: "", editing: null,
  };
  let returnFocus = null;

  function visible() { return state.visible && !document.hidden; }
  function locked() {
    return !visible() || !state.loaded || state.loading || !!state.loadError || !!state.action || state.healer.active === true;
  }
  function rows() {
    const query = state.search.trim().toLowerCase();
    return state.accounts.filter((row) => (!state.status || row.status === state.status)
      && (!state.heal || row.heal_state === state.heal)
      && (!query || [row.email, row.note].some((value) => String(value || "").toLowerCase().includes(query))));
  }
  function selectedIds() { return rows().filter((row) => state.selected.has(row.id)).map((row) => row.id); }
  function text(id, value) {
    const el = $(id);
    if (el.textContent !== value) el.textContent = value;
  }
  function message(id, value) { text(id, value); $(id).hidden = !value; }
  function html(el, value) { if (el.innerHTML !== value) el.innerHTML = value; }
  function options(id, labels, field, selected, heading) {
    const values = new Map(labels);
    for (const row of state.accounts) if (row[field] && !values.has(row[field])) values.set(row[field], row[field]);
    html($(id), `<option value="">${heading}</option>` + Array.from(values, ([value, label]) =>
      `<option value="${esc(value)}">${esc(label)}</option>`).join(""));
    $(id).value = selected;
  }
  function badge(value, labels) {
    if (!value) return '<span class="muted-note">暂无诊断</span>';
    const tone = ["ready", "pushed", "healthy"].includes(value) ? "ok" : value === "error" ? "err" : "muted";
    return `<span class="pill ${tone}">${esc(labels.get(value) || value)}</span>`;
  }
  function quota(row) {
    let data;
    try { data = JSON.parse(row.quota_json); } catch (_) { return "额度数据无效，请重新测额度"; }
    if (!data || typeof data !== "object" || Array.isArray(data)) return "额度数据无效，请重新测额度";
    const percent = (window) => typeof window?.remaining_percent === "number" && Number.isFinite(window.remaining_percent)
      ? `${window.remaining_percent}%` : "未提供";
    if (!data.primary && !data.secondary) return "尚未测额度";
    return `5h：${percent(data.primary)}<br>7d：${percent(data.secondary)}`;
  }

  function render() {
    if (!visible()) return;
    const current = rows(), ids = selectedIds(), busy = locked();
    options("plusStatusFilter", statusLabels, "status", state.status, "全部账号状态");
    options("plusHealFilter", healLabels, "heal_state", state.heal, "全部自愈状态");
    const hidden = state.selected.size - ids.length;
    text("plusSelection", `当前显示 ${current.length} / ${state.accounts.length} 个 · 可执行已选 ${ids.length} 个`
      + (hidden ? ` · 隐藏已选 ${hidden} 个（不执行）` : ""));
    $("plusSelectAll").checked = current.length > 0 && ids.length === current.length;
    $("plusSelectAll").indeterminate = ids.length > 0 && ids.length < current.length;
    $("plusSelectAll").disabled = !state.loaded || !!state.loadError || !current.length;
    const task = state.healer;
    text("plusTaskStatus", !state.loaded ? "正在读取任务状态" : task.active === true
      ? `共享任务：${phaseLabels.get(task.phase) || task.phase} · ${task.processed ?? 0}/${task.total ?? 0}`
      : `任务空闲 · 成功 ${task.succeeded ?? 0} / 失败 ${task.failed ?? 0} / 跳过 ${task.skipped ?? 0}`);
    $("plusTaskStatus").className = `pill ${task.active === true ? "warn" : "muted"}`;
    text("plusLoadStatus", state.loadError ? "加载失败，请点击刷新重试。当前数据不可执行修改或批量任务。"
      : state.loading ? (state.loaded ? "正在刷新 Plus 账号…" : "正在加载 Plus 账号…")
        : "仅在 Plus 页签可见时每 5 秒刷新。停止按钮会停止当前共享的 Sub2 / Plus 任务。");
    message("plusError", state.error || state.loadError || task.last_error || "");
    message("plusNotice", state.notice);
    document.querySelectorAll("[data-plus-write]").forEach((button) => {
      button.disabled = busy || (button.getAttribute("data-plus-mode") !== null && !ids.length);
    });
    $("btnPlusDelete").disabled = busy || !ids.length || state.confirming;
    $("btnPlusEditSave").disabled = busy || !state.editing;
    $("btnPlusRefresh").disabled = state.loading || !!state.action;
    $("btnPlusStop").disabled = task.active !== true || task.phase === "stopping" || state.action === "stop";
    $("btnPlusStop").textContent = task.phase === "stopping" ? "正在停止…" : "停止任务";
    $("btnPlusClearSelection").disabled = state.selected.size === 0;
    const empty = !state.loaded ? (state.loadError ? "Plus 账号加载失败，请刷新重试。" : "正在加载 Plus 账号…")
      : state.accounts.length ? "没有符合当前搜索或状态筛选的账号。" : "暂无 Plus 账号，请先导入账密和 2FA。";
    html($("plusTbody"), current.length ? current.map((row) => `<tr>
      <td><input type="checkbox" data-plus-id="${esc(row.id)}" aria-label="选择 ${esc(row.email)}"${state.selected.has(row.id) ? " checked" : ""}></td>
      <td><div class="email-text">${esc(row.email)}</div><div class="plus-detail">${esc(row.note || "无备注")}</div></td>
      <td><div>密码：${row.has_password ? "已保存" : "缺少"}</div><div>2FA：${row.has_totp ? "已保存" : "缺少"}</div><div>OAuth：${row.has_oauth ? "已保存" : "未获取"}</div></td>
      <td>${quota(row)}</td>
      <td>${badge(row.status, statusLabels)}<div class="plus-detail">${esc(row.message || "")}</div></td>
      <td>${badge(row.heal_state, healLabels)}<div class="plus-detail">${esc(row.heal_message || "")}</div></td>
      <td>${row.sub2_account_id ? `已绑定 #${esc(row.sub2_account_id)}` : "未绑定"}</td>
      <td><button class="btn xs" type="button" data-plus-edit="${esc(row.id)}"${busy ? " disabled" : ""}>编辑材料 / 备注</button></td>
    </tr>`).join("") : `<tr><td colspan="8" class="empty-cell">${empty}</td></tr>`);
  }

  function schedule() {
    clearTimeout(state.timer);
    state.timer = null;
    if (visible() && !state.action) state.timer = setTimeout(refresh, 5000);
  }
  function refresh() {
    if (!visible() || state.action) return Promise.resolve();
    if (state.loading) return state.request;
    clearTimeout(state.timer);
    state.timer = null;
    state.loading = true;
    const version = state.version;
    render();
    state.request = (async () => {
      try {
        const result = await api("/api/plus/accounts");
        if (version !== state.version || !visible()) return;
        if (!Array.isArray(result.accounts) || !result.healer || typeof result.healer.active !== "boolean") {
          throw new Error("Plus 账号响应格式无效，请刷新重试");
        }
        state.accounts = result.accounts;
        state.healer = result.healer;
        state.loaded = true;
        state.loadError = "";
        const existing = new Set(state.accounts.map((row) => row.id));
        for (const id of state.selected) if (!existing.has(id)) state.selected.delete(id);
      } catch (error) {
        if (version === state.version && visible()) state.loadError = error.message;
      } finally {
        state.loading = false;
        state.request = null;
        render();
        if (version !== state.version && visible() && !state.action) void refresh();
        else schedule();
      }
    })();
    return state.request;
  }

  function closeDialog(id) {
    $(id).hidden = true;
    if (id === "plusImportModal") $("plusImportText").value = "";
    if (id === "plusEditModal") {
      state.editing = null;
      $("plusEditPassword").value = $("plusEditTotp").value = $("plusEditNote").value = "";
    }
    returnFocus?.focus();
    returnFocus = null;
  }
  function openDialog(id, focusId, trigger) {
    returnFocus = trigger;
    $(id).hidden = false;
    $(focusId).focus();
  }
  async function mutate(action, url, method, body, success, errorId = "plusError") {
    state.action = action;
    state.version++;
    state.error = state.notice = "";
    message(errorId, "");
    clearTimeout(state.timer);
    render();
    try {
      const result = await api(url, { method, body });
      if (result.healer) state.healer = result.healer;
      success(result);
    } catch (error) {
      state.error = `${error.status === 409 ? "状态冲突或任务忙：" : ""}${error.message}`;
      message(errorId, state.error);
      if (action === "edit" && error.status === 409) {
        state.editing = null;
        $("plusEditPassword").value = $("plusEditTotp").value = "";
      }
    } finally {
      state.action = "";
      render();
      void refresh();
    }
  }
  function guard(errorId = "plusError") {
    if (!locked()) return true;
    const value = "请等待刷新或当前任务结束后操作；运行中的共享任务可点击停止。";
    state.error = value;
    message(errorId, value);
    render();
    return false;
  }

  $("btnPlusRefresh").addEventListener("click", refresh);
  $("plusSearch").addEventListener("input", (event) => { state.search = event.target.value; render(); });
  $("plusStatusFilter").addEventListener("change", (event) => { state.status = event.target.value; render(); });
  $("plusHealFilter").addEventListener("change", (event) => { state.heal = event.target.value; render(); });
  $("btnPlusResetFilters").addEventListener("click", () => {
    state.search = state.status = state.heal = "";
    $("plusSearch").value = "";
    render();
  });
  $("plusSelectAll").addEventListener("change", (event) => {
    if (!visible() || !state.loaded || state.loadError) return;
    for (const row of rows()) {
      if (event.target.checked) state.selected.add(row.id); else state.selected.delete(row.id);
    }
    render();
  });
  $("btnPlusClearSelection").addEventListener("click", () => { state.selected.clear(); render(); });
  $("plusTbody").addEventListener("change", (event) => {
    const id = event.target.getAttribute("data-plus-id");
    if (!visible() || !rows().some((row) => row.id === id)) return;
    if (event.target.checked) state.selected.add(id); else state.selected.delete(id);
    render();
  });
  $("plusTbody").addEventListener("click", (event) => {
    const button = event.target.closest("[data-plus-edit]");
    if (!button || !guard()) return;
    const row = rows().find((item) => item.id === button.getAttribute("data-plus-edit"));
    if (!row) return;
    state.editing = { id: row.id, revision: row.revision };
    text("plusEditEmail", row.email);
    $("plusEditPassword").value = $("plusEditTotp").value = "";
    $("plusEditNote").value = row.note || "";
    message("plusEditError", "");
    openDialog("plusEditModal", "plusEditPassword", button);
    render();
  });
  $("btnPlusImport").addEventListener("click", (event) => {
    if (!guard()) return;
    message("plusImportError", "");
    openDialog("plusImportModal", "plusImportText", event.currentTarget);
  });
  $("plusImportForm").addEventListener("submit", (event) => {
    event.preventDefault();
    if (!guard("plusImportError")) return;
    const value = $("plusImportText").value;
    if (!value.trim()) return message("plusImportError", "请粘贴需要导入的账号材料。");
    return mutate("import", "/api/plus/accounts/import", "POST", { text: value }, (result) => {
      state.notice = `导入完成：新增 ${result.added} 个，更新 ${result.updated} 个。`
        + (result.invalid_lines.length ? `无效行：${result.invalid_lines.join("、")}，请修正这些行后重新导入。` : "");
      closeDialog("plusImportModal");
    }, "plusImportError");
  });
  $("plusEditForm").addEventListener("submit", (event) => {
    event.preventDefault();
    if (!guard("plusEditError") || !state.editing) return;
    const { id, revision } = state.editing;
    const body = { revision, note: $("plusEditNote").value };
    if ($("plusEditPassword").value) body.password = $("plusEditPassword").value;
    if ($("plusEditTotp").value.trim()) body.totp_secret = $("plusEditTotp").value;
    return mutate("edit", `/api/plus/accounts/${encodeURIComponent(id)}`, "PATCH", body, () => {
      state.notice = "材料与备注已保存。";
      closeDialog("plusEditModal");
    }, "plusEditError");
  });
  panel.querySelectorAll("[data-plus-mode]").forEach((button) => button.addEventListener("click", () => {
    if (!guard()) return;
    const ids = selectedIds();
    if (!ids.length) { state.error = "请勾选当前筛选可见的 Plus 账号；空选择不会执行全部账号。"; render(); return; }
    return mutate("run", "/api/plus/run", "POST", { mode: button.getAttribute("data-plus-mode"), account_ids: ids }, () => {
      state.notice = `已提交 ${ids.length} 个可见勾选账号的任务。`;
    });
  }));
  $("btnPlusDelete").addEventListener("click", async () => {
    if (state.confirming || !guard()) return;
    const ids = selectedIds();
    if (!ids.length) { state.error = "请先勾选当前可见的 Plus 账号。"; render(); return; }
    state.confirming = true;
    render();
    const confirmed = await uiConfirm(`仅从本地删除当前可见已选的 ${ids.length} 个 Plus 账号并清除本地凭证，停止这些账号的自愈。不会删除 Sub2 远端账号。`, "删除本地 Plus 账号", true);
    state.confirming = false;
    render();
    if (!confirmed || !guard()) return;
    const current = selectedIds();
    if (current.length !== ids.length || ids.some((id) => !current.includes(id))) {
      state.error = "筛选或勾选已变化，请重新确认删除。"; render(); return;
    }
    return mutate("delete", "/api/plus/accounts/delete", "POST", { account_ids: current }, (result) => {
      for (const id of current) state.selected.delete(id);
      state.notice = `已删除 ${result.deleted} 个本地账号并停止其自愈；远端账号未删除。`;
    });
  });
  $("btnPlusStop").addEventListener("click", () => {
    if (!visible() || state.healer.active !== true || state.healer.phase === "stopping" || state.action) return;
    return mutate("stop", "/api/sub2/healer/stop", "POST", {}, () => { state.notice = "已请求停止共享任务，等待后台安全退出。"; });
  });
  document.querySelectorAll("[data-plus-close]").forEach((button) => button.addEventListener("click", () => closeDialog(button.getAttribute("data-plus-close"))));
  for (const id of ["plusImportModal", "plusEditModal"]) {
    $(id).addEventListener("click", (event) => { if (event.target === $(id)) closeDialog(id); });
  }
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    for (const id of ["plusImportModal", "plusEditModal"]) if (!$(id).hidden) closeDialog(id);
  });
  document.addEventListener("visibilitychange", () => {
    state.version++;
    clearTimeout(state.timer);
    if (visible()) void refresh();
  });
  window.PlusPool = {
    setVisible(value) {
      if (state.visible === value) return;
      state.visible = value;
      state.version++;
      clearTimeout(state.timer);
      if (value) { render(); void refresh(); }
      else for (const id of ["plusImportModal", "plusEditModal"]) if (!$(id).hidden) closeDialog(id);
    },
  };
})();
