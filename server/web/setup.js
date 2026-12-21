(function () {
  "use strict";

  const INSTALL_SNIPPETS = {
    win: {
      cmd: "python -m pip install -U devcompanion-client",
      note: "在 Windows PowerShell 中，请切换到运行训练脚本的同一 Python / Conda 环境执行。",
    },
    linux: {
      cmd: "python3 -m pip install -U devcompanion-client",
      note: "在 Linux 训练机中，请激活对应的 Conda / venv 环境后执行。",
    },
    mac: {
      cmd: "python3 -m pip install -U devcompanion-client",
      note: "在 macOS 终端中，请激活对应的虚拟环境后执行（如使用别名注意不要与 /usr/bin/dc 混淆）。",
    },
  };

  const serverUrlInput = document.getElementById("server-url");
  const apiTokenInput = document.getElementById("api-token");
  const runCmdInput = document.getElementById("run-cmd-input");
  const agentNameInput = document.getElementById("agent-name-input");
  const installCmdEl = document.getElementById("install-cmd");
  const installNoteEl = document.getElementById("install-note");
  const cmdLoginEl = document.getElementById("cmd-login");
  const cmdRunEl = document.getElementById("cmd-run");
  const verifyStatusEl = document.getElementById("verify-status");
  const testCardStatusEl = document.getElementById("test-card-status");
  const envStatusEl = document.getElementById("env-status");
  const toastEl = document.getElementById("toast");

  let toastTimer = null;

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

  function cleanUrl() {
    const raw = (serverUrlInput.value || "").trim().replace(/\/+$/, "");
    return raw || window.location.origin.replace(/\/+$/, "");
  }

  function cleanToken() {
    return (apiTokenInput.value || "").trim();
  }

  function refreshCommands() {
    const url = cleanUrl();
    const runCmd = (runCmdInput.value || "").trim() || "python train.py";
    cmdLoginEl.textContent = "devcompanion login --server-url " + url;
    cmdRunEl.textContent = "devcompanion run -- " + runCmd;
  }

  function setStatus(container, level, lines, kvPairs) {
    container.className = "status-box " + level;
    container.textContent = "";
    lines.forEach(function (line) {
      const p = document.createElement("p");
      p.textContent = line;
      container.appendChild(p);
    });
    if (kvPairs && kvPairs.length) {
      const kvWrap = document.createElement("div");
      kvWrap.className = "status-kv";
      kvPairs.forEach(function (item) {
        const span = document.createElement("span");
        const strong = document.createElement("strong");
        strong.textContent = item.label + "：";
        span.appendChild(strong);
        span.appendChild(document.createTextNode(item.value));
        kvWrap.appendChild(span);
      });
      container.appendChild(kvWrap);
    }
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

  // Init default gateway URL
  serverUrlInput.value = window.location.origin.replace(/\/+$/, "");
  refreshCommands();

  // OS Tabs
  document.querySelectorAll(".tab-btn").forEach(function (btn) {
    btn.addEventListener("click", function () {
      document.querySelectorAll(".tab-btn").forEach(function (b) {
        b.classList.remove("active");
      });
      btn.classList.add("active");
      const snippet = INSTALL_SNIPPETS[btn.dataset.os] || INSTALL_SNIPPETS.win;
      installCmdEl.textContent = snippet.cmd;
      installNoteEl.textContent = snippet.note;
    });
  });

  // Copy buttons
  document.querySelectorAll("[data-copy-target]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      const target = document.getElementById(btn.dataset.copyTarget);
      if (target) {
        copyText(target.textContent || "");
      }
    });
  });

  // Toggle password visibility
  const toggleBtn = document.getElementById("btn-toggle-token");
  toggleBtn.addEventListener("click", function () {
    const showing = apiTokenInput.type === "text";
    apiTokenInput.type = showing ? "password" : "text";
    toggleBtn.textContent = showing ? "显示 Token" : "隐藏 Token";
  });

  serverUrlInput.addEventListener("input", refreshCommands);
  runCmdInput.addEventListener("input", refreshCommands);

  // Step 2: Verify health + whoami
  const verifyBtn = document.getElementById("btn-verify");
  verifyBtn.addEventListener("click", async function () {
    const url = cleanUrl();
    const token = cleanToken();
    if (!token) {
      setStatus(verifyStatusEl, "warn", ["请先粘贴管理员发放的 API Token。"]);
      return;
    }

    verifyBtn.disabled = true;
    setStatus(verifyStatusEl, "", ["正在检查网关健康状态与身份鉴权..."]);

    try {
      const healthResp = await fetch(url + "/health", { method: "GET" });
      let healthData = {};
      try {
        healthData = await healthResp.json();
      } catch (_err) {
        healthData = {};
      }
      if (!healthResp.ok || healthData.status !== "ok") {
        setStatus(verifyStatusEl, "err", [
          "网关健康检查未通过（HTTP " + healthResp.status + "）。",
          "请联系管理员确认网关、PostgreSQL 和 Redis 是否均已正常启动。",
        ]);
        return;
      }

      const whoamiResp = await fetch(url + "/api/v1/auth/whoami", {
        method: "GET",
        headers: { Authorization: "Bearer " + token },
      });
      if (whoamiResp.status === 401 || whoamiResp.status === 403) {
        setStatus(verifyStatusEl, "err", [
          "API Token 无效或账号已停用（HTTP " + whoamiResp.status + "）。",
          "请确认是否多复制了空格或换行，或联系管理员为你轮换新 Token。",
        ]);
        return;
      }
      if (!whoamiResp.ok) {
        setStatus(verifyStatusEl, "err", [
          "身份校验失败（HTTP " + whoamiResp.status + "）。",
          "请确认服务端版本支持 /api/v1/auth/whoami 接口。",
        ]);
        return;
      }

      const data = await whoamiResp.json();
      const bound = Boolean(data.feishu_bound);
      const level = bound ? "ok" : "warn";
      const lines = bound
        ? ["连接与身份验证通过，飞书账号已绑定。可直接发测试卡片或在训练机运行命令。"]
        : [
            "连接与身份验证通过，但当前账号尚未绑定飞书。",
            "请打开飞书私聊团队机器人，发送：bind <你的API Token>（去掉尖括号），绑定完成后再点击验证或发测试卡片。",
          ];
      setStatus(verifyStatusEl, level, lines, [
        { label: "网关状态", value: "正常" },
        { label: "当前账号", value: String(data.username || "unknown") },
        { label: "飞书绑定", value: bound ? "已绑定" : "未绑定" },
        { label: "服务端版本", value: String(data.server_version || "unknown") },
      ]);
    } catch (_err) {
      setStatus(verifyStatusEl, "err", [
        "无法连接到网关：" + url,
        "请确认网关地址拼写正确、服务已启动，且当前浏览器能够访问该地址。",
      ]);
    } finally {
      verifyBtn.disabled = false;
    }
  });

  // Step 3: Send test card
  const testCardBtn = document.getElementById("btn-test-card");
  testCardBtn.addEventListener("click", async function () {
    const url = cleanUrl();
    const token = cleanToken();
    if (!token) {
      setStatus(testCardStatusEl, "warn", ["请先在步骤 2 中粘贴你的 API Token。"]);
      return;
    }

    testCardBtn.disabled = true;
    setStatus(testCardStatusEl, "", ["正在向飞书发送测试消息..."]);
    try {
      const resp = await fetch(url + "/api/v1/auth/test_card", {
        method: "POST",
        headers: { Authorization: "Bearer " + token },
      });
      if (resp.status === 401 || resp.status === 403) {
        setStatus(testCardStatusEl, "err", ["API Token 无效或账号已停用，请检查步骤 2 中的 Token。"]);
        return;
      }
      if (!resp.ok) {
        setStatus(testCardStatusEl, "err", ["发送请求失败（HTTP " + resp.status + "），请稍后重试。"]);
        return;
      }
      const data = await resp.json();
      if (data.sent) {
        setStatus(testCardStatusEl, "ok", [
          String(data.message || "测试通知已发送到飞书，请查看手机消息。"),
        ]);
      } else if (data.feishu_bound === false) {
        setStatus(testCardStatusEl, "warn", [
          String(data.message || "尚未绑定飞书账号。"),
          "请打开飞书私聊团队机器人发送 bind <你的API Token>，看到“绑定成功”后再点此按钮。",
        ]);
      } else {
        setStatus(testCardStatusEl, "err", [
          String(data.message || "测试通知发送失败，请联系管理员检查飞书应用配置。"),
        ]);
      }
    } catch (_err) {
      setStatus(testCardStatusEl, "err", [
        "请求网关失败，请确认网关地址与网络连接正常。",
      ]);
    } finally {
      testCardBtn.disabled = false;
    }
  });

  // Step 4 Method B: Local Blob .env download
  const downloadEnvBtn = document.getElementById("btn-download-env");
  downloadEnvBtn.addEventListener("click", function () {
    const url = cleanUrl();
    const token = cleanToken();
    const agentName = (agentNameInput.value || "").trim().replace(/[\r\n]/g, "");
    if (!token) {
      setStatus(envStatusEl, "warn", ["请先在步骤 2 粘贴你的 API Token，再生成本地 .env 文件。"]);
      return;
    }
    const cleanTok = token.replace(/[\r\n]/g, "");
    const lines = [
      "# DevCompanion 客户端本地配置（由浏览器本地生成，请勿提交到 Git）",
      "DC_SERVER_URL=" + url,
      "DC_API_TOKEN=" + cleanTok,
    ];
    if (agentName) {
      lines.push("DC_AGENT_NAME=" + agentName);
    } else {
      lines.push("# DC_AGENT_NAME=my-gpu-server");
    }
    lines.push("");

    const blob = new Blob([lines.join("\n")], { type: "text/plain;charset=utf-8" });
    const blobUrl = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = blobUrl;
    link.download = ".env";
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    setTimeout(function () {
      URL.revokeObjectURL(blobUrl);
    }, 1000);

    setStatus(envStatusEl, "ok", [
      "已在浏览器本地生成 .env 文件（不经过服务端保存）。",
      "将下载的 .env 放到训练项目根目录，即可直接运行 devcompanion run -- <你的命令>。",
    ]);
  });
})();
