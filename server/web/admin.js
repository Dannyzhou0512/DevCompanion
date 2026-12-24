(function () {
  "use strict";

  const byId = (id) => document.getElementById(id);
  const usersPath = "/api/v1/admin/users";
  const gatewayStorageKey = "devcompanion.admin.gateway";
  const adminTokenInput = byId("admin-token-input");
  const loginButton = byId("btn-admin-login");
  const logoutButton = byId("btn-admin-logout");
  const createButton = byId("btn-create-user");
  const refreshButton = byId("btn-refresh");
  const gatewayInput = byId("public-gateway-url");
  const usernameInput = byId("new-username");
  const searchInput = byId("member-search");
  const filterInput = byId("member-filter");
  const usersTbody = byId("users-tbody");
  const dialog = byId("token-modal");
  const dialogGatewayInput = byId("modal-gateway-url");
  const tokenField = byId("modal-token-value");
  const manualCopy = byId("manual-copy");
  const manualCopyText = byId("manual-copy-text");
  let adminToken = "";
  let users = [];
  let busy = false;
  let issuedUser = "";
  let credentialCopied = false;
  let returnFocus = null;

  function setStatus(id, message, level = "") {
    const element = byId(id);
    element.className = message ? ("admin-feedback status-box " + level) : "admin-feedback";
    element.textContent = message;
  }

  function normalizeGateway(value) {
    if (!value.trim()) return "";
    const url = new URL(value.trim());
    if (!["https:", "http:"].includes(url.protocol) || url.username || url.password ||
        url.pathname !== "/" || url.search || url.hash) {
      throw new Error("请输入完整网关地址，例如 https://你的网关域名，地址末尾无需加 /setup。");
    }
    return url.origin;
  }

  function gatewayValue(input) {
    try {
      return normalizeGateway(input.value);
    } catch (_error) {
      throw new Error("请输入完整网关地址，例如 https://你的网关域名，地址末尾无需加 /setup。");
    }
  }

  function saveGateway(value) {
    gatewayInput.value = value;
    try {
      if (value) localStorage.setItem(gatewayStorageKey, value);
      else localStorage.removeItem(gatewayStorageKey);
    } catch (_error) {
      // The gateway remains available on this page when storage is blocked.
    }
  }

  try {
    gatewayInput.value = normalizeGateway(
      localStorage.getItem(gatewayStorageKey) || sessionStorage.getItem(gatewayStorageKey) || ""
    );
  } catch (_error) {
    // Start with an empty gateway field if saved settings are unavailable.
  }

  async function adminRequest(path, options) {
    let response;
    try {
      response = await fetch(path, {
        ...options,
        headers: { ...options?.headers, "X-Admin-Token": adminToken },
      });
    } catch (_error) {
      const message = options?.method === "POST"
        ? "连接中断。请先刷新列表确认操作结果，再决定是否重试。"
        : "无法连接网关，请检查网关是否正在运行，然后重试。";
      throw new Error(message);
    }
    if (response.ok) return response.json();
    const messages = {
      401: "管理员 Token 无效，请核对后重新登录。",
      403: "当前入口无法访问管理接口。请在网关主机用 localhost 打开管理员控制台。",
      409: "该用户名已存在。可在成员列表搜索并管理该账号。",
      503: "管理功能尚未启用。请在网关服务配置 DC_ADMIN_TOKEN 后重启网关。",
    };
    const data = await response.json().catch(() => null);
    throw new Error(messages[response.status] ||
      (typeof data?.detail === "string" ? data.detail : "网关返回 HTTP " + response.status + "，请稍后重试。"));
  }

  function badge(label, style) {
    const element = document.createElement("span");
    element.className = "badge " + style;
    element.textContent = label;
    return element;
  }

  function memberAction(user, action, label) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "btn btn-secondary";
    button.dataset.member = user.username;
    button.dataset.action = action;
    button.textContent = label;
    button.setAttribute("aria-label", label + "（" + user.username + "）");
    button.disabled = busy;
    button.addEventListener("click", () => changeUser(user, action, label));
    return button;
  }

  function renderUsers() {
    const query = searchInput.value.trim().toLowerCase();
    const pending = (user) => user.is_active && !user.feishu_bound;
    const visibleUsers = users.filter((user) => {
      if (!user.username.toLowerCase().includes(query)) return false;
      if (filterInput.value === "unbound") return pending(user);
      if (filterInput.value === "disabled") return !user.is_active;
      return true;
    });

    byId("members-summary").textContent = "共 " + users.length + " 位 · 待绑定飞书 " +
      users.filter(pending).length + " 位 · 当前显示 " + visibleUsers.length + " 位";
    byId("members-table").classList.toggle("hidden", visibleUsers.length === 0);
    byId("members-empty").classList.toggle("hidden", visibleUsers.length > 0);
    byId("members-empty-text").textContent = users.length
      ? "没有符合条件的成员。"
      : "还没有成员。可在上方添加第一位成员。";
    byId("btn-clear-filters").classList.toggle("hidden", !query && filterInput.value === "all");
    usersTbody.replaceChildren();

    for (const user of visibleUsers) {
      const row = usersTbody.insertRow();
      const name = row.insertCell();
      name.className = "mono";
      name.textContent = user.username;
      row.insertCell().append(badge(user.is_active ? "已启用" : "已停用", user.is_active ? "badge-ok" : "badge-off"));
      row.insertCell().append(badge(user.feishu_bound ? "已绑定" : "未绑定", user.feishu_bound ? "badge-ok" : "badge-warn"));
      const actions = document.createElement("div");
      actions.className = "admin-user-actions";
      actions.append(
        memberAction(user, "rotate", "更换 Token"),
        memberAction(user, user.is_active ? "disable" : "enable", user.is_active ? "停用" : "启用"),
      );
      if (user.feishu_bound) {
        actions.append(memberAction(user, "unbind", "解绑飞书"));
      }
      row.insertCell().append(actions);
    }
  }

  function setBusy(value) {
    busy = value;
    for (const button of [createButton, refreshButton, logoutButton, ...usersTbody.querySelectorAll("button")]) {
      button.disabled = value;
    }
  }

  function updateMember(user) {
    const index = users.findIndex((member) => member.username === user.username);
    if (index === -1) users = [...users, user];
    else users[index] = user;
    renderUsers();
  }

  function openCredential(title, data, gateway, focusAfterClose) {
    issuedUser = data.user.username;
    credentialCopied = false;
    returnFocus = focusAfterClose;
    tokenField.value = data.api_token;
    dialogGatewayInput.value = gateway;
    byId("modal-title").textContent = title;
    byId("modal-user-meta").textContent = "成员账号 " + issuedUser;
    dialog.showModal();
  }

  function closeCredential(event) {
    event.preventDefault();
    if (!credentialCopied && !window.confirm("关闭后无法再次查看此 Token。确认关闭吗？")) return;
    tokenField.value = "";
    dialogGatewayInput.value = "";
    manualCopyText.value = "";
    manualCopy.classList.add("hidden");
    setStatus("modal-status", "");
    issuedUser = "";
    dialog.close();
    returnFocus?.focus();
    returnFocus = null;
  }

  function customerGuide(gateway) {
    return [
      "你的 DevCompanion 账号已开通，用户名为 " + issuedUser + "。",
      "",
      "接入向导 " + gateway + "/setup",
      "网关地址 " + gateway,
      "成员 API Token " + tokenField.value,
      "",
      "1. 在训练机打开接入向导，按页面提示安装客户端并验证身份。",
      "2. 在飞书私聊团队机器人，发送 bind 后加一个空格和你的 Token，完成绑定。",
      "3. 回到接入向导发送测试通知，确认收到后按向导生成运行命令。",
      "",
      "请妥善保管 Token，避免发到群聊或提交到 Git。",
    ].join("\n");
  }

  async function copyCredential(text, fallback, button) {
    const issuedToken = tokenField.value;
    const stillOpen = () => dialog.open && tokenField.value === issuedToken;
    button.disabled = true;
    try {
      try {
        if (!navigator.clipboard || !window.isSecureContext) throw new Error();
        await navigator.clipboard.writeText(text);
      } catch (_error) {
        if (!stillOpen()) return;
        if (fallback === manualCopyText) {
          manualCopy.classList.remove("hidden");
          fallback.value = text;
        }
        fallback.focus();
        fallback.select();
        if (!document.execCommand?.("copy")) throw new Error();
      }
      if (!stillOpen()) return;
      credentialCopied = true;
      setStatus("modal-status", "已复制。请通过私聊发给对应成员。", "ok");
    } catch (_error) {
      if (stillOpen()) setStatus("modal-status", "自动复制未成功，内容已选中，请按 Ctrl+C 或使用系统的复制操作。", "warn");
    } finally {
      button.disabled = false;
    }
  }

  function renderSystemStatus(status) {
    const bar = byId("system-status-bar");
    const items = byId("system-status-items");
    if (!bar || !items || !status) return;
    items.replaceChildren();
    const entries = [
      ["PostgreSQL", status.postgres === "ok" ? "正常" : "异常", status.postgres === "ok" ? "badge-ok" : "badge-off"],
      ["Redis", status.redis === "ok" ? "正常" : "异常", status.redis === "ok" ? "badge-ok" : "badge-off"],
      ["归档待发", String(status.outbox_pending ?? 0) + " 条", (status.outbox_pending || 0) > 0 ? "badge-warn" : "badge-ok"],
      ["归档失败", String(status.outbox_failed ?? 0) + " 条", (status.outbox_failed || 0) > 0 ? "badge-off" : "badge-ok"],
    ];
    for (const [label, value, style] of entries) {
      const wrap = document.createElement("span");
      wrap.className = "admin-sysbar-item";
      const text = document.createElement("span");
      text.textContent = label + " ";
      wrap.append(text, badge(value, style));
      items.append(wrap);
    }
    if (!gatewayInput.value && status.public_url) {
      try {
        saveGateway(normalizeGateway(status.public_url));
      } catch (_err) {
        // Ignore invalid default URL
      }
    }
    bar.classList.remove("hidden");
  }

  async function refreshSystemStatus() {
    try {
      const status = await adminRequest("/api/v1/admin/status");
      renderSystemStatus(status);
    } catch (_error) {
      // System status strip is best-effort.
    }
  }

  byId("login-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (loginButton.disabled) return;
    const candidate = adminTokenInput.value.trim();
    if (!/^[\x21-\x7e]+$/.test(candidate)) {
      setStatus("login-status", "请粘贴管理员 Token，确认其中没有空格或中文字符。", "warn");
      return;
    }
    loginButton.disabled = true;
    adminToken = candidate;
    setStatus("login-status", "正在验证管理员身份…");
    try {
      users = (await adminRequest(usersPath)).users;
      renderUsers();
      adminTokenInput.value = "";
      setStatus("login-status", "");
      byId("login-card").classList.add("hidden");
      byId("admin-panel").classList.remove("hidden");
      logoutButton.classList.remove("hidden");
      refreshSystemStatus();
      byId("create-title").focus();
    } catch (error) {
      adminToken = "";
      setStatus("login-status", error.message, "err");
      adminTokenInput.focus();
    } finally {
      loginButton.disabled = false;
    }
  });

  logoutButton.addEventListener("click", () => {
    adminToken = "";
    users = [];
    usernameInput.value = "";
    searchInput.value = "";
    filterInput.value = "all";
    renderUsers();
    setStatus("create-status", "");
    setStatus("list-status", "");
    byId("system-status-bar")?.classList.add("hidden");
    byId("admin-panel").classList.add("hidden");
    logoutButton.classList.add("hidden");
    byId("login-card").classList.remove("hidden");
    setStatus("login-status", "已退出控制台。", "ok");
    adminTokenInput.focus();
  });

  gatewayInput.addEventListener("change", () => {
    try {
      saveGateway(gatewayValue(gatewayInput));
    } catch (_error) {
      // The form shows the validation message on submit.
    }
  });

  byId("create-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (busy) return;
    const username = usernameInput.value.trim();
    if (!/^[A-Za-z0-9._-]{1,64}$/.test(username)) {
      setStatus("create-status", "请按输入框下方的规则填写用户名。", "warn");
      usernameInput.focus();
      return;
    }
    let gateway;
    try {
      gateway = gatewayValue(gatewayInput);
    } catch (error) {
      setStatus("create-status", error.message, "warn");
      gatewayInput.focus();
      return;
    }
    setBusy(true);
    setStatus("create-status", "正在创建成员…");
    try {
      const data = await adminRequest(usersPath, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username, server_url: gateway }),
      });
      updateMember(data.user);
      usernameInput.value = "";
      setStatus("create-status", "已创建成员 " + data.user.username + "。", "ok");
      openCredential("成员已创建", data, gateway, usernameInput);
    } catch (error) {
      setStatus("create-status", error.message, "err");
    } finally {
      setBusy(false);
    }
  });

  async function changeUser(user, action, label) {
    if (busy) return;
    const confirmText = {
      rotate: "更换后旧 Token 立即失效，请将新 Token 发给成员更新训练机配置。",
      disable: "停用后此账号无法继续通过网关鉴权。",
      enable: "启用后此账号可以恢复接入。",
      unbind: "解绑后该账号将不再收到飞书告警，成员可使用新飞书号重新发送 bind 绑定。",
    };
    if (!window.confirm("确认对成员「" + user.username + "」执行" + label + "吗？" + confirmText[action])) return;

    setBusy(true);
    setStatus("list-status", "正在更新成员 " + user.username + "…");
    try {
      const data = await adminRequest(usersPath + "/" + encodeURIComponent(user.username) + "/" + action, { method: "POST" });
      updateMember(data.user);
      const nextButton = Array.from(usersTbody.querySelectorAll("button")).find((button) =>
        button.dataset.member === user.username &&
        button.dataset.action === (action === "disable" ? "enable" : action === "enable" ? "disable" : action));
      setStatus("list-status", "成员 " + user.username + " 已" + label + "。", "ok");
      setBusy(false);
      const focusTarget = nextButton || byId("members-title");
      focusTarget.focus();
      if (action === "rotate") {
        let gateway = "";
        try {
          gateway = gatewayValue(gatewayInput);
        } catch (_error) {
          // The administrator can correct the address in the dialog.
        }
        openCredential("Token 已更换", data, gateway, focusTarget);
      }
    } catch (error) {
      setStatus("list-status", error.message, "err");
    } finally {
      setBusy(false);
    }
  }

  refreshButton.addEventListener("click", async () => {
    if (busy) return;
    setBusy(true);
    setStatus("list-status", "正在刷新成员列表…");
    try {
      users = (await adminRequest(usersPath)).users;
      renderUsers();
      refreshSystemStatus();
      setStatus("list-status", "成员列表已刷新。", "ok");
    } catch (error) {
      setStatus("list-status", error.message, "err");
    } finally {
      setBusy(false);
      refreshButton.focus();
    }
  });

  searchInput.addEventListener("input", renderUsers);
  filterInput.addEventListener("change", renderUsers);
  byId("btn-clear-filters").addEventListener("click", () => {
    searchInput.value = "";
    filterInput.value = "all";
    renderUsers();
    searchInput.focus();
  });

  dialogGatewayInput.addEventListener("input", () => {
    manualCopy.classList.add("hidden");
    manualCopyText.value = "";
    setStatus("modal-status", "");
  });
  byId("btn-copy-guide").addEventListener("click", (event) => {
    try {
      const gateway = gatewayValue(dialogGatewayInput);
      if (!gateway) throw new Error("请先填写成员电脑能访问的网关地址。也可以先单独复制 Token。");
      saveGateway(gateway);
      copyCredential(customerGuide(gateway), manualCopyText, event.currentTarget);
    } catch (error) {
      setStatus("modal-status", error.message, "warn");
      dialogGatewayInput.focus();
    }
  });
  byId("btn-copy-token").addEventListener("click", (event) => {
    copyCredential(tokenField.value, tokenField, event.currentTarget);
  });
  byId("btn-close-modal").addEventListener("click", closeCredential);
  dialog.addEventListener("cancel", closeCredential);
})();
