(function () {
  "use strict";

  const INSTALL_SNIPPETS = {
    win: {
      cmd: "python -m pip install -U devcompanion-client",
      note: "在 Windows PowerShell 中，请切换到运行训练脚本的同一 Python / Conda 环境执行。",
      tip: "如果安装后终端提示找不到 devcompanion，可直接用 python -m devcompanion_client.cli 替代 devcompanion。",
      idePlaceholder: "例如 D:\\Anaconda3\\python.exe",
    },
    linux: {
      cmd: "python3 -m pip install -U devcompanion-client",
      note: "在 Linux 训练机中，请激活对应的 Conda / venv 环境后执行（请使用 devcompanion 命令，避免与 /usr/bin/dc 混淆）。",
      tip: "如果安装后终端提示找不到 devcompanion，可直接用 python3 -m devcompanion_client.cli 替代 devcompanion。",
      idePlaceholder: "例如 /opt/conda/envs/train/bin/python",
    },
    mac: {
      cmd: "python3 -m pip install -U devcompanion-client",
      note: "在 macOS 终端中，请激活虚拟环境后执行（勿用 /usr/bin/dc 别名；纯 CPU 训练如需启用假死告警，可设置 DC_HANG_UNKNOWN_POLICY=cpu_only）。",
      tip: "如果安装后终端提示找不到 devcompanion，可直接用 python3 -m devcompanion_client.cli 替代 devcompanion。",
      idePlaceholder: "例如 /Users/you/miniconda3/envs/train/bin/python",
    },
  };

  const serverUrlInput = document.getElementById("server-url");
  const apiTokenInput = document.getElementById("api-token");
  const runCmdInput = document.getElementById("run-cmd-input");
  const agentNameInput = document.getElementById("agent-name-input");
  const installCmdEl = document.getElementById("install-cmd");
  const installNoteEl = document.getElementById("install-note");
  const installTipEl = document.getElementById("install-tip");
  const cmdLoginEl = document.getElementById("cmd-login");
  const cmdRunEl = document.getElementById("cmd-run");
  const verifyStatusEl = document.getElementById("verify-status");
  const testCardStatusEl = document.getElementById("test-card-status");
  const envStatusEl = document.getElementById("env-status");
  const ideStatusEl = document.getElementById("ide-status");
  const idePythonInput = document.getElementById("ide-python");
  const directModeCheck = document.getElementById("direct-mode-check");
  const copyBindBtn = document.getElementById("btn-copy-bind");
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

  function trainingCommand() {
    return runCmdInput.value.trim() || "python train.py";
  }

  function refreshCommands() {
    const url = cleanUrl();
    const directFlag = directModeCheck && directModeCheck.checked ? " --direct" : "";
    const agent = (agentNameInput.value || "").trim().replace(/[\r\n]/g, "");
    const agentFlag = agent && !/\s/.test(agent) ? " --agent-name " + agent : "";
    cmdLoginEl.textContent = "devcompanion login --server-url " + url + agentFlag + directFlag;
    cmdRunEl.textContent = "devcompanion run -- " + trainingCommand();
  }

  function downloadText(filename, content, type) {
    const blobUrl = URL.createObjectURL(new Blob([content], { type: type + ";charset=utf-8" }));
    const link = document.createElement("a");
    link.href = blobUrl;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    setTimeout(function () {
      URL.revokeObjectURL(blobUrl);
    }, 1000);
  }

  function trainingArguments(command) {
    const argv = [];
    const fragments = /"[^"]*"|'[^']*'|[^\s"'|&;<>\x60$]+|\s+|./gs;
    let argument = null;
    for (const [fragment] of command.matchAll(fragments)) {
      if (/^\s/.test(fragment)) {
        if (argument !== null) argv.push(argument);
        argument = null;
        continue;
      }
      if (/^["'].*["']$/.test(fragment)) {
        argument = (argument ?? "") + fragment.slice(1, -1);
      } else if (/^["'|&;<>\x60$]$/.test(fragment)) {
        throw new Error("请输入一条可直接运行的命令。请检查引号，并移除管道、重定向或 Shell 表达式。");
      } else {
        argument = (argument ?? "") + fragment;
      }
    }
    if (argument !== null) argv.push(argument);
    if (!argv[0]) throw new Error("请在上方填写训练命令。");
    return argv;
  }

  function pycharmArgument(value) {
    const escaped = value.replace(/"/g, '\\"');
    if (value && !/[\s|]/.test(value)) return escaped;
    // Keep trailing backslashes outside the quotes so the closing quote is parsed correctly.
    const tail = escaped.match(/\\*$/)[0];
    return '"' + escaped.slice(0, escaped.length - tail.length) + '"' + tail;
  }

  function escapeXml(value) {
    const entities = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" };
    return value.replace(/[&<>"]/g, (char) => entities[char]);
  }

  function exportIdeConfig(ide) {
    const python = idePythonInput.value.trim().replace(/^"([^"]+)"$/, "$1");
    let argv;
    try {
      if (!/^(?:[a-z]:[\\/]|\\\\|\/)/i.test(python) || /["\x00-\x1f]/.test(python)) {
        throw new Error("请填写训练环境 Python 的完整路径。");
      }
      argv = trainingArguments(trainingCommand());
    } catch (err) {
      setStatus(ideStatusEl, "warn", [err.message]);
      return;
    }
    if (/^python(?:3)?(?:\.exe)?$/i.test(argv[0])) argv[0] = python;
    const args = ["run", "--", ...argv];
    const moduleName = "devcompanion_client.cli";
    const name = "DevCompanion 训练";

    if (ide === "vscode") {
      const config = {
        version: "2.0.0",
        tasks: [{
          label: name,
          type: "process",
          command: python,
          args: ["-m", moduleName, ...args],
          options: { cwd: "${workspaceFolder}" },
          problemMatcher: [],
        }],
      };
      downloadText("tasks.json", JSON.stringify(config, null, 2) + "\n", "application/json");
      setStatus(ideStatusEl, "ok", [
        "将 tasks.json 放到训练项目的 .vscode 目录。如果已有 tasks.json，将新任务加入现有的 tasks 数组。",
        "在 VS Code 打开训练项目，选择 Tasks: Run Task → DevCompanion 训练。",
      ]);
      return;
    }

    const options = {
      SDK_HOME: python,
      IS_MODULE_SDK: "false",
      WORKING_DIRECTORY: "$PROJECT_DIR$",
      SCRIPT_NAME: moduleName,
      MODULE_MODE: "true",
      PARAMETERS: args.map(pycharmArgument).join(" "),
    };
    const xml = [
      '<component name="ProjectRunConfigurationManager">',
      '  <configuration default="false" name="' + name + '" type="PythonConfigurationType" factoryName="Python">',
      ...Object.entries(options).map(([key, value]) => '    <option name="' + key + '" value="' + escapeXml(value) + '" />'),
      '    <method v="2" />',
      '  </configuration>',
      '</component>',
      '',
    ].join("\n");
    downloadText("DevCompanion.run.xml", xml, "application/xml");
    setStatus(ideStatusEl, "ok", [
      "将 DevCompanion.run.xml 放到训练项目的 .run 目录，在 PyCharm 选择 DevCompanion 训练并运行。",
      "如果 PyCharm 提示解释器未配置，请在 Edit Configurations 中选择已安装 DevCompanion 的训练环境。",
    ]);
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
      if (installTipEl && snippet.tip) {
        installTipEl.textContent = snippet.tip;
      }
      if (idePythonInput && snippet.idePlaceholder) {
        idePythonInput.placeholder = snippet.idePlaceholder;
      }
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
  agentNameInput.addEventListener("input", refreshCommands);
  if (directModeCheck) {
    directModeCheck.addEventListener("change", refreshCommands);
  }
  document.getElementById("btn-vscode").addEventListener("click", () => exportIdeConfig("vscode"));
  document.getElementById("btn-pycharm").addEventListener("click", () => exportIdeConfig("pycharm"));

  if (copyBindBtn) {
    copyBindBtn.addEventListener("click", function () {
      const token = cleanToken();
      if (!token) {
        setStatus(testCardStatusEl, "warn", ["请先在步骤 2 粘贴你的 API Token，再一键复制飞书绑定指令。"]);
        return;
      }
      copyText("bind " + token);
      setStatus(testCardStatusEl, "ok", [
        "已复制完整的飞书绑定指令（bind <你的Token>）。请打开飞书私聊团队机器人直接粘贴发送。",
      ]);
    });
  }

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

    downloadText(".env", lines.join("\n"), "text/plain");

    setStatus(envStatusEl, "ok", [
      "已在浏览器本地生成 .env 文件（不经过服务端保存）。",
      "将下载的 .env 放到训练项目根目录，即可直接运行 devcompanion run -- <你的命令>。",
    ]);
  });
})();
