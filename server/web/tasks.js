(function () {
  "use strict";

  const byId = (id) => document.getElementById(id);
  const tokenInput = byId("member-token-input");
  const toggleTokenBtn = byId("btn-toggle-member-token");
  const loginBtn = byId("btn-tasks-login");
  const logoutBtn = byId("btn-tasks-logout");
  const refreshBtn = byId("btn-tasks-refresh");
  const autoRefreshCheck = byId("tasks-auto-refresh");
  const searchInput = byId("tasks-search");
  const filterSelect = byId("tasks-filter");
  const tbody = byId("tasks-tbody");
  const dialog = byId("task-detail-dialog");
  const detailBody = byId("detail-body");

  let memberToken = "";
  let tasks = [];
  let refreshTimer = null;

  const STATUS_META = {
    running: { label: "运行中", style: "badge-run" },
    succeeded: { label: "已成功", style: "badge-ok" },
    failed: { label: "失败", style: "badge-off" },
    circuit_broken: { label: "已熔断", style: "badge-off" },
    cannot_downscale: { label: "无法降参", style: "badge-warn" },
    restarting: { label: "重启中", style: "badge-run" },
    action_received: { label: "已处置", style: "badge-warn" },
    ignored: { label: "已忽略", style: "" },
  };

  const TYPE_LABELS = {
    train: "训练",
    download: "下载",
    preprocess: "清洗",
  };

  function setFeedback(id, message, level = "") {
    const el = byId(id);
    if (!el) return;
    el.className = message ? ("tasks-feedback status-box " + level) : "tasks-feedback";
    el.textContent = message;
  }

  function makeBadge(label, style) {
    const el = document.createElement("span");
    el.className = style ? ("badge " + style) : "badge";
    el.textContent = label;
    return el;
  }

  function formatDuration(sec) {
    if (typeof sec !== "number" || !Number.isFinite(sec) || sec < 0) return "-";
    const total = Math.round(sec);
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    if (h > 0) return h + "h " + m + "m";
    if (m > 0) return m + "m " + s + "s";
    return s + "s";
  }

  function formatTime(iso) {
    if (!iso) return "-";
    const dt = new Date(iso);
    if (Number.isNaN(dt.getTime())) return iso;
    return dt.toLocaleString("zh-CN", { hour12: false });
  }

  async function apiGet(path) {
    let resp;
    try {
      resp = await fetch(path, {
        method: "GET",
        headers: { Authorization: "Bearer " + memberToken },
      });
    } catch (_err) {
      throw new Error("无法连接网关，请检查网络连接后重试。");
    }
    if (resp.status === 401 || resp.status === 403) {
      throw new Error("API Token 无效或账号已停用，请核对后重新输入。");
    }
    if (!resp.ok) {
      throw new Error("请求失败（HTTP " + resp.status + "），请稍后重试。");
    }
    return resp.json();
  }

  function buildMetricCell(task) {
    const wrap = document.createElement("div");
    const chips = document.createElement("div");
    chips.className = "metric-chips";

    const source = task.status === "running" && task.live_progress
      ? task.live_progress
      : (task.experiment || {});
    const isLive = task.status === "running" && Boolean(task.live_progress);
    const preferred = source.best_metrics || source.final_metrics || {};
    const secondary = source.final_metrics || {};
    const entries = Object.entries(Object.keys(preferred).length ? preferred : secondary).slice(0, 4);

    if (entries.length) {
      for (const [k, v] of entries) {
        const chip = document.createElement("span");
        chip.className = isLive ? "metric-chip metric-chip-live" : "metric-chip";
        chip.textContent = k + "=" + v;
        chips.appendChild(chip);
      }
      wrap.appendChild(chips);
    } else if (task.diagnosis && task.diagnosis.error_type) {
      const p = document.createElement("div");
      p.className = "task-summary-text";
      p.textContent = "[" + task.diagnosis.error_type + "] " + (task.diagnosis.root_cause || "");
      wrap.appendChild(p);
    } else if (task.summary) {
      const p = document.createElement("div");
      p.className = "task-summary-text";
      p.textContent = task.summary;
      wrap.appendChild(p);
    } else {
      const p = document.createElement("span");
      p.className = "muted";
      p.textContent = task.status === "running" ? "等待指标上报…" : "无识别指标";
      wrap.appendChild(p);
    }
    return wrap;
  }

  function renderTasks() {
    const q = searchInput.value.trim().toLowerCase();
    const filter = filterSelect.value;
    const visible = tasks.filter((task) => {
      if (q) {
        const hay = ((task.task_name || "") + " " + (task.agent_name || "") + " " + (task.id || "")).toLowerCase();
        if (!hay.includes(q)) return false;
      }
      if (filter === "running") return task.status === "running";
      if (filter === "succeeded") return task.status === "succeeded";
      if (filter === "failed") return ["failed", "circuit_broken", "cannot_downscale"].includes(task.status);
      return true;
    });

    byId("tasks-list-summary").textContent = "共 " + tasks.length + " 条记录 · 当前显示 " + visible.length + " 条";
    byId("tasks-table-wrap").classList.toggle("hidden", visible.length === 0);
    byId("tasks-empty").classList.toggle("hidden", visible.length > 0);
    byId("tasks-empty-text").textContent = tasks.length
      ? "没有符合筛选条件的任务。"
      : "还没有任务记录。在训练机执行 devcompanion run -- <你的训练命令> 后，这里会自动出现。";

    tbody.replaceChildren();
    for (const task of visible) {
      const row = tbody.insertRow();

      const nameCell = row.insertCell();
      const box = document.createElement("div");
      box.className = "task-name-cell";
      const mainLine = document.createElement("span");
      mainLine.className = "task-name-main";
      mainLine.textContent = task.task_name || task.id.slice(0, 8);
      const subLine = document.createElement("span");
      subLine.className = "task-meta-sub";
      const typeLabel = TYPE_LABELS[task.task_type] || task.task_type || "训练";
      subLine.textContent = typeLabel + " · " + task.id.slice(0, 8) +
        (task.git_commit && task.git_commit !== "unknown" ? (" · " + task.git_commit.slice(0, 8)) : "");
      box.append(mainLine, subLine);
      nameCell.appendChild(box);

      const statusMeta = (task.status === "running" && task.heartbeat_stale)
        ? { label: "心跳失联", style: "badge-warn" }
        : (STATUS_META[task.status] || { label: task.status, style: "" });
      row.insertCell().appendChild(makeBadge(statusMeta.label, statusMeta.style));

      row.insertCell().appendChild(buildMetricCell(task));

      const hostCell = row.insertCell();
      const hostBox = document.createElement("div");
      hostBox.className = "task-name-cell";
      const hostName = document.createElement("span");
      hostName.textContent = (task.agent_name || "unknown") + " · " + formatDuration(task.duration_sec);
      const timeSub = document.createElement("span");
      timeSub.className = "task-meta-sub";
      timeSub.textContent = formatTime(task.started_at);
      hostBox.append(hostName, timeSub);
      hostCell.appendChild(hostBox);

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn btn-secondary btn-sm";
      btn.textContent = "详情";
      btn.addEventListener("click", () => openTaskDetail(task.id));
      row.insertCell().appendChild(btn);
    }
  }

  function scheduleAutoRefresh() {
    if (refreshTimer) {
      clearInterval(refreshTimer);
      refreshTimer = null;
    }
    if (!memberToken || !autoRefreshCheck.checked) return;
    const hasRunning = tasks.some((t) => t.status === "running");
    if (!hasRunning) return;
    refreshTimer = setInterval(() => {
      if (!document.hidden && memberToken) {
        loadTasks(true);
      }
    }, 15000);
  }

  async function loadTasks(silent = false) {
    if (!silent) {
      refreshBtn.disabled = true;
      setFeedback("tasks-list-status", "正在加载任务列表…");
    }
    try {
      const data = await apiGet("/api/v1/tasks?limit=50");
      tasks = Array.isArray(data.tasks) ? data.tasks : [];
      byId("tasks-username").textContent = data.username || "member";
      const feishuBadge = byId("tasks-feishu-badge");
      feishuBadge.className = data.feishu_bound ? "badge badge-ok" : "badge badge-warn";
      feishuBadge.textContent = data.feishu_bound ? "飞书已绑定" : "飞书未绑定";
      byId("kpi-total").textContent = String(data.counts?.total ?? tasks.length);
      byId("kpi-running").textContent = String(data.counts?.running ?? 0);
      byId("kpi-succeeded").textContent = String(data.counts?.succeeded ?? 0);
      byId("kpi-failed").textContent = String(data.counts?.failed ?? 0);
      byId("tasks-updated-at").textContent = "最近刷新：" + new Date().toLocaleTimeString("zh-CN", { hour12: false }) +
        " · 也可在飞书私聊发送 status 查进度";
      renderTasks();
      scheduleAutoRefresh();
      if (!silent) setFeedback("tasks-list-status", "");
      return true;
    } catch (err) {
      if (!silent) setFeedback("tasks-list-status", err.message, "err");
      throw err;
    } finally {
      refreshBtn.disabled = false;
    }
  }

  function addDetailSection(title, contentEl) {
    const sec = document.createElement("div");
    sec.className = "detail-section";
    const h3 = document.createElement("h3");
    h3.textContent = title;
    sec.append(h3, contentEl);
    detailBody.appendChild(sec);
  }

  function renderMetricsBlock(title, obj) {
    if (!obj || !Object.keys(obj).length) return;
    const chips = document.createElement("div");
    chips.className = "metric-chips";
    for (const [k, v] of Object.entries(obj)) {
      const chip = document.createElement("span");
      chip.className = "metric-chip";
      chip.textContent = k + "=" + v;
      chips.appendChild(chip);
    }
    addDetailSection(title, chips);
  }

  async function openTaskDetail(taskId) {
    byId("detail-title").textContent = "加载中…";
    byId("detail-subtitle").textContent = taskId;
    detailBody.replaceChildren();
    dialog.showModal();
    try {
      const detail = await apiGet("/api/v1/tasks/" + encodeURIComponent(taskId));
      byId("detail-title").textContent = detail.task_name || detail.id;
      byId("detail-subtitle").textContent = "ID: " + detail.id + " · Git: " + (detail.git_commit || "unknown");

      const kv = document.createElement("div");
      kv.className = "detail-kv";
      const meta = STATUS_META[detail.status] || { label: detail.status };
      const fields = [
        ["当前状态", meta.label],
        ["执行机器", detail.agent_name + (detail.hostname ? " (" + detail.hostname + ")" : "")],
        ["运行耗时", formatDuration(detail.duration_sec)],
        ["重试次数", String(detail.retry_count ?? 0)],
        ["退出码", detail.exit_code === null || detail.exit_code === undefined ? "-" : String(detail.exit_code)],
        ["开始时间", formatTime(detail.started_at)],
      ];
      for (const [k, v] of fields) {
        const item = document.createElement("div");
        const label = document.createElement("span");
        label.textContent = k;
        const val = document.createElement("strong");
        val.textContent = v;
        item.append(label, val);
        kv.appendChild(item);
      }
      detailBody.appendChild(kv);

      if (detail.args) {
        const pre = document.createElement("pre");
        pre.className = "code-box";
        pre.textContent = detail.args;
        addDetailSection("脱敏启动参数", pre);
      }

      if (detail.live_progress) {
        renderMetricsBlock("实时上报指标（运行中）", detail.live_progress.final_metrics);
        renderMetricsBlock("当前最佳指标（运行中）", detail.live_progress.best_metrics);
      }
      if (detail.experiment) {
        renderMetricsBlock("关键超参", detail.experiment.hyperparameters);
        renderMetricsBlock("最佳指标", detail.experiment.best_metrics);
        renderMetricsBlock("最终指标", detail.experiment.final_metrics);
      }

      if (detail.diagnosis) {
        const box = document.createElement("div");
        box.className = "status-box warn";
        const p1 = document.createElement("p");
        p1.textContent = "异常类型：" + (detail.diagnosis.error_type || "UNKNOWN") +
          "（来源：" + (detail.diagnosis.source === "llm" ? "LLM" : "规则引擎") + "）";
        const p2 = document.createElement("p");
        p2.textContent = "根因分析：" + (detail.diagnosis.root_cause || "");
        const p3 = document.createElement("p");
        p3.textContent = "修复建议：" + (detail.diagnosis.suggestion || "");
        box.append(p1, p2, p3);
        addDetailSection("故障诊断", box);
      }

      if (detail.tail_logs) {
        const logPre = document.createElement("pre");
        logPre.className = "detail-log";
        logPre.textContent = detail.tail_logs;
        addDetailSection("脱敏日志尾部", logPre);
      }
    } catch (err) {
      const box = document.createElement("div");
      box.className = "status-box err";
      box.textContent = err.message;
      detailBody.appendChild(box);
    }
  }

  toggleTokenBtn.addEventListener("click", () => {
    const showing = tokenInput.type === "text";
    tokenInput.type = showing ? "password" : "text";
    toggleTokenBtn.textContent = showing ? "显示 Token" : "隐藏 Token";
  });

  byId("tasks-login-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const candidate = tokenInput.value.trim();
    if (!candidate) {
      setFeedback("tasks-login-status", "请粘贴你的个人 API Token。", "warn");
      return;
    }
    loginBtn.disabled = true;
    memberToken = candidate;
    setFeedback("tasks-login-status", "正在验证身份并加载任务…");
    try {
      await loadTasks(false);
      tokenInput.value = "";
      setFeedback("tasks-login-status", "");
      byId("tasks-login-card").classList.add("hidden");
      byId("tasks-dashboard").classList.remove("hidden");
      logoutBtn.classList.remove("hidden");
      byId("tasks-list-title").focus();
    } catch (err) {
      memberToken = "";
      setFeedback("tasks-login-status", err.message, "err");
      tokenInput.focus();
    } finally {
      loginBtn.disabled = false;
    }
  });

  logoutBtn.addEventListener("click", () => {
    memberToken = "";
    tasks = [];
    if (refreshTimer) {
      clearInterval(refreshTimer);
      refreshTimer = null;
    }
    tbody.replaceChildren();
    byId("tasks-dashboard").classList.add("hidden");
    logoutBtn.classList.add("hidden");
    byId("tasks-login-card").classList.remove("hidden");
    setFeedback("tasks-login-status", "已退出任务看板。", "ok");
    tokenInput.focus();
  });

  refreshBtn.addEventListener("click", () => {
    if (memberToken) loadTasks(false).catch(() => {});
  });
  autoRefreshCheck.addEventListener("change", scheduleAutoRefresh);
  searchInput.addEventListener("input", renderTasks);
  filterSelect.addEventListener("change", renderTasks);
  byId("btn-close-detail").addEventListener("click", () => dialog.close());
})();
