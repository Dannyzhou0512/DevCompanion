(function () {
  "use strict";

  let adminToken = "";
  let modalToken = "";
  let modalUsername = "";
  let modalGatewayUrl = "";
  let toastTimer = null;

  const loginCard = document.getElementById("login-card");
  const adminPanel = document.getElementById("admin-panel");
  const adminTokenInput = document.getElementById("admin-token-input");
  const loginStatusEl = document.getElementById("login-status");
  const publicGatewayInput = document.getElementById("public-gateway-url");
  const newUsernameInput = document.getElementById("new-username");
  const createStatusEl = document.getElementById("create-status");
  const listStatusEl = document.getElementById("list-status");
  const usersTbody = document.getElementById("users-tbody");
  const modalBackdrop = document.getElementById("token-modal-backdrop");
  const modalTitleEl = document.getElementById("modal-title");
  const modalUserMetaEl = document.getElementById("modal-user-meta");
  const modalTokenEl = document.getElementById("modal-token-value");
  const toastEl = document.getElementById("toast");

  function showToast(message) {
    toastEl.textContent = message;
    toastEl.classList.remove("hidden");
    if (toastTimer) {
      clearTimeout(toastTimer);
    }
    toastTimer = setTimeout(function () {
      toastEl.classList.add("hidden");
    }, 2200);
  }

  function setStatus(el, level, text) {
    if (!text) {
      el.className = "status-box hidden";
      el.textContent = "";
      return;
    }
    el.className = "status-box " + level;
    el.textContent = text;
  }

  async function copyText(text) {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        showToast("已复制到剪贴板");
        return;
      }
    } catch (_err) {
      // Fallback below
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try {
      document.execCommand("copy");
      showToast("已复制到剪贴板");
    } catch (_err) {
      showToast("复制失败，请手动选中复制");
    } finally {
      document.body.removeChild(ta);
    }
  }

  async function adminFetch(path, options) {
    const opts = options || {};
    const headers = Object.assign({}, opts.headers || {}, {
      "X-Admin-Token": adminToken,
    });
    return fetch(path, Object.assign({}, opts, { headers: headers }));
  }

  async function parseDetail(resp) {
    try {
      const data = await resp.json();
      if (data && data.detail) {
        return String(data.detail);
      }
    } catch (_err) {
      // ignore
    }
    return "HTTP " + resp.status;
  }

  function openTokenModal(title, username, token, serverUrl) {
    modalUsername = username;
    modalToken = token;
    modalGatewayUrl = (serverUrl || publicGatewayInput.value || "").trim().replace(/\/+$/, "");
    modalTitleEl.textContent = title;
    modalUserMetaEl.textContent = "目标账号：" + username;
    modalTokenEl.textContent = token;
    modalBackdrop.classList.remove("hidden");
  }

  function closeTokenModal() {
    modalToken = "";
    modalUsername = "";
    modalTokenEl.textContent = "";
    modalBackdrop.classList.add("hidden");
  }

  function buildCustomerGuide() {
    const gw = modalGatewayUrl || "<请填入对外网关地址>";
    const setupUrl = modalGatewayUrl ? gw + "/setup" : "<网关地址>/setup";
    return [
      "你好，已为你开通 DevCompanion 实验监控账号（用户名：" + modalUsername + "）。",
      "",
      "网关地址：" + gw,
      "自助接入向导：" + setupUrl,
      "一次性 API Token：" + modalToken,
      "",
      "快速接入 3 步：",
      "1. 在训练机安装或升级客户端：pip install -U devcompanion-client",
      "2. 在飞书私聊团队机器人发送：bind " + modalToken,
      "3. 打开上方接入向导 " + setupUrl + " 验证连接、发测试卡片，并复制登录或运行命令。",
      "",
      "提示：请妥善保管 API Token，勿提交到 Git 仓库。",
    ].join("\n");
  }

  function makeBadge(text, cls) {
    const span = document.createElement("span");
    span.className = "badge " + cls;
    span.textContent = text;
    return span;
  }

  function renderUsers(users) {
    usersTbody.textContent = "";
    if (!users || users.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 4;
      td.className = "muted";
      td.textContent = "暂无成员账号，请在上方创建第一个成员。";
      tr.appendChild(td);
      usersTbody.appendChild(tr);
      return;
    }

    users.forEach(function (user) {
      const tr = document.createElement("tr");

      const tdName = document.createElement("td");
      tdName.className = "mono";
      tdName.textContent = String(user.username || "");
      tr.appendChild(tdName);

      const tdActive = document.createElement("td");
      tdActive.appendChild(
        makeBadge(user.is_active ? "启用" : "已停用", user.is_active ? "badge-ok" : "badge-off")
      );
      tr.appendChild(tdActive);

      const tdFeishu = document.createElement("td");
      tdFeishu.appendChild(
        makeBadge(user.feishu_bound ? "已绑定" : "未绑定", user.feishu_bound ? "badge-ok" : "badge-warn")
      );
      tr.appendChild(tdFeishu);

      const tdOps = document.createElement("td");
      const opsWrap = document.createElement("div");
      opsWrap.className = "actions";

      const rotateBtn = document.createElement("button");
      rotateBtn.type = "button";
      rotateBtn.className = "btn btn-secondary btn-sm";
      rotateBtn.textContent = "轮换 Token";
      rotateBtn.addEventListener("click", function () {
        handleRotate(user.username);
      });
      opsWrap.appendChild(rotateBtn);

      const toggleBtn = document.createElement("button");
      toggleBtn.type = "button";
      toggleBtn.className = "btn btn-secondary btn-sm";
      toggleBtn.textContent = user.is_active ? "停用" : "启用";
      toggleBtn.addEventListener("click", function () {
        handleToggleActive(user.username, !user.is_active);
      });
      opsWrap.appendChild(toggleBtn);

      tdOps.appendChild(opsWrap);
      tr.appendChild(tdOps);
      usersTbody.appendChild(tr);
    });
  }

  async function loadUsers() {
    setStatus(listStatusEl, "", "");
    try {
      const resp = await adminFetch("/api/v1/admin/users", { method: "GET" });
      if (!resp.ok) {
        const detail = await parseDetail(resp);
        setStatus(listStatusEl, "err", "加载成员列表失败：" + detail);
        if (resp.status === 401 || resp.status === 403 || resp.status === 503) {
          return false;
        }
        return false;
      }
      const data = await resp.json();
      renderUsers(data.users || []);
      return true;
    } catch (_err) {
      setStatus(listStatusEl, "err", "无法连接网关，请检查服务是否正常运行。");
      return false;
    }
  }

  async function handleRotate(username) {
    const confirmed = window.confirm(
      "确认轮换账号「" + username + "」的 API Token 吗？轮换后旧 Token 将立即失效。"
    );
    if (!confirmed) {
      return;
    }
    try {
      const resp = await adminFetch(
        "/api/v1/admin/users/" + encodeURIComponent(username) + "/rotate",
        { method: "POST" }
      );
      if (!resp.ok) {
        setStatus(listStatusEl, "err", "轮换失败：" + (await parseDetail(resp)));
        return;
      }
      const data = await resp.json();
      openTokenModal("Token 已轮换（旧 Token 已失效）", username, data.api_token, "");
      await loadUsers();
    } catch (_err) {
      setStatus(listStatusEl, "err", "轮换请求失败，请检查网络连接。");
    }
  }

  async function handleToggleActive(username, targetActive) {
    const actionLabel = targetActive ? "启用" : "停用";
    const confirmed = window.confirm("确认" + actionLabel + "账号「" + username + "」吗？");
    if (!confirmed) {
      return;
    }
    const endpoint = targetActive ? "enable" : "disable";
    try {
      const resp = await adminFetch(
        "/api/v1/admin/users/" + encodeURIComponent(username) + "/" + endpoint,
        { method: "POST" }
      );
      if (!resp.ok) {
        setStatus(listStatusEl, "err", actionLabel + "失败：" + (await parseDetail(resp)));
        return;
      }
      showToast("账号 " + username + " 已" + actionLabel);
      await loadUsers();
    } catch (_err) {
      setStatus(listStatusEl, "err", actionLabel + "请求失败，请检查网络连接。");
    }
  }

  // Login
  const loginBtn = document.getElementById("btn-admin-login");
  async function doLogin() {
    const candidate = (adminTokenInput.value || "").trim();
    if (!candidate) {
      setStatus(loginStatusEl, "warn", "请输入服务端 .env 中配置的 DC_ADMIN_TOKEN。");
      return;
    }
    loginBtn.disabled = true;
    setStatus(loginStatusEl, "", "正在验证管理员凭据...");
    adminToken = candidate;
    try {
      const resp = await adminFetch("/api/v1/admin/users", { method: "GET" });
      if (!resp.ok) {
        const detail = await parseDetail(resp);
        adminToken = "";
        setStatus(loginStatusEl, "err", detail);
        return;
      }
      const data = await resp.json();
      adminTokenInput.value = "";
      setStatus(loginStatusEl, "", "");
      loginCard.classList.add("hidden");
      adminPanel.classList.remove("hidden");
      renderUsers(data.users || []);
    } catch (_err) {
      adminToken = "";
      setStatus(loginStatusEl, "err", "无法连接网关，请确认服务已启动。");
    } finally {
      loginBtn.disabled = false;
    }
  }

  loginBtn.addEventListener("click", doLogin);
  adminTokenInput.addEventListener("keydown", function (evt) {
    if (evt.key === "Enter") {
      doLogin();
    }
  });

  // Logout
  document.getElementById("btn-admin-logout").addEventListener("click", function () {
    adminToken = "";
    closeTokenModal();
    usersTbody.textContent = "";
    setStatus(createStatusEl, "", "");
    setStatus(listStatusEl, "", "");
    adminPanel.classList.add("hidden");
    loginCard.classList.remove("hidden");
    showToast("已退出管理控制台");
  });

  // Refresh
  document.getElementById("btn-refresh").addEventListener("click", function () {
    loadUsers();
  });

  // Create user
  const createBtn = document.getElementById("btn-create-user");
  createBtn.addEventListener("click", async function () {
    const username = (newUsernameInput.value || "").trim();
    const serverUrl = (publicGatewayInput.value || "").trim();
    if (!username) {
      setStatus(createStatusEl, "warn", "请输入新成员用户名。");
      return;
    }
    createBtn.disabled = true;
    setStatus(createStatusEl, "", "");
    try {
      const resp = await adminFetch("/api/v1/admin/users", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username: username, server_url: serverUrl }),
      });
      if (!resp.ok) {
        setStatus(createStatusEl, "err", "创建失败：" + (await parseDetail(resp)));
        return;
      }
      const data = await resp.json();
      newUsernameInput.value = "";
      openTokenModal(
        "成员已创建 · 一次性 API Token",
        data.user.username,
        data.api_token,
        data.server_url || serverUrl
      );
      await loadUsers();
    } catch (_err) {
      setStatus(createStatusEl, "err", "创建请求失败，请检查网络连接。");
    } finally {
      createBtn.disabled = false;
    }
  });

  // Modal actions
  document.getElementById("btn-copy-token").addEventListener("click", function () {
    copyText(modalToken);
  });
  document.getElementById("btn-copy-guide").addEventListener("click", function () {
    copyText(buildCustomerGuide());
  });
  document.getElementById("btn-close-modal").addEventListener("click", closeTokenModal);
})();
