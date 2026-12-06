/* TouchLearn chat front end.
 * No framework, no build step: the competition machine may be offline.
 */
(() => {
  "use strict";

  const MAX_FILE = 30 * 1024 * 1024;
  const MAX_TOTAL = 80 * 1024 * 1024;
  const MAX_FILES = 12;
  const ACCEPT = ".png,.jpg,.jpeg,.webp,.bmp,.gif,.tif,.tiff,.pdf,.docx,.pptx,.xlsx,.odt,.stl,.obj,.json,.txt,.md,.csv,.html,.htm,.rtf";
  const ALLOWED = new Set(ACCEPT.split(","));

  const SUBJECT_LABEL = {
    auto: "任意需求",
    function: "函数图像",
    robot: "机械臂",
    mesh: "三维文件",
    scene: "触觉场景",
    document: "盲文文档",
    model3d: "触觉 3D 模型",
    reconstruct: "照片级 3D 重建",
    unsupported: "暂不支持",
  };
  const MODE_LABEL = {
    tactile_plate: "触觉教材板（A5–A3）",
    tactile_document: "盲文文档板（逐页）",
    volumetric_model: "三维立体模型",
    silhouette_relief: "轮廓浮雕",
    model3d: "触觉 3D 模型",
    reconstruction: "照片级 3D 重建",
  };
  const STATUS_LABEL = {
    PASS: "通过",
    FAIL: "失败",
    DEVIATION: "工艺偏离",
    NEEDS_REVIEW: "待复核",
    NOT_APPLICABLE: "不适用",
  };
  const KEY_POINT_LABEL = {
    root: "零点",
    minimum: "极小值",
    maximum: "极大值",
    y_intercept: "y 轴截距",
    extremum: "极值",
  };
  const JOB_TABS = [
    ["preview", "预览与下载"],
    ["compliance", "合规报告"],
    ["audio", "讲解音频"],
    ["qr", "二维码"],
    ["print", "打印说明"],
  ];
  const SELECTION_KEY = "touchlearn.llm.selection.v1";
  const PAPER_KEY = "touchlearn.paper.v1";
  // Mirrors touchlearn.paper.PAPER_SIZES.  The server validates the value
  // again, so a stale local choice can never reach the geometry.
  const PAPER_CHOICES = [
    { id: "", label: "自动", note: "按盲文选型" },
    { id: "A5", label: "A5", note: "148 × 210" },
    { id: "B5", label: "B5", note: "176 × 250" },
    { id: "16K", label: "16K", note: "185 × 260" },
    { id: "A4", label: "A4", note: "210 × 297" },
    { id: "B4", label: "B4", note: "250 × 353" },
    { id: "A3", label: "A3", note: "297 × 420" },
  ];
  const PAPER_IDS = new Set(PAPER_CHOICES.map((item) => item.id));
  // Free-form plates are named 自定义长×宽 and validated on the server too.
  // Bounds mirror touchlearn.paper: short side at least 148 mm (A5 width), long
  // side at most 420 mm (A3).  Square plates (150×150) are allowed on purpose.
  const CUSTOM_PAPER_RE = /^自定义([0-9]+(?:\.[0-9]+)?)×([0-9]+(?:\.[0-9]+)?)$/;
  const CUSTOM_MIN_SIDE = 148;
  const CUSTOM_MAX_SIDE = 420;
  // Plate thickness is separate from the sheet: 1–2 mm is the bulk-print range,
  // 2 mm is the default, and the server keeps 3 mm when the field is omitted.
  const PLATE_THICKNESS_KEY = "touchlearn.paper.thickness.v1";
  const PLATE_THICKNESS_MIN = 1;
  const PLATE_THICKNESS_MAX = 2;
  const PLATE_THICKNESS_DEFAULT = 2;
  const GENERATION_MODES_KEY = "touchlearn.generation.modes.v1";
  const AUTH_TAB_KEY = "touchlearn.auth.tab.v1";
  const savedAuthTab = (() => {
    try {
      return window.localStorage.getItem(AUTH_TAB_KEY) === "email" ? "email" : "phone";
    } catch (error) {
      return "phone";
    }
  })();
  const FALLBACK_EFFORTS = [
    { id: "low", label: "低", note: "响应更快，适合大多数分类与结构化任务" },
    { id: "medium", label: "中", note: "在速度与推理之间取平衡" },
    { id: "high", label: "高", note: "复杂描述更稳，响应更慢" },
  ];

  const state = {
    health: null,
    providers: null,
    models: null,
    selection: null,
    paper: (() => {
      try {
        const saved = window.localStorage.getItem(PAPER_KEY) || "";
        return PAPER_IDS.has(saved) || CUSTOM_PAPER_RE.test(saved) ? saved : "";
      } catch (error) {
        return "";
      }
    })(),
    thickness: (() => {
      try {
        const saved = Number(window.localStorage.getItem(PLATE_THICKNESS_KEY));
        return Number.isFinite(saved) && saved >= PLATE_THICKNESS_MIN && saved <= PLATE_THICKNESS_MAX
          ? saved
          : PLATE_THICKNESS_DEFAULT;
      } catch (error) {
        return PLATE_THICKNESS_DEFAULT;
      }
    })(),
    paperOpen: false,
    generationModes: (() => {
      try {
        const saved = JSON.parse(window.localStorage.getItem(GENERATION_MODES_KEY) || "[]");
        const modes = Array.isArray(saved) ? saved.filter((item) => item === "tactile" || item === "model3d") : [];
        return modes.length ? Array.from(new Set(modes)) : ["tactile"];
      } catch (error) {
        return ["tactile"];
      }
    })(),
    popoverOpen: false,
    popoverView: "models",
    templates: [],
    files: [],
    sending: false,
    turn: 0,
    lastRun: null,
    lastDraft: null,
    history: [],
    activeJob: null,
    timer: null,
    viewer: null,
    speaking: null,
    bootstrapped: false,
    sceneEditor: null,
    user: null,
    auth: null,
    authTab: savedAuthTab,
    authBusy: false,
    authCooldownUntil: 0,
    authTimer: null,
    devCode: "",
    linkKind: "",
    linkValue: "",
    linkBusy: false,
    linkCooldownUntil: 0,
    linkTimer: null,
  };

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

  class AuthError extends Error {}

  /* ------------------------------------------------------------------ */
  /* Helpers                                                             */
  /* ------------------------------------------------------------------ */

  function escapeHtml(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#039;");
  }

  function icon(name) {
    return `<svg class="icon" aria-hidden="true"><use href="#icon-${name}"/></svg>`;
  }

  function fmtBytes(bytes) {
    if (!Number.isFinite(bytes)) return "";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
  }

  function fmtNumber(value, digits = 2) {
    const number = Number(value);
    if (!Number.isFinite(number)) return String(value ?? "");
    const text = number.toFixed(digits);
    return text.includes(".") ? text.replace(/\.?0+$/, "") : text;
  }

  function fmtTime(value) {
    const date = value ? new Date(value) : new Date();
    if (Number.isNaN(date.getTime())) return "";
    return date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false });
  }

  let toastTimer = null;
  function toast(message, isError = false) {
    const node = $("#toast");
    node.textContent = message;
    node.classList.toggle("error", Boolean(isError));
    node.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => node.classList.remove("show"), 4200);
    // Error toasts are invisible to a blind user who is not looking at the
    // corner; repeat them through the same voice when that mode is on.
    if (isError && window.touchlearnVoice && window.touchlearnVoice.isOn && window.touchlearnVoice.isOn()) {
      window.touchlearnVoice.announce(message);
    }
  }

  /* Keyboard focus stays inside a modal.  Without this a blind user can Tab
     out of a dialog into the page behind it and lose their place. */
  const FOCUS_SELECTOR = 'a[href], button:not([disabled]), input:not([disabled]), textarea:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])';
  const focusTraps = [];

  function focusableIn(container) {
    return Array.from(container.querySelectorAll(FOCUS_SELECTOR)).filter((node) => {
      if (node.closest(".hidden")) return false;
      return node.getClientRects().length > 0;
    });
  }

  function pushFocusTrap(container, initial) {
    if (!container) return;
    if (focusTraps.some((trap) => trap.container === container)) {
      if (initial && typeof initial.focus === "function") initial.focus();
      return;
    }
    const previous = document.activeElement;
    const onKeydown = (event) => {
      if (event.key !== "Tab") return;
      const items = focusableIn(container);
      if (!items.length) return;
      const first = items[0];
      const last = items[items.length - 1];
      if (!container.contains(document.activeElement)) {
        event.preventDefault();
        first.focus();
        return;
      }
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };
    container.addEventListener("keydown", onKeydown);
    focusTraps.push({ container, onKeydown, previous });
    const target = initial || focusableIn(container)[0];
    if (target && typeof target.focus === "function") {
      try {
        target.focus({ preventScroll: true });
      } catch (error) {
        target.focus();
      }
    }
  }

  function popFocusTrap(container, options) {
    if (!container) return;
    const restore = !options || options.restore !== false;
    const index = focusTraps.findIndex((trap) => trap.container === container);
    if (index < 0) return;
    const [trap] = focusTraps.splice(index, 1);
    trap.container.removeEventListener("keydown", trap.onKeydown);
    const previous = trap.previous;
    if (!restore || !previous || previous === document.body) return;
    if (typeof previous.focus === "function" && document.contains(previous)) {
      try {
        previous.focus({ preventScroll: true });
      } catch (error) {
        /* focus is best effort */
      }
    }
  }

  const TRAP_TARGETS = ["#paperPopover", "#modelPopover", "#settingsSheet", "#templateSheet", "#accountSheet", "#sceneEditor"];

  function popAllFocusTraps(options) {
    TRAP_TARGETS.forEach((selector) => {
      const node = $(selector);
      if (node) popFocusTrap(node, options);
    });
  }

  async function fetchJSON(url, options = {}) {
    const response = await fetch(url, { credentials: "same-origin", ...options });
    let payload = null;
    try {
      payload = await response.json();
    } catch (error) {
      payload = null;
    }
    if (response.status === 401) {
      const error = new AuthError((payload && payload.error) || "请先登录。");
      error.status = 401;
      error.code = payload && payload.code;
      throw error;
    }
    if (!response.ok) {
      const error = new Error((payload && payload.error) || `请求失败（${response.status}）`);
      error.status = response.status;
      error.code = payload && payload.code;
      error.retryAfter = payload && payload.retry_after;
      throw error;
    }
    return payload;
  }

  function fileExt(name) {
    const index = String(name).lastIndexOf(".");
    return index >= 0 ? String(name).slice(index).toLowerCase() : "";
  }

  function base64FromFile(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        const result = String(reader.result || "");
        const comma = result.indexOf(",");
        resolve(comma >= 0 ? result.slice(comma + 1) : result);
      };
      reader.onerror = () => reject(new Error(`读取文件失败：${file.name}`));
      reader.readAsDataURL(file);
    });
  }

  async function copyText(text) {
    const value = String(text || "");
    if (!value) return;
    try {
      await navigator.clipboard.writeText(value);
      toast("链接已复制");
      return;
    } catch (error) {
      /* fall through to the legacy path */
    }
    const area = document.createElement("textarea");
    area.value = value;
    area.setAttribute("readonly", "readonly");
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    try {
      document.execCommand("copy");
      toast("链接已复制");
    } catch (error) {
      toast("复制失败，请手动选择链接。", true);
    } finally {
      area.remove();
    }
  }

  function downloadBlob(content, filename, type) {
    const blob = new Blob([content], { type });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = filename;
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 2000);
  }

  /* ------------------------------------------------------------------ */
  /* Chat shell                                                          */
  /* ------------------------------------------------------------------ */

  function scrollToEnd() {
    const scroller = $("#chatScroll");
    requestAnimationFrame(() => {
      scroller.scrollTop = scroller.scrollHeight;
    });
  }

  function showConversation() {
    $("#welcome").classList.add("hidden");
  }

  function userMessage(text, files) {
    const installed = Array.isArray(files) ? files : [];
    const wrap = document.createElement("div");
    wrap.className = "msg user";
    const fileHtml = installed.length
      ? `<div class="bubble-files">${installed.map((file) => `<span class="bubble-file">${escapeHtml(file.name)}</span>`).join("")}</div>`
      : "";
    wrap.innerHTML = `<div class="bubble">${escapeHtml(text || "（已添加文件）")}${fileHtml}</div>`;
    $("#messages").appendChild(wrap);
    scrollToEnd();
  }

  function agentMessage() {
    const wrap = document.createElement("div");
    wrap.className = "msg agent";
    wrap.innerHTML = `
      <span class="avatar" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i><i></i></span>
      <div class="msg-body">
        <div class="msg-meta"><strong>触见</strong><span>${fmtTime()}</span></div>
      </div>
    `;
    $("#messages").appendChild(wrap);
    return { wrap, body: wrap.querySelector(".msg-body") };
  }

  function agentText(body, text, isBad = false) {
    const node = document.createElement("div");
    node.className = `agent-text${isBad ? " bad" : ""}`;
    node.innerHTML = escapeHtml(text).replace(/\n/g, "<br>");
    body.appendChild(node);
    scrollToEnd();
    return node;
  }

  function thinking(body, text) {
    const node = document.createElement("div");
    node.className = "thinking";
    node.innerHTML = `<span class="thinking-dots" aria-hidden="true"><i></i><i></i><i></i></span><span>${escapeHtml(text)}</span>`;
    body.appendChild(node);
    scrollToEnd();
    return node;
  }

  function setThinking(node, text) {
    const label = node.querySelector("span:last-child");
    if (label) label.textContent = text;
  }

  function retryRow(body, request, files) {
    const row = document.createElement("div");
    row.className = "draft-actions";
    row.innerHTML = `
      <button class="btn primary" type="button" data-retry>${icon("refresh")}重试</button>
      <button class="btn ghost" type="button" data-edit>修改描述</button>
    `;
    row.querySelector("[data-retry]").addEventListener("click", () => {
      row.remove();
      runTurn(request, { userText: "", files, echoUser: false });
    });
    row.querySelector("[data-edit]").addEventListener("click", () => {
      $("#promptInput").focus();
    });
    body.appendChild(row);
  }

  /* ------------------------------------------------------------------ */
  /* Auth and status                                                     */
  /* ------------------------------------------------------------------ */

  function setStatus(kind, text, title) {
    const pill = $("#statusPill");
    pill.classList.remove("ok", "bad");
    if (kind) pill.classList.add(kind);
    $("#statusText").textContent = text;
    pill.title = title || text;
  }

  function showLogin() {
    const overlay = $("#loginOverlay");
    if (!overlay.classList.contains("hidden")) return;
    // The login overlay sits above every sheet, so background traps must go
    // first; otherwise Tab keeps circling a dialog the user cannot see.
    popAllFocusTraps({ restore: false });
    closeSheets({ restore: false });
    closePaperPopover();
    closeModelPopover();
    overlay.classList.remove("hidden");
    pushFocusTrap(overlay);
    applyAuthConfig();
    setTimeout(() => {
      const input = state.authTab === "email" ? $("#loginEmail") : $("#loginPhone");
      if (input) input.focus();
    }, 80);
  }

  function hideLogin() {
    const overlay = $("#loginOverlay");
    overlay.classList.add("hidden");
    popFocusTrap(overlay);
    // The scene editor stays open across an auth round-trip, so give it its
    // trap back instead of leaving a visible modal that Tab can escape.
    const editor = $("#sceneEditor");
    if (state.sceneEditor && editor && !editor.classList.contains("hidden")) {
      pushFocusTrap(editor, $("#sceneEditorApply"));
    }
    $("#loginError").classList.add("hidden");
  }

  function authConfig() {
    return (state.health && state.health.auth) || {
      phone: false,
      email: false,
      dev_mode: false,
      code_ttl: 600,
      resend_after: 60,
      session_days: 30,
    };
  }

  function normalizePhoneInput(raw) {
    let digits = String(raw || "").replace(/\D/g, "");
    if (digits.startsWith("0086")) digits = digits.slice(4);
    if (digits.length === 13 && digits.startsWith("86")) digits = digits.slice(2);
    return digits.slice(0, 11);
  }

  function authValue(kind) {
    return kind === "email" ? $("#loginEmail").value.trim() : normalizePhoneInput($("#loginPhone").value);
  }

  function authValid(kind, value) {
    if (kind === "email") return /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(value) && value.length <= 254;
    return /^1[3-9]\d{9}$/.test(value);
  }

  function setAuthTab(kind, options = {}) {
    const config = authConfig();
    let next = kind === "email" ? "email" : "phone";
    if (!config[next]) {
      if (config.phone) next = "phone";
      else if (config.email) next = "email";
    }
    state.authTab = next;
    try {
      window.localStorage.setItem(AUTH_TAB_KEY, next);
    } catch (error) {
      /* storage disabled: the in-memory tab still works */
    }
    $$("[data-auth-tab]").forEach((tab) => {
      const active = tab.dataset.authTab === next;
      tab.classList.toggle("is-active", active);
      tab.setAttribute("aria-selected", active ? "true" : "false");
      tab.tabIndex = active ? 0 : -1;
    });
    $("#loginPhoneField").classList.toggle("hidden", next !== "phone");
    $("#loginEmailField").classList.toggle("hidden", next !== "email");
    const hint = $("#loginHint");
    if (hint) {
      if (!config.phone && !config.email) {
        hint.textContent = "部署者尚未配置短信或邮件通道，暂时无法接收验证码。";
      } else if (config.dev_mode) {
        hint.textContent = "当前是开发模式：验证码会直接显示在页面上，不会真的发送短信或邮件。";
      } else {
        hint.textContent = "未注册的手机号或邮箱，验证通过后会自动创建账号。";
      }
    }
    if (options.focus) {
      setTimeout(() => {
        const input = next === "email" ? $("#loginEmail") : $("#loginPhone");
        if (input) input.focus();
      }, 40);
    }
  }

  function applyAuthConfig(config) {
    const cfg = config || authConfig();
    $$("[data-auth-tab]").forEach((tab) => {
      const kind = tab.dataset.authTab;
      const ready = Boolean(cfg[kind]);
      tab.disabled = !ready;
      tab.title = ready ? "" : (kind === "phone" ? "手机号登录尚未配置" : "邮箱登录尚未配置");
    });
    setAuthTab(state.authTab);
  }

  function showLoginError(message) {
    const error = $("#loginError");
    if (!error) return;
    error.textContent = message;
    error.classList.remove("hidden");
    if (window.touchlearnVoice && window.touchlearnVoice.isOn && window.touchlearnVoice.isOn()) {
      window.touchlearnVoice.announce(message);
    }
  }

  function showDevCode(code) {
    state.devCode = String(code || "");
    const box = $("#loginDev");
    if (!box) return;
    if (!state.devCode) {
      box.classList.add("hidden");
      box.innerHTML = "";
      return;
    }
    box.innerHTML = `${icon("key")}<span>开发模式验证码：<strong>${escapeHtml(state.devCode)}</strong></span><button class="btn sm ghost" type="button" data-use-dev>填入</button>`;
    box.classList.remove("hidden");
    const input = $("#loginCode");
    if (input) input.value = state.devCode;
  }

  function startLoginCooldown(seconds) {
    const button = $("#loginSendCode");
    const total = Math.max(0, Math.round(Number(seconds) || 0));
    if (state.authTimer) {
      clearInterval(state.authTimer);
      state.authTimer = null;
    }
    if (!total) {
      state.authCooldownUntil = 0;
      if (button) {
        button.disabled = false;
        button.textContent = "获取验证码";
      }
      return;
    }
    state.authCooldownUntil = Date.now() + total * 1000;
    const tick = () => {
      if (!button) return;
      const left = Math.ceil((state.authCooldownUntil - Date.now()) / 1000);
      if (left <= 0) {
        clearInterval(state.authTimer);
        state.authTimer = null;
        state.authCooldownUntil = 0;
        button.disabled = false;
        button.textContent = "获取验证码";
        return;
      }
      button.disabled = true;
      button.textContent = `${left}s 后重发`;
    };
    tick();
    state.authTimer = setInterval(tick, 1000);
  }

  async function sendLoginCode() {
    if (state.authBusy) return;
    const kind = state.authTab;
    const value = authValue(kind);
    const button = $("#loginSendCode");
    $("#loginError").classList.add("hidden");
    if (!authValid(kind, value)) {
      showLoginError(kind === "email" ? "请输入有效的邮箱地址。" : "请输入 11 位手机号。");
      return;
    }
    state.authBusy = true;
    button.disabled = true;
    button.textContent = "发送中…";
    try {
      const payload = await fetchJSON("/api/auth/request-code", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ kind, value }),
      });
      toast(`验证码已发送至 ${payload.masked || value}`);
      if (payload.dev_code) showDevCode(payload.dev_code);
      startLoginCooldown(payload.resend_after || authConfig().resend_after || 60);
    } catch (error) {
      showLoginError(error.message || "验证码发送失败，请稍后再试。");
      if (error.retryAfter) startLoginCooldown(Number(error.retryAfter));
      else {
        button.disabled = false;
        button.textContent = "获取验证码";
      }
    } finally {
      state.authBusy = false;
      if (!state.authCooldownUntil && button) {
        button.disabled = false;
        button.textContent = "获取验证码";
      }
    }
  }

  function fillIcpNode(node, value) {
    if (!node) return;
    if (!value) {
      node.classList.add("hidden");
      node.textContent = "";
      return;
    }
    const link = document.createElement("a");
    link.href = "https://beian.miit.gov.cn/";
    link.target = "_blank";
    link.rel = "noopener";
    link.textContent = value;
    node.textContent = "";
    node.append(link);
    node.classList.remove("hidden");
  }

  function renderIcp(health) {
    const value = health && health.icp ? String(health.icp).trim() : "";
    fillIcpNode($("#loginIcp"), value);
    fillIcpNode($("#siteIcp"), value);
  }

  async function refreshHealth() {
    try {
      const health = await fetchJSON("/api/health");
      state.health = health;
      state.auth = health.auth || null;
      state.user = health.user || null;
      renderIcp(health);
      let host = "";
      try {
        host = new URL(health.public_base_url).host;
      } catch (error) {
        host = health.public_base_url || "";
      }
      setStatus("ok", health.authenticated ? "在线" : "待登录", `二维码地址：${health.public_base_url}`);
      renderModelChip();
      renderPaperChip();
      renderAccountButton();
      applyAuthConfig(health.auth);
      if (health.auth_required && !health.authenticated) {
        showLogin();
        return false;
      }
      hideLogin();
      if (!state.bootstrapped) {
        state.bootstrapped = true;
        await afterAuth();
      }
      return true;
    } catch (error) {
      setStatus("bad", "离线", String(error.message || error));
      return false;
    }
  }

  async function afterAuth() {
    await Promise.all([loadProviders(), loadTemplates()]);
  }

  async function loadProviders() {
    try {
      state.providers = await fetchJSON("/api/providers");
    } catch (error) {
      state.providers = null;
    }
    state.models = state.providers && state.providers.models ? state.providers.models : null;
    syncSelection();
    renderModelChip();
    if (state.popoverOpen) renderModelPopover();
  }

  async function loadTemplates() {
    try {
      const payload = await fetchJSON("/api/scene-templates");
      state.templates = payload.templates || [];
    } catch (error) {
      state.templates = [];
    }
    renderTemplateList();
  }

  /* ------------------------------------------------------------------ */
  /* Model and thinking-strength picker                                  */
  /* ------------------------------------------------------------------ */

  function readStoredSelection() {
    try {
      const raw = window.localStorage.getItem(SELECTION_KEY);
      const value = raw ? JSON.parse(raw) : null;
      return value && typeof value === "object" ? value : null;
    } catch (error) {
      return null;
    }
  }

  function saveSelection(selection) {
    try {
      window.localStorage.setItem(SELECTION_KEY, JSON.stringify(selection));
    } catch (error) {
      /* private mode or storage disabled: the in-memory choice still works */
    }
  }

  function supportsEffort() {
    return !(state.models && state.models.supports_effort === false);
  }

  function effortOptions() {
    if (!supportsEffort()) return [];
    const list = state.models && Array.isArray(state.models.efforts) ? state.models.efforts : [];
    return list.length ? list : FALLBACK_EFFORTS;
  }

  function effortLabel(id) {
    const entry = effortOptions().find((item) => item.id === id);
    return entry ? entry.label : String(id || "");
  }

  function modelEntry(id) {
    const list = state.models && Array.isArray(state.models.models) ? state.models.models : [];
    return list.find((item) => String(item.id) === String(id)) || null;
  }

  function syncSelection() {
    const models = state.models;
    if (!models || !models.configured || !Array.isArray(models.models) || !models.models.length) {
      state.selection = null;
      return;
    }
    const stored = state.selection && state.selection.model ? state.selection : readStoredSelection();
    const ids = new Set(models.models.map((item) => String(item.id)));
    const defaultModel = String((models.default && models.default.model) || models.models[0].id || "");
    const model = stored && ids.has(String(stored.model || "")) ? String(stored.model) : defaultModel;
    const efforts = effortOptions();
    const effortIds = new Set(efforts.map((item) => item.id));
    const defaultEffort = String((models.default && models.default.effort) || "low");
    const effort = !efforts.length
      ? ""
      : (stored && effortIds.has(String(stored.effort || ""))
        ? String(stored.effort)
        : (effortIds.has(defaultEffort) ? defaultEffort : "low"));
    state.selection = { model, effort };
    saveSelection(state.selection);
  }

  function renderModelChip() {
    const chip = $("#modelChip");
    if (!chip) return;
    const text = $("#modelChipText");
    const setText = (value, title) => {
      if (text) text.textContent = value;
      else chip.textContent = value;
      chip.title = title || value;
    };
    const llm = state.health && state.health.llm;
    chip.classList.remove("active", "offline");
    if (!llm) {
      setText("离线规则", "尚未读取模型配置");
      chip.classList.add("offline");
      return;
    }
    if (llm.mode === "locked") {
      setText("待登录", "登录后选择模型与思考强度");
      chip.classList.add("offline");
      return;
    }
    const models = state.models;
    if (!models || !models.configured || !state.selection) {
      setText("离线规则", llm.message || "未配置大模型：使用规则与离线模板");
      chip.classList.add("offline");
      return;
    }
    const entry = modelEntry(state.selection.model);
    const effort = state.selection.effort ? effortLabel(state.selection.effort) : "";
    const short = entry ? entry.short || entry.label : state.selection.model;
    setText(
      effort ? `${short} · 思考${effort}` : short,
      `${models.label || models.provider || "已配置"} · ${entry ? entry.label : state.selection.model}${effort ? ` · 思考强度 ${effort}` : ""}`,
    );
    chip.classList.toggle("active", state.popoverOpen);
  }

  function renderModelPopover() {
    const popover = $("#modelPopover");
    if (!popover) return;
    const models = state.models;
    if (!models || !models.configured || !Array.isArray(models.models) || !models.models.length) {
      popover.innerHTML = `
        <div class="popover-head">
          <div class="popover-title"><strong>模型</strong><small>当前实例没有配置可用模型</small></div>
          <button class="popover-close" type="button" data-close-model aria-label="关闭">${icon("close")}</button>
        </div>
        <p class="popover-empty">智能体会使用规则解析与 5 个离线模板，仍然可以生成可打印的触觉板。配置服务端环境变量后，这里会出现可选模型。</p>
        <div class="popover-actions"><button class="btn sm" type="button" data-model-settings>打开设置</button></div>
      `;
      return;
    }
    const selected = state.selection || {};
    const current = modelEntry(selected.model);
    const efforts = effortOptions();
    const effortEntry = efforts.find((item) => item.id === selected.effort);
    if (state.popoverView === "effort" && !supportsEffort()) state.popoverView = "models";

    if (state.popoverView === "effort") {
      popover.innerHTML = `
        <div class="popover-head">
          <button class="popover-icon-btn" type="button" data-model-view aria-label="返回模型列表">${icon("back")}</button>
          <div class="popover-title"><strong>思考强度</strong><small>${escapeHtml(current ? current.label : "")}</small></div>
          <button class="popover-close" type="button" data-close-model aria-label="关闭">${icon("close")}</button>
        </div>
        <div class="effort-list" role="listbox" aria-label="思考强度">
          ${efforts.map((item) => {
            const active = item.id === selected.effort;
            return `
              <button class="effort-row${active ? " selected" : ""}" type="button" role="option" aria-selected="${active}" data-effort="${escapeHtml(item.id)}">
                <span class="effort-glyph${active ? " on" : ""}" aria-hidden="true"><i></i><i></i><i></i></span>
                <span class="effort-copy"><strong>${escapeHtml(item.label)}</strong><small>${escapeHtml(item.note || "")}</small></span>
                <span class="model-check">${active ? icon("check") : ""}</span>
              </button>
            `;
          }).join("")}
        </div>
        <p class="popover-foot">强度越高，复杂描述的处理越稳，但响应更慢。长 JSON 输出被截断时会自动关闭隐藏推理重试。</p>
      `;
      return;
    }

    popover.innerHTML = `
      <div class="popover-head">
        <div class="popover-title">
          <strong>选择模型</strong>
          <small>${escapeHtml(models.label || models.provider || "当前服务商")} · 切换只影响下一次请求</small>
        </div>
        <button class="popover-close" type="button" data-close-model aria-label="关闭">${icon("close")}</button>
      </div>
      <div class="model-list" role="listbox" aria-label="模型">
        ${models.models.map((item) => {
          const active = String(item.id) === String(selected.model);
          return `
            <button class="model-row${active ? " selected" : ""}" type="button" role="option" aria-selected="${active}" data-model="${escapeHtml(item.id)}">
              <span class="model-row-head">
                <span class="model-name">${escapeHtml(item.label)}</span>
                ${item.tag ? `<span class="model-tag${item.vision ? " vision" : ""}">${escapeHtml(item.tag)}</span>` : ""}
                ${item.default ? '<span class="model-tag subtle">初始默认</span>' : ""}
              </span>
              <span class="model-note">${escapeHtml(item.note || "")}</span>
              <span class="model-check">${active ? icon("check") : ""}</span>
            </button>
          `;
        }).join("")}
      </div>
      ${supportsEffort() ? `
      <button class="effort-entry" type="button" data-effort-view>
        <span class="effort-glyph${effortEntry && effortEntry.id !== "low" ? " on" : ""}" aria-hidden="true"><i></i><i></i><i></i></span>
        <span class="effort-entry-copy">
          <strong>思考强度</strong>
          <small>${escapeHtml(effortEntry ? `${effortEntry.label} · ${effortEntry.note}` : "低 · 响应更快")}</small>
        </span>
        <span class="effort-current">${escapeHtml(effortEntry ? effortEntry.label : "")}</span>
        ${icon("chevron")}
      </button>` : ""}
      <p class="popover-foot">${escapeHtml(models.note || "")}</p>
    `;
  }

  function openModelPopover(view = "models") {
    const models = state.models;
    if (!models || !models.configured || !state.selection) {
      openSettings();
      return;
    }
    closePaperPopover();
    state.popoverView = view === "effort" && supportsEffort() ? "effort" : "models";
    state.popoverOpen = true;
    renderModelPopover();
    $("#modelPopover").classList.remove("hidden");
    $("#modelChip").setAttribute("aria-expanded", "true");
    renderModelChip();
    pushFocusTrap($("#modelPopover"), $("#modelPopover").querySelector(".model-row.selected, .effort-row.selected, .model-row, .effort-row"));
  }

  function closeModelPopover() {
    if (!state.popoverOpen) return;
    state.popoverOpen = false;
    const popover = $("#modelPopover");
    if (popover) popover.classList.add("hidden");
    const chip = $("#modelChip");
    if (chip) chip.setAttribute("aria-expanded", "false");
    renderModelChip();
    popFocusTrap(popover);
  }

  function toggleModelPopover() {
    if (state.popoverOpen) {
      closeModelPopover();
      return;
    }
    openModelPopover("models");
  }

  /* Paper size -------------------------------------------------------- */
  /* "" means auto: the server picks the smallest catalogue size that still
     fits every braille line at its physical width and row count. */

  function parseCustomPaper(value) {
    const match = CUSTOM_PAPER_RE.exec(String(value || "").trim());
    if (!match) return null;
    return { width: Number(match[1]), height: Number(match[2]) };
  }

  function mmLabel(value) {
    return String(Number(Number(value).toFixed(2)));
  }

  function customPaperProblem(width, height) {
    if (!Number.isFinite(width) || !Number.isFinite(height) || width <= 0 || height <= 0) {
      return "请填写长和宽，单位毫米。";
    }
    const shortSide = Math.min(width, height);
    const longSide = Math.max(width, height);
    if (shortSide < CUSTOM_MIN_SIDE) return "短边不能小于 148 mm（A5 宽度）。";
    if (longSide > CUSTOM_MAX_SIDE) return "长边不能大于 420 mm（A3 长度）。";
    return "";
  }

  function customThicknessProblem(value) {
    if (!Number.isFinite(value) || value <= 0) return "请填写板厚，单位毫米。";
    if (value < PLATE_THICKNESS_MIN || value > PLATE_THICKNESS_MAX) {
      return "板厚需在 1–2 mm 之间；更薄撑不住 0.8 mm 浮雕，更厚请用默认 3 mm 底板。";
    }
    return "";
  }

  function paperEntry(id) {
    const custom = parseCustomPaper(id);
    if (custom) {
      const thickness = mmLabel(state.thickness);
      return {
        id,
        label: `自定义 ${custom.width}×${custom.height}×${thickness}`,
        note: `${custom.width} × ${custom.height} × ${thickness}`,
        custom: true,
      };
    }
    return PAPER_CHOICES.find((item) => item.id === id) || PAPER_CHOICES[0];
  }

  function savePaper(value) {
    try {
      window.localStorage.setItem(PAPER_KEY, value);
    } catch (error) {
      /* Private mode: the choice still applies to this session. */
    }
  }

  function saveThickness(value) {
    try {
      window.localStorage.setItem(PLATE_THICKNESS_KEY, mmLabel(value));
    } catch (error) {
      /* Private mode: the choice still applies to this session. */
    }
  }

  function renderPaperChip() {
    const chip = $("#paperChip");
    if (!chip) return;
    const entry = paperEntry(state.paper);
    const label = entry.id ? entry.label : "自动纸张";
    const text = $("#paperChipText");
    if (text) text.textContent = label;
    else chip.textContent = label;
    chip.title = entry.custom
      ? `自定义板材 ${entry.note} mm（长×宽×厚），打印按实际毫米出图`
      : entry.id
        ? `板材 ${entry.label}（${entry.note} mm）`
        : "按中文盲文的行数与宽度自动选纸";
    chip.classList.toggle("active", Boolean(entry.id) || state.paperOpen);
  }

  function renderPaperPopover() {
    const grid = $("#paperOptions");
    if (!grid) return;
    grid.innerHTML = PAPER_CHOICES.map((item) => {
      const active = item.id === state.paper;
      return `
        <button class="paper-option${active ? " selected" : ""}" type="button" aria-pressed="${active}" data-paper="${escapeHtml(item.id)}">
          <strong>${escapeHtml(item.label)}</strong>
          <small>${escapeHtml(item.note)}</small>
        </button>`;
    }).join("");
    syncCustomPaperFields();
  }

  function syncCustomPaperFields() {
    const block = document.querySelector(".paper-custom");
    const width = $("#paperCustomW");
    const height = $("#paperCustomH");
    const thickness = $("#paperCustomT");
    const custom = parseCustomPaper(state.paper);
    if (block) block.classList.toggle("is-active", Boolean(custom));
    if (thickness) thickness.value = mmLabel(state.thickness);
    if (!width || !height) return;
    if (custom) {
      if (!width.value) width.value = mmLabel(custom.width);
      if (!height.value) height.value = mmLabel(custom.height);
    }
  }

  function applyCustomPaper() {
    const widthInput = $("#paperCustomW");
    const heightInput = $("#paperCustomH");
    const thicknessInput = $("#paperCustomT");
    const hint = $("#paperCustomHint");
    const width = Number(widthInput?.value);
    const height = Number(heightInput?.value);
    const thickness = Number(thicknessInput?.value);
    const problem = customPaperProblem(width, height) || customThicknessProblem(thickness);
    if (problem) {
      if (hint) {
        hint.textContent = problem;
        hint.classList.add("warn");
      }
      toast(problem, true);
      const field = customPaperProblem(width, height) ? widthInput : thicknessInput;
      field?.focus();
      return;
    }
    if (hint) {
      hint.classList.remove("warn");
      hint.textContent = "长与宽：短边不小于 148 mm，长边不超过 420 mm；板厚 1–2 mm。按实际毫米出图，不缩放盲文点。";
    }
    state.thickness = Math.round(thickness * 10) / 10;
    saveThickness(state.thickness);
    choosePaper(`自定义${mmLabel(width)}×${mmLabel(height)}`);
  }

  function openPaperPopover() {
    closeModelPopover();
    state.paperOpen = true;
    renderPaperPopover();
    const popover = $("#paperPopover");
    if (popover) popover.classList.remove("hidden");
    const chip = $("#paperChip");
    if (chip) chip.setAttribute("aria-expanded", "true");
    renderPaperChip();
    pushFocusTrap(popover, popover && popover.querySelector(".paper-option.selected, .paper-option"));
  }

  function closePaperPopover() {
    if (!state.paperOpen) return;
    state.paperOpen = false;
    const popover = $("#paperPopover");
    if (popover) popover.classList.add("hidden");
    const chip = $("#paperChip");
    if (chip) chip.setAttribute("aria-expanded", "false");
    renderPaperChip();
    popFocusTrap(popover);
  }

  function togglePaperPopover() {
    if (state.paperOpen) {
      closePaperPopover();
      return;
    }
    openPaperPopover();
  }

  function choosePaper(id) {
    if (id !== "" && !PAPER_IDS.has(id) && !parseCustomPaper(id)) return;
    state.paper = id;
    savePaper(state.paper);
    closePaperPopover();
    const entry = paperEntry(state.paper);
    const message = entry.custom
      ? `已切到自定义板材 ${entry.note} mm（长×宽×厚）`
      : entry.id
        ? `板材已切换为 ${entry.label}（${entry.note} mm）`
        : "已改回自动选纸：按中文盲文的行数与宽度选最小规格";
    toast(message);
    if (window.touchlearnVoice && window.touchlearnVoice.isOn && window.touchlearnVoice.isOn()) {
      window.touchlearnVoice.announce(message);
    }
  }

  function chooseModel(id) {
    const entry = modelEntry(id);
    if (!entry || !state.selection) return;
    state.selection = { ...state.selection, model: String(entry.id) };
    saveSelection(state.selection);
    closeModelPopover();
    const visionHint = entry.vision ? "；读图请求也会优先用它" : "";
    toast(`已切换到 ${entry.label}${visionHint}`);
  }

  function chooseEffort(id) {
    const entry = effortOptions().find((item) => item.id === id);
    if (!entry || !state.selection) return;
    state.selection = { ...state.selection, effort: String(entry.id) };
    saveSelection(state.selection);
    closeModelPopover();
    toast(`思考强度已设为「${entry.label}」`);
  }

  async function submitLogin(event) {
    event.preventDefault();
    if (state.authBusy) return;
    const error = $("#loginError");
    const button = $("#loginBtn");
    const kind = state.authTab;
    const value = authValue(kind);
    const code = $("#loginCode").value.replace(/\D/g, "").slice(0, 6);
    error.classList.add("hidden");
    if (!authValid(kind, value)) {
      showLoginError(kind === "email" ? "请输入有效的邮箱地址。" : "请输入 11 位手机号。");
      return;
    }
    if (code.length !== 6) {
      showLoginError("请输入 6 位验证码；没有收到可以先点「获取验证码」。");
      return;
    }
    state.authBusy = true;
    button.disabled = true;
    button.textContent = "验证中…";
    try {
      const payload = await fetchJSON("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ kind, value, code }),
      });
      state.user = payload.user || null;
      state.devCode = "";
      showDevCode("");
      $("#loginCode").value = "";
      hideLogin();
      renderAccountButton();
      toast(`欢迎，${(state.user && state.user.display_name) || "朋友"}`);
      state.bootstrapped = false;
      await refreshHealth();
    } catch (err) {
      showLoginError(err.message || "验证码不正确。");
    } finally {
      state.authBusy = false;
      button.disabled = false;
      button.textContent = "登录 / 注册";
    }
  }

  async function logout() {
    try {
      await fetchJSON("/api/auth/logout", { method: "POST" });
    } catch (error) {
      /* the reload below still clears the UI */
    }
    state.user = null;
    closeSheets();
    location.reload();
  }

  /* ------------------------------------------------------------------ */
  /* Composer                                                            */
  /* ------------------------------------------------------------------ */

  function updateSend() {
    const button = $("#sendBtn");
    const text = $("#promptInput").value.trim();
    button.disabled = state.sending || (!text && !state.files.length);
  }

  function resizeComposer() {
    const input = $("#promptInput");
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, 150)}px`;
  }

  function renderAttachments() {
    const bar = $("#attachmentBar");
    if (!state.files.length) {
      bar.innerHTML = "";
      bar.classList.add("hidden");
      return;
    }
    bar.classList.remove("hidden");
    bar.innerHTML = state.files.map((file, index) => `
      <span class="file-chip">
        <span class="ext">${escapeHtml(fileExt(file.name).replace(".", "").toUpperCase() || "FILE")}</span>
        <span class="name" title="${escapeHtml(file.name)}">${escapeHtml(file.name)}</span>
        <button type="button" data-remove-file="${index}" aria-label="移除 ${escapeHtml(file.name)}">×</button>
      </span>
    `).join("");
  }

  function addFiles(fileList) {
    const incoming = Array.from(fileList || []);
    for (const file of incoming) {
      const ext = fileExt(file.name);
      if (!ALLOWED.has(ext)) {
        toast(`不支持 ${ext || "该文件"}。可上传图片、PDF、Word、PPT、Excel、TXT、CSV、HTML、RTF、STL 或 OBJ。`, true);
        continue;
      }
      if (state.files.length >= MAX_FILES) {
        toast(`一次最多添加 ${MAX_FILES} 个文件。`, true);
        break;
      }
      if (file.size > MAX_FILE) {
        toast(`${file.name} 超过 30 MB 限制。`, true);
        continue;
      }
      const total = state.files.reduce((sum, item) => sum + item.size, 0) + file.size;
      if (total > MAX_TOTAL) {
        toast("文件总大小超过 80 MB 限制。", true);
        continue;
      }
      if (state.files.some((item) => item.name === file.name && item.size === file.size && item.lastModified === file.lastModified)) {
        continue;
      }
      state.files.push(file);
    }
    renderAttachments();
    updateSend();
  }

  function clearComposer() {
    state.files = [];
    $("#promptInput").value = "";
    renderAttachments();
    resizeComposer();
    updateSend();
  }

  function prefillComposer(prompt) {
    const input = $("#promptInput");
    const marker = prompt.indexOf("@@");
    const text = marker >= 0 ? prompt.slice(0, marker) + prompt.slice(marker + 2) : prompt;
    input.value = text;
    resizeComposer();
    updateSend();
    input.focus();
    const caret = marker >= 0 ? marker : text.length;
    input.setSelectionRange(caret, caret);
    toast(marker >= 0 ? "已填入输入框，请在 y= 后填写你的函数。" : "已填入输入框，可修改后发送。");
  }

  function missingFunctionExpression(text) {
    return /\b(?:y|f\s*\(\s*x\s*\))\s*=\s*(?:$|[\s，,。；;]*(?:做成|生成|画出?|绘制|$))/i.test(text);
  }

  function selectedModes() {
    const active = $$(".mode-option.is-active")
      .map((button) => button.dataset.mode)
      .filter((mode) => mode === "tactile" || mode === "model3d" || mode === "reconstruct");
    return active.length ? Array.from(new Set(active)) : ["tactile"];
  }

  function saveGenerationModes(modes) {
    state.generationModes = modes.slice();
    try {
      window.localStorage.setItem(GENERATION_MODES_KEY, JSON.stringify(state.generationModes));
    } catch (error) {
      /* private mode / storage disabled: the in-memory choice still works */
    }
    applyGenerationModes();
  }

  function applyGenerationModes() {
    const modes = state.generationModes.length ? state.generationModes : ["tactile"];
    $$(".mode-option").forEach((button) => {
      const active = modes.includes(button.dataset.mode);
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", active ? "true" : "false");
    });
    const input = $("#promptInput");
    if (input) {
      if (modes.includes("reconstruct")) {
        input.placeholder = "上传 1-4 张照片，说明想保留或调整什么，例如“保留羽毛纹理，把翅膀展开，高 120 毫米”…";
      } else {
        input.placeholder = modes.includes("model3d")
          ? "描述你想做的触觉教材或 3D 模型…"
          : "描述你想做的触觉教材…";
      }
    }
  }

  function toggleGenerationMode(mode) {
    if (mode !== "tactile" && mode !== "model3d" && mode !== "reconstruct") return;
    const current = selectedModes();
    const next = current.includes(mode) ? current.filter((item) => item !== mode) : [...current, mode];
    if (!next.length) {
      toast("至少保留一种输出：触觉教材、触觉 3D 模型或照片级重建。", true);
      return;
    }
    saveGenerationModes(next);
  }

  function handleSubmit(event) {
    event.preventDefault();
    if (state.sending) return;
    const text = $("#promptInput").value.trim();
    const files = state.files.slice();
    if (!text && !files.length) {
      toast("先描述你的需求，或添加一个文件。", true);
      return;
    }
    if (!files.length && missingFunctionExpression(text)) {
      toast("请在 y= 后面填写函数解析式，例如 y=x^2-2x-4。", true);
      $("#promptInput").focus();
      return;
    }
    const request = { subject: "auto", text, generation_modes: selectedModes() };
    if (state.pendingTemplate) {
      request.template = state.pendingTemplate;
      state.pendingTemplate = "";
    }
    clearComposer();
    runTurn(request, { userText: text, files });
  }

  /* ------------------------------------------------------------------ */
  /* One analysis turn                                                   */
  /* ------------------------------------------------------------------ */

  function draftIntro(draft) {
    // Follow-ups edit the previous draft.  Saying what was carried over makes
    // the retained context visible instead of looking like a fresh guess.
    const context = (draft.fields && draft.fields.context) || {};
    const carried = Array.isArray(context.carried_fields) ? context.carried_fields.filter(Boolean) : [];
    const body = draftIntroBody(draft);
    if (!carried.length) return body;
    const shown = carried.slice(0, 4).join("；");
    return `${body}（本轮在上一张草稿上继续：${shown}。）`;
  }

  function draftIntroBody(draft) {
    if (draft.subject === "function") {
      return draft.ready
        ? "我识别到这是一张函数图像。解析式和视窗已经填好，关键点由确定性几何引擎计算；请核对后再生成。"
        : "我识别到函数图像需求，但还缺少可靠的解析式。请在草稿里补上，或重新上传更清晰的图片。";
    }
    if (draft.subject === "robot") {
      if (!draft.output_mode) {
        return "我读到了机械臂结构。请先选择输出形态：缩小成立体模型，还是做成浮雕触觉板（最短边 A5）。";
      }
      return draft.ready
        ? "我读到了机械臂结构，参数在下面。确认后我会生成可直接切片的 STL。"
        : "我读到了机械臂，但还需要补充参数。";
    }
    if (draft.subject === "mesh") {
      return draft.ready
        ? "我已经读取了三维文件并检查网格。请选择缩放或轮廓浮雕参数。"
        : "三维文件读取有问题，请检查文件后重试。";
    }
    if (draft.subject === "scene") {
      const hasCircuit = draft.fields && draft.fields.circuit && typeof draft.fields.circuit === "object";
      if (!draft.ready) return "我还不能可靠地排出这张场景。请补充结构，或选择一个离线模板。";
      if (hasCircuit) {
        return "我把需求整理成了一张触觉场景草稿（A5 起，按复杂度自动放大到 A4/A3），并生成了可编辑电路。元件位置、开关状态和导线已预置，可以直接在图形编辑器里拖动，或输入一句话让智能体修改。";
      }
      return "我把需求整理成了一张触觉场景草稿（A5 起，按复杂度自动放大到 A4/A3）。请核对图块顺序、标签和连接关系。";
    }
    if (draft.subject === "document") {
      const fields = draft.fields || {};
      const stats = fields.document_stats || {};
      if (!draft.ready) {
        return "我读到的是要打印的正文，但这次没能排出可靠版面。请直接粘贴文字，或上传 PDF / Word / PPT / Excel / 图片，我会先提取正文与图片，再按中文盲文逐方转写。";
      }
      return `我把正文排成了 ${stats.paper || "A4"} 盲文文档，共 ${Number(stats.pages || 0)} 页，每行 ${Number(stats.cells_per_line || 0)} 方、行距 ${fmtNumber(stats.line_pitch_mm, 1)} mm。正文可以在这里直接修改；盲文由确定性编码器逐字转写，点径和间距不随文字缩放。`;
    }
    if (draft.subject === "reconstruct") {
      const fields = draft.fields || {};
      const status = fields.reconstruction || {};
      if (fields.sheet_blocked) {
        return "这张图看起来是多个视角拼在一张图里，但我没能自动拆分。整张图直接送去重建会被当成多个物体，所以这次先不提交。请把三视图拆成 2–4 张单独照片，或换一张背景干净、视角之间有空白间隔的拼图。";
      }
      if (!fields.image_count) {
        if (fields.generation_route === "text" && fields.text_route && fields.text_route.available) {
          return "这次没有照片。我已经把你的文字描述整理成建模要求，默认走“按文字重新生成”（文生3D）：生成的是按文字想象的新模型，外观不会和照片一致。想保留照片外观，请上传正面/侧面/背面照片后再确认。";
        }
        return "照片级三维重建需要至少一张照片。请上传 1-4 张同一物体的照片（正面、侧面、顶面各一张效果最好）；只有文字描述时请改用“触觉3D模型”。";
      }
      if (!status.configured) {
        return "照片已经收到，但服务端还没有配置三维重建接口（TOUCHLEARN_3D_KEY）。可以直接改用“触觉3D模型”由本地编译器建模，或配置密钥后重试。";
      }
      const viewNote = fields.sheet
        ? `检测到一张多视角拼图，已自动拆成 ${Number(fields.image_count || 0)} 个视角（${(fields.view_order || []).join(" / ") || "front/left/back"}），会按同一个物体做多视图重建。`
        : `我读到了 ${Number(fields.image_count || 0)} 张照片。`;
      return `${viewNote}重建计划：${fields.subject_text || fields.title || "按照片重建"}。请确认高度、底座和盲文名称；照片重建以照片为准，文字改写不会保证改变几何结构，需要按文字改结构请把重建方式切到“按文字重新生成”。`;
    }
    if (draft.subject === "model3d") {
      const fields = draft.fields || {};
      const plan = fields.generation || {};
      if (!draft.ready) {
        return `我读到了三维建模需求，但还不能可靠地排成模型：${plan.message || "请补充对象、部件和中文名称。"}`;
      }
      const summary = fields.summary || {};
      if (summary.kind === "solar_system") {
        return `我把需求排成了一个太阳系触觉展示模型：太阳 + ${Number(summary.planet_count || 0)} 颗行星，行星大小保持真实顺序（压缩后），名称按轨道顺序用中文盲文刻在底座外缘。确认后我会生成可切片的 STL${fields.companion_tactile ? "，并附一张触觉总览板" : ""}。`;
      }
      if (summary.kind === "generative") {
        return `我会把这段描述交给${summary.provider_label || "三维生成模型"} ${summary.model || ""}（${summary.quality || "high"} 质量），生成一个完整网格，再由本地统一加盲文标题、底座、前后方向和二维码位。确认后即可开始生成。`;
      }
      return `我把需求排成了一个触觉三维装配模型：${Number(summary.part_count || 0)} 个部件，带底座、支撑，名称优先直接刻在部件表面。确认后我会生成可切片的 STL${fields.companion_tactile ? "，并附一张触觉总览板" : ""}。`;
    }
    return "这类请求目前不能可靠地转成可触摸的 STL。我不会为了出图而编造结构。";
  }

  async function runTurn(request, { userText = "", files = [], echoUser = true, autoBuild = false } = {}) {
    if (state.sending) {
      toast("上一条还在处理，请稍等。", true);
      return;
    }
    state.sending = true;
    updateSend();
    const token = ++state.turn;
    if (echoUser) userMessage(userText, files);
    showConversation();
    const { wrap, body } = agentMessage();
    const wait = thinking(body, files.length ? `正在读取 ${files.length} 个文件并理解需求…` : "正在理解你的需求…");
    try {
      const payload = {
        subject: request.subject || "auto",
        text: request.text || "",
        generation_modes: request.generation_modes || selectedModes(),
      };
      if (request.template) payload.template = request.template;
      if (request.scene) payload.scene = request.scene;
      if (request.circuit) payload.circuit = request.circuit;
      // Empty means "auto": the backend picks the smallest paper that fits
      // every braille line, so only a concrete choice is sent.  The 1-2 mm
      // thickness belongs to the custom size; catalogue sizes keep 3 mm.
      if (state.paper) payload.paper = state.paper;
      if (parseCustomPaper(state.paper)) payload.thickness_mm = state.thickness;
      // Follow-up turns must not feel like a new conversation.  The previous
      // draft id lets the server reuse its photos; the compact history keeps
      // "这是同一人物的三视图" attached to the earlier description.
      if (state.lastDraft && state.lastDraft.id) payload.reuse_draft_id = state.lastDraft.id;
      const history = (state.history || []).filter(Boolean).slice(-6);
      if (history.length) payload.history = history;
      // The server validates these against its own catalog.  Only send them
      // when a model is actually configured, so an offline instance sees the
      // same request as before.
      if (state.models && state.models.configured && state.selection) {
        payload.model = state.selection.model;
        if (state.selection.effort) payload.effort = state.selection.effort;
      }
      payload.files = await Promise.all(files.map(async (file) => ({
        name: file.name,
        data: await base64FromFile(file),
      })));
      if (token !== state.turn) return;
      const result = await fetchJSON("/api/analyze", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (token !== state.turn) return;
      wait.remove();
      const draft = result.draft;
      state.lastRun = { request, files };
      state.lastDraft = draft;
      const said = String(userText || "").trim();
      if (echoUser && said && said !== "重新理解这份需求") {
        state.history = [...state.history, said].slice(-8);
      }
      agentText(body, draftIntro(draft));
      const card = renderDraftCard(body, draft, { request, files });
      if (autoBuild) {
        if (draft.ready) buildDraft(card, draft, { request, files }, { auto: true });
        else toast("已按你的选择重新理解；草稿还缺信息，请补全后再生成。", true);
      }
      scrollToEnd();
    } catch (error) {
      wait.remove();
      if (error instanceof AuthError) {
        agentText(body, "登录状态已失效。请在登录窗口用手机号或邮箱验证码重新登录。", true);
        showLogin();
      } else if (String(error.message || "").includes("不支持所选模型")) {
        const stale = state.selection ? state.selection.model : "";
        await loadProviders();
        const entry = state.selection ? modelEntry(state.selection.model) : null;
        const label = entry ? entry.label : ((state.selection && state.selection.model) || "初始默认");
        agentText(body, `原先选择的模型 ${stale} 已不在当前实例的可用列表里，已回退到 ${label}。请重试。`, true);
        retryRow(body, request, files);
      } else {
        agentText(body, `这次没有理解成功：${error.message || "未知错误"}`, true);
        retryRow(body, request, files);
      }
    } finally {
      state.sending = false;
      updateSend();
    }
  }

  /* ------------------------------------------------------------------ */
  /* Draft card                                                          */
  /* ------------------------------------------------------------------ */

  function confidenceLabel(value) {
    if (value >= 0.85) return "高置信度";
    if (value >= 0.6) return "中等置信度 · 请核对";
    return "低置信度 · 需要补充";
  }

  function field(label, control, full = false) {
    return `<label class="field${full ? " full" : ""}"><span>${escapeHtml(label)}</span>${control}</label>`;
  }

  function renderKeyPoints(points) {
    if (!Array.isArray(points) || !points.length) return "";
    return `
      <div class="table-scroll">
        <table class="data">
          <thead><tr><th>标记</th><th>类型</th><th>x</th><th>y</th></tr></thead>
          <tbody>${points.map((point) => `
            <tr>
              <td>${escapeHtml(point.label)}</td>
              <td>${escapeHtml(KEY_POINT_LABEL[point.kind] || point.kind)}</td>
              <td class="mono">${fmtNumber(point.x, 3)}</td>
              <td class="mono">${fmtNumber(point.y, 3)}</td>
            </tr>
          `).join("")}</tbody>
        </table>
      </div>
    `;
  }

  function renderFunctionFields(draft) {
    const fields = draft.fields || {};
    const autoWindow = fields.auto_window !== false;
    const windowWarnings = Array.isArray(fields.window_warnings) ? fields.window_warnings : [];
    const windowError = String(fields.window_error || "");
    const hasWindow = Number.isFinite(Number(fields.x_min)) && Number.isFinite(Number(fields.x_max))
      && Number.isFinite(Number(fields.y_min)) && Number.isFinite(Number(fields.y_max));
    const windowText = hasWindow
      ? `视窗 x∈[${fmtNumber(fields.x_min, 3)}, ${fmtNumber(fields.x_max, 3)}]，y∈[${fmtNumber(fields.y_min, 3)}, ${fmtNumber(fields.y_max, 3)}]${autoWindow ? " · 由解析式自动计算" : " · 手动视窗"}`
      : "视窗尚未计算；填写解析式后会自动更新。";
    const derived = autoWindow ? "readonly" : "";
    return `
      <div class="field-grid">
        ${field("函数解析式", `<input class="input mono" data-field="expression" type="text" spellcheck="false" autocapitalize="off" autocorrect="off" autocomplete="off" value="${escapeHtml(fields.expression || "")}" placeholder="例如 x^2-2x-3、2sin(x)+1 或 x^2+y^2=1">`, true)}
      </div>
      <label class="checkline">
        <input type="checkbox" data-field="auto_window" ${autoWindow ? "checked" : ""}>
        <span><strong>自动视窗</strong>：根据解析式的零点、极值和曲线范围自动计算 x / y 范围；修改解析式后立即重算。</span>
      </label>
      <div class="field-grid">
        ${field("x 最小", `<input class="input${autoWindow ? " is-derived" : ""}" data-field="x_min" type="number" inputmode="decimal" step="any" value="${escapeHtml(fields.x_min ?? "")}" ${derived}>`)}
        ${field("x 最大", `<input class="input${autoWindow ? " is-derived" : ""}" data-field="x_max" type="number" inputmode="decimal" step="any" value="${escapeHtml(fields.x_max ?? "")}" ${derived}>`)}
        ${field("y 最小", `<input class="input${autoWindow ? " is-derived" : ""}" data-field="y_min" type="number" inputmode="decimal" step="any" value="${escapeHtml(fields.y_min ?? "")}" ${derived}>`)}
        ${field("y 最大", `<input class="input${autoWindow ? " is-derived" : ""}" data-field="y_max" type="number" inputmode="decimal" step="any" value="${escapeHtml(fields.y_max ?? "")}" ${derived}>`)}
      </div>
      <div class="window-status${windowError || windowWarnings.length ? " error" : ""}" data-window-status>${escapeHtml(windowError || windowText)}</div>
      <div data-window-warnings>${windowWarnings.length ? `<div class="callout warn"><strong>视窗提示</strong><ul>${windowWarnings.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</ul></div>` : ""}</div>
      <div data-key-points>${renderKeyPoints(fields.key_points)}</div>
      <p class="hint-line">关键点由解析式自动计算。取消自动视窗后，x 必须成对填写；y 两项留空时仍会按当前 x 区间自动计算。</p>
    `;
  }

  function renderRobotFields(draft) {
    const fields = draft.fields || {};
    const spec = fields.spec || {};
    const lengths = Array.isArray(spec.link_lengths_mm) ? spec.link_lengths_mm : [];
    const longest = lengths.length ? Math.max(...lengths) : 40;
    const modeOptions = [];
    if (!draft.output_mode) modeOptions.push('<option value="">请选择输出形态</option>');
    modeOptions.push(`<option value="volumetric_model" ${draft.output_mode === "volumetric_model" ? "selected" : ""}>三维立体缩小模型</option>`);
    modeOptions.push(`<option value="tactile_plate" ${draft.output_mode === "tactile_plate" ? "selected" : ""}>浮雕触觉板（A5 起）</option>`);
    return `
      <div class="field-grid">
        <div class="field full"><span>已理解的描述</span><div class="readonly-value">${escapeHtml(fields.description || "使用快速参数构建，未提供文字描述。")}</div></div>
        ${field("自由度", `<select class="select" data-field="dof">${[3, 4, 5, 6, 7].map((dof) => `<option value="${dof}" ${Number(spec.dof) === dof ? "selected" : ""}>${dof} 轴</option>`).join("")}</select>`)}
        ${field("代表连杆长度 / mm", `<input class="input" data-field="link" type="number" min="8" step="1" value="${escapeHtml(fmtNumber(longest, 1))}">`)}
        ${field("末端执行器", `<select class="select" data-field="end_effector">
          <option value="gripper" ${spec.end_effector === "gripper" ? "selected" : ""}>两指夹爪</option>
          <option value="suction" ${spec.end_effector === "suction" ? "selected" : ""}>吸盘</option>
          <option value="none" ${spec.end_effector === "none" ? "selected" : ""}>无末端</option>
        </select>`)}
        ${field("输出形态", `<select class="select" data-field="output_mode">${modeOptions.join("")}</select>`)}
        <label class="field" data-mode-only="volumetric_model"><span>目标高度 / mm（立体）</span><input class="input" data-field="target_height" type="number" inputmode="decimal" min="30" max="220" step="5" value="${escapeHtml(fmtNumber(fields.target_height_mm || 135, 0))}"></label>
      </div>
      <p class="hint-line">修改代表连杆长度会按比例缩放整条运动链；未标注的尺寸都是比例化估算，不是工程测量。</p>
    `;
  }

  function renderSceneFields(draft) {
    const fields = draft.fields || {};
    const scene = fields.scene || null;
    const summary = fields.summary || {};
    const order = Array.isArray(summary.reading_order) ? summary.reading_order : [];
    const warnings = Array.isArray(fields.warnings) ? fields.warnings : [];
    if (!scene || !Array.isArray(scene.blocks) || !scene.blocks.length) {
      const suggestions = Array.isArray(fields.suggested_templates) && fields.suggested_templates.length
        ? fields.suggested_templates
        : state.templates.slice(0, 8);
      return `
        <div class="callout warn"><strong>还没有可排版的场景。</strong> 请补充图块组成和连接关系，或选择一个离线模板。智能体不会凭空编造结构。</div>
        ${suggestions.length ? `
          <p class="hint-line">这些模板不调用大模型，断网也能生成：</p>
          <div class="template-grid">
            ${suggestions.map((entry) => `
              <button class="template-card" type="button" data-template="${escapeHtml(entry.id)}">
                ${entry.thumbnail ? `<img class="template-thumb" src="${escapeHtml(entry.thumbnail)}?crop=content" alt="${escapeHtml(entry.label)} 预览" loading="lazy">` : ""}
                <strong>${escapeHtml(entry.label)}${entry.editor === "circuit" ? " · 可编辑" : ""}</strong>
                <small>${escapeHtml(entry.description || "")}</small>
              </button>
            `).join("")}
          </div>
        ` : ""}
      `;
    }
    const rows = order.map((item) => `
      <tr>
        <td class="mono">${escapeHtml(item.index)}</td>
        <td>${escapeHtml(item.label || item.id)}</td>
        <td>${escapeHtml(item.label_zh || "")}</td>
        <td>${escapeHtml(item.note || "—")}</td>
      </tr>
    `).join("");
    const circuit = fields.circuit && typeof fields.circuit === "object" ? fields.circuit : null;
    const previewSvg = typeof fields.scene_svg === "string" ? fields.scene_svg : "";
    const plateNames = (Array.isArray(scene.blocks) ? scene.blocks : [])
      .map((block) => String(block.label_zh || "").trim())
      .filter(Boolean);
    const plateFooters = (Array.isArray(scene.footer_lines) ? scene.footer_lines : [])
      .map((line) => String(line || "").trim())
      .filter(Boolean);
    const plateCaption = `
      <div class="braille-caption">
        <strong>板面盲文 · GF 0019 国家通用盲文</strong>
        <span>标题「${escapeHtml(scene.title_zh || "未设置")}」${scene.subtitle ? ` · 副标题「${escapeHtml(scene.subtitle)}」` : ""}${plateNames.length ? ` · 图块 ${plateNames.map((name) => `「${escapeHtml(name)}」`).join("、")}` : ""}${plateFooters.length ? ` · 页脚 ${plateFooters.slice(0, 2).map((line) => `「${escapeHtml(line)}」`).join("、")}` : ""}</span>
        <small>预览中的点阵是中文盲文，不是英文盲文。请按上面的中文标题和图块名理解，不要用拉丁字母表逐格硬读。</small>
      </div>
    `;
    const previewBlock = `
      <div class="scene-preview-frame">
        ${plateCaption}
        ${previewSvg || '<div class="scene-loading">正在准备图形预览…</div>'}
        <div class="scene-preview-open">
          <span>${circuit ? "元件位置、开关状态和导线已预置，可直接拖动或让智能体修改。" : "这是结构预览；电路示意图可以进入图形编辑器逐件调整。"}</span>
          ${circuit ? `<button class="btn sm primary" type="button" data-open-scene-editor>${icon("diagram")}打开图形编辑器</button>` : ""}
        </div>
      </div>
    `;
    return `
      ${previewBlock}
      <div class="field-grid">
        ${field("英文标题（网页与文件名）", `<input class="input" data-field="scene_title" type="text" maxlength="32" value="${escapeHtml(scene.title || "")}">`)}
        ${field("中文标题（板面与讲解）", `<input class="input" data-field="scene_title_zh" type="text" maxlength="40" value="${escapeHtml(scene.title_zh || "")}">`)}
      </div>
      ${rows ? `
        <div class="table-scroll">
          <table class="data">
            <thead><tr><th>编号</th><th>标签</th><th>中文</th><th>触摸说明</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      ` : ""}
      ${warnings.length ? `<div class="callout warn"><strong>排版提示</strong><ul>${warnings.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</ul></div>` : ""}
      <p class="hint-line">图块按阅读顺序自动编号；板面只凸起中文盲文和阿拉伯数字编号，英文标签仅用于网页与文件。位置和连接关系可触摸，绝对尺寸以打印设置为准。</p>
    `;
  }

  const DOCUMENT_BLOCK_LABEL = {
    heading: "小标题",
    paragraph: "段落",
    question: "题目",
    option: "选项",
    note: "注释",
    blank: "空行",
    page_break: "分页",
  };

  function renderDocumentLines(page) {
    const lines = page && Array.isArray(page.lines) ? page.lines : [];
    if (!lines.length) {
      return '<p class="hint-line">这一页没有正文行，排版可能出错了，请检查正文内容。</p>';
    }
    const shown = lines.slice(0, 60);
    const rows = shown.map((line, index) => `
      <tr>
        <td class="mono">${index + 1}</td>
        <td>${escapeHtml(DOCUMENT_BLOCK_LABEL[line.kind] || line.kind || "")}</td>
        <td class="mono">${Number(line.indent || 0)}</td>
        <td class="mono">${escapeHtml(line.text || "（空行）")}</td>
      </tr>
    `).join("");
    const more = lines.length > shown.length
      ? `<p class="hint-line">只列出前 ${shown.length} 行；完整内容在生成后的 braille_map.md 里逐行给出。</p>`
      : "";
    return `
      <div class="table-scroll">
        <table class="data">
          <thead><tr><th>行</th><th>类型</th><th>缩进 / 方</th><th>盲文源文本</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
      ${more}
    `;
  }

  function renderDocumentPages(pageCount, current) {
    const total = Math.max(1, Number(pageCount) || 1);
    const active = Math.min(Math.max(1, Number(current) || 1), total);
    if (total <= 1) return "";
    const options = [];
    for (let index = 1; index <= total; index += 1) {
      options.push(`<option value="${index - 1}" ${index === active ? "selected" : ""}>第 ${index} 页</option>`);
    }
    return options.join("");
  }

  function renderDocumentNotes(warnings, cleaning) {
    const substitutions = cleaning && cleaning.substitutions && typeof cleaning.substitutions === "object" ? cleaning.substitutions : {};
    const dropped = cleaning && cleaning.dropped && typeof cleaning.dropped === "object" ? cleaning.dropped : {};
    const substitutionItems = Object.keys(substitutions).slice(0, 8);
    const droppedItems = Object.keys(dropped);
    const warningNote = warnings.length
      ? `<div class="callout warn"><strong>排版提示（${warnings.length}）</strong><ul>${warnings.slice(0, 8).map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</ul>${warnings.length > 8 ? '<p class="hint-line">其余提示见生成后的 README 与合规报告。</p>' : ""}</div>`
      : "";
    const substitutionNote = substitutionItems.length
      ? `<div class="callout warn"><strong>已按盲文表确定性改写（${substitutionItems.length} 类）</strong><ul>${
        substitutionItems.map((key) => `<li>“${escapeHtml(key)}” 出现 ${Number(substitutions[key] || 0)} 次</li>`).join("")
      }</ul>${Object.keys(substitutions).length > substitutionItems.length ? '<p class="hint-line">其余改写项见生成后的 README 与 braille_map.md。</p>' : ""}</div>`
      : "";
    const droppedNote = droppedItems.length
      ? `<div class="callout warn"><strong>已移除不在盲文表内的字符</strong><ul>${
        droppedItems.slice(0, 8).map((key) => `<li>“${escapeHtml(key)}” × ${Number(dropped[key] || 0)}</li>`).join("")
      }</ul><p class="hint-line">这些字符不会出现在板上；如果必须保留，请先改成可转写的表述。</p></div>`
      : "";
    return warningNote + substitutionNote + droppedNote;
  }

  function documentFigureTemplates() {
    return (state.templates || []).filter((entry) => entry && (entry.circuit || entry.scene));
  }

  function renderFigureTemplateOptions() {
    const items = documentFigureTemplates();
    if (!items.length) return '<option value="">模板尚未加载</option>';
    return ['<option value="">选择内置图形…</option>'].concat(items.map((entry) => (
      `<option value="${escapeHtml(entry.id)}">${escapeHtml(entry.label)}${entry.editor === "circuit" ? " · 电路" : ""}</option>`
    ))).join("");
  }

  function figuresFromDocument(fields) {
    // Drafts created before the editable list existed only carry the confirmed
    // figure blocks inside the document spec.  Rebuild the editable list from
    // them so an untouched card cannot send an empty list and drop its figures.
    const blocks = fields && fields.document && Array.isArray(fields.document.blocks)
      ? fields.document.blocks
      : [];
    return blocks
      .filter((block) => block && block.type === "figure" && block.scene && typeof block.scene === "object")
      .map((block) => {
        const item = { scene: block.scene };
        if (block.text) item.text = block.text;
        if (Number.isFinite(Number(block.height_mm))) item.height_mm = Number(block.height_mm);
        return item;
      });
  }

  function documentFigureJson(fields) {
    const direct = fields && Array.isArray(fields.figures) ? fields.figures : [];
    const figures = direct.length ? direct : figuresFromDocument(fields);
    return figures.length ? JSON.stringify(figures, null, 2) : "";
  }

  function figureMarkerCount(text) {
    const matches = String(text || "").match(/^[ \t]*[\[【]{1,2}[ \t]*图[ \t]*\d{0,2}[ \t]*[\]】]{1,2}[ \t]*$/gm);
    return matches ? matches.length : 0;
  }

  function renderDocumentFigureStatus(summary, markerCount) {
    const list = Array.isArray(summary) ? summary : [];
    const pills = list.length
      ? list.map((item) => `<span class="pill">第 ${Number(item.page || 0)} 页 · ${escapeHtml(item.caption || item.figure_id || "图形")} · 高 ${fmtNumber(item.height_mm, 1)} mm · ${Number(item.blocks || 0)} 个图块</span>`).join("")
      : '<span class="pill">还没有图形</span>';
    let mismatch = "";
    if (markerCount !== undefined) {
      if (list.length > markerCount) {
        mismatch = `<p class="hint-line">正文有 ${markerCount} 处“图”标记，图形 ${list.length} 张；多出的图形按顺序追加到文末。</p>`;
      } else if (markerCount > list.length) {
        mismatch = `<p class="hint-line">正文有 ${markerCount} 处“图”标记，只有 ${list.length} 张图形；没有对应图形的标记会被跳过。</p>`;
      }
    }
    return `<div class="draft-summary">${pills}</div>${mismatch}`;
  }

  function renderDocumentFields(draft) {
    const fields = draft.fields || {};
    const stats = fields.document_stats || {};
    const cleaning = fields.document_cleaning || {};
    const warnings = Array.isArray(fields.document_warnings) ? fields.document_warnings : [];
    const text = typeof fields.document_text === "string" ? fields.document_text : "";
    if (!fields.document || !text) {
      const failure = typeof fields.document_error === "string" ? fields.document_error.trim() : "";
      if (failure) {
        return `
        <div class="callout bad"><strong>这次没能排出可靠版面。</strong> ${escapeHtml(failure)}</div>
        <p class="hint-line">文字和图形已经读到，但当前纸张放不下。可以换更大的纸张（至少 A5），或删减正文后重试；盲文点径和行距是固定物理尺寸，不会为了塞下内容而缩小。</p>
      `;
      }
      return `
        <div class="callout bad"><strong>还没有可排版的正文。</strong> 请粘贴文字，或上传 PDF / Word / PPT / Excel / 图片；扫描件会由视觉模型逐页转写，未配置视觉模型时无法识别图片里的文字。</div>
        <p class="hint-line">盲文文档按行排版：每方是一个声母、韵母或声调符号。点径、行距和方距是固定物理尺寸，不会因为文字多就被压缩。</p>
      `;
    }
    const pages = Number(stats.pages || 1);
    const firstPage = Array.isArray(fields.document_pages) ? fields.document_pages[0] : null;
    const figureSummary = Array.isArray(fields.document_figures) ? fields.document_figures : [];
    return `
      <div class="field-grid">
        ${field("标题（每页页眉；只允许 24 字内）", `<input class="input" data-field="document_title" type="text" maxlength="24" value="${escapeHtml(fields.title || "")}">`)}
        ${field("副标题", `<input class="input" data-field="document_subtitle" type="text" maxlength="32" value="${escapeHtml(fields.subtitle || "")}">`)}
      </div>
      <label class="field full"><span>正文（可直接修改，改完自动重新排版）</span>
        <textarea class="textarea mono" data-field="document_text" rows="12" spellcheck="false">${escapeHtml(text)}</textarea>
      </label>
      <details class="mini" data-figure-panel ${figureSummary.length ? "open" : ""}>
        <summary>触觉图形 · ${figureSummary.length} 张（题目里的电路、几何、结构、函数图）</summary>
        <div class="mini-body">
          <p class="hint-line">在正文里单独一行写 <code>[[图]]</code>，图形就排在那个位置；多个图形按标记顺序一一对应，多余的追加到文末。图形支持 <code>{"circuit": …}</code>、<code>{"scene": …}</code>、<code>{"roadmap": …}</code> 或 <code>{"template": "模板名"}</code>，可选 <code>text</code> 图注和 <code>height_mm</code> 高度（40–160 mm）。</p>
          <div class="field-grid">
            <label class="field"><span>内置图形模板</span>
              <select class="select" data-field="figure_template">${renderFigureTemplateOptions()}</select>
            </label>
            <div class="field"><span>操作</span>
              <button class="btn" type="button" data-figure-add>添加这张图</button>
            </div>
          </div>
          ${field("图形列表（JSON 数组或单个对象；留空表示不插图）", `<textarea class="textarea mono" data-field="document_figures" rows="6" spellcheck="false" placeholder='[{"template": "circuit-lamp", "text": "照明电路"}]'>${escapeHtml(documentFigureJson(fields))}</textarea>`, true)}
          <div data-figure-status>${renderDocumentFigureStatus(figureSummary, figureMarkerCount(text))}</div>
        </div>
      </details>
      <div class="draft-summary" data-document-stats>
        <span class="pill">纸张 · ${escapeHtml(stats.paper || "自动")}</span>
        <span class="pill">${pages} 页</span>
        <span class="pill">每行 ${Number(stats.cells_per_line || 0)} 方</span>
        <span class="pill">行距 ${fmtNumber(stats.line_pitch_mm, 1)} mm</span>
        <span class="pill">方距 ${fmtNumber(stats.cell_pitch_mm, 1)} mm</span>
      </div>
      <div class="document-toolbar">
        <label class="inline-field"><span>预览页</span>
          <select class="select" data-field="document_page" ${pages <= 1 ? "disabled" : ""}>${renderDocumentPages(pages, 1)}</select>
        </label>
        <span class="window-status" data-document-status>第 1 / ${pages} 页 · ${Number((firstPage && firstPage.line_count) || 0)} 行</span>
      </div>
      <div class="scene-preview-frame">
        <div class="document-preview" data-document-preview>${typeof fields.document_svg === "string" ? fields.document_svg : ""}</div>
      </div>
      <div data-document-lines>${renderDocumentLines(firstPage)}</div>
      <div data-document-notes>${renderDocumentNotes(warnings, cleaning)}</div>
      <p class="hint-line">大模型只负责读取和整理文字；每一方盲文、每个点的坐标由确定性编码器计算。图形整块排入、不跨页，点径和线宽不随版面缩放。文字多时自动分页，不会压小行距；需要更大字面请换 A4 / A3，仍不够就按章节拆分文件。生成后每页是一个独立 STL。</p>
    `;
  }

  function renderMeshFields(draft) {
    const fields = draft.fields || {};
    const info = fields.mesh_info || {};
    return `
      <div class="field-grid">
        <div class="field full"><span>三维文件</span><div class="readonly-value mono">${escapeHtml(fields.mesh_name || "未读取")}</div></div>
        ${field("三角面", `<div class="readonly-value mono">${escapeHtml(info.triangles ?? "—")}</div>`)}
        ${field("水密", `<div class="readonly-value">${info.watertight ? "是" : "否"}</div>`)}
        ${field("包围盒 / mm", `<div class="readonly-value mono">${escapeHtml(Array.isArray(info.bounds_mm) ? info.bounds_mm.map((value) => fmtNumber(value, 1)).join(" × ") : "—")}</div>`, true)}
        ${field("输出形态", `<select class="select" data-field="output_mode">
          <option value="volumetric_model" ${draft.output_mode === "volumetric_model" ? "selected" : ""}>缩放为立体模型</option>
          <option value="silhouette_relief" ${draft.output_mode === "silhouette_relief" ? "selected" : ""}>轮廓浮雕（A5 起）</option>
        </select>`)}
        <label class="field" data-mode-only="volumetric_model"><span>目标高度 / mm</span><input class="input" data-field="target_height" type="number" inputmode="decimal" min="20" max="220" step="5" value="${escapeHtml(fmtNumber(fields.target_height_mm || 120, 0))}"></label>
        <label class="field" data-mode-only="silhouette_relief"><span>浮雕分辨率 / mm</span><input class="input" data-field="resolution" type="number" inputmode="decimal" min="0.6" max="3" step="0.1" value="${escapeHtml(fmtNumber(fields.resolution_mm || 1, 1))}"></label>
      </div>
      ${info.watertight === false ? '<div class="callout warn"><strong>网格不是水密。</strong> 可以生成 STL，但合规报告会标记失败项；建议先在 CAD 中修复。</div>' : ""}
      <p class="hint-line">轮廓浮雕只做投影，不恢复内部结构、标签和隐藏特征。</p>
    `;
  }

  function renderModel3DFields(draft) {
    const fields = draft.fields || {};
    const summary = fields.summary || {};
    const braille = fields.braille || {};
    const labels = Array.isArray(braille.labels) ? braille.labels : [];
    const isSolar = summary.kind === "solar_system";
    const isGenerative = summary.kind === "generative";
    const planets = Array.isArray(summary.planets) ? summary.planets : [];
    const parts = Array.isArray(summary.parts) ? summary.parts : [];
    const shapeLabel = { sphere: "球体", cylinder: "圆柱", box: "长方体", cone: "圆锥", frustum: "圆台", tube: "空心圆管", torus: "圆环", plate: "薄板", profile: "轮廓拉伸体" };
    const rows = isSolar
      ? planets.map((item, index) => `
          <tr>
            <td class="mono">${index + 1}</td>
            <td>${escapeHtml(item.name_zh || item.name_en || "")}</td>
            <td class="mono">${fmtNumber(item.radius_mm, 1)}</td>
            <td class="mono">${fmtNumber(item.orbit_mm, 1)}</td>
          </tr>`).join("")
      : parts.map((item, index) => `
          <tr>
            <td class="mono">${index + 1}</td>
            <td>${escapeHtml(item.name_zh || "")}</td>
            <td>${escapeHtml(shapeLabel[item.shape] || item.shape || "")}</td>
            <td class="mono">${escapeHtml(Array.isArray(item.position) ? item.position.map((value) => fmtNumber(value, 1)).join(" / ") : "—")}</td>
          </tr>`).join("");
    const table = isGenerative ? "" : rows
      ? `<div class="table-scroll"><table class="data">
          <thead><tr><th>顺序</th><th>${isSolar ? "行星" : "部件"}</th><th>${isSolar ? "半径 / mm" : "形状"}</th><th>${isSolar ? "轨道半径 / mm" : "相对位置"}</th></tr></thead>
          <tbody>${rows}</tbody>
        </table></div>`
      : "";
    const brailleList = labels.length
      ? `<ul class="braille-list">${labels.map((item) => `
          <li>
            <b>${escapeHtml(item.text || "")}</b>
            <span class="mono">${escapeHtml((item.pinyin || []).join(" "))}</span>
            <span>${fmtNumber(item.width_mm, 1)} mm</span>
            <span class="mono">${escapeHtml((item.cells || []).map((cell) => (cell || []).join("-")).join(" / "))}</span>
          </li>`).join("")}</ul>`
      : '<div class="callout warn">这个模型还没有中文盲文名称。请补充对象名称后重新理解。</div>';
    const heightField = isSolar ? "" : isGenerative
      ? field(
        "打印高度 / mm",
        `<input class="input" data-field="height_mm" type="number" inputmode="decimal" min="60" max="200" step="5" value="${escapeHtml(fmtNumber(fields.height_mm || 120, 0))}">`,
      )
      : field(
        "目标高度 / mm",
        `<input class="input" data-field="target_height_mm" type="number" inputmode="decimal" min="40" max="220" step="5" value="${escapeHtml(fmtNumber(fields.target_height_mm || 120, 0))}">`,
      );
    const titleField = isGenerative
      ? field(
        "盲文标题",
        `<input class="input" data-field="title" type="text" maxlength="6" value="${escapeHtml(fields.title || "")}">`,
      )
      : "";
    const baseField = isGenerative
      ? field(
        "底座形状",
        `<select class="input" data-field="base">
          <option value="disc" ${fields.base === "disc" ? "selected" : ""}>圆形</option>
          <option value="rounded_rect" ${fields.base === "rounded_rect" ? "selected" : ""}>圆角矩形</option>
        </select>`,
      )
      : "";
    const generationLine = isGenerative
      ? `<p class="hint-line">生成模型：${escapeHtml(summary.provider_label || summary.provider || "三维服务")} · ${escapeHtml(summary.model || "默认")} · ${escapeHtml(summary.quality || "high")} 质量。文字只描述物体本身；标题、底座、前后方向、盲文和二维码位由本地统一后处理。</p>`
      : "";
    return `
      <div class="field-grid">
        ${field("模型类型", `<div class="readonly-value">${isSolar ? "太阳系展示模型" : isGenerative ? "生成式完整网格" : "部件装配模型"}</div>`)}
        ${field("盲文标准", `<div class="readonly-value">GF 0019-2018 · ${labels.length} 处标注</div>`)}
        ${titleField}
        ${heightField}
        ${baseField}
      </div>
      ${table}
      <p class="hint-line">${isSolar ? "行星直径只有 9–25 mm，名称按离太阳由近到远的顺序刻在底座外缘；从正面标题牌左侧起绕底座摸读。" : isGenerative ? "主体由三维生成模型一次输出，不再用基础几何体拼装；部件名不再刻到模型表面，只保留标题牌、底座图例和统一的前后方向。" : "部件按相对大小和位置装配，底部有底座与支撑柱；名称优先直接刻在部件表面，过小或没有合适平面的部件按编号刻在底座图例上。"}</p>
      ${isGenerative ? "" : `<label class="check-line">
        <input type="checkbox" data-field="companion_tactile" ${fields.companion_tactile ? "checked" : ""}>
        <span>同时生成一张触觉总览板，先摸整体方位，再摸 3D 模型</span>
      </label>`}
      <div class="braille-box">
        <strong>中文盲文标注（GF 0019-2018）</strong>
        ${brailleList}
      </div>
      ${generationLine}
      <p class="hint-line">${isGenerative ? "生成网格不是测量数据；高度按目标缩放，开放边会在合规报告里标出，切片前需要修复。" : "模型由本地确定性编译器生成：大模型只描述部件、相对大小和位置，毫米尺寸、轨道、支撑和盲文点位由编译器计算，保证可复现和可打印。"}</p>
    `;
  }

  function renderReconstructFields(draft) {
    const fields = draft.fields || {};
    const status = fields.reconstruction || {};
    const plan = fields.plan || {};
    const labels = Array.isArray(fields.labels) ? fields.labels.slice(0, 3) : [];
    const braille = fields.braille || {};
    const brailleLabels = Array.isArray(braille.labels) ? braille.labels : [];
    const keep = Array.isArray(fields.keep_features) ? fields.keep_features : [];
    const changes = Array.isArray(fields.changes) ? fields.changes : [];
    const imageCount = Number(fields.image_count || 0);
    const route = fields.generation_route === "text" ? "text" : "photo";
    const textRoute = fields.text_route || {};
    const textAvailable = Boolean(textRoute.available);
    const viewOrder = Array.isArray(fields.view_order) ? fields.view_order : [];
    const photoLabel = fields.sheet
      ? `${imageCount} 个视角（${viewOrder.join(" / ") || "front/left/back"}）`
      : imageCount
        ? `${imageCount} 张`
        : "尚未上传";
    const routeNote = route === "text"
      ? "按文字重新生成会交给文生 3D，不再使用照片；外观、比例和细节都会与照片不同，但结构会按文字调整。"
      : changes.length
        ? "照片重建以照片为准，当前接口不会按文字改变几何结构；下面的“按要求调整”只会写进计划与报告。需要真的改结构，请切换到“按文字重新生成”。"
        : "照片重建保留照片里的外观；高度、底座和盲文由本地确定性后处理添加。";
    const rows = [];
    for (let index = 0; index < 3; index += 1) {
      const item = labels[index] || { text: "", target: "" };
      rows.push(`
        <tr>
          <td class="mono">${index + 1}</td>
          <td><input class="input" data-label-text="${index}" maxlength="3" placeholder="${index === 0 ? "必填，如：小鸟" : "可选"}" value="${escapeHtml(item.text || "")}"></td>
          <td><input class="input" data-label-target="${index}" placeholder="如：左翼 / 尾羽" value="${escapeHtml(item.target || "")}"></td>
        </tr>`);
    }
    const brailleList = brailleLabels.length
      ? `<ul class="braille-list">${brailleLabels.map((item) => `
          <li>
            <b>${escapeHtml(item.text || "")}</b>
            <span class="mono">${escapeHtml((item.pinyin || []).join(" "))}</span>
            <span>${fmtNumber(item.width_mm, 1)} mm</span>
          </li>`).join("")}</ul>`
      : '<p class="hint-line">生成前会按你填写的名称编码中文盲文。</p>';
    const list = (items, empty) => items.length
      ? `<ul>${items.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</ul>`
      : `<span>${empty}</span>`;
    return `
      <div class="field-grid">
        ${field("盲文标题", `<input class="input" data-field="title" maxlength="6" value="${escapeHtml(fields.title || "")}">`)}
        ${field("重建对象", `<div class="readonly-value">${escapeHtml(fields.subject_text || fields.title || "按照片重建")}</div>`)}
        ${field("打印高度 / mm", `<input class="input" data-field="height_mm" type="number" inputmode="decimal" min="60" max="200" step="5" value="${escapeHtml(fmtNumber(fields.height_mm || 120, 0))}">`)}
        ${field("底座形状", `<select class="select" data-field="base">
          <option value="disc" ${fields.base !== "rounded_rect" ? "selected" : ""}>圆形 + 前舌</option>
          <option value="rounded_rect" ${fields.base === "rounded_rect" ? "selected" : ""}>圆角矩形 + 前舌</option>
        </select>`)}
        ${field("重建方式", `<select class="select" data-field="generation_route">
          <option value="photo" ${route === "photo" ? "selected" : ""}>照片重建（保留照片外观）</option>
          <option value="text" ${route === "text" ? "selected" : ""} ${textAvailable ? "" : "disabled"}>按文字重新生成（外观会变）${textAvailable ? "" : " · 未配置"}</option>
        </select>`)}
        ${field("照片", `<div class="readonly-value">${escapeHtml(photoLabel)}</div>`)}
        ${field("重建服务", `<div class="readonly-value">${escapeHtml(status.label || status.provider || "未配置")}${status.configured ? " · 已配置" : " · 未配置"}</div>`)}
      </div>
      <div class="callout ${!status.configured || route === "text" || (changes.length && route === "photo") ? "warn" : ""}">
        <strong>${!status.configured ? "还缺重建接口" : route === "text" ? "文字重新生成 · 不使用照片" : fields.sheet ? "多视图重建" : "照片级重建"}</strong><br>
        ${escapeHtml(!status.configured ? (status.message || "请配置 TOUCHLEARN_3D_KEY，或改用触觉 3D 模型。") : routeNote)}
      </div>
      <table class="data">
        <thead><tr><th>顺序</th><th>盲文名称（1–3 字）</th><th>指向部位</th></tr></thead>
        <tbody>${rows.join("")}</tbody>
      </table>
      <div class="field-grid">
        ${field("必须保留", list(keep, "按照片原样保留"))}
        ${field("按要求调整", list(changes, "没有额外几何调整"))}
      </div>
      <label class="check-line">
        <input type="checkbox" data-field="companion_tactile" ${fields.companion_tactile ? "checked" : ""}>
        <span>同时生成一张触觉总览板，先摸特征名称与阅读顺序</span>
      </label>
      <div class="braille-box">
        <strong>中文盲文标注（GF 0019-2018）</strong>
        ${brailleList}
      </div>
      <p class="hint-line">多视角拼图会在本地自动拆成 front/left/back 等视角，并按多视图重建同一个物体；如果拆分失败，系统会停止提交并提示你分开上传。照片重建不能保证按文字改几何，需要改结构时请切换到“按文字重新生成”。重建会同时输出保留颜色的 GLB，以及带底座、盲文标题和图例的 STL。高度、底座和盲文由本地确定。标题和名称各 1–3 字最稳。${plan.message ? ` ${escapeHtml(plan.message)}` : ""}</p>
    `;
  }

  function renderDraftFields(draft) {
    if (draft.subject === "function") return renderFunctionFields(draft);
    if (draft.subject === "robot") return renderRobotFields(draft);
    if (draft.subject === "scene") return renderSceneFields(draft);
    if (draft.subject === "document") return renderDocumentFields(draft);
    if (draft.subject === "mesh") return renderMeshFields(draft);
    if (draft.subject === "model3d") return renderModel3DFields(draft);
    if (draft.subject === "reconstruct") return renderReconstructFields(draft);
    return `
      <div class="callout bad">
        <strong>智能体的判断</strong><br>
        ${escapeHtml((draft.fields && draft.fields.source_text) || "该请求未提供足够信息。")}
      </div>
    `;
  }

  function questionChoices(text, draft, context) {
    const q = String(text || "");
    const hasFiles = Boolean(context && Array.isArray(context.files) && context.files.length);
    const choices = [];
    const add = (label, action, extra = {}) => choices.push({ label, action, ...extra });
    const hasText = /文字|题干|正文|题号|选项|教材|试卷|段落/.test(q);
    const hasFigure = /图形|图块|光路|装置|示意图|电路|几何|图注/.test(q);
    if (/还是|或者/.test(q) && hasText && hasFigure) {
      const alreadyHasText = Boolean(
        draft && (draft.subject === "document" || (draft.fields && draft.fields.body))
      );
      if (alreadyHasText || !hasFiles) {
        add("题干文字和图形都保留（推荐）", "confirm");
      } else {
        add("题干文字和图形都保留（推荐）", "reanalyze", {
          instruction: "请把图片里的题干文字和图形都排版成盲文，不要只打印图形。",
        });
      }
      if (hasFiles) {
        add("只打印图形", "reanalyze", {
          instruction: "只保留图形和图中标注，不要排版题干文字。",
        });
      } else {
        add("只打印图形", "confirm");
      }
      return choices;
    }
    if (/哪些.*保留|必须保留|保留哪些/.test(q)) {
      add("全部保留（推荐）", "confirm");
      if (hasFiles) {
        add("只保留主体结构", "reanalyze", {
          instruction: "只保留图中的主体结构和关键标注，不要文字。",
        });
      }
      return choices;
    }
    if (/顺序|标签|连接|方向/.test(q)) {
      add("顺序、标签和连接都正确（推荐）", "confirm");
      if (hasFiles) {
        add("按从左到右重排", "reanalyze", {
          instruction: "请按从左到右、从上到下的阅读顺序重新排列图块，并保留原有标签。",
        });
      }
      return choices;
    }
    if (/纸张|A[345]|尺寸|板材/.test(q)) {
      add("自动选纸（推荐）", "confirm");
      add("A4", "patch", { patch: { fields: { paper: "A4" } } });
      add("A3", "patch", { patch: { fields: { paper: "A3" } } });
      return choices;
    }
    if (/输出形态|三维立体|浮雕/.test(q)) {
      add("浮雕触觉板（推荐）", "patch", { patch: { output_mode: "tactile_plate" } });
      add("三维立体模型", "patch", { patch: { output_mode: "volumetric_model" } });
      return choices;
    }
    if (/标题|盲文名称/.test(q)) {
      add("使用当前标题和名称（推荐）", "confirm");
      return choices;
    }
    if (/正文|题号|选项/.test(q)) {
      add("正文、题号和选项无误（推荐）", "confirm");
      if (hasFiles) {
        add("重新识读这一页", "reanalyze", {
          instruction: "请重新逐字识别这一页的题干、题号和选项，不要遗漏或改写。",
        });
      }
      return choices;
    }
    add("按当前草稿继续（推荐）", "confirm");
    if (hasFiles) {
      add("重新识读文字和图形", "reanalyze", {
        instruction: "请重新逐字识别上传图片里的文字和图形，不要遗漏。",
      });
    }
    return choices;
  }

  function collectQuestionChoices(card) {
    const plan = { fields: {}, output_mode: "", instructions: [] };
    $$("[data-question]", card).forEach((group) => {
      const checked = group.querySelector('input[type="radio"]:checked');
      if (!checked) return;
      const action = checked.dataset.action || "confirm";
      if (action === "patch") {
        try {
          const patch = JSON.parse(checked.dataset.patch || "{}");
          if (patch.fields && typeof patch.fields === "object") Object.assign(plan.fields, patch.fields);
          if (patch.output_mode) plan.output_mode = String(patch.output_mode);
        } catch (_) {
          /* an invalid patch is ignored; the user can still build */
        }
      } else if (action === "reanalyze" && checked.dataset.instruction) {
        plan.instructions.push(checked.dataset.instruction);
      }
    });
    plan.instruction = plan.instructions.join("；");
    return plan;
  }

  function renderQuestions(draft, context) {
    const questions = Array.isArray(draft.questions) ? draft.questions : [];
    if (!questions.length) return "";
    return `
      <div class="callout warn question-panel">
        <div class="question-head">
          <strong>需要你确认</strong>
          <span>直接选一项，再按下方绿色按钮应用</span>
        </div>
        ${questions.map((item, qi) => {
          const options = questionChoices(item, draft, context);
          return `
            <fieldset class="question-item" data-question="${qi}">
              <legend>${escapeHtml(item)}</legend>
              <div class="question-options">
                ${options.map((opt, oi) => `
                  <label class="question-choice">
                    <input type="radio" name="draft-${escapeHtml(draft.id)}-q${qi}" value="${oi}" ${oi === 0 ? "checked" : ""} data-action="${escapeHtml(opt.action)}"${opt.instruction ? ` data-instruction="${escapeHtml(opt.instruction)}"` : ""}${opt.patch ? ` data-patch="${escapeHtml(JSON.stringify(opt.patch))}"` : ""}>
                    <span>${escapeHtml(opt.label)}</span>
                  </label>`).join("")}
              </div>
            </fieldset>`;
        }).join("")}
        <p class="question-foot">不改选项也能直接生成；选择“重新识读”会先按你的选择重新理解，再自动生成。</p>
      </div>
    `;
  }

  function renderNotes(draft) {
    const notes = Array.isArray(draft.notes) ? draft.notes : [];
    if (!notes.length) return "";
    return `
      <details class="mini">
        <summary>智能体的依据与限制（${notes.length}）</summary>
        <div class="mini-body">${notes.map((item) => escapeHtml(item)).join("<br><br>")}</div>
      </details>
    `;
  }

  function renderDraftCard(body, draft, context) {
    const percent = Math.round((draft.confidence || 0) * 100);
    const hasQuestions = Array.isArray(draft.questions) && draft.questions.length > 0;
    const buildLabel = hasQuestions ? "确认应用并生成" : "确认并生成触觉产物";
    const summary = draft.fields && draft.fields.summary;
    const extraPills = draft.subject === "scene" && summary
      ? `<span class="pill">${Number(summary.block_count || 0)} 个图块</span><span class="pill">${Number(summary.primitive_count || 0)} 个图元</span>`
      : draft.subject === "model3d" && summary
        ? `${summary.kind === "solar_system" ? `<span class="pill">${Number(summary.planet_count || 0)} 颗行星</span>` : summary.kind === "generative" ? `<span class="pill info">${escapeHtml(summary.model || "生成式三维")}</span>` : `<span class="pill">${Number(summary.part_count || 0)} 个部件</span>`}<span class="pill">${Number((draft.fields && draft.fields.braille && draft.fields.braille.labels || []).length)} 处盲文标注</span>`
        : draft.subject === "reconstruct"
          ? `<span class="pill">${Number(draft.fields && draft.fields.image_count || 0)} 张照片</span><span class="pill">${Number(draft.fields && draft.fields.height_mm || 120)} mm</span><span class="pill">${Number((draft.fields && draft.fields.braille && draft.fields.braille.labels || []).length)} 处底座标注</span>`
          : draft.subject === "document" && draft.fields && draft.fields.document_stats
            ? `<span class="pill">${Number(draft.fields.document_stats.pages || 0)} 页</span><span class="pill">每行 ${Number(draft.fields.document_stats.cells_per_line || 0)} 方</span><span class="pill">行距 ${fmtNumber(draft.fields.document_stats.line_pitch_mm, 1)} mm</span>${Number(draft.fields.document_stats.figures || 0) ? `<span class="pill info">图 ${Number(draft.fields.document_stats.figures)} 张</span>` : ""}`
            : "";
    const generation = draft.fields && draft.fields.generation;
    const generationPill = generation && generation.provider
      ? `<span class="pill info">${escapeHtml(generation.provider)}${generation.model ? ` · ${escapeHtml(generation.model)}` : ""}</span>`
      : "";
    const llm = draft.fields && draft.fields.llm;
    const llmPill = llm && llm.model
      ? `<span class="pill">${escapeHtml(llm.label || llm.model)}${llm.effort ? ` · 思考${escapeHtml(effortLabel(llm.effort))}` : ""}${llm.requested ? "" : " · 默认"}</span>`
      : "";
    const subjectPill = `<span class="pill">${escapeHtml(SUBJECT_LABEL[draft.subject] || draft.subject)}</span>`;
    const modePill = draft.output_mode
      ? `<span class="pill info">${escapeHtml(MODE_LABEL[draft.output_mode] || draft.output_mode)}</span>`
      : '<span class="pill warn">待选择形态</span>';
    const readyPill = draft.ready
      ? '<span class="pill good">可以生成</span>'
      : '<span class="pill warn">需要确认</span>';
    const filePill = draft.files && draft.files.length
      ? `<span class="pill">${draft.files.length} 个来源文件</span>`
      : "";
    const routing = draft.fields && draft.fields.routing;
    const routeLine = routing
      ? `<p class="route-line">初始路径判断：${escapeHtml(SUBJECT_LABEL[routing.subject] || routing.subject)} · ${escapeHtml(routing.reason || "")}（${escapeHtml(routing.provider || "heuristic")}）</p>`
      : "";

    const card = document.createElement("section");
    card.className = "card";
    card.innerHTML = `
      <div class="draft-head">
        <div>
          <span class="eyebrow">STEP 02 · 理解草稿</span>
          <h3>${draft.ready ? "请核对，再生成" : "还需要一点信息"}</h3>
          <p>草稿 ${escapeHtml(draft.id)} · ${escapeHtml(fmtTime(draft.created_at))}</p>
        </div>
        <div class="confidence">
          <b>${percent}%</b>
          <small>${escapeHtml(confidenceLabel(draft.confidence || 0))}</small>
          <div class="confidence-bar"><i style="width:${percent}%"></i></div>
        </div>
      </div>
      <div class="draft-summary">${subjectPill}${modePill}${readyPill}${filePill}${extraPills}${llmPill}${generationPill}</div>
      ${routeLine}
      ${renderDraftFields(draft)}
      ${renderQuestions(draft, context)}
      ${renderNotes(draft)}
      <div class="draft-actions">
        <button class="btn primary" type="button" data-build data-label="${buildLabel}">${icon("spark")}<span>${buildLabel}</span></button>
        <button class="btn" type="button" data-reanalyze>${icon("refresh")}重新理解</button>
        <button class="btn ghost" type="button" data-download-draft>${icon("download")}原始草稿 JSON</button>
      </div>
      <p class="hint-line" data-build-hint></p>
    `;
    body.appendChild(card);
    bindDraftCard(card, draft, context);
    updateBuildState(draft, card);
    scrollToEnd();
    return card;
  }

  function bindDraftCard(card, draft, context) {
    card.__draftContext = context;
    card.querySelector("[data-build]").addEventListener("click", () => buildDraft(card, draft, context));
    card.querySelector("[data-reanalyze]").addEventListener("click", () => {
      runTurn(context.request, { userText: "重新理解这份需求", files: context.files, echoUser: true });
    });
    card.querySelector("[data-download-draft]").addEventListener("click", () => {
      downloadBlob(JSON.stringify(draft, null, 2), `touchlearn-draft-${draft.id}.json`, "application/json");
    });
    $$("[data-template]", card).forEach((button) => {
      button.addEventListener("click", () => chooseTemplate(button.dataset.template));
    });
    $$("[data-open-scene-editor]", card).forEach((button) => {
      button.addEventListener("click", () => {
        const fields = draft.fields || {};
        const circuit = fields.circuit && typeof fields.circuit === "object"
          ? JSON.parse(JSON.stringify(fields.circuit))
          : null;
        const scene = fields.scene && typeof fields.scene === "object"
          ? JSON.parse(JSON.stringify(fields.scene))
          : null;
        const titleInput = card.querySelector('[data-field="scene_title"]');
        const titleZhInput = card.querySelector('[data-field="scene_title_zh"]');
        const title = titleInput ? titleInput.value.trim() : "";
        const titleZh = titleZhInput ? titleZhInput.value.trim() : "";
        if (circuit && title) {
          circuit.title = title;
          if (titleZh) circuit.title_zh = titleZh;
          else delete circuit.title_zh;
        }
        if (scene && title) {
          scene.title = title;
          if (titleZh) scene.title_zh = titleZh;
          else delete scene.title_zh;
        }
        openSceneEditor({ draft, card, circuit, scene });
      });
    });
    if (draft.subject === "function") bindFunctionCard(card, draft);
    if (draft.subject === "document") bindDocumentCard(card, draft);
    card.addEventListener("input", () => {
      updateModeFields(draft, card);
      updateBuildState(draft, card);
    });
    card.addEventListener("change", () => {
      updateModeFields(draft, card);
      updateBuildState(draft, card);
    });
  }

  /* ------------------------------------------------------------------ */
  /* Function window preview                                             */
  /* ------------------------------------------------------------------ */

  function functionPreviewState(card) {
    if (!card.__functionPreview) {
      card.__functionPreview = { seq: 0, timer: null, pending: false, valid: true, message: "" };
    }
    return card.__functionPreview;
  }

  function functionAutoChecked(card) {
    const input = card.querySelector('[data-field="auto_window"]');
    return input ? input.checked : true;
  }

  function setFunctionStatus(card, text, kind = "") {
    const status = card.querySelector("[data-window-status]");
    if (!status) return;
    status.textContent = text;
    status.classList.toggle("error", kind === "error");
    status.classList.toggle("warn", kind === "warn");
    status.classList.toggle("pending", kind === "pending");
  }

  function setFunctionWarnings(card, warnings) {
    const holder = card.querySelector("[data-window-warnings]");
    if (!holder) return;
    const items = (Array.isArray(warnings) ? warnings : []).filter(Boolean);
    holder.innerHTML = items.length
      ? `<div class="callout warn"><strong>视窗提示</strong><ul>${items.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</ul></div>`
      : "";
  }

  function setFunctionInputsReadonly(card) {
    const auto = functionAutoChecked(card);
    ["x_min", "x_max", "y_min", "y_max"].forEach((name) => {
      const input = card.querySelector(`[data-field="${name}"]`);
      if (!input) return;
      input.readOnly = auto;
      input.classList.toggle("is-derived", auto);
      if (auto) input.setAttribute("aria-readonly", "true");
      else input.removeAttribute("aria-readonly");
    });
  }

  function functionWindowDraft(card) {
    if (functionAutoChecked(card)) return { auto_window: true };
    const read = (name) => {
      const input = card.querySelector(`[data-field="${name}"]`);
      return input ? input.value.trim() : "";
    };
    const labels = { x_min: "x 最小", x_max: "x 最大", y_min: "y 最小", y_max: "y 最大" };
    const xValues = [read("x_min"), read("x_max")];
    if (!xValues[0] || !xValues[1]) {
      throw new Error("取消自动视窗后，请同时填写 x 最小和 x 最大。");
    }
    const yValues = [read("y_min"), read("y_max")];
    if (Boolean(yValues[0]) !== Boolean(yValues[1])) {
      throw new Error("y 最小和 y 最大要么都填写，要么都留空自动计算。");
    }
    const payload = { auto_window: false };
    ["x_min", "x_max"].forEach((name, index) => {
      const value = Number(xValues[index]);
      if (!Number.isFinite(value)) throw new Error(`${labels[name]}必须是数字。`);
      payload[name] = value;
    });
    if (payload.x_max <= payload.x_min) throw new Error("x 的上界必须大于下界。");
    if (yValues[0]) {
      ["y_min", "y_max"].forEach((name, index) => {
        const value = Number(yValues[index]);
        if (!Number.isFinite(value)) throw new Error(`${labels[name]}必须是数字。`);
        payload[name] = value;
      });
      if (payload.y_max <= payload.y_min) throw new Error("y 的上界必须大于下界。");
    }
    return payload;
  }

  function functionPreviewPayload(card) {
    const expressionInput = card.querySelector('[data-field="expression"]');
    const expression = expressionInput ? expressionInput.value.trim() : "";
    if (!expression) throw new Error("请填写函数解析式。");
    return { expression, ...functionWindowDraft(card) };
  }

  function scheduleFunctionPreview(card, draft, delay = 360) {
    const state = functionPreviewState(card);
    clearTimeout(state.timer);
    // Invalidate any in-flight response now, not when the debounced request
    // starts.  Otherwise an older reply can land after the user has typed and
    // re-enable the build button with stale values.
    state.seq += 1;
    const expressionInput = card.querySelector('[data-field="expression"]');
    if (!expressionInput || !expressionInput.value.trim()) {
      state.pending = false;
      state.valid = false;
      state.message = "请填写函数解析式。";
      setFunctionStatus(card, "请填写函数解析式，例如 x^2-2x-4。", "error");
      updateBuildState(draft, card);
      return;
    }
    state.pending = true;
    state.valid = false;
    state.message = "";
    setFunctionStatus(card, "正在按解析式重新计算视窗与关键点…", "pending");
    updateBuildState(draft, card);
    state.timer = setTimeout(() => runFunctionPreview(card, draft), delay);
  }

  async function runFunctionPreview(card, draft) {
    const state = functionPreviewState(card);
    const seq = state.seq;
    let payload;
    try {
      payload = functionPreviewPayload(card);
    } catch (error) {
      state.pending = false;
      state.valid = false;
      state.message = error.message;
      setFunctionStatus(card, error.message, "error");
      updateBuildState(draft, card);
      return;
    }
    try {
      const result = await fetchJSON("/api/function-preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (seq !== state.seq) return;
      state.pending = false;
      state.valid = true;
      state.message = "";
      applyFunctionPreview(card, draft, result);
    } catch (error) {
      if (seq !== state.seq) return;
      state.pending = false;
      state.valid = false;
      state.message = error.message || "函数视窗校验失败。";
      if (error instanceof AuthError) {
        showLogin();
        return;
      }
      setFunctionStatus(card, `无法更新视窗：${state.message}`, "error");
      updateBuildState(draft, card);
    }
  }

  function applyFunctionPreview(card, draft, result) {
    const auto = functionAutoChecked(card);
    const setValue = (name, value) => {
      const input = card.querySelector(`[data-field="${name}"]`);
      if (input) input.value = fmtNumber(value, 3);
    };
    if (auto) {
      setValue("x_min", result.x_min);
      setValue("x_max", result.x_max);
      setValue("y_min", result.y_min);
      setValue("y_max", result.y_max);
    } else {
      const yMin = card.querySelector('[data-field="y_min"]');
      const yMax = card.querySelector('[data-field="y_max"]');
      if (yMin && yMax) {
        if (!yMin.value.trim() && !yMax.value.trim()) {
          yMin.placeholder = fmtNumber(result.y_min, 3);
          yMax.placeholder = fmtNumber(result.y_max, 3);
        } else {
          yMin.placeholder = "";
          yMax.placeholder = "";
        }
      }
    }
    const points = card.querySelector("[data-key-points]");
    if (points) {
      const emptyHint = result.implicit
        ? '<p class="hint-line">这是隐式方程，已按整条曲线绘制（含上下各支），因此不标单值关键点。</p>'
        : '<p class="hint-line">当前视窗内没有自动关键点，请检查解析式与范围。</p>';
      points.innerHTML = renderKeyPoints(result.key_points) || emptyHint;
    }
    updateFunctionQuestions(card, result);
    const warnings = Array.isArray(result.warnings) ? result.warnings.slice() : [];
    if (result.clipped && !warnings.some((item) => String(item).includes("视窗"))) {
      warnings.push(auto
        ? "自动视窗按分位数避开极端值，部分远端采样点不在板面内。"
        : "当前 y 视窗会裁掉部分曲线；可勾选自动视窗或手动增大 y 范围。");
    }
    setFunctionWarnings(card, warnings);
    const mode = auto ? "自动" : (result.y_source === "auto" ? "手动 x / 自动 y" : "手动");
    setFunctionStatus(
      card,
      `视窗 x∈[${fmtNumber(result.x_min, 3)}, ${fmtNumber(result.x_max, 3)}]，y∈[${fmtNumber(result.y_min, 3)}, ${fmtNumber(result.y_max, 3)}] · ${mode}`,
      warnings.length ? "warn" : "",
    );
    updateBuildState(draft, card);
  }

  const FUNCTION_DYNAMIC_QUESTION_RE = /[xXyY]\s*[∈=]|坐标范围|顶点与零点|同一点\s*\(|修改解析式/;

  function updateFunctionQuestions(card, result) {
    const list = card.querySelector("[data-question-list]");
    if (!list) return;
    // The confirmation list is generated during analysis.  Questions that
    // embed an old range or a point coordinate must not survive an expression
    // edit, otherwise the card tells the user to confirm numbers it no longer
    // displays.
    Array.from(list.querySelectorAll("li")).forEach((item) => {
      if (FUNCTION_DYNAMIC_QUESTION_RE.test(item.textContent || "")) item.remove();
    });
    list.querySelectorAll("[data-function-guidance]").forEach((item) => item.remove());
    const auto = result.auto_window !== false;
    const guidance = document.createElement("li");
    guidance.dataset.functionGuidance = "1";
    if (auto) {
      guidance.textContent = "窗口由解析式自动计算；修改解析式后会重新计算。如需固定定义域，请取消“自动视窗”后填写 x 范围。";
    } else if (result.y_source === "auto") {
      guidance.textContent = "当前 x 范围固定，y 范围按曲线自动计算；如需固定 y，请同时填写 y 最小和 y 最大。";
    } else {
      guidance.textContent = "当前为手动视窗；如果曲线被裁切，可扩大 y 范围或重新勾选自动视窗。";
    }
    if (list.firstChild) list.insertBefore(guidance, list.firstChild);
    else list.appendChild(guidance);

    const points = Array.isArray(result.key_points) ? result.key_points : [];
    const extrema = points.filter((point) => point.kind === "minimum" || point.kind === "maximum");
    const roots = points.filter((point) => point.kind === "root");
    const coincident = extrema.find((extremum) => roots.some(
      (root) => Math.abs(Number(root.x) - Number(extremum.x)) < 1e-3
        && Math.abs(Number(root.y) - Number(extremum.y)) < 1e-3,
    ));
    if (coincident) {
      const item = document.createElement("li");
      item.textContent = `顶点与零点在同一点 (${fmtNumber(coincident.x, 3)}, ${fmtNumber(coincident.y, 3)})，希望用何种触觉标记区分（如凸点/盲文标签）？`;
      list.appendChild(item);
    }
  }

  function bindFunctionCard(card, draft) {
    setFunctionInputsReadonly(card);
    if (draft.ready) updateFunctionQuestions(card, draft.fields || {});
    const auto = card.querySelector('[data-field="auto_window"]');
    if (auto) {
      auto.addEventListener("change", () => {
        setFunctionInputsReadonly(card);
        scheduleFunctionPreview(card, draft, 0);
      });
    }
    const expression = card.querySelector('[data-field="expression"]');
    if (expression) {
      expression.addEventListener("input", () => scheduleFunctionPreview(card, draft));
    }
    ["x_min", "x_max", "y_min", "y_max"].forEach((name) => {
      const input = card.querySelector(`[data-field="${name}"]`);
      if (!input) return;
      input.addEventListener("input", () => {
        if (!functionAutoChecked(card)) scheduleFunctionPreview(card, draft);
      });
    });
  }

  /* ------------------------------------------------------------------ */
  /* Braille document preview                                            */
  /* ------------------------------------------------------------------ */

  function documentPreviewState(card) {
    if (!card.__documentPreview) {
      card.__documentPreview = { seq: 0, timer: null, pending: false, valid: true, message: "", page: 0, pages: 1 };
    }
    return card.__documentPreview;
  }

  function readDocumentFigures(card) {
    const node = card.querySelector('[data-field="document_figures"]');
    const raw = node ? node.value.trim() : "";
    if (!raw) return { ok: true, figures: [] };
    let parsed;
    try {
      parsed = JSON.parse(raw);
    } catch (error) {
      return { ok: false, figures: [], error: `图形 JSON 格式错误：${error.message}` };
    }
    if (parsed === null) return { ok: true, figures: [] };
    if (Array.isArray(parsed)) {
      const figures = parsed.filter((item) => item && typeof item === "object" && !Array.isArray(item));
      if (figures.length !== parsed.length) {
        return { ok: false, figures: [], error: "图形列表里每一项都必须是对象。" };
      }
      return { ok: true, figures };
    }
    if (typeof parsed === "object") return { ok: true, figures: [parsed] };
    return { ok: false, figures: [], error: "图形 JSON 必须是一个对象或对象数组。" };
  }

  function documentPreviewInputs(card, draft) {
    const read = (name) => {
      const node = card.querySelector(`[data-field="${name}"]`);
      return node ? node.value : "";
    };
    // The card has no paper picker: paper is chosen on the upload form and
    // stored in the draft. Sending it here keeps the preview on the same sheet
    // as the build; without it the preview would silently auto-select.
    const fields = (draft && draft.fields) || {};
    const figures = readDocumentFigures(card);
    return {
      document_text: read("document_text"),
      title: read("document_title").trim(),
      subtitle: read("document_subtitle").trim(),
      paper: typeof fields.paper === "string" ? fields.paper : "",
      figures: figures.ok ? figures.figures : [],
    };
  }

  function setDocumentStatus(card, text, kind = "") {
    const node = card.querySelector("[data-document-status]");
    if (!node) return;
    node.textContent = text;
    node.classList.toggle("error", kind === "error");
    node.classList.toggle("warn", kind === "warn");
    node.classList.toggle("pending", kind === "pending");
  }

  function scheduleDocumentPreview(card, draft, delay = 500) {
    const state = documentPreviewState(card);
    // Bump the sequence immediately: a reply for older text must never
    // repaint the preview or re-enable 生成 after the user kept typing.
    clearTimeout(state.timer);
    state.seq += 1;
    const inputs = documentPreviewInputs(card, draft);
    if (!inputs.document_text.trim()) {
      state.pending = false;
      state.valid = false;
      state.message = "请填写要打印的正文。";
      setDocumentStatus(card, "正文为空，先粘贴文字。", "error");
      updateBuildState(draft, card);
      return;
    }
    const figures = readDocumentFigures(card);
    if (!figures.ok) {
      // A malformed figure list must block the build instead of silently
      // typesetting a body with its diagrams missing.
      state.pending = false;
      state.valid = false;
      state.message = figures.error;
      setDocumentStatus(card, figures.error, "error");
      updateBuildState(draft, card);
      return;
    }
    state.pending = true;
    state.valid = false;
    state.message = "";
    setDocumentStatus(card, "正在按新文字重新排版…", "pending");
    updateBuildState(draft, card);
    state.timer = setTimeout(() => runDocumentPreview(card, draft), delay);
  }

  async function runDocumentPreview(card, draft) {
    const state = documentPreviewState(card);
    const seq = state.seq;
    const inputs = documentPreviewInputs(card, draft);
    try {
      const result = await fetchJSON("/api/document-preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...inputs, page_index: state.page }),
      });
      if (seq !== state.seq) return;
      state.pending = false;
      state.valid = true;
      state.message = "";
      applyDocumentPreview(card, draft, result);
    } catch (error) {
      if (seq !== state.seq) return;
      if (error instanceof AuthError) {
        showLogin();
        return;
      }
      state.pending = false;
      state.valid = false;
      state.message = error.message || "排版失败。";
      setDocumentStatus(card, `无法排版：${state.message}`, "error");
      updateBuildState(draft, card);
    }
  }

  function applyDocumentPreview(card, draft, result) {
    const state = documentPreviewState(card);
    state.pages = Math.max(1, Number(result.pages || 1));
    state.page = Math.min(Math.max(0, Number(result.page_index || 1) - 1), state.pages - 1);
    const holder = card.querySelector("[data-document-preview]");
    if (holder && typeof result.svg === "string") holder.innerHTML = result.svg;
    const select = card.querySelector('[data-field="document_page"]');
    if (select) {
      // The server clamps page_index, so a shorter document after an edit
      // cannot leave the selector pointing at a page that no longer exists.
      select.innerHTML = renderDocumentPages(state.pages, state.page + 1);
      select.disabled = state.pages <= 1;
    }
    const lines = card.querySelector("[data-document-lines]");
    if (lines) lines.innerHTML = renderDocumentLines(result.page);
    const figures = Array.isArray(result.figures) ? result.figures : [];
    const figureHolder = card.querySelector("[data-figure-status]");
    if (figureHolder) {
      const textarea = card.querySelector('[data-field="document_text"]');
      figureHolder.innerHTML = renderDocumentFigureStatus(
        figures,
        figureMarkerCount(textarea ? textarea.value : ""),
      );
    }
    const figurePanel = card.querySelector("[data-figure-panel] > summary");
    if (figurePanel) {
      figurePanel.textContent = `触觉图形 · ${figures.length} 张（题目里的电路、几何、结构、函数图）`;
    }
    const notes = card.querySelector("[data-document-notes]");
    if (notes) {
      // Re-editing the text can add or remove substitutions and warnings; the
      // panel must show the state of the text that is actually typeset.
      notes.innerHTML = renderDocumentNotes(
        Array.isArray(result.warnings) ? result.warnings : [],
        result.cleaning || {},
      );
    }
    const stats = result.stats || {};
    const chips = card.querySelector("[data-document-stats]");
    if (chips) {
      chips.innerHTML = `
        <span class="pill">纸张 · ${escapeHtml(result.paper || stats.paper || "自动")}</span>
        <span class="pill">${Number(stats.pages || state.pages)} 页</span>
        <span class="pill">每行 ${Number(stats.cells_per_line || 0)} 方</span>
        <span class="pill">行距 ${fmtNumber(stats.line_pitch_mm, 1)} mm</span>
        <span class="pill">方距 ${fmtNumber(stats.cell_pitch_mm, 1)} mm</span>
      `;
    }
    setDocumentStatus(
      card,
      `第 ${state.page + 1} / ${state.pages} 页 · ${Number(stats.lines || 0)} 行${figures.length ? ` · 图 ${figures.length} 张` : ""}`,
      "",
    );
    updateBuildState(draft, card);
  }

  function addTemplateFigure(card, draft) {
    const select = card.querySelector('[data-field="figure_template"]');
    const templateId = select ? select.value : "";
    if (!templateId) {
      toast("先选一个内置图形模板。", true);
      return;
    }
    const entry = (state.templates || []).find((item) => item.id === templateId);
    if (!entry) {
      toast("这个模板已经不可用，请重新选择。", true);
      return;
    }
    const current = readDocumentFigures(card);
    if (!current.ok) {
      toast(current.error, true);
      return;
    }
    // A template reference keeps the JSON short; the server resolves it with
    // the same deterministic scene compiler the editor uses.
    const figures = [...current.figures, { template: templateId, text: entry.label }];
    const textarea = card.querySelector('[data-field="document_figures"]');
    if (textarea) textarea.value = JSON.stringify(figures, null, 2);
    if (select) select.value = "";
    scheduleDocumentPreview(card, draft, 0);
  }

  function bindDocumentCard(card, draft) {
    const textarea = card.querySelector('[data-field="document_text"]');
    if (textarea) textarea.addEventListener("input", () => scheduleDocumentPreview(card, draft));
    ["document_title", "document_subtitle"].forEach((name) => {
      const input = card.querySelector(`[data-field="${name}"]`);
      if (input) input.addEventListener("input", () => scheduleDocumentPreview(card, draft));
    });
    const figureText = card.querySelector('[data-field="document_figures"]');
    if (figureText) figureText.addEventListener("input", () => scheduleDocumentPreview(card, draft));
    const addButton = card.querySelector("[data-figure-add]");
    if (addButton) addButton.addEventListener("click", () => addTemplateFigure(card, draft));
    const select = card.querySelector('[data-field="document_page"]');
    if (select) {
      select.addEventListener("change", () => {
        const state = documentPreviewState(card);
        state.page = Math.max(0, Number(select.value) || 0);
        scheduleDocumentPreview(card, draft, 0);
      });
    }
  }

  function updateModeFields(draft, card) {
    if (draft.subject !== "robot" && draft.subject !== "mesh") return;
    const select = card.querySelector('[data-field="output_mode"]');
    const mode = select ? select.value : (draft.output_mode || "");
    $$("[data-mode-only]", card).forEach((node) => {
      const allowed = String(node.dataset.modeOnly || "").split(/\s+/).filter(Boolean);
      node.hidden = allowed.length > 0 && !allowed.includes(mode);
    });
  }

  function updateBuildState(draft, card) {
    const button = card.querySelector("[data-build]");
    const hint = card.querySelector("[data-build-hint]");
    if (!button) return;
    updateModeFields(draft, card);
    let ok = true;
    let reason = "";
    if (draft.subject === "unsupported") {
      ok = false;
      reason = "这类请求暂时无法可靠生成触觉几何。";
    } else if (draft.subject === "scene") {
      ok = Boolean(draft.fields && draft.fields.scene && Array.isArray(draft.fields.scene.blocks) && draft.fields.scene.blocks.length);
      const title = card.querySelector('[data-field="scene_title"]');
      if (ok && (!title || !title.value.trim())) {
        ok = false;
        reason = "请填写英文标题。";
      }
      if (!ok && !reason) reason = "请先补充场景结构，或选择一个离线模板。";
    } else if (draft.subject === "robot") {
      const mode = card.querySelector('[data-field="output_mode"]');
      const dof = card.querySelector('[data-field="dof"]');
      const link = card.querySelector('[data-field="link"]');
      if (!mode || !mode.value) {
        ok = false;
        reason = "请选择输出形态后再生成。";
      } else if (!dof || !Number.isInteger(Number(dof.value)) || Number(dof.value) < 3 || Number(dof.value) > 7) {
        ok = false;
        reason = "自由度需在 3–7 之间。";
      } else if (!link || !Number.isFinite(Number(link.value)) || Number(link.value) < 8) {
        ok = false;
        reason = "代表连杆长度需为不小于 8 mm 的数字。";
      } else if (mode.value === "volumetric_model") {
        const target = card.querySelector('[data-field="target_height"]');
        if (!target || !Number.isFinite(Number(target.value)) || Number(target.value) < 30 || Number(target.value) > 220) {
          ok = false;
          reason = "目标高度需在 30–220 mm 之间。";
        }
      }
    } else if (draft.subject === "reconstruct") {
      const fields = draft.fields || {};
      const status = fields.reconstruction || {};
      const routeSelect = card.querySelector('[data-field="generation_route"]');
      const route = routeSelect ? routeSelect.value : (fields.generation_route === "text" ? "text" : "photo");
      const textRoute = fields.text_route || {};
      if (fields.sheet_blocked) {
        ok = false;
        reason = "这张多视角拼图没能自动拆开，请按视角分别上传照片，或换一张各视角边界清晰的拼图。";
      } else if (route === "text") {
        if (!textRoute.available) {
          ok = false;
          reason = "文生3D未配置，请切回照片重建，或配置三维生成接口后再用文字重新生成。";
        } else if (!String(textRoute.prompt || "").trim()) {
          ok = false;
          reason = "请用文字描述要生成/修改的结构，再按文字重新生成。";
        }
      } else if (!fields.image_count) {
        ok = false;
        reason = "照片重建需要至少一张照片；需要只按文字生成请把重建方式切到“按文字重新生成”，或改用“触觉3D模型”。";
      } else if (!status.configured) {
        ok = false;
        reason = "服务端未配置 TOUCHLEARN_3D_KEY，无法调用照片级重建。";
      }
      if (ok) {
        const height = card.querySelector('[data-field="height_mm"]');
        const title = card.querySelector('[data-field="title"]');
        const firstLabel = card.querySelector('[data-label-text="0"]');
        if (!title || !title.value.trim()) {
          ok = false;
          reason = "请填写 1–6 个字的盲文标题。";
        } else if (!firstLabel || !firstLabel.value.trim()) {
          ok = false;
          reason = "请至少填写一个 1–4 字的盲文名称。";
        } else if (!height || !Number.isFinite(Number(height.value)) || Number(height.value) < 60 || Number(height.value) > 200) {
          ok = false;
          reason = "打印高度需在 60–200 mm 之间。";
        }
      }
    } else if (draft.subject === "model3d") {
      const fields = draft.fields || {};
      const provider = fields.provider_generation || {};
      const generative = Boolean(provider.enabled);
      if (!draft.ready || (!generative && !fields.spec)) {
        ok = false;
        reason = (fields.generation && fields.generation.message) || "这个三维需求还没有可靠的建模方案，请补充对象和部件描述。";
      } else if (generative) {
        const title = card.querySelector('[data-field="title"]');
        const height = card.querySelector('[data-field="height_mm"]');
        if (!title || !title.value.trim() || title.value.trim().length > 6) {
          ok = false;
          reason = "请填写 1–6 个字的盲文标题。";
        } else if (!height || !Number.isFinite(Number(height.value)) || Number(height.value) < 60 || Number(height.value) > 200) {
          ok = false;
          reason = "打印高度需在 60–200 mm 之间。";
        }
      } else {
        const target = card.querySelector('[data-field="target_height_mm"]');
        if (target && (!Number.isFinite(Number(target.value)) || Number(target.value) < 40 || Number(target.value) > 220)) {
          ok = false;
          reason = "目标高度需在 40–220 mm 之间。";
        }
      }
    } else if (draft.subject === "function") {
      const expression = card.querySelector('[data-field="expression"]');
      const preview = functionPreviewState(card);
      const auto = functionAutoChecked(card);
      if (!expression || !expression.value.trim()) {
        ok = false;
        reason = "请填写函数解析式。";
      } else if (preview.pending) {
        ok = false;
        reason = "正在校验解析式与视窗…";
      } else if (preview.valid === false) {
        ok = false;
        reason = preview.message || "请先修正函数解析式或视窗。";
      } else if (!auto) {
        const value = (name) => {
          const input = card.querySelector(`[data-field="${name}"]`);
          return input ? input.value.trim() : "";
        };
        const xMin = value("x_min");
        const xMax = value("x_max");
        const yMin = value("y_min");
        const yMax = value("y_max");
        if (!xMin || !xMax) {
          ok = false;
          reason = "取消自动视窗后，请同时填写 x 最小和 x 最大。";
        } else if (!(Number(xMax) > Number(xMin))) {
          ok = false;
          reason = "x 的上界必须大于下界。";
        } else if (Boolean(yMin) !== Boolean(yMax)) {
          ok = false;
          reason = "y 最小和 y 最大要么都填写，要么都留空自动计算。";
        } else if (yMin && !(Number(yMax) > Number(yMin))) {
          ok = false;
          reason = "y 的上界必须大于下界。";
        }
      }
    } else if (draft.subject === "document") {
      const fields = draft.fields || {};
      const textarea = card.querySelector('[data-field="document_text"]');
      const preview = documentPreviewState(card);
      if (!fields.document) {
        ok = false;
        reason = "还没有可排版的正文，请粘贴文字或上传 PDF / Word / PPT / Excel / 图片。";
      } else if (!textarea || !textarea.value.trim()) {
        ok = false;
        reason = "正文不能为空。";
      } else if (preview.pending) {
        ok = false;
        reason = "正在重新排版，请稍等。";
      } else if (preview.valid === false) {
        ok = false;
        reason = preview.message || "排版失败，请检查正文。";
      } else {
        const figures = readDocumentFigures(card);
        if (!figures.ok) {
          ok = false;
          reason = figures.error;
        }
      }
    } else if (draft.subject === "mesh") {
      const fields = draft.fields || {};
      const error = fields.mesh_info && fields.mesh_info.error;
      const mode = card.querySelector('[data-field="output_mode"]');
      if (error) {
        ok = false;
        reason = "三维文件读取失败，请重新上传。";
      } else if (!fields.mesh_path) {
        ok = false;
        reason = "请先上传 STL 或 OBJ 三维文件。";
      } else if (mode && mode.value === "volumetric_model") {
        const target = card.querySelector('[data-field="target_height"]');
        if (!target || !Number.isFinite(Number(target.value)) || Number(target.value) < 20 || Number(target.value) > 220) {
          ok = false;
          reason = "目标高度需在 20–220 mm 之间。";
        }
      } else if (mode && mode.value === "silhouette_relief") {
        const resolution = card.querySelector('[data-field="resolution"]');
        if (!resolution || !Number.isFinite(Number(resolution.value)) || Number(resolution.value) < 0.6 || Number(resolution.value) > 3) {
          ok = false;
          reason = "浮雕分辨率需在 0.6–3 mm 之间。";
        }
      }
    }
    const selectedChoice = card.querySelector('[data-question] input[type="radio"]:checked');
    const context = card.__draftContext;
    const canReanalyze = Boolean(
      selectedChoice
      && selectedChoice.dataset.action === "reanalyze"
      && context
      && Array.isArray(context.files)
      && context.files.length
    );
    if (canReanalyze) {
      ok = true;
      reason = "将按所选方案重新识读，并自动生成。";
    }
    button.disabled = !ok;
    if (hint) hint.textContent = reason;
  }

  function numberFrom(card, name, label) {
    const input = card.querySelector(`[data-field="${name}"]`);
    if (!input) throw new Error(`缺少字段：${label}`);
    const raw = input.value.trim();
    if (!raw) throw new Error(`${label}不能为空。`);
    const value = Number(raw);
    if (!Number.isFinite(value)) throw new Error(`${label}必须是数字。`);
    if (input.min !== "" && Number.isFinite(Number(input.min)) && value < Number(input.min)) {
      throw new Error(`${label}不能小于 ${input.min}。`);
    }
    if (input.max !== "" && Number.isFinite(Number(input.max)) && value > Number(input.max)) {
      throw new Error(`${label}不能大于 ${input.max}。`);
    }
    return value;
  }

  function collectOverrides(draft, card) {
    const fields = {};
    let outputMode = draft.output_mode || "";
    if (draft.subject === "reconstruct") {
      const source = draft.fields || {};
      const titleInput = card.querySelector('[data-field="title"]');
      const title = titleInput ? titleInput.value.trim() : "";
      if (!title) throw new Error("请填写盲文标题。");
      const labels = [];
      $$("[data-label-text]", card).forEach((input) => {
        const text = input.value.trim();
        if (!text) return;
        if (!/^[\u4e00-\u9fa5A-Za-z0-9]{1,3}$/.test(text)) {
          throw new Error("每个盲文名称需为 1–4 个汉字或字母数字。");
        }
        const index = input.dataset.labelText;
        const target = card.querySelector(`[data-label-target="${index}"]`);
        labels.push({ text, target: target ? target.value.trim() : "" });
      });
      if (!labels.length) throw new Error("请至少填写一个 1–4 字的盲文名称。");
      const height = numberFrom(card, "height_mm", "打印高度");
      const base = card.querySelector('[data-field="base"]');
      const companion = card.querySelector('[data-field="companion_tactile"]');
      const routeSelect = card.querySelector('[data-field="generation_route"]');
      fields.title = title;
      fields.height_mm = height;
      fields.generation_route = routeSelect
        ? routeSelect.value
        : (source.generation_route === "text" ? "text" : "photo");
      fields.base = base ? base.value : (source.base || "disc");
      fields.labels = labels.slice(0, 3);
      fields.companion_tactile = companion ? companion.checked : Boolean(source.companion_tactile);
      fields.plan = source.plan || {};
      fields.keep_features = source.keep_features || [];
      fields.changes = source.changes || [];
      fields.subject_text = source.subject_text || "";
      fields.source_text = source.source_text || "";
      outputMode = "reconstruction";
    } else if (draft.subject === "model3d") {
      const source = draft.fields || {};
      const provider = source.provider_generation || {};
      if (provider.enabled) {
        const titleInput = card.querySelector('[data-field="title"]');
        const title = titleInput ? titleInput.value.trim() : "";
        if (!title) throw new Error("请填写盲文标题。");
        if (title.length > 6) throw new Error("盲文标题最多 6 个字。");
        const height = numberFrom(card, "height_mm", "打印高度");
        const base = card.querySelector('[data-field="base"]');
        fields.title = title;
        fields.height_mm = height;
        fields.base = base ? base.value : (source.base || "disc");
        fields.labels = [{ text: title, target: "主体" }];
        fields.source_text = source.source_text || "";
        outputMode = "model3d";
      } else {
        if (!source.spec || typeof source.spec !== "object") {
          throw new Error("还没有可生成的三维模型规格，请重新理解需求。");
        }
        fields.spec = JSON.parse(JSON.stringify(source.spec));
        fields.source_text = source.source_text || "";
        const companion = card.querySelector('[data-field="companion_tactile"]');
        fields.companion_tactile = companion ? companion.checked : Boolean(source.companion_tactile);
        const target = card.querySelector('[data-field="target_height_mm"]');
        if (target) fields.target_height_mm = numberFrom(card, "target_height_mm", "目标高度");
        outputMode = "model3d";
      }
    } else if (draft.subject === "function") {
      const expression = card.querySelector('[data-field="expression"]').value.trim();
      if (!expression) throw new Error("请填写函数解析式。");
      const preview = functionPreviewState(card);
      if (preview.pending) throw new Error("视窗还在计算，请稍等。");
      if (preview.valid === false) throw new Error(preview.message || "请先修正函数解析式或视窗。");
      fields.expression = expression;
      fields.auto_window = functionAutoChecked(card);
      if (!fields.auto_window) {
        const { auto_window: _auto, ...window } = functionWindowDraft(card);
        Object.assign(fields, window);
        // Clear stale draft values when the user leaves y empty so the
        // backend derives y from the current x interval.
        if (window.y_min === undefined) {
          fields.y_min = null;
          fields.y_max = null;
        }
      }
      outputMode = "tactile_plate";
    } else if (draft.subject === "document") {
      const textarea = card.querySelector('[data-field="document_text"]');
      const text = textarea ? textarea.value.replace(/\r\n/g, "\n").trim() : "";
      if (!text) throw new Error("正文不能为空。");
      const preview = documentPreviewState(card);
      if (preview.pending) throw new Error("排版还在计算，请稍等。");
      if (preview.valid === false) throw new Error(preview.message || "请先修正正文。");
      const figures = readDocumentFigures(card);
      if (!figures.ok) throw new Error(figures.error);
      const titleInput = card.querySelector('[data-field="document_title"]');
      const subtitleInput = card.querySelector('[data-field="document_subtitle"]');
      fields.document_text = text;
      fields.figures = figures.figures;
      // An empty title is intentional: the server then promotes the first
      // short line, exactly like the preview does.
      fields.title = titleInput ? titleInput.value.trim() : "";
      fields.subtitle = subtitleInput ? subtitleInput.value.trim() : "";
      outputMode = "tactile_plate";
    } else if (draft.subject === "robot") {
      const mode = card.querySelector('[data-field="output_mode"]').value;
      if (!mode) throw new Error("请选择输出形态。");
      outputMode = mode;
      const dof = Number(card.querySelector('[data-field="dof"]').value);
      const link = Number(card.querySelector('[data-field="link"]').value);
      const end = card.querySelector('[data-field="end_effector"]').value;
      if (!Number.isInteger(dof) || dof < 3 || dof > 7) throw new Error("自由度需在 3–7 之间。");
      if (!Number.isFinite(link) || link < 8) throw new Error("代表连杆长度需为不小于 8 mm 的数字。");
      const spec = JSON.parse(JSON.stringify((draft.fields && draft.fields.spec) || {}));
      const lengths = Array.isArray(spec.link_lengths_mm) ? spec.link_lengths_mm.slice(0, dof) : [];
      while (lengths.length < dof) lengths.push(lengths.length ? lengths[lengths.length - 1] : link);
      const currentMax = Math.max(...lengths, 0.001);
      const scale = link / currentMax;
      spec.link_lengths_mm = lengths.map((value) => Number((value * scale).toFixed(3)));
      spec.link_widths_mm = (spec.link_widths_mm || []).slice(0, dof).map((value) => Number((value * Math.max(0.75, scale * 0.9)).toFixed(3)));
      while (spec.link_widths_mm.length < dof) spec.link_widths_mm.push(Math.max(4, Number((link * 0.12).toFixed(3))));
      spec.joint_radii_mm = (spec.joint_radii_mm || []).slice(0, dof).map((value) => Number((value * Math.max(0.8, scale * 0.85)).toFixed(3)));
      while (spec.joint_radii_mm.length < dof) spec.joint_radii_mm.push(Math.max(3, Number((link * 0.08).toFixed(3))));
      spec.joint_angles_deg = (spec.joint_angles_deg || []).slice(0, dof);
      while (spec.joint_angles_deg.length < dof) spec.joint_angles_deg.push(0);
      spec.base_width_mm = Number(Math.min(60, Math.max(24, (spec.base_width_mm || 34) * Math.min(scale, 1.8))).toFixed(3));
      spec.base_height_mm = Number(Math.min(24, Math.max(10, (spec.base_height_mm || 14) * Math.min(scale, 1.8))).toFixed(3));
      spec.end_effector = end;
      spec.dof = dof;
      fields.spec = spec;
      fields.description = (draft.fields && draft.fields.description) || "";
      if (mode === "volumetric_model") {
        fields.target_height_mm = numberFrom(card, "target_height", "目标高度");
      }
    } else if (draft.subject === "scene") {
      const scene = JSON.parse(JSON.stringify((draft.fields && draft.fields.scene) || {}));
      if (!Array.isArray(scene.blocks) || !scene.blocks.length) {
        throw new Error("还没有可排版的场景，请先补充描述或选择模板。");
      }
      const titleInput = card.querySelector('[data-field="scene_title"]');
      const titleZhInput = card.querySelector('[data-field="scene_title_zh"]');
      const title = titleInput ? titleInput.value.trim() : "";
      const titleZh = titleZhInput ? titleZhInput.value.trim() : "";
      if (!title) throw new Error("请填写英文标题。");
      scene.title = title;
      // Do not keep the analysed Chinese title when the user deliberately
      // clears the field; otherwise the build silently uses a stale value.
      if (titleZh) scene.title_zh = titleZh;
      else delete scene.title_zh;
      fields.scene = scene;
      const circuit = draft.fields && draft.fields.circuit;
      if (circuit && typeof circuit === "object") {
        const nextCircuit = JSON.parse(JSON.stringify(circuit));
        // The build recompiles the circuit, so the title fields must be
        // mirrored into the semantic model or the printed plate reverts to
        // the title captured when the editor opened.
        nextCircuit.title = title;
        if (titleZh) nextCircuit.title_zh = titleZh;
        else delete nextCircuit.title_zh;
        fields.circuit = nextCircuit;
        fields.editor = "circuit";
      }
      outputMode = "tactile_plate";
    } else if (draft.subject === "mesh") {
      if (!draft.fields || !draft.fields.mesh_path) {
        throw new Error("请先上传 STL 或 OBJ 三维文件。");
      }
      const mode = card.querySelector('[data-field="output_mode"]');
      outputMode = mode ? mode.value : "volumetric_model";
      if (outputMode === "volumetric_model") {
        fields.target_height_mm = numberFrom(card, "target_height", "目标高度");
      } else {
        fields.resolution_mm = numberFrom(card, "resolution", "浮雕分辨率");
      }
    } else {
      throw new Error("这个草稿还没有可生成的产物。");
    }
    return { fields, output_mode: outputMode };
  }

  async function buildDraft(card, draft, context = null, options = {}) {
    const button = card.querySelector("[data-build]");
    if (!button || button.disabled || button.dataset.busy === "1") return;
    const choicePlan = collectQuestionChoices(card);
    if (!options.auto && choicePlan.instruction && context && context.request && Array.isArray(context.files) && context.files.length) {
      runTurn(
        { ...context.request, text: choicePlan.instruction },
        { userText: choicePlan.instruction, files: context.files, echoUser: true, autoBuild: true },
      );
      return;
    }
    let overrides;
    try {
      overrides = collectOverrides(draft, card);
    } catch (error) {
      toast(error.message, true);
      return;
    }
    overrides.fields = { ...(overrides.fields || {}), ...(choicePlan.fields || {}) };
    if (choicePlan.output_mode) overrides.output_mode = choicePlan.output_mode;
    button.dataset.busy = "1";
    button.disabled = true;
    const label = button.querySelector("span");
    if (label) label.textContent = "正在提交…";
    try {
      const result = await fetchJSON("/api/build", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ draft_id: draft.id, overrides }),
      });
      const ui = createJobMessage(result.job_id, draft, card);
      startPolling(ui);
    } catch (error) {
      if (error instanceof AuthError) {
        showLogin();
      } else {
        toast(error.message || "提交生成任务失败", true);
      }
    } finally {
      button.dataset.busy = "";
      if (label) label.textContent = button.dataset.label || "确认并生成触觉产物";
      updateBuildState(draft, card);
    }
  }

  /* ------------------------------------------------------------------ */
  /* Job card and polling                                                */
  /* ------------------------------------------------------------------ */

  function jobTitle(subject, mode) {
    if (subject === "function") return "函数图像 · 触觉教材板";
    if (subject === "robot") return mode === "volumetric_model" ? "机械臂 · 三维立体模型" : "机械臂 · 浮雕触觉板";
    if (subject === "scene") return "触觉场景 · 触觉教材板";
    if (subject === "document") return "盲文文档 · 逐页触觉板";
    if (subject === "mesh") return mode === "silhouette_relief" ? "三维文件 · 轮廓浮雕" : "三维文件 · 缩放立体模型";
    if (subject === "model3d") return "触觉 3D 模型";
    if (subject === "reconstruct") return "照片级 3D 重建";
    return "触觉产物";
  }

  function createJobMessage(jobId, draft, draftCard) {
    showConversation();
    const { wrap, body } = agentMessage();
    agentText(body, "收到。现在开始生成 STL、触觉预览、合规报告、讲解音频和二维码；完成后可以直接下载。");
    const card = document.createElement("section");
    card.className = "card";
    body.appendChild(card);
    const ui = {
      jobId,
      body,
      card,
      draftCard,
      subject: draft.subject,
      tab: "preview",
      job: { status: "queued", progress: 0, message: "任务已排队" },
      details: null,
      detailsPromise: null,
      signature: "",
      pollErrors: 0,
      viewer: null,
      wrap,
    };
    card.addEventListener("click", (event) => handleJobClick(event, ui));
    state.activeJob = ui;
    renderJob(ui, true);
    scrollToEnd();
    return ui;
  }

  function jobStepIndex(progress) {
    const value = Number(progress || 0);
    if (value >= 90) return 4;
    if (value >= 72) return 3;
    if (value >= 45) return 2;
    if (value >= 10) return 1;
    return 0;
  }

  function stepperHtml(job) {
    const labels = ["读取草稿", "几何建模", "讲解与二维码", "合规与清单"];
    const active = jobStepIndex(job.progress);
    return `
      <div class="stepper">
        ${labels.map((label, index) => {
          let className = "";
          if (job.status === "failed" && index === Math.min(active, labels.length - 1)) className = "failed";
          else if (job.status === "done" || index < active) className = "done";
          else if (index === active) className = "active";
          return `<div class="step ${className}"><i>${index + 1}</i><span>${label}</span></div>`;
        }).join("")}
      </div>
    `;
  }

  function jobBadges(job) {
    const badges = [];
    if (job.mode) badges.push(`<span class="pill info">${escapeHtml(MODE_LABEL[job.mode] || job.mode)}</span>`);
    if (job.status === "done") {
      badges.push(job.printable
        ? '<span class="pill good">可打印 · 无 FAIL</span>'
        : '<span class="pill bad">存在阻断打印的 FAIL</span>');
      badges.push(job.standards_clear
        ? '<span class="pill good">完全合规</span>'
        : '<span class="pill warn">未达完全合规 · 见报告</span>');
    }
    if (Array.isArray(job.artifacts) && job.artifacts.length) {
      badges.push(`<span class="pill">${job.artifacts.length} 个文件</span>`);
    }
    return badges.join("");
  }

  function renderJob(ui, force = false) {
    const job = ui.job || {};
    const signature = [
      job.status, job.progress, job.message, job.title, job.mode,
      job.printable, job.standards_clear,
      Array.isArray(job.artifacts) ? job.artifacts.length : 0,
      ui.tab,
    ].join("|");
    if (!force && signature === ui.signature) return;
    if (ui.viewer) closeViewer(ui);
    ui.signature = signature;

    const progress = job.status === "done" || job.status === "failed"
      ? 100
      : Math.max(0, Math.min(100, Number(job.progress || 0)));
    const statusLabel = { queued: "排队", building: "建模中", done: "完成", failed: "失败" }[job.status] || job.status;
    const statusClass = job.status === "failed" ? "bad" : job.status === "done" ? "good" : "warn";
    const title = job.title || jobTitle(ui.subject, job.mode);
    const message = job.message || (job.status === "done" ? "全部产物已写入作业目录" : "正在处理");

    let content = `
      <div class="job-top">
        <div>
          <span class="eyebrow">STEP 03 · 触觉产物</span>
          <h3>${escapeHtml(title)}</h3>
          <p>作业 ${escapeHtml(ui.jobId)} · ${escapeHtml(message)}</p>
        </div>
        <span class="pill ${statusClass}">${escapeHtml(statusLabel)}</span>
      </div>
      ${stepperHtml(job)}
      <div class="progress-line"><i style="width:${progress}%"></i></div>
      <div class="progress-meta"><span>${escapeHtml(message)}</span><span>${progress}%</span></div>
      <div class="job-meta">${jobBadges(job)}</div>
    `;

    if (job.status === "failed") {
      content += `
        <div class="callout bad" style="margin-top:12px">
          <strong>生成没有完成。</strong><br>
          ${escapeHtml(job.error || message)}
        </div>
        <div class="action-row">
          <button class="btn" type="button" data-scroll-draft>${icon("refresh")}回到草稿重试</button>
          <a class="btn ghost" href="/files/${encodeURIComponent(ui.jobId)}/error.txt" target="_blank" rel="noopener">查看 error.txt</a>
        </div>
      `;
    } else if (job.status === "done") {
      content += `
        <div class="tabs" role="tablist">
          ${JOB_TABS.map(([key, label]) => `<button class="tab ${ui.tab === key ? "active" : ""}" type="button" data-job-tab="${key}">${label}</button>`).join("")}
        </div>
        <div class="panel" data-panel></div>
      `;
    } else {
      content += `
        <div class="building-note">
          正在生成 STL、触觉预览、合规报告、讲解音频与二维码。这个页面会自动刷新。
        </div>
        <div class="skeleton"></div>
        <div class="skeleton short"></div>
      `;
    }

    ui.card.innerHTML = content;
    if (job.status === "done") {
      renderJobPanel(ui);
      ensureJobDetails(ui);
    }
  }

  function loadingPanel(text) {
    return `<div class="building-note">${escapeHtml(text || "正在读取作业文件…")}</div><div class="skeleton"></div>`;
  }

  function evidencePanel(ui) {
    const manifest = ui.details && ui.details.manifest;
    if (!manifest) return "";
    const artifacts = Array.isArray(manifest.artifacts) ? manifest.artifacts : [];
    const stl = artifacts.find((item) => item && item.name === "model.stl")
      || artifacts.find((item) => item && /\.stl$/i.test(item.name));
    const software = manifest.software || {};
    const fields = (manifest.input && manifest.input.fields) || {};
    const extraction = fields.extraction || {};
    const sourceParts = [];
    if (extraction.provider) sourceParts.push(extraction.provider);
    if (extraction.model) sourceParts.push(extraction.model);
    const reconstruction = fields.reconstruction || {};
    const providerGeneration = fields.provider_generation || {};
    if (ui.job && ui.job.mode === "reconstruction") {
      sourceParts.length = 0;
      if (reconstruction.label || reconstruction.provider) sourceParts.push(reconstruction.label || reconstruction.provider);
      if (reconstruction.model) sourceParts.push(reconstruction.model);
      sourceParts.push("照片级重建服务");
    } else if (ui.job && ui.job.mode === "model3d" && providerGeneration.enabled) {
      sourceParts.length = 0;
      if (providerGeneration.provider_label || providerGeneration.provider) sourceParts.push(providerGeneration.provider_label || providerGeneration.provider);
      if (providerGeneration.model) sourceParts.push(providerGeneration.model);
      if (providerGeneration.quality) sourceParts.push(`${providerGeneration.quality} 质量`);
      sourceParts.push("文字生成三维模型");
    }
    const source = sourceParts.length ? sourceParts.join(" / ") : "本地解析或图形编辑器";
    const report = ui.details.report || {};
    const verdict = report.standards_clear
      ? "完全合规"
      : report.printable
        ? "可打印，存在偏离项"
        : "未通过";
    const hash = (stl && stl.sha256) || "";
    const isModel3D = ui.job && ui.job.mode === "model3d";
    const isReconstruct = ui.job && ui.job.mode === "reconstruction";
    const isGenerated3D = isModel3D && Boolean(providerGeneration.enabled);
    return `
      <section class="evidence-card">
        <div class="evidence-head">
          <span class="eyebrow">MANUFACTURING EVIDENCE</span>
          <strong>${isReconstruct ? "纹理来自照片级重建服务，打印结构由本地组装" : isGenerated3D ? "主体来自三维生成模型，盲文与底座由本地组装" : isModel3D ? "这个模型由本地确定性编译器生成" : "这块板不是大模型画出来的 mesh"}</strong>
        </div>
        <p class="evidence-note">${isReconstruct ? "大模型只负责读图与写重建计划；纹理网格由专门的三维重建服务生成，底座、支撑、盲文和 PASS/FAIL 由本地确定性内核计算。" : isGenerated3D ? "文字只描述物体本身；完整网格由三维生成模型输出，标题、底座、方向、盲文和 PASS/FAIL 由本地确定性内核计算。" : "大模型只负责理解与结构化；毫米坐标、网格和 PASS/FAIL 由本地确定性内核计算。"}下面这些值可以复核。</p>
        <div class="evidence-grid">
          <div><span>语义来源</span><b>${escapeHtml(source)}</b></div>
          <div><span>几何内核</span><b>TouchLearn ${escapeHtml(software.agent_version || "—")} · Python ${escapeHtml(software.python || "—")}</b></div>
          <div><span>STL SHA-256</span><b class="mono" title="${escapeHtml(hash)}">${escapeHtml(hash ? `${hash.slice(0, 16)}…` : "未找到")}</b></div>
          <div><span>合规判定</span><b>${escapeHtml(verdict)}</b></div>
        </div>
        <div class="evidence-actions">
          <button class="btn ghost" type="button" data-verify-artifacts>${icon("check")}校验产物完整性</button>
          <span class="hint-line" data-verify-result>对照 manifest.json 的 SHA-256 检查文件是否被截断或篡改。</span>
        </div>
      </section>`;
  }

  function previewPanel(ui) {
    const base = `/files/${encodeURIComponent(ui.jobId)}`;
    const mode = ui.job.mode;
    let hint = "立体模型：预览为等轴测投影；切片时请检查支撑与摆放方向。预览与 STL 来自同一份几何。";
    if (mode === "tactile_plate") {
      hint = "触觉教材板（A5 起，按内容自动放大到 A4/A3）：浮雕面朝上、底座贴床，勿开启顶面熨烫。预览 SVG 与 STL 来自同一份几何，不是另画的示意图。";
    } else if (mode === "tactile_document") {
      hint = "盲文文档板：每页一个独立 STL，行距 12 mm、方距 6.9 mm 固定不变。浮雕面朝上、底座贴床，勿开启顶面熨烫；打印后按 braille_map.md 逐方读校。";
    } else if (mode === "model3d") {
      const artifacts = (ui.details && ui.details.manifest && ui.details.manifest.artifacts) || [];
      const generated = artifacts.some((item) => item && item.name === "model_view.html");
      hint = generated
        ? "生成式 3D 模型：主体由三维生成模型一次输出，底座贴床；标题、底座、前后方向和盲文由本地统一添加。AI 网格可能含开放边，切片前请先修复。"
        : "触觉 3D 模型：底座贴床，行星/部件由立柱支撑在轨道或底板上；名称用 GF 0019-2018 中文盲文优先刻在部件表面，行星和过小部件刻在底座表面。预览与 STL 来自同一份几何。";
    } else if (mode === "reconstruction") {
      hint = "照片级 3D 重建：带纹理的 GLB 保留颜色与细节；STL 是带底座、盲文标题、底座盲文图例和二维码位的单色打印件。AI 重建网格可能含开放边，切片前请先修复。";
    }
    const artifacts = (ui.details && ui.details.manifest && ui.details.manifest.artifacts) || [];
    const hasGlb = artifacts.some((item) => item && item.name === "model_textured.glb");
    const hasPhotoView = artifacts.some((item) => item && item.name === "photo_view.html");
    const hasModelView = artifacts.some((item) => item && item.name === "model_view.html");
    const viewerPage = hasPhotoView ? "photo_view.html" : hasModelView ? "model_view.html" : "";
    const textured = hasGlb
      ? `<div class="action-row">
          <a class="btn" href="${base}/model_textured.glb?download=1" download="touchlearn-${ui.jobId}-model_textured.glb">${icon("download")}下载纹理 GLB</a>
          ${viewerPage ? `<a class="btn ghost" href="${base}/${viewerPage}" target="_blank" rel="noopener">${icon("cube")}旋转查看纹理模型</a>` : ""}
        </div>
        <p class="hint-line">GLB 保留颜色与材质，可在支持 glTF 的查看器或多材料切片器中打开；STL 不携带颜色。</p>`
      : "";
    const hasCompanion = artifacts.some((item) => item && item.name === "plate_model.stl");
    const companion = hasCompanion
      ? `<div class="action-row">
          <a class="btn" href="${base}/plate_model.stl?download=1" download="touchlearn-${ui.jobId}-plate_model.stl">${icon("download")}下载配套触觉板 STL</a>
          <a class="btn ghost" href="${base}/plate_preview.svg" target="_blank" rel="noopener">${icon("external")}查看配套触觉板预览</a>
        </div>
        <p class="hint-line">配套触觉板用二维图块表达整体方位、轨道顺序和名称索引；先摸板建立方位，再摸 3D 模型。</p>`
      : "";
    let documentPages = "";
    if (mode === "tactile_document") {
      const pages = artifacts
        .map((item) => {
          const match = item && /^model(?:-p(\d+))?\.stl$/i.exec(item.name || "");
          if (!match) return null;
          return { page: match[1] ? Number(match[1]) : 1, model: item.name };
        })
        .filter(Boolean)
        .sort((a, b) => a.page - b.page);
      const mapAll = artifacts.some((item) => item && item.name === "braille_map_all.md");
      if (pages.length) {
        documentPages = `
          <div class="table-scroll">
            <table class="data">
              <thead><tr><th>页</th><th>STL</th><th>板面预览</th><th>逐方对照</th></tr></thead>
              <tbody>${pages.map((entry) => {
                const suffix = entry.page === 1 ? "" : `-p${entry.page}`;
                return `<tr>
                  <td class="mono">${entry.page}</td>
                  <td><a href="${base}/${entry.model}?download=1" download="touchlearn-${ui.jobId}-${entry.model}">${icon("download")}${escapeHtml(entry.model)}</a></td>
                  <td><a href="${base}/preview${suffix}.svg" target="_blank" rel="noopener">打开 SVG</a></td>
                  <td><a href="${base}/braille_map${suffix}.md" target="_blank" rel="noopener">对照表</a></td>
                </tr>`;
              }).join("")}</tbody>
            </table>
          </div>
          <p class="hint-line">每页是一个独立板材，逐页装夹打印。${mapAll ? `<a href="${base}/braille_map_all.md" target="_blank" rel="noopener">braille_map_all.md</a> 是整本逐方对照表。` : ""}</p>
        `;
      }
    }
    return `
      <div class="preview-frame"><img src="${base}/preview.svg" alt="触觉产物预览"></div>
      ${textured}
      ${companion}
      ${documentPages}
      <div class="action-row">
        <a class="btn primary" href="${base}/model.stl?download=1" download="touchlearn-${ui.jobId}-model.stl">${icon("download")}下载 STL${mode === "tactile_document" ? "（第 1 页）" : ""}</a>
        <button class="btn" type="button" data-print-job>${icon("printer")}发送到打印机</button>
        <a class="btn" href="/api/jobs/${encodeURIComponent(ui.jobId)}/bundle.zip" download="touchlearn-${ui.jobId}.zip">${icon("download")}下载整包 ZIP</a>
        ${mode === "tactile_document" ? "" : `<button class="btn" type="button" data-open-viewer>${icon("cube")}三维旋转查看</button>`}
        <a class="btn" href="${base}/compliance.md" target="_blank" rel="noopener">${icon("external")}打开合规报告</a>
      </div>
      ${evidencePanel(ui)}
      <div data-viewer-slot></div>
      <p class="hint-line">${escapeHtml(hint)}</p>
      <p class="hint-line">STL 是二进制网格文件，请用 Bambu Studio、PrusaSlicer 或 Cura 打开；ZIP 是标准压缩包。Word 和 VS Code 不是查看这两种文件的工具。</p>
    `;
  }

  function compliancePanel(ui) {
    if (!ui.details) {
      ensureJobDetails(ui);
      return loadingPanel("正在读取合规报告…");
    }
    const report = ui.details.report;
    if (!report) {
      return `
        <div class="callout warn"><strong>合规报告还没准备好。</strong> 可以稍后重试，或直接打开 compliance.md。</div>
        <div class="action-row">
          <button class="btn" type="button" data-reload-details>${icon("refresh")}重新读取</button>
          <a class="btn" href="/files/${encodeURIComponent(ui.jobId)}/compliance.md" target="_blank" rel="noopener">打开 compliance.md</a>
        </div>
      `;
    }
    const counts = report.counts || {};
    const order = ["PASS", "FAIL", "DEVIATION", "NEEDS_REVIEW", "NOT_APPLICABLE"];
    const pills = order
      .filter((status) => counts[status])
      .map((status) => {
        const kind = status === "FAIL" ? "bad" : status === "PASS" ? "good" : status === "NOT_APPLICABLE" ? "" : "warn";
        return `<span class="pill ${kind}">${escapeHtml(STATUS_LABEL[status] || status)} ${counts[status]}</span>`;
      }).join("");
    const note = report.printable
      ? (report.standards_clear
        ? '<div class="callout good">几何与工艺检查全部通过，可以进入切片打印。</div>'
        : '<div class="callout warn"><strong>可打印，但还不是“完全合规”。</strong> 报告里存在工艺偏离或待人工复核项；交付给教学场景前请逐条确认。</div>')
      : '<div class="callout bad"><strong>存在阻断打印的 FAIL。</strong> 请先修复网格或参数，再下载 STL。</div>';
    const rows = (report.checks || []).map((check) => `
      <tr>
        <td><span class="status-tag ${escapeHtml(check.status)}">${escapeHtml(STATUS_LABEL[check.status] || check.status)}</span></td>
        <td class="mono">${escapeHtml(check.rule_id)}</td>
        <td>${escapeHtml(check.measured)}</td>
        <td>${escapeHtml(check.message)}</td>
      </tr>
    `).join("");
    const standards = (report.standards || []).map((standard) => `
      <details class="standard-item">
        <summary>
          <span class="standard-number">${escapeHtml(standard.number)}</span>
          <span class="standard-title">${escapeHtml(standard.title)}</span>
          <span class="standard-status">${escapeHtml(standard.status)} · ${escapeHtml(standard.effective || "")}</span>
        </summary>
        <div class="standard-body">
          ${escapeHtml(standard.scope || "")}
          ${standard.note ? `<br><br>${escapeHtml(standard.note)}` : ""}
          <br><br><a href="${escapeHtml(standard.url)}" target="_blank" rel="noopener">${escapeHtml(standard.url)}</a>
        </div>
      </details>
    `).join("");
    return `
      ${note}
      <div class="pill-row" style="margin-top:9px">${pills}</div>
      <div class="check-table-wrap">
        <table class="checks">
          <thead><tr><th>状态</th><th>规则</th><th>实测</th><th>说明</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
      <div class="standard-list">${standards}</div>
      <p class="hint-line"><strong>可打印</strong>只表示没有 FAIL；<strong>完全合规</strong>还要求没有工艺偏离和待人工复核项。内部检查通过不等于国家标准认证。</p>
    `;
  }

  function audioPanel(ui) {
    if (!ui.details) {
      ensureJobDetails(ui);
      return loadingPanel("正在读取讲解稿与音频…");
    }
    const manifest = ui.details.manifest;
    const audio = (manifest && manifest.audio) || {};
    const script = ui.details.script || "";
    const base = `/files/${encodeURIComponent(ui.jobId)}`;
    const audioFile = audio.audio_file || (audio.wav_ready ? "narration.wav" : "");
    const audioReady = Boolean(audioFile);
    const audioLabel = audioFile.endsWith(".mp3") ? "下载 MP3" : "下载 WAV";
    const player = audioReady
      ? `<audio controls preload="metadata" src="${base}/${encodeURIComponent(audioFile)}"></audio>`
      : `
        <div class="callout">
          当前服务器没有可用的语音合成${audio.tts_message ? `（${escapeHtml(audio.tts_message)}）` : ""}。可以先用浏览器朗读讲解稿。
        </div>
        ${script ? `<div class="action-row"><button class="btn primary" type="button" data-speak>${icon("audio")}<span>朗读讲解稿</span></button></div>` : ""}
      `;
    return `
      ${player}
      <div class="action-row">
        ${audioReady ? `<a class="btn" href="${base}/${encodeURIComponent(audioFile)}?download=1" download="touchlearn-${ui.jobId}-${audioFile}">${icon("download")}${audioLabel}</a>` : ""}
        <a class="btn" href="${base}/audio_script.txt?download=1" download="touchlearn-${ui.jobId}-audio_script.txt">${icon("download")}下载讲解稿</a>
        <a class="btn" href="/audio/${encodeURIComponent(ui.jobId)}/" target="_blank" rel="noopener">${icon("external")}手机版音频页</a>
      </div>
      <pre class="script-box">${escapeHtml(script || "讲解稿尚未生成。")}</pre>
      <p class="hint-line">讲解按触摸探索路径组织：先定位板面与方向，再沿曲线或结构追踪，最后报关键点与尺寸。</p>
    `;
  }

  function qrPanel(ui) {
    const base = `/files/${encodeURIComponent(ui.jobId)}`;
    const manifest = ui.details && ui.details.manifest;
    const fallback = `${(state.health && state.health.public_base_url) || location.origin}/audio/${ui.jobId}/`;
    const payload = (manifest && manifest.qr && manifest.qr.payload) || fallback;
    return `
      <div class="qr-layout">
        <div class="qr-frame"><img src="${base}/qr_card.svg" alt="讲解音频二维码卡片"></div>
        <div>
          <h3>手机扫码听讲解</h3>
          <p class="hint-line">二维码地址取自本次访问的域名。用同一网络或同一公网地址打开即可；如果服务停止，链接会失效。</p>
          <span class="qr-url">${escapeHtml(payload)}</span>
          <div class="action-row">
            <a class="btn" href="${base}/qr.png?download=1" download="touchlearn-${ui.jobId}-qr.png">${icon("download")}二维码 PNG</a>
            <a class="btn" href="${base}/qr_card.svg?download=1" download="touchlearn-${ui.jobId}-qr_card.svg">${icon("download")}二维码卡片</a>
            <button class="btn" type="button" data-copy="${escapeHtml(payload)}">${icon("copy")}复制链接</button>
          </div>
        </div>
      </div>
      <p class="hint-line">建议把二维码卡片贴在作品卡或说明页上；二维码指向本作业的讲解音频页，不需要登录。</p>
    `;
  }

  function orientationLabel(value) {
    if (!value) return "—";
    if (String(value).includes("relief face up")) return "浮雕面朝上，底座贴床";
    if (String(value).includes("base flat on the bed")) return "底座贴床，轨道与行星按预览摆放";
    if (String(value).includes("as previewed")) return "按预览方向摆放，底座贴床";
    return value;
  }

  function supportsLabel(value) {
    if (!value) return "—";
    if (value === "none") return "无";
    if (String(value).includes("long overhangs")) return "仅在长悬垂和太阳底座下使用树状支撑，避开盲文表面";
    if (String(value).includes("tree supports")) return "关节、夹爪和悬垂处使用树状支撑";
    return value;
  }

  function printNote(value) {
    if (!value) return "";
    if (String(value).includes("do not iron")) {
      return "0.2 mm 层高可保留 0.8 mm 浮雕与 0.6 mm 盲文点；不要开启顶面熨烫。";
    }
    if (String(value).includes("1.6 mm braille dots")) {
      return "0.16 mm 层高和 0.4 mm 喷嘴可保留 1.6 mm 盲文点；打印前确认模型在 220×220×250 mm 成型空间内。";
    }
    if (String(value).includes("standards report flags overhang")) {
      return "请在切片软件中检查预览；报告把超过 5% 的悬垂标为工艺提示，而不是几何错误。";
    }
    return value;
  }

  function brailleCellHtml(cell) {
    // Visual order of the six dots: 1 4 / 2 5 / 3 6.
    const order = [1, 4, 2, 5, 3, 6];
    const dots = new Set(Array.isArray(cell) ? cell : []);
    const title = dots.size ? `点 ${Array.from(dots).join("-")}` : "空单元";
    return `<span class="braille-cell" title="${escapeHtml(title)}">${order
      .map((dot) => `<i class="${dots.has(dot) ? "on" : ""}"></i>`)
      .join("")}</span>`;
  }

  function brailleRowsHtml(rows) {
    if (!Array.isArray(rows) || !rows.length) return "";
    return rows
      .map((row) => {
        const label = row.kind === "space" ? "空格" : escapeHtml(row.char || "");
        const pinyin = row.pinyin ? `<small>${escapeHtml(row.pinyin)}</small>` : "";
        const cells = (row.cells || []).map(brailleCellHtml).join("");
        return `<div class="braille-char"><b>${label}</b>${pinyin}<span class="braille-cells">${cells}</span></div>`;
      })
      .join("");
  }

  function brailleDecoder(braille) {
    if (!braille) return "";
    const titleCells = Array.isArray(braille.title_cells) ? braille.title_cells : [];
    const labels = Array.isArray(braille.labels) ? braille.labels : [];
    if (!titleCells.length && !labels.length) return "";
    const truncation = braille.title_truncated
      ? '<div class="callout warn">标题太长，当前底座只能放下部分字符；这不是乱码，但请缩短标题后重新生成。</div>'
      : "";
    const titleLines = Array.isArray(braille.title_lines) ? braille.title_lines : [];
    const layout = titleLines.length
      ? `<p class="hint-line">铭牌排版：${titleLines.map((line) => escapeHtml(line)).join(" / ")}</p>`
      : "";
    const labelList = labels.length
      ? `<div class="braille-label-list">${labels
          .map(
            (item) => `
          <div class="braille-label">
            <strong>${escapeHtml(String(item.legend_index || ""))}. ${escapeHtml(item.text || "")}</strong>
            ${item.truncated ? '<small class="braille-warn">名称过长，图例只放下了部分字符</small>' : ""}
            <span class="mono">${(item.cells || []).map((cell) => (cell || []).join("-") || "空").join(" / ")}</span>
            <div class="braille-decode-row">${brailleRowsHtml(item.reading)}</div>
          </div>`
          )
          .join("")}</div>`
      : "";
    return `
      <div class="braille-decoder">
        <h3>盲文对照（给明眼人看）</h3>
        <p class="hint-line">每个 2×3 点格是一个盲文单元，点按 1–6 编号；同一格里的点组合对应一个声母、韵母或声调，不是随机装饰。${escapeHtml(braille.standard || "GF 0019-2018")} 的声调省略规则也会让不同音节的格数不一样。</p>
        ${truncation}
        ${layout}
        <div class="braille-decode-row">${brailleRowsHtml(titleCells)}</div>
        ${labelList}
        <p class="hint-line">点格顺序：左上 1、左中 2、左下 3；右上 4、右中 5、右下 6。空单元表示词间空格。</p>
      </div>
    `;
  }

  function printPanel(ui) {
    if (!ui.details) {
      ensureJobDetails(ui);
      return loadingPanel("正在读取打印参数…");
    }
    const manifest = ui.details.manifest;
    if (!manifest) {
      return `
        <div class="callout warn">清单还没准备好。可以重新读取，或直接下载整包。</div>
        <div class="action-row">
          <button class="btn" type="button" data-reload-details>${icon("refresh")}重新读取</button>
          <a class="btn" href="/api/jobs/${encodeURIComponent(ui.jobId)}/bundle.zip" download="touchlearn-${ui.jobId}.zip">下载整包 ZIP</a>
        </div>
      `;
    }
    const print = manifest.print || {};
    const mesh = (manifest.geometry && manifest.geometry.mesh) || {};
    const braille = (manifest.geometry && manifest.geometry.meta && manifest.geometry.meta.braille) || {};
    const size = print.size_mm || mesh.size_mm;
    const items = [
      ["板面 / 形态", print.paper || "—"],
      ["尺寸 / mm", Array.isArray(size) ? size.map((value) => fmtNumber(value, 1)).join(" × ") : "—"],
      ["摆放方向", orientationLabel(print.orientation)],
      ["喷嘴", print.nozzle_mm ? `${print.nozzle_mm} mm` : "—"],
      ["层高", print.layer_height_mm ? `${print.layer_height_mm} mm` : "—"],
      ["墙线", print.perimeters ? `${print.perimeters} 圈` : "—"],
      ["填充", print.infill_percent ? `${print.infill_percent}%` : "—"],
      ["支撑", supportsLabel(print.supports)],
      ["三角面", mesh.triangles ?? "—"],
    ];
    return `
      <div class="print-grid">
        ${items.map(([key, value]) => `<div class="print-item"><span class="k">${escapeHtml(key)}</span><span class="v">${escapeHtml(value)}</span></div>`).join("")}
      </div>
      <p class="hint-line">${escapeHtml(printNote(print.notes) || "请按切片软件预览确认摆放方向与支撑。")}</p>
      ${brailleDecoder(braille)}
      <div class="action-row">
        <a class="btn" href="/files/${encodeURIComponent(ui.jobId)}/README.txt?download=1" download="touchlearn-${ui.jobId}-README.txt">${icon("download")}下载打印说明</a>
        <a class="btn" href="/api/jobs/${encodeURIComponent(ui.jobId)}/bundle.zip" download="touchlearn-${ui.jobId}.zip">${icon("download")}下载整包 ZIP</a>
      </div>
      <p class="hint-line">STL 可直接导入 Bambu Studio、PrusaSlicer、Cura 等切片软件；如果管理员配置了 OctoPrint 或 Moonraker，也可以点“发送到打印机”，先做尺寸检查再下发。若模型有悬垂，报告会标记为工艺提示而不是几何错误。</p>
    `;
  }

  function renderJobPanel(ui) {
    const panel = ui.card.querySelector("[data-panel]");
    if (!panel) return;
    // 三维视图是独立 WebGL 上下文，重绘 panel 会直接把它从 DOM 里摘掉。
    // 详情异步返回时不要覆盖正在查看的视图，等用户关闭后再刷新。
    if (ui.viewer) return;
    if (ui.tab === "preview") panel.innerHTML = previewPanel(ui);
    else if (ui.tab === "compliance") panel.innerHTML = compliancePanel(ui);
    else if (ui.tab === "audio") panel.innerHTML = audioPanel(ui);
    else if (ui.tab === "qr") panel.innerHTML = qrPanel(ui);
    else panel.innerHTML = printPanel(ui);
  }

  function handleJobClick(event, ui) {
    const tab = event.target.closest("[data-job-tab]");
    if (tab) {
      ui.tab = tab.dataset.jobTab;
      renderJob(ui, true);
      return;
    }
    const copy = event.target.closest("[data-copy]");
    if (copy) {
      copyText(copy.dataset.copy || "");
      return;
    }
    if (event.target.closest("[data-open-viewer]")) {
      openViewer(ui);
      return;
    }
    if (event.target.closest("[data-print-job]")) {
      if (window.TouchLearnPrint) window.TouchLearnPrint.open({ jobId: ui.jobId });
      else toast("打印扩展没有加载，请刷新页面。", true);
      return;
    }
    const verify = event.target.closest("[data-verify-artifacts]");
    if (verify) {
      verifyArtifacts(ui, verify);
      return;
    }
    if (event.target.closest("[data-close-viewer]")) {
      closeViewer(ui);
      return;
    }
    if (event.target.closest("[data-speak]")) {
      toggleSpeak(ui);
      return;
    }
    if (event.target.closest("[data-scroll-draft]")) {
      if (ui.draftCard) ui.draftCard.scrollIntoView({ behavior: "smooth", block: "start" });
      return;
    }
    if (event.target.closest("[data-reload-details]")) {
      ui.details = null;
      ui.detailsPromise = null;
      ensureJobDetails(ui);
      renderJobPanel(ui);
    }
  }

  async function verifyArtifacts(ui, button) {
    const result = button.parentElement.querySelector("[data-verify-result]");
    button.disabled = true;
    if (result) result.textContent = "正在核对 manifest.json 里的 SHA-256…";
    try {
      const data = await fetchJSON(`/api/jobs/${encodeURIComponent(ui.jobId)}/verify`);
      if (result) {
        if (data.ok) {
          result.textContent = `${data.checked} 个文件哈希一致，产物未被截断或篡改。`;
        } else {
          const names = (data.mismatches || []).map((item) => item.name).filter(Boolean);
          result.textContent = `校验失败：${names.length ? names.join("、") : "有文件缺失"}。建议重新生成。`;
        }
      }
    } catch (error) {
      if (result) result.textContent = `校验失败：${error.message || "网络错误"}`;
    } finally {
      button.disabled = false;
    }
  }

  function ensureJobDetails(ui) {
    if (ui.details || ui.detailsPromise) return ui.detailsPromise || ui.details;
    const base = `/files/${encodeURIComponent(ui.jobId)}`;
    ui.detailsPromise = (async () => {
      const [report, manifest, script] = await Promise.all([
        fetchJSON(`/api/jobs/${encodeURIComponent(ui.jobId)}/report`).catch(() => null),
        fetchJSON(`${base}/manifest.json`).catch(() => null),
        fetch(`${base}/audio_script.txt`, { credentials: "same-origin" })
          .then((response) => (response.ok ? response.text() : ""))
          .catch(() => ""),
      ]);
      ui.details = { report, manifest, script: script || "" };
      renderJobPanel(ui);
    })().finally(() => {
      ui.detailsPromise = null;
    });
    return ui.detailsPromise;
  }

  const JOB_STEP_LINES = [
    "正在读取草稿。",
    "正在做几何建模，计算盲文点位和板体。",
    "正在生成讲解音频和二维码。",
    "正在做合规检查并写清单。",
  ];

  /* A blind user cannot see the progress bar, so each stage change is spoken
     once.  `notify` queues instead of interrupting whatever is being read. */
  function announceJobProgress(ui, job) {
    const voice = window.touchlearnVoice;
    if (!voice || typeof voice.notify !== "function" || !voice.isOn || !voice.isOn()) return;
    const status = String(job.status || "");
    if (status === "done" || status === "failed") {
      if (ui.spokenStatus === status) return;
      ui.spokenStatus = status;
      if (status === "done") {
        voice.notify("建模完成，产物已经生成。");
      } else {
        const reason = String(job.error || job.message || "").trim();
        voice.notify(reason ? `生成失败。${reason}` : "生成失败，请回到草稿重试。");
      }
      return;
    }
    const step = Math.min(jobStepIndex(job.progress), JOB_STEP_LINES.length - 1);
    if (ui.spokenStep === step) return;
    ui.spokenStep = step;
    const message = String(job.message || "").trim().replace(/^正在/, "");
    let line = JOB_STEP_LINES[step];
    if (status === "queued" || message === "排队中") {
      line = "已提交，正在等待构建。";
    } else if (message && message !== "开始构建") {
      line = `正在${message}。`;
    }
    voice.notify(line);
  }

  function startPolling(ui) {
    stopPolling();
    state.activeJob = ui;
    const tick = async () => {
      try {
        const job = await fetchJSON(`/api/jobs/${encodeURIComponent(ui.jobId)}`);
        ui.job = job;
        ui.pollErrors = 0;
        announceJobProgress(ui, job);
        renderJob(ui);
        if (job.status === "done") {
          stopPolling();
          await ensureJobDetails(ui);
        } else if (job.status === "failed") {
          stopPolling();
        }
      } catch (error) {
        if (error instanceof AuthError) {
          stopPolling();
          showLogin();
          return;
        }
        ui.pollErrors += 1;
        if (ui.pollErrors > 10) {
          stopPolling();
          agentText(ui.body, `作业状态读取失败：${error.message || "未知错误"}`, true);
        }
      }
    };
    state.timer = setInterval(tick, 700);
    tick();
  }

  function stopPolling() {
    if (state.timer) {
      clearInterval(state.timer);
      state.timer = null;
    }
  }

  /* ------------------------------------------------------------------ */
  /* STL viewer                                                          */
  /* ------------------------------------------------------------------ */

  function parseBinarySTL(buffer) {
    const view = new DataView(buffer);
    if (buffer.byteLength < 84) return null;
    const count = view.getUint32(80, true);
    if (84 + count * 50 !== buffer.byteLength) return null;
    const positions = new Float32Array(count * 9);
    let offset = 84;
    for (let index = 0; index < count; index += 1) {
      offset += 12;
      for (let vertex = 0; vertex < 3; vertex += 1) {
        positions[index * 9 + vertex * 3] = view.getFloat32(offset, true);
        positions[index * 9 + vertex * 3 + 1] = view.getFloat32(offset + 4, true);
        positions[index * 9 + vertex * 3 + 2] = view.getFloat32(offset + 8, true);
        offset += 12;
      }
      offset += 2;
    }
    return { positions, count };
  }

  function parseAsciiSTL(text) {
    const values = [];
    const regex = /vertex\s+(-?[\d.eE+]+)\s+(-?[\d.eE+]+)\s+(-?[\d.eE+]+)/g;
    let match;
    while ((match = regex.exec(text))) {
      values.push(Number(match[1]), Number(match[2]), Number(match[3]));
    }
    if (values.length < 9) return null;
    const count = Math.floor(values.length / 9);
    return { positions: new Float32Array(values.slice(0, count * 9)), count };
  }

  async function loadSTL(url) {
    const response = await fetch(url, { credentials: "same-origin" });
    if (!response.ok) throw new Error("无法读取 STL 文件");
    const buffer = await response.arrayBuffer();
    let geometry = parseBinarySTL(buffer);
    if (!geometry) {
      const text = new TextDecoder("utf-8", { fatal: false }).decode(buffer);
      geometry = parseAsciiSTL(text);
    }
    if (!geometry || !geometry.count) throw new Error("STL 解析失败或文件为空");
    return geometry;
  }

  async function openViewer(ui) {
    const slot = ui.card.querySelector("[data-viewer-slot]");
    if (!slot) return;
    if (ui.viewer) {
      closeViewer(ui);
      return;
    }
    slot.innerHTML = `
      <div class="viewer-wrap">
        <div class="viewer-toolbar">
          <button class="viewer-tool" type="button" data-viewer-zoom-out aria-label="缩小" title="缩小">${icon("minus")}</button>
          <button class="viewer-tool" type="button" data-viewer-zoom-in aria-label="放大" title="放大">${icon("plus")}</button>
          <button class="viewer-tool" type="button" data-viewer-reset aria-label="重置视角" title="重置视角">${icon("refresh")}</button>
          <button class="viewer-tool" type="button" data-viewer-fullscreen aria-label="全屏查看" title="全屏查看">${icon("expand")}</button>
          <button class="viewer-tool viewer-close" type="button" data-close-viewer aria-label="关闭三维视图" title="关闭">${icon("close")}</button>
        </div>
        <canvas aria-label="STL 三维预览"></canvas>
        <span class="viewer-hint">拖动旋转 · 滚轮/双指缩放 · 双击重置 · Esc 关闭</span>
        <span class="viewer-zoom" data-viewer-zoom>100%</span>
      </div>
    `;
    try {
      const geometry = await loadSTL(`/files/${encodeURIComponent(ui.jobId)}/model.stl`);
      const canvas = slot.querySelector("canvas");
      if (!canvas || !canvas.isConnected) return;
      ui.viewer = createViewer(canvas, geometry, () => closeViewer(ui));
      requestAnimationFrame(() => {
        if (!slot.isConnected || !ui.viewer) return;
        const scroller = document.querySelector("#chatScroll");
        if (!scroller) return;
        const view = scroller.getBoundingClientRect();
        const rect = slot.getBoundingClientRect();
        if (rect.bottom > view.bottom - 10) {
          scroller.scrollTo({
            top: scroller.scrollTop + rect.bottom - view.bottom + 14,
            behavior: "smooth",
          });
        } else if (rect.top < view.top + 10) {
          scroller.scrollTo({
            top: scroller.scrollTop - (view.top + 10 - rect.top),
            behavior: "smooth",
          });
        }
      });
    } catch (error) {
      slot.innerHTML = `<p class="hint-line" style="color:var(--red)">${escapeHtml(error.message)}</p>`;
      ui.viewer = null;
    }
  }

  function closeViewer(ui) {
    if (!ui) return;
    if (ui.viewer) {
      ui.viewer.destroy();
      ui.viewer = null;
    }
    const slot = ui.card.querySelector("[data-viewer-slot]");
    if (slot) slot.innerHTML = "";
  }

  function createViewer(canvas, geometry, onClose) {
    const wrap = canvas.closest(".viewer-wrap") || canvas.parentElement;
    const gl = canvas.getContext("webgl", {
      alpha: true,
      antialias: true,
      depth: true,
      premultipliedAlpha: false,
      powerPreference: "high-performance",
    }) || canvas.getContext("experimental-webgl");
    if (!gl) {
      throw new Error("当前浏览器不支持 WebGL，无法显示三维预览。请使用最新版 Chrome、Edge 或 Safari。");
    }

    const count = geometry.count;
    const positions = geometry.positions;
    const bounds = {
      minX: Infinity,
      maxX: -Infinity,
      minY: Infinity,
      maxY: -Infinity,
      minZ: Infinity,
      maxZ: -Infinity,
    };
    for (let index = 0; index < count * 9; index += 3) {
      const x = positions[index];
      const y = positions[index + 1];
      const z = positions[index + 2];
      bounds.minX = Math.min(bounds.minX, x);
      bounds.maxX = Math.max(bounds.maxX, x);
      bounds.minY = Math.min(bounds.minY, y);
      bounds.maxY = Math.max(bounds.maxY, y);
      bounds.minZ = Math.min(bounds.minZ, z);
      bounds.maxZ = Math.max(bounds.maxZ, z);
    }
    const center = {
      x: (bounds.minX + bounds.maxX) / 2,
      y: (bounds.minY + bounds.maxY) / 2,
      z: (bounds.minZ + bounds.maxZ) / 2,
    };
    const radius = Math.max(
      0.5 * Math.hypot(
        bounds.maxX - bounds.minX,
        bounds.maxY - bounds.minY,
        bounds.maxZ - bounds.minZ,
      ),
      0.001,
    );
    const corners = [];
    for (const x of [bounds.minX, bounds.maxX]) {
      for (const y of [bounds.minY, bounds.maxY]) {
        for (const z of [bounds.minZ, bounds.maxZ]) {
          corners.push([x - center.x, y - center.y, z - center.z]);
        }
      }
    }

    // 触觉板是“底板 + 凸起字/点”的结构：按面积统计 z 分布，找出面积最大的
    // 上层平面（底板顶面），把高出来的部分标成浮雕。这样即使正对俯视，
    // 字和点也能靠颜色和光照边界和底板分开。
    const relief = (() => {
      const range = bounds.maxZ - bounds.minZ;
      if (range < 0.3) return { baseZ: bounds.maxZ, height: 1 };
      const bins = 96;
      const weights = new Float64Array(bins);
      for (let tri = 0; tri < count; tri += 1) {
        const base = tri * 9;
        const ax = positions[base];
        const ay = positions[base + 1];
        const az = positions[base + 2];
        const bx = positions[base + 3];
        const by = positions[base + 4];
        const bz = positions[base + 5];
        const cx = positions[base + 6];
        const cy = positions[base + 7];
        const cz = positions[base + 8];
        const ux = bx - ax;
        const uy = by - ay;
        const uz = bz - az;
        const vx = cx - ax;
        const vy = cy - ay;
        const vz = cz - az;
        const nx = uy * vz - uz * vy;
        const ny = uz * vx - ux * vz;
        const nz = ux * vy - uy * vx;
        const area = 0.5 * Math.hypot(nx, ny, nz);
        const zc = (az + bz + cz) / 3;
        const index = Math.min(
          bins - 1,
          Math.max(0, Math.floor(((zc - bounds.minZ) / range) * bins)),
        );
        weights[index] += area;
      }
      let best = bins - 1;
      let bestWeight = -1;
      for (let index = Math.floor(bins * 0.55); index < bins; index += 1) {
        if (weights[index] > bestWeight) {
          bestWeight = weights[index];
          best = index;
        }
      }
      const baseZ = bounds.minZ + ((best + 0.5) / bins) * range;
      const height = bounds.maxZ - baseZ;
      if (height < range * 0.03) return { baseZ: bounds.maxZ, height: 1 };
      return { baseZ, height };
    })();

    const normals = new Float32Array(count * 9);
    for (let tri = 0; tri < count; tri += 1) {
      const base = tri * 9;
      const ax = positions[base + 3] - positions[base];
      const ay = positions[base + 4] - positions[base + 1];
      const az = positions[base + 5] - positions[base + 2];
      const bx = positions[base + 6] - positions[base];
      const by = positions[base + 7] - positions[base + 1];
      const bz = positions[base + 8] - positions[base + 2];
      let nx = ay * bz - az * by;
      let ny = az * bx - ax * bz;
      let nz = ax * by - ay * bx;
      const length = Math.hypot(nx, ny, nz) || 1;
      nx /= length;
      ny /= length;
      nz /= length;
      for (let vertex = 0; vertex < 3; vertex += 1) {
        normals[base + vertex * 3] = nx;
        normals[base + vertex * 3 + 1] = ny;
        normals[base + vertex * 3 + 2] = nz;
      }
    }

    const vertexSource = `
      attribute vec3 aPos;
      attribute vec3 aNormal;
      uniform vec3 uCenter;
      uniform float uYaw;
      uniform float uPitch;
      uniform float uScale;
      uniform vec2 uPan;
      uniform vec2 uResolution;
      uniform float uRadius;
      uniform float uBaseZ;
      uniform float uRelief;
      varying vec3 vNormal;
      varying float vRelief;

      void main() {
        vRelief = clamp((aPos.z - uBaseZ) / uRelief, 0.0, 1.0);
        vec3 p = aPos - uCenter;
        float cy = cos(uYaw);
        float sy = sin(uYaw);
        vec3 r = vec3(p.x * cy - p.y * sy, p.x * sy + p.y * cy, p.z);
        float cp = cos(uPitch);
        float sp = sin(uPitch);
        vec3 q = vec3(r.x, r.y * cp - r.z * sp, r.y * sp + r.z * cp);
        vec2 screen = vec2(q.x * uScale + uPan.x, q.y * uScale + uPan.y);
        gl_Position = vec4(screen * 2.0 / uResolution, -q.z / uRadius, 1.0);

        vec3 n = aNormal;
        n = vec3(n.x * cy - n.y * sy, n.x * sy + n.y * cy, n.z);
        n = vec3(n.x, n.y * cp - n.z * sp, n.y * sp + n.z * cp);
        vNormal = n;
      }
    `;
    // 触觉字和圆点只有 0.4–1.6 mm 高，纯平面着色很容易糊成一片。
    // 用 dFdx/dFdy 在面法线突变处压一条暗边，相当于给浮雕加轮廓线。
    const derivatives = gl.getExtension("OES_standard_derivatives");
    const fragmentSource = `
      ${derivatives ? "#extension GL_OES_standard_derivatives : enable" : ""}
      precision mediump float;
      varying vec3 vNormal;
      varying float vRelief;

      void main() {
        vec3 n = normalize(vNormal);
        if (!gl_FrontFacing) n = -n;
        vec3 key = normalize(vec3(-0.38, 0.52, 0.76));
        vec3 fill = normalize(vec3(0.72, -0.42, 0.48));
        float keyLight = max(dot(n, key), 0.0);
        float fillLight = max(dot(n, fill), 0.0);
        // 相机方向补一点“头灯”，避免转到背光角度时整块板发黑。
        float headlight = max(dot(n, vec3(0.0, 0.0, 1.0)), 0.0);
        float up = clamp(n.z, 0.0, 1.0);
        vec3 base = mix(vec3(0.16, 0.35, 0.28), vec3(0.60, 0.88, 0.72), up);
        base = mix(base, vec3(0.30, 0.62, 0.47), vRelief * 0.58);
        vec3 color = base * (0.26 + 0.58 * keyLight + 0.12 * fillLight + 0.16 * headlight);
        vec3 halfDir = normalize(key + vec3(0.0, 0.0, 1.0));
        color += vec3(pow(max(dot(n, halfDir), 0.0), 26.0) * 0.10);
        ${derivatives ? `
        vec3 dx = dFdx(vNormal);
        vec3 dy = dFdy(vNormal);
        float edge = clamp((length(dx) + length(dy)) * 0.95, 0.0, 0.52);
        color *= 1.0 - edge;
        ` : ""}
        gl_FragColor = vec4(color, 1.0);
      }
    `;

    function compileShader(type, source) {
      const shader = gl.createShader(type);
      gl.shaderSource(shader, source);
      gl.compileShader(shader);
      if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
        const message = gl.getShaderInfoLog(shader) || "着色器编译失败";
        gl.deleteShader(shader);
        throw new Error(message);
      }
      return shader;
    }

    const program = gl.createProgram();
    gl.attachShader(program, compileShader(gl.VERTEX_SHADER, vertexSource));
    gl.attachShader(program, compileShader(gl.FRAGMENT_SHADER, fragmentSource));
    gl.linkProgram(program);
    if (!gl.getProgramParameter(program, gl.LINK_STATUS)) {
      throw new Error(gl.getProgramInfoLog(program) || "着色器链接失败");
    }
    gl.useProgram(program);

    const positionBuffer = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, positionBuffer);
    gl.bufferData(gl.ARRAY_BUFFER, positions, gl.STATIC_DRAW);
    const normalBuffer = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, normalBuffer);
    gl.bufferData(gl.ARRAY_BUFFER, normals, gl.STATIC_DRAW);

    const aPos = gl.getAttribLocation(program, "aPos");
    const aNormal = gl.getAttribLocation(program, "aNormal");
    gl.bindBuffer(gl.ARRAY_BUFFER, positionBuffer);
    gl.enableVertexAttribArray(aPos);
    gl.vertexAttribPointer(aPos, 3, gl.FLOAT, false, 0, 0);
    gl.bindBuffer(gl.ARRAY_BUFFER, normalBuffer);
    gl.enableVertexAttribArray(aNormal);
    gl.vertexAttribPointer(aNormal, 3, gl.FLOAT, false, 0, 0);

    const uniforms = {
      center: gl.getUniformLocation(program, "uCenter"),
      yaw: gl.getUniformLocation(program, "uYaw"),
      pitch: gl.getUniformLocation(program, "uPitch"),
      scale: gl.getUniformLocation(program, "uScale"),
      pan: gl.getUniformLocation(program, "uPan"),
      resolution: gl.getUniformLocation(program, "uResolution"),
      radius: gl.getUniformLocation(program, "uRadius"),
      baseZ: gl.getUniformLocation(program, "uBaseZ"),
      relief: gl.getUniformLocation(program, "uRelief"),
    };

    gl.disable(gl.CULL_FACE);
    gl.enable(gl.DEPTH_TEST);
    gl.depthFunc(gl.LEQUAL);
    gl.clearColor(0, 0, 0, 0);

    const MIN_ZOOM = 0.35;
    const MAX_ZOOM = 12;
    const DEFAULT_YAW = -0.3;
    const DEFAULT_PITCH = 0.46;
    const clamp = (value, min, max) => Math.min(max, Math.max(min, value));
    let yaw = DEFAULT_YAW;
    let pitch = DEFAULT_PITCH;
    let zoom = 1;
    let panX = 0;
    let panY = 0;
    let cssWidth = 1;
    let cssHeight = 1;
    let baseScale = 1;
    let fullscreenPlaceholder = null;
    let frame = 0;
    let observer = null;
    const pointers = new Map();
    let mode = "rotate";
    let lastX = 0;
    let lastY = 0;
    let pinch = null;

    // 按默认视角下模型投影后的真实包围盒取景，而不是按包围球取景。
    // 平板类模型用包围球会浪费约 30% 的画布，字和点自然就小。
    function computeFitScale() {
      const cy = Math.cos(DEFAULT_YAW);
      const sy = Math.sin(DEFAULT_YAW);
      const cp = Math.cos(DEFAULT_PITCH);
      const sp = Math.sin(DEFAULT_PITCH);
      let maxX = 0.001;
      let maxY = 0.001;
      for (const [x, y, z] of corners) {
        const rx = x * cy - y * sy;
        const ry = x * sy + y * cy;
        maxX = Math.max(maxX, Math.abs(rx));
        maxY = Math.max(maxY, Math.abs(ry * cp - z * sp));
      }
      baseScale = Math.min(cssWidth / (2 * maxX * 1.08), cssHeight / (2 * maxY * 1.08));
      if (!Number.isFinite(baseScale) || baseScale <= 0) baseScale = 1;
    }

    function fitScale() {
      return baseScale;
    }

    function updateZoomLabel() {
      const label = wrap ? wrap.querySelector("[data-viewer-zoom]") : null;
      if (label) label.textContent = `${Math.round(zoom * 100)}%`;
    }

    function draw() {
      frame = 0;
      const scale = fitScale() * zoom;
      gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
      gl.useProgram(program);
      gl.uniform3f(uniforms.center, center.x, center.y, center.z);
      gl.uniform1f(uniforms.yaw, yaw);
      gl.uniform1f(uniforms.pitch, pitch);
      gl.uniform1f(uniforms.scale, scale);
      gl.uniform2f(uniforms.pan, panX, panY);
      gl.uniform2f(uniforms.resolution, cssWidth, cssHeight);
      gl.uniform1f(uniforms.radius, radius);
      gl.uniform1f(uniforms.baseZ, relief.baseZ);
      gl.uniform1f(uniforms.relief, relief.height);
      gl.drawArrays(gl.TRIANGLES, 0, count * 3);
      updateZoomLabel();
    }

    function scheduleDraw() {
      if (frame) return;
      frame = requestAnimationFrame(draw);
    }

    function resize() {
      const rect = canvas.getBoundingClientRect();
      const width = Math.max(1, rect.width);
      const height = Math.max(1, rect.height);
      // 即使屏幕是 1x，也用 2x 超采样，再交给浏览器缩小；
      // 触觉字和盲文点的边缘会明显更干净。
      const dpr = Math.min(Math.max(window.devicePixelRatio || 1, 2), 2.5);
      const maxPixels = 12000000;
      const scale = Math.max(0.75, Math.min(dpr, Math.sqrt(maxPixels / (width * height))));
      const pixelWidth = Math.max(1, Math.round(width * scale));
      const pixelHeight = Math.max(1, Math.round(height * scale));
      if (canvas.width !== pixelWidth || canvas.height !== pixelHeight) {
        canvas.width = pixelWidth;
        canvas.height = pixelHeight;
      }
      cssWidth = width;
      cssHeight = height;
      computeFitScale();
      gl.viewport(0, 0, pixelWidth, pixelHeight);
      scheduleDraw();
    }

    function pointerDown(event) {
      canvas.setPointerCapture(event.pointerId);
      pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
      if (pointers.size === 1) {
        mode = "rotate";
        lastX = event.clientX;
        lastY = event.clientY;
        pinch = null;
      } else if (pointers.size === 2) {
        const [first, second] = Array.from(pointers.values());
        mode = "pinch";
        pinch = {
          distance: Math.hypot(first.x - second.x, first.y - second.y) || 1,
          zoom,
          panX,
          panY,
          midX: (first.x + second.x) / 2,
          midY: (first.y + second.y) / 2,
        };
      }
    }

    function pointerMove(event) {
      if (!pointers.has(event.pointerId)) return;
      pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
      if (mode === "pinch" && pointers.size >= 2 && pinch) {
        const [first, second] = Array.from(pointers.values());
        const distance = Math.hypot(first.x - second.x, first.y - second.y) || 1;
        const midX = (first.x + second.x) / 2;
        const midY = (first.y + second.y) / 2;
        const nextZoom = clamp(pinch.zoom * (distance / pinch.distance), MIN_ZOOM, MAX_ZOOM);
        const ratio = nextZoom / pinch.zoom;
        zoom = nextZoom;
        panX = pinch.panX * ratio + (midX - cssWidth / 2) - (pinch.midX - cssWidth / 2) * ratio;
        panY = pinch.panY * ratio + (cssHeight / 2 - midY) - (cssHeight / 2 - pinch.midY) * ratio;
        scheduleDraw();
        return;
      }
      if (mode === "rotate" && pointers.size === 1) {
        const dx = event.clientX - lastX;
        const dy = event.clientY - lastY;
        lastX = event.clientX;
        lastY = event.clientY;
        yaw += dx * 0.008;
        pitch = clamp(pitch + dy * 0.008, -1.5, 1.5);
        scheduleDraw();
      }
    }

    function pointerUp(event) {
      pointers.delete(event.pointerId);
      try {
        canvas.releasePointerCapture(event.pointerId);
      } catch (error) {
        /* pointer may already be released */
      }
      if (!pointers.size) {
        mode = "rotate";
        pinch = null;
        return;
      }
      if (pointers.size === 1) {
        const [remaining] = Array.from(pointers.values());
        mode = "rotate";
        lastX = remaining.x;
        lastY = remaining.y;
        pinch = null;
      }
    }

    function onWheel(event) {
      event.preventDefault();
      const rect = canvas.getBoundingClientRect();
      const mouseX = event.clientX - rect.left;
      const mouseY = event.clientY - rect.top;
      const oldScale = fitScale() * zoom;
      if (!oldScale) return;
      const worldX = (mouseX - cssWidth / 2 - panX) / oldScale;
      const worldY = (cssHeight / 2 - mouseY - panY) / oldScale;
      const delta = event.deltaMode === 1 ? event.deltaY * 16 : event.deltaY;
      const nextZoom = clamp(zoom * Math.exp(-delta * 0.0018), MIN_ZOOM, MAX_ZOOM);
      const newScale = fitScale() * nextZoom;
      panX = mouseX - cssWidth / 2 - worldX * newScale;
      panY = cssHeight / 2 - mouseY - worldY * newScale;
      zoom = nextZoom;
      scheduleDraw();
    }

    function zoomBy(factor) {
      const nextZoom = clamp(zoom * factor, MIN_ZOOM, MAX_ZOOM);
      if (nextZoom === zoom) return;
      const ratio = nextZoom / zoom;
      panX *= ratio;
      panY *= ratio;
      zoom = nextZoom;
      scheduleDraw();
    }

    function resetView() {
      yaw = DEFAULT_YAW;
      pitch = DEFAULT_PITCH;
      zoom = 1;
      panX = 0;
      panY = 0;
      computeFitScale();
      scheduleDraw();
    }

    // .msg 的入场动画带 transform + fill-mode，会让 position:fixed 相对 .msg
    // 而不是视口定位。全屏时必须把 viewer 临时挂到 body 上，退出时放回原位。
    function enterFullscreen() {
      if (!wrap || !wrap.parentNode) return;
      if (!fullscreenPlaceholder) {
        fullscreenPlaceholder = document.createComment("viewer-fullscreen-placeholder");
        wrap.parentNode.insertBefore(fullscreenPlaceholder, wrap);
      }
      document.body.appendChild(wrap);
      wrap.classList.add("is-fullscreen");
      document.body.classList.add("viewer-lock");
      resetView();
      requestAnimationFrame(() => {
        resize();
        requestAnimationFrame(resize);
      });
    }

    function exitFullscreen() {
      if (!wrap) return;
      wrap.classList.remove("is-fullscreen");
      document.body.classList.remove("viewer-lock");
      if (fullscreenPlaceholder && fullscreenPlaceholder.parentNode) {
        fullscreenPlaceholder.parentNode.replaceChild(wrap, fullscreenPlaceholder);
      } else if (wrap.parentNode === document.body) {
        wrap.remove();
      }
      fullscreenPlaceholder = null;
      resetView();
      requestAnimationFrame(resize);
    }

    function toggleFullscreen() {
      if (!wrap) return;
      const fullscreen = !wrap.classList.contains("is-fullscreen");
      if (fullscreen) enterFullscreen();
      else exitFullscreen();
      const button = wrap.querySelector("[data-viewer-fullscreen]");
      if (button) {
        button.innerHTML = icon(fullscreen ? "contract" : "expand");
        const label = fullscreen ? "退出全屏" : "全屏查看";
        button.setAttribute("aria-label", label);
        button.title = label;
      }
      requestAnimationFrame(resize);
    }

    function onKeyDown(event) {
      if (event.key !== "Escape") return;
      if (wrap && wrap.classList.contains("is-fullscreen")) {
        toggleFullscreen();
        return;
      }
      const close = wrap ? wrap.querySelector("[data-close-viewer]") : null;
      if (close) close.click();
    }

    function onDoubleClick(event) {
      event.preventDefault();
      resetView();
    }

    const zoomIn = wrap ? wrap.querySelector("[data-viewer-zoom-in]") : null;
    const zoomOut = wrap ? wrap.querySelector("[data-viewer-zoom-out]") : null;
    const reset = wrap ? wrap.querySelector("[data-viewer-reset]") : null;
    const fullscreen = wrap ? wrap.querySelector("[data-viewer-fullscreen]") : null;
    const closeButton = wrap ? wrap.querySelector("[data-close-viewer]") : null;
    const onZoomIn = () => zoomBy(1.3);
    const onZoomOut = () => zoomBy(1 / 1.3);
    const onReset = () => resetView();
    const onFullscreen = () => toggleFullscreen();
    // 全屏时 viewer 被移到 body，卡片上的点击委托收不到事件，所以直接监听。
    const onCloseClick = (event) => {
      event.stopPropagation();
      if (typeof onClose === "function") onClose();
    };
    if (zoomIn) zoomIn.addEventListener("click", onZoomIn);
    if (zoomOut) zoomOut.addEventListener("click", onZoomOut);
    if (reset) reset.addEventListener("click", onReset);
    if (fullscreen) fullscreen.addEventListener("click", onFullscreen);
    if (closeButton) closeButton.addEventListener("click", onCloseClick);

    canvas.addEventListener("pointerdown", pointerDown);
    canvas.addEventListener("pointermove", pointerMove);
    canvas.addEventListener("pointerup", pointerUp);
    canvas.addEventListener("pointercancel", pointerUp);
    canvas.addEventListener("wheel", onWheel, { passive: false });
    canvas.addEventListener("dblclick", onDoubleClick);
    document.addEventListener("keydown", onKeyDown);
    if ("ResizeObserver" in window) {
      observer = new ResizeObserver(() => resize());
      observer.observe(canvas);
    } else {
      window.addEventListener("resize", resize);
    }
    resize();

    return {
      destroy() {
        if (observer) observer.disconnect();
        window.removeEventListener("resize", resize);
        document.removeEventListener("keydown", onKeyDown);
        canvas.removeEventListener("pointerdown", pointerDown);
        canvas.removeEventListener("pointermove", pointerMove);
        canvas.removeEventListener("pointerup", pointerUp);
        canvas.removeEventListener("pointercancel", pointerUp);
        canvas.removeEventListener("wheel", onWheel);
        canvas.removeEventListener("dblclick", onDoubleClick);
        if (zoomIn) zoomIn.removeEventListener("click", onZoomIn);
        if (zoomOut) zoomOut.removeEventListener("click", onZoomOut);
        if (reset) reset.removeEventListener("click", onReset);
        if (fullscreen) fullscreen.removeEventListener("click", onFullscreen);
        if (closeButton) closeButton.removeEventListener("click", onCloseClick);
        if (wrap && wrap.classList.contains("is-fullscreen")) {
          wrap.classList.remove("is-fullscreen");
        }
        document.body.classList.remove("viewer-lock");
        if (fullscreenPlaceholder && fullscreenPlaceholder.parentNode) {
          if (wrap) fullscreenPlaceholder.parentNode.replaceChild(wrap, fullscreenPlaceholder);
          else fullscreenPlaceholder.remove();
        } else if (wrap && wrap.parentNode === document.body) {
          wrap.remove();
        }
        fullscreenPlaceholder = null;
        if (frame) cancelAnimationFrame(frame);
      },
    };
  }

  /* ------------------------------------------------------------------ */
  /* Browser speech fallback                                             */
  /* ------------------------------------------------------------------ */

  function stopSpeaking() {
    if (!state.speaking) return;
    if ("speechSynthesis" in window) window.speechSynthesis.cancel();
    const label = state.speaking.label;
    if (label) label.textContent = "朗读讲解稿";
    state.speaking = null;
  }

  function toggleSpeak(ui) {
    const script = ui.details && ui.details.script;
    if (!script) {
      toast("讲解稿还没有生成。", true);
      return;
    }
    if (!("speechSynthesis" in window)) {
      toast("当前浏览器不支持语音朗读。", true);
      return;
    }
    if (state.speaking) {
      stopSpeaking();
      return;
    }
    const button = ui.card.querySelector("[data-speak]");
    const label = button ? button.querySelector("span") : null;
    const utterance = new SpeechSynthesisUtterance(script);
    utterance.lang = "zh-CN";
    utterance.rate = 0.95;
    const reset = () => {
      if (state.speaking && state.speaking.utterance === utterance) {
        state.speaking = null;
        if (label) label.textContent = "朗读讲解稿";
      }
    };
    utterance.onend = reset;
    utterance.onerror = reset;
    if (label) label.textContent = "停止朗读";
    state.speaking = { utterance, label };
    window.speechSynthesis.cancel();
    window.speechSynthesis.speak(utterance);
  }

  /* ------------------------------------------------------------------ */
  /* Templates, settings, sheets                                         */
  /* ------------------------------------------------------------------ */

  function renderTemplateList() {
    const list = $("#templateList");
    if (!list) return;
    if (!state.templates.length) {
      list.innerHTML = '<p class="sheet-lead">模板尚未加载。请检查服务连接或登录状态。</p>';
      return;
    }
    list.innerHTML = state.templates.map((entry) => `
      <button class="template-card" type="button" data-template="${escapeHtml(entry.id)}">
        ${entry.thumbnail ? `<img class="template-thumb" src="${escapeHtml(entry.thumbnail)}?crop=content" alt="${escapeHtml(entry.label)} 预览" loading="lazy">` : ""}
        <strong>${escapeHtml(entry.label)}${entry.editor === "circuit" ? " · 可编辑" : ""}</strong>
        <small>${escapeHtml(entry.description || "")}</small>
      </button>
    `).join("");
  }

  function openTemplates() {
    closeModelPopover();
    renderTemplateList();
    const sheet = $("#templateSheet");
    sheet.classList.remove("hidden");
    pushFocusTrap(sheet, sheet.querySelector(".template-card"));
  }

  function chooseTemplate(templateId) {
    const entry = state.templates.find((item) => item.id === templateId);
    if (!entry) {
      toast("未找到这个模板。", true);
      return;
    }
    if (state.sending) {
      toast("上一条还在处理，请稍等。", true);
      return;
    }
    closeSheets();
    if (entry.editor === "circuit") {
      openSceneEditor({ templateId: entry.id });
      return;
    }
    clearComposer();
    const text = `使用离线模板「${entry.label}」：${entry.description || ""}。请按这个结构做成触觉教材板（最短边 A5，可自动放大）。`;
    runTurn(
      { subject: "auto", text, template: entry.id },
      { userText: `用「${entry.label}」模板做一块触觉教材板`, files: [] },
    );
  }

  /* ------------------------------------------------------------------ */
  /* Visual scene / circuit editor                                      */
  /* ------------------------------------------------------------------ */

  const SCENE_SIDE_ZH = { top: "上边", right: "右边", bottom: "下边", left: "左边" };

  function sceneStatus(text, kind = "") {
    const node = $("#sceneEditorStatus");
    if (!node) return;
    node.textContent = text;
    node.classList.remove("warn", "error", "good");
    if (kind) node.classList.add(kind);
  }

  function sceneBusy(busy) {
    if (!state.sceneEditor) return;
    state.sceneEditor.busy = busy;
    ["#sceneEditorApply", "#sceneInstructionBtn", "#sceneUploadBtn", "#sceneResetBtn"].forEach((selector) => {
      const node = $(selector);
      if (node) node.disabled = busy;
    });
  }

  function sceneError(error) {
    if (error instanceof AuthError) {
      showLogin();
      return "登录后才能使用图形编辑器。";
    }
    return error.message || "图形编辑器请求失败。";
  }

  function scenePost(url, payload) {
    return fetchJSON(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  }

  function sceneContentBox(svg) {
    const raw = (svg.dataset.contentBox || "8,24,132,142").split(",").map(Number);
    return { left: raw[0], top: raw[1], width: raw[2], height: raw[3] };
  }

  function scenePointFromEvent(svg, event) {
    if (!svg || !svg.getScreenCTM) return null;
    const point = svg.createSVGPoint();
    point.x = event.clientX;
    point.y = event.clientY;
    const local = point.matrixTransform(svg.getScreenCTM().inverse());
    const box = sceneContentBox(svg);
    return {
      mm: { x: local.x, y: local.y },
      norm: {
        x: ((local.x - box.left) / box.width) * 100,
        y: ((local.y - box.top) / box.height) * 100,
      },
    };
  }

  function sceneLoopPoint(component, loop) {
    const [x0, y0, x1, y1] = loop;
    const offset = Math.max(0, Math.min(1, Number(component.offset) || 0));
    if (component.side === "top") return { x: x0 + offset * (x1 - x0), y: y0 };
    if (component.side === "right") return { x: x1, y: y0 + offset * (y1 - y0) };
    if (component.side === "bottom") return { x: x0 + offset * (x1 - x0), y: y1 };
    return { x: x0, y: y0 + offset * (y1 - y0) };
  }

  function nearestLoopPoint(point, loop) {
    const [x0, y0, x1, y1] = loop;
    const sides = [
      { side: "top", ax: x0, ay: y0, bx: x1, by: y0 },
      { side: "right", ax: x1, ay: y0, bx: x1, by: y1 },
      { side: "bottom", ax: x0, ay: y1, bx: x1, by: y1 },
      { side: "left", ax: x0, ay: y0, bx: x0, by: y1 },
    ];
    let best = null;
    for (const item of sides) {
      const dx = item.bx - item.ax;
      const dy = item.by - item.ay;
      const length2 = dx * dx + dy * dy || 1;
      let t = ((point.x - item.ax) * dx + (point.y - item.ay) * dy) / length2;
      t = Math.max(0.06, Math.min(0.94, t));
      const px = item.ax + t * dx;
      const py = item.ay + t * dy;
      const distance = Math.hypot(point.x - px, point.y - py);
      if (!best || distance < best.distance) {
        best = { side: item.side, offset: t, distance };
      }
    }
    return best;
  }

  function sceneComponent() {
    const editor = state.sceneEditor;
    if (!editor || !editor.circuit) return null;
    const components = editor.circuit.components || [];
    return components.find((item) => item.id === editor.selectedId) || components[0] || null;
  }

  function renderScenePalette() {
    const editor = state.sceneEditor;
    const palette = $("#scenePalette");
    if (!palette) return;
    if (!editor || !editor.circuit) {
      palette.innerHTML = '<p class="scene-inspector-empty">这个场景没有可识别的电路元件。</p>';
      return;
    }
    const library = Array.isArray(editor.library) ? editor.library : [];
    palette.innerHTML = library.map((item) => `
      <button type="button" data-scene-add="${escapeHtml(item.type)}" title="添加${escapeHtml(item.label_zh)}">${escapeHtml(item.label_zh)}</button>
    `).join("");
  }

  function renderSceneInspector() {
    const editor = state.sceneEditor;
    const inspector = $("#sceneInspector");
    if (!editor || !inspector) return;
    if (!editor.circuit) {
      inspector.innerHTML = '<p class="scene-inspector-empty">当前是通用场景预览，暂不支持逐块编辑。可以回到对话，用文字描述修改。</p>';
      return;
    }
    const component = sceneComponent();
    if (!component) {
      inspector.innerHTML = '<p class="scene-inspector-empty">回路里还没有元件，从下面的面板添加一个。</p>';
      return;
    }
    editor.selectedId = component.id;
    const library = Array.isArray(editor.library) ? editor.library : [];
    const spec = library.find((item) => item.type === component.type);
    const typeOptions = library.map((item) => `
      <option value="${escapeHtml(item.type)}" ${item.type === component.type ? "selected" : ""}>${escapeHtml(item.label_zh)}</option>
    `).join("");
    const sideOptions = Object.keys(SCENE_SIDE_ZH).map((side) => `
      <option value="${side}" ${component.side === side ? "selected" : ""}>${SCENE_SIDE_ZH[side]}</option>
    `).join("");
    const percent = Math.round((Number(component.offset) || 0) * 100);
    inspector.innerHTML = `
      <label class="field"><span>元件类型</span><select class="select" data-scene-type>${typeOptions}</select></label>
      <label class="field"><span>中文标签</span><input class="input" data-scene-label maxlength="24" value="${escapeHtml(component.label_zh || "")}"></label>
      ${component.type === "switch" ? `
        <label class="field"><span>开关状态</span><select class="select" data-scene-state>
          <option value="open" ${component.state !== "closed" ? "selected" : ""}>断开</option>
          <option value="closed" ${component.state === "closed" ? "selected" : ""}>闭合</option>
        </select></label>
      ` : ""}
      <label class="field"><span>所在边</span><select class="select" data-scene-side>${sideOptions}</select></label>
      <div class="scene-inspector-meta">
        <span class="pill">${SCENE_SIDE_ZH[component.side] || component.side} ${percent}%</span>
        ${spec ? `<span class="pill">${escapeHtml(spec.note || "")}</span>` : ""}
      </div>
      <div class="scene-inspector-actions">
        <button class="btn sm" type="button" data-scene-rotate="ccw">逆时针</button>
        <button class="btn sm" type="button" data-scene-rotate="cw">顺时针</button>
        <button class="btn sm ghost" type="button" data-scene-delete>删除</button>
      </div>
    `;
  }

  function sceneSelect(id) {
    const editor = state.sceneEditor;
    if (!editor) return;
    editor.selectedId = id || "";
    const stage = $("#sceneStage");
    $$(".scene-block", stage).forEach((block) => {
      block.classList.toggle("is-selected", block.dataset.blockId === editor.selectedId);
    });
    renderSceneInspector();
  }

  function applyScenePreview(result, { keepSelection = true } = {}) {
    const editor = state.sceneEditor;
    if (!editor) return;
    const previous = keepSelection ? editor.selectedId : "";
    editor.circuit = result.circuit && typeof result.circuit === "object" ? result.circuit : null;
    editor.scene = result.scene || null;
    editor.preview = result;
    editor.changes = Array.isArray(result.changes) ? result.changes : [];
    if (Array.isArray(result.library) && result.library.length) {
      const known = new Set(editor.library.map((item) => item.type));
      editor.library = result.library.some((item) => !known.has(item.type)) || !editor.library.length
        ? result.library
        : editor.library;
    }
    const components = editor.circuit ? editor.circuit.components || [] : [];
    editor.selectedId = components.some((item) => item.id === previous) ? previous : (components[0] ? components[0].id : "");
    const stage = $("#sceneStage");
    stage.innerHTML = result.svg || '<div class="scene-loading">没有收到图形。</div>';
    const title = result.scene && (result.scene.title_zh || result.scene.title);
    if (title) $("#sceneEditorTitle").textContent = title;
    renderScenePalette();
    renderSceneInspector();
    if (editor.selectedId) sceneSelect(editor.selectedId);
    const hint = $("#sceneEditHint");
    if (hint) {
      hint.textContent = result.warnings && result.warnings.length
        ? `提示：${result.warnings[0]}`
        : "导线会跟着元件重新生成，不需要手动补线。";
    }
  }

  async function sceneApplyOp(op) {
    const editor = state.sceneEditor;
    if (!editor || !editor.circuit || editor.busy) return;
    sceneBusy(true);
    sceneStatus("正在应用修改…");
    try {
      const result = await scenePost("/api/scene-edit", { circuit: editor.circuit, op });
      applyScenePreview(result, { keepSelection: true });
      editor.dirty = true;
      const message = result.changes && result.changes[0] ? result.changes[0] : "已更新电路。";
      sceneStatus(message, "good");
    } catch (error) {
      sceneStatus(sceneError(error), "error");
    } finally {
      sceneBusy(false);
    }
  }

  async function sceneApplyInstruction() {
    const editor = state.sceneEditor;
    const input = $("#sceneInstruction");
    if (!editor || !editor.circuit || editor.busy || !input) return;
    const instruction = input.value.trim();
    if (!instruction) {
      input.focus();
      return;
    }
    sceneBusy(true);
    sceneStatus("正在按这句话修改电路…");
    try {
      const result = await scenePost("/api/scene-edit", {
        circuit: editor.circuit,
        instruction,
        model: state.selection ? state.selection.model : undefined,
        effort: state.selection ? state.selection.effort : undefined,
      });
      applyScenePreview(result, { keepSelection: true });
      editor.dirty = true;
      input.value = "";
      const message = result.changes && result.changes.length ? result.changes.join(" ") : "电路已更新。";
      sceneStatus(message, "good");
    } catch (error) {
      sceneStatus(sceneError(error), "error");
    } finally {
      sceneBusy(false);
    }
  }

  async function sceneAddComponent(type) {
    const editor = state.sceneEditor;
    if (!editor || !editor.circuit || editor.busy) return;
    await sceneApplyOp({ type: "add_component", component_type: type, side: "top", offset: 0.5 });
  }

  async function resetSceneEditor() {
    const editor = state.sceneEditor;
    if (!editor || editor.busy) return;
    if (!window.confirm("恢复默认电路会覆盖当前修改，继续？")) return;
    sceneBusy(true);
    sceneStatus("正在恢复默认串联电路…");
    try {
      const result = await scenePost("/api/scene-preview", {});
      applyScenePreview(result, { keepSelection: false });
      editor.dirty = true;
      sceneStatus("已恢复默认串联电路。", "good");
    } catch (error) {
      sceneStatus(sceneError(error), "error");
    } finally {
      sceneBusy(false);
    }
  }

  async function sceneRecognizeImage(file) {
    if (!file) return;
    if (!String(file.type || "").startsWith("image/")) {
      toast("请选择 PNG、JPG 或 WebP 图片。", true);
      return;
    }
    const editor = state.sceneEditor;
    if (!editor || editor.busy) return;
    sceneBusy(true);
    sceneStatus("正在识别图片里的电路元件…");
    try {
      const data = await base64FromFile(file);
      const result = await scenePost("/api/scene-recognize", {
        files: [{ name: file.name || "circuit.png", data }],
        text: "",
      });
      if (result.kind === "circuit" && result.circuit) {
        applyScenePreview(result, { keepSelection: false });
        editor.dirty = true;
        sceneStatus(result.message || "已识别为电路图，并载入编辑器。", "good");
        const hint = $("#sceneEditHint");
        if (hint && result.questions && result.questions.length) {
          hint.textContent = `需要确认：${result.questions[0]}`;
        }
      } else {
        sceneStatus(result.message || "这张图片没有被识别为电路图。", "warn");
        const hint = $("#sceneEditHint");
        if (hint) {
          hint.textContent = "可以回到主界面上传这张图，按普通触觉示意图生成；也可以继续在这里手动搭建电路。";
        }
      }
    } catch (error) {
      sceneStatus(sceneError(error), "error");
    } finally {
      sceneBusy(false);
    }
  }

  function bindSceneStage() {
    const stage = $("#sceneStage");
    if (!stage || stage.dataset.bound === "1") return;
    stage.dataset.bound = "1";

    stage.addEventListener("pointerdown", (event) => {
      const editor = state.sceneEditor;
      if (!editor || editor.busy || !editor.circuit) return;
      if (event.button !== undefined && event.button !== 0) return;
      const block = event.target.closest(".scene-block");
      if (!block || block.dataset.kind === "wire") return;
      const id = block.dataset.blockId;
      if (!id) return;
      sceneSelect(id);
      const component = (editor.circuit.components || []).find((item) => item.id === id);
      const svg = stage.querySelector("svg.scene-svg");
      const point = scenePointFromEvent(svg, event);
      if (!component || !point || !Array.isArray(editor.circuit.loop)) return;
      const center = sceneLoopPoint(component, editor.circuit.loop);
      editor.drag = {
        pointerId: event.pointerId,
        id,
        block,
        svg,
        start: point,
        center,
        moved: false,
        target: null,
      };
      block.classList.add("is-dragging");
      stage.classList.add("is-dragging");
      try { stage.setPointerCapture(event.pointerId); } catch (error) { /* ignore */ }
      event.preventDefault();
    });

    stage.addEventListener("pointermove", (event) => {
      const editor = state.sceneEditor;
      const drag = editor && editor.drag;
      if (!drag || drag.pointerId !== event.pointerId) return;
      const point = scenePointFromEvent(drag.svg, event);
      if (!point) return;
      const dxMm = point.mm.x - drag.start.mm.x;
      const dyMm = point.mm.y - drag.start.mm.y;
      if (Math.abs(dxMm) + Math.abs(dyMm) > 1.5) drag.moved = true;
      if (!drag.moved) return;
      drag.block.setAttribute("transform", `translate(${dxMm.toFixed(3)} ${dyMm.toFixed(3)})`);
      const moved = {
        x: drag.center.x + (point.norm.x - drag.start.norm.x),
        y: drag.center.y + (point.norm.y - drag.start.norm.y),
      };
      drag.target = nearestLoopPoint(moved, editor.circuit.loop);
      if (drag.target) {
        sceneStatus(`松手放到：${SCENE_SIDE_ZH[drag.target.side]} ${Math.round(drag.target.offset * 100)}%`);
      }
      event.preventDefault();
    });

    const finishDrag = (event, cancelled = false) => {
      const editor = state.sceneEditor;
      const drag = editor && editor.drag;
      if (!drag || drag.pointerId !== event.pointerId) return;
      drag.block.removeAttribute("transform");
      drag.block.classList.remove("is-dragging");
      stage.classList.remove("is-dragging");
      editor.drag = null;
      try { stage.releasePointerCapture(event.pointerId); } catch (error) { /* ignore */ }
      if (cancelled) {
        sceneStatus("拖动已取消。", "warn");
        return;
      }
      if (!drag.moved) {
        sceneStatus("拖动元件可沿回路移动；导线会自动重画。");
        return;
      }
      if (!drag.target) {
        sceneStatus("没有找到合适的回路位置，已取消这次拖动。", "warn");
        return;
      }
      sceneApplyOp({
        type: "move_component",
        id: drag.id,
        side: drag.target.side,
        offset: Number(drag.target.offset.toFixed(3)),
      });
    };

    stage.addEventListener("pointerup", (event) => finishDrag(event, false));
    stage.addEventListener("pointercancel", (event) => finishDrag(event, true));
  }

  async function openSceneEditor({ templateId = "", circuit = null, scene = null, draft = null, card = null, prompt = "" } = {}) {
    if (state.sending) {
      toast("上一条还在处理，请稍等。", true);
      return;
    }
    if (!state.templates.length) {
      try { await loadTemplates(); } catch (error) { /* keep going with defaults */ }
    }
    let template = templateId ? state.templates.find((item) => item.id === templateId) : null;
    if (!template && templateId) {
      toast("未找到这个模板。", true);
      return;
    }
    const payload = {};
    if (circuit && typeof circuit === "object") payload.circuit = circuit;
    else if (scene && typeof scene === "object") payload.scene = scene;
    else if (template && template.circuit) payload.circuit = template.circuit;
    else if (template && template.scene) payload.scene = template.scene;

    state.sceneEditor = {
      templateId,
      prompt,
      draft,
      card,
      circuit: null,
      scene: null,
      library: [],
      selectedId: "",
      busy: false,
      drag: null,
      dirty: false,
      applied: false,
    };
    $("#sceneEditor").classList.remove("hidden");
    pushFocusTrap($("#sceneEditor"), $("#sceneEditorApply"));
    $("#sceneEditorApply").textContent = draft && card ? "应用到草稿" : "用这份电路生成";
    $("#sceneEditorTitle").textContent = template ? template.label : "串联电路";
    $("#sceneStage").innerHTML = '<div class="scene-loading">正在编译可编辑图形…</div>';
    $("#sceneInspector").innerHTML = "";
    $("#scenePalette").innerHTML = "";
    $("#sceneEditHint").textContent = "导线会跟着元件重新生成，不需要手动补线。";
    sceneStatus("正在加载可编辑电路…");
    sceneBusy(true);
    bindSceneStage();
    try {
      const result = await scenePost("/api/scene-preview", payload);
      applyScenePreview(result, { keepSelection: false });
      sceneStatus(
        result.changes && result.changes.length ? result.changes[0] : "拖动元件可沿回路移动；导线会自动重画。",
      );
    } catch (error) {
      $("#sceneStage").innerHTML = `<div class="scene-loading">${escapeHtml(sceneError(error))}</div>`;
      sceneStatus(sceneError(error), "error");
    } finally {
      sceneBusy(false);
    }
  }

  function closeSceneEditor({ silent = false } = {}) {
    const editor = state.sceneEditor;
    if (!editor) return;
    if (!silent && editor.dirty && !editor.applied) {
      const leave = window.confirm("关闭后，本次图形修改不会应用到草稿。继续关闭？");
      if (!leave) return;
    }
    state.sceneEditor = null;
    const overlay = $("#sceneEditor");
    if (overlay) overlay.classList.add("hidden");
    const stage = $("#sceneStage");
    if (stage) {
      stage.innerHTML = '<div class="scene-loading">正在编译可编辑图形…</div>';
      stage.classList.remove("is-dragging");
    }
    const inspector = $("#sceneInspector");
    if (inspector) inspector.innerHTML = "";
    const palette = $("#scenePalette");
    if (palette) palette.innerHTML = "";
    popFocusTrap(overlay);
  }

  function applySceneEditor() {
    const editor = state.sceneEditor;
    if (!editor || editor.busy) return;
    if (!editor.circuit) {
      toast("当前预览没有可编辑的电路。", true);
      return;
    }
    const circuit = JSON.parse(JSON.stringify(editor.circuit));
    const scene = editor.scene ? JSON.parse(JSON.stringify(editor.scene)) : null;
    const plain = editor.preview && editor.preview.svg_plain
      ? editor.preview.svg_plain
      : (editor.preview && editor.preview.svg) || "";
    if (editor.draft && editor.card && editor.card.isConnected) {
      const draft = editor.draft;
      draft.fields = draft.fields || {};
      draft.fields.circuit = circuit;
      if (scene) draft.fields.scene = scene;
      draft.fields.editor = "circuit";
      draft.fields.scene_svg = plain;
      if (editor.preview && editor.preview.summary) draft.fields.summary = editor.preview.summary;
      if (editor.preview && Array.isArray(editor.preview.warnings)) draft.fields.warnings = editor.preview.warnings;
      const card = editor.card;
      const titleInput = card.querySelector('[data-field="scene_title"]');
      const titleZhInput = card.querySelector('[data-field="scene_title_zh"]');
      if (titleInput && scene) titleInput.value = scene.title || "";
      if (titleZhInput && scene) titleZhInput.value = scene.title_zh || "";
      const frame = card.querySelector(".scene-preview-frame");
      const svgNode = frame ? frame.querySelector("svg") : null;
      if (svgNode && plain) {
        svgNode.outerHTML = plain;
      }
      editor.applied = true;
      closeSceneEditor({ silent: true });
      toast("已应用到草稿；生成时会按这份电路重新编译。");
      return;
    }
    const text = editor.prompt || "把这份串联电路做成触觉教材板，标出电池、开关、电阻和灯泡。";
    editor.applied = true;
    closeSceneEditor({ silent: true });
    runTurn(
      { subject: "scene", text, circuit, scene },
      { userText: "用图形编辑器里的串联电路做一块触觉教材板", files: [] },
    );
  }

  function providerText(status) {
    if (!status) return "未读取";
    if (status.mode === "locked") return "登录后可查看";
    if (status.configured) {
      return `${status.label || status.provider || "已配置"} · ${status.model || ""}`.trim();
    }
    return "未配置（规则与离线模板）";
  }

  function settingRow(label, value, mono = false) {
    return `<div class="setting-row"><span class="k">${escapeHtml(label)}</span><span class="v${mono ? " mono" : ""}">${escapeHtml(value)}</span></div>`;
  }

  function renderSettings() {
    const health = state.health || {};
    const llm = health.llm || null;
    const vision = health.vision || null;
    const voices = Array.isArray(health.voices) ? health.voices : [];
    const providers = state.providers || {};
    const privacy = providers.privacy || "密钥只从服务端环境变量读取，不会返回给浏览器，也不会写入产物。";
    const voiceText = voices.length ? voices.slice(0, 3).join("、") + (voices.length > 3 ? ` 等 ${voices.length} 个` : "") : "未检测到系统语音";
    const baseUrl = health.public_base_url || location.origin;
    const models = state.models || providers.models || null;
    const selectedModel = state.selection ? modelEntry(state.selection.model) : null;
    const selectionText = models && models.configured && selectedModel
      ? `${selectedModel.label} · 思考强度 ${effortLabel(state.selection.effort)}`
      : "未配置（规则与离线模板）";
    $("#settingsBody").innerHTML = `
      <div class="setting-group">
        <h3>服务</h3>
        ${settingRow("版本", health.version || "—", true)}
        ${settingRow("当前地址", location.origin, true)}
        ${settingRow("二维码基础地址", baseUrl, true)}
        ${settingRow("局域网 IP", health.lan_ip || "—", true)}
        ${settingRow("登录账号", health.authenticated && state.user ? state.user.display_name : "未登录")}
        ${health.icp ? `<div class="setting-row"><span class="k">ICP备案号</span><span class="v"><a href="https://beian.miit.gov.cn/" target="_blank" rel="noopener">${escapeHtml(health.icp)}</a></span></div>` : ""}
        <p class="setting-note">公网临时隧道地址会变化；如果换了地址，请回到本页重新复制二维码基础地址。正式部署见 docs/deploy.md。</p>
        <div class="action-row">
          <button class="btn sm" type="button" id="settingsRefresh">${icon("refresh")}重新检查服务</button>
          <button class="btn sm" type="button" data-copy="${escapeHtml(baseUrl)}">${icon("copy")}复制链接</button>
          ${health.auth_required ? `<button class="btn sm ghost" type="button" id="settingsAccount">${icon("user")}账户中心</button>` : ""}
        </div>
      </div>
      <div class="setting-group">
        <h3>理解模型</h3>
        ${settingRow("当前选择", selectionText)}
        ${settingRow("文本理解", providerText(llm))}
        ${settingRow("图像理解", providerText(vision))}
        <p class="setting-note">${escapeHtml((llm && llm.message) || "未配置大模型时，智能体会使用规则解析和 5 个离线模板，仍然可以生成可打印的触觉板。")}</p>
        <p class="setting-note">环境变量只提供初始默认模型和初始思考强度；日常使用时，点底部模型按钮即可切换，选择会保存在本机浏览器，只影响之后的请求。</p>
        <div class="action-row">
          ${models && models.configured ? `<button class="btn sm" type="button" id="settingsModelPick">${icon("spark")}选择模型与思考强度</button>` : ""}
        </div>
        <p class="setting-note">${escapeHtml(privacy)}</p>
        <pre class="code-block"># 这几项只决定“初始默认”，用户可在底部菜单里改选
TOUCHLEARN_LLM_PROVIDER=tokenhub
TOUCHLEARN_LLM_KEY=sk-...
TOUCHLEARN_LLM_MODEL=deepseek-v4.1-flash
TOUCHLEARN_LLM_EFFORT=low

# 场景 JSON 的内部快速通道；用户选择优先
TOUCHLEARN_SCENE_MODEL=deepseek-v4.1-flash
TOUCHLEARN_SCENE_EFFORT=off

# 读图与照片理解（同一 provider 自动复用上面的 KEY）
TOUCHLEARN_VLM_PROVIDER=tokenhub
TOUCHLEARN_VLM_MODEL=deepseek/deepseek-flash</pre>
        <p class="setting-note">把变量写进服务端的 <code>.env</code> 或部署平台环境变量，然后重启服务。不要把密钥贴进聊天框。</p>
      </div>
      <div class="setting-group">
        <h3>讲解语音</h3>
        ${settingRow("系统语音", voiceText)}
        <p class="setting-note">Windows 本机优先用系统 SAPI 生成 WAV；Linux 容器用 edge-tts 生成 MP3。两者都不可用时，讲解页会自动降级为浏览器朗读，讲解稿仍可下载。可用 <code>TOUCHLEARN_TTS_ENGINE=sapi|edge</code> 强制引擎，<code>TOUCHLEARN_TTS_VOICE</code> 更换 edge 音色。</p>
      </div>
      <div class="setting-group">
        <h3>快捷入口</h3>
        <div class="action-row">
          <button class="btn sm" type="button" id="settingsTemplates">${icon("grid")}示例模板</button>
          <a class="btn sm" href="/api/health" target="_blank" rel="noopener">${icon("server")}服务状态</a>
        </div>
      </div>
    `;
  }

  function openSettings() {
    closeModelPopover();
    renderSettings();
    const sheet = $("#settingsSheet");
    sheet.classList.remove("hidden");
    pushFocusTrap(sheet, sheet.querySelector(".sheet-close, button, input, select"));
  }

  function closeSheets(options) {
    const popOptions = options || {};
    ["#settingsSheet", "#templateSheet", "#accountSheet"].forEach((selector) => {
      const sheet = $(selector);
      if (sheet) sheet.classList.add("hidden");
      popFocusTrap(sheet, popOptions);
    });
  }

  /* ------------------------------------------------------------------ */
  /* Account center                                                      */
  /* ------------------------------------------------------------------ */

  function userInitial(user) {
    const name = String((user && user.display_name) || "").trim();
    if (!name) return "我";
    return Array.from(name)[0].toUpperCase();
  }

  function identityOf(user, kind) {
    const list = Array.isArray(user && user.identities) ? user.identities : [];
    return list.find((item) => item.kind === kind) || null;
  }

  function formatJoinDate(seconds) {
    const value = Number(seconds);
    if (!Number.isFinite(value) || value <= 0) return "";
    try {
      return new Intl.DateTimeFormat("zh-CN", { year: "numeric", month: "long", day: "numeric" }).format(new Date(value * 1000));
    } catch (error) {
      return "";
    }
  }

  function renderAccountButton() {
    const button = $("#accountBtn");
    if (!button) return;
    const user = state.user;
    if (user) {
      button.classList.add("is-signed-in");
      button.textContent = userInitial(user);
      button.title = `${user.display_name || "账户"} · 账户中心`;
      button.setAttribute("aria-label", "账户中心");
    } else {
      button.classList.remove("is-signed-in");
      button.innerHTML = icon("user");
      button.title = "登录 / 账户中心";
      button.setAttribute("aria-label", "登录或创建账号");
    }
  }

  function openAccount() {
    closeModelPopover();
    closeSheets({ restore: false });
    state.linkKind = "";
    renderAccount();
    const sheet = $("#accountSheet");
    sheet.classList.remove("hidden");
    pushFocusTrap(sheet, sheet.querySelector(".sheet-close, button, input, select"));
  }

  function identityRow(kind, identity, user, config) {
    const label = kind === "phone" ? "手机号" : "邮箱";
    const channelReady = Boolean(config && config[kind]);
    const actions = [];
    if (identity) {
      if (user.can_unlink) {
        actions.push(`<button class="btn sm ghost" type="button" data-account-unlink="${identity.id}" data-kind="${kind}">解绑</button>`);
      } else {
        actions.push(`<span class="account-badge">唯一登录方式</span>`);
      }
    } else if (!channelReady) {
      actions.push(`<span class="account-badge">未开通</span>`);
    } else {
      actions.push(`<button class="btn sm" type="button" data-account-link="${kind}">绑定</button>`);
    }
    return `
      <div class="identity-row">
        <span class="identity-icon">${icon(kind === "phone" ? "user" : "mail")}</span>
        <span class="identity-copy">
          <strong>${label}</strong>
          <small>${identity ? escapeHtml(identity.masked) : `未绑定${label}`}</small>
        </span>
        <span class="identity-actions">${actions.join("")}</span>
      </div>
    `;
  }

  function linkForm(kind) {
    const label = kind === "phone" ? "手机号" : "邮箱";
    const isPhone = kind === "phone";
    return `
      <form class="account-link-form" id="linkForm" data-kind="${kind}" novalidate>
        <div class="account-link-head">
          <strong>绑定${label}</strong>
          <button class="btn sm ghost" type="button" data-link-cancel>取消</button>
        </div>
        <input class="input" id="linkValue" type="${isPhone ? "tel" : "email"}" inputmode="${isPhone ? "numeric" : "email"}" maxlength="${isPhone ? 16 : 254}" placeholder="${isPhone ? "请输入要绑定的手机号" : "请输入要绑定的邮箱"}" aria-label="要绑定的${label}">
        <div class="auth-code-row">
          <input class="input" id="linkCode" type="text" inputmode="numeric" autocomplete="one-time-code" maxlength="6" placeholder="6 位验证码" aria-label="验证码">
          <button class="btn sm ghost auth-code-btn" id="linkSendCode" type="button">获取验证码</button>
        </div>
        <button class="btn primary" type="submit" id="linkSubmit">确认绑定</button>
        <p class="setting-note">绑定后，${label}也能登录同一个账号；每个${label}只能属于一个账号。</p>
      </form>
    `;
  }

  function renderAccount() {
    const body = $("#accountBody");
    if (!body) return;
    const user = state.user;
    if (!user) {
      body.innerHTML = `
        <div class="setting-group">
          <h3>还没有登录</h3>
          <p class="setting-note">用手机号或邮箱验证码登录；第一次验证会自动创建账号。</p>
          <button class="btn primary block" type="button" id="accountLogin">去登录</button>
        </div>
      `;
      return;
    }
    const config = authConfig();
    const phone = identityOf(user, "phone");
    const email = identityOf(user, "email");
    const joined = formatJoinDate(user.created_at);
    const primary = (phone && phone.masked) || (email && email.masked) || "—";
    body.innerHTML = `
      <div class="account-hero">
        <span class="account-avatar" aria-hidden="true">${escapeHtml(userInitial(user))}</span>
        <div class="account-hero-copy">
          <strong>${escapeHtml(user.display_name || "未命名账号")}</strong>
          <span>${escapeHtml(primary)}</span>
          <small>${joined ? `注册于 ${escapeHtml(joined)}` : "已登录"}${config.dev_mode ? ' · <span class="account-badge">开发模式</span>' : ""}</small>
        </div>
      </div>

      <div class="setting-group">
        <h3>昵称</h3>
        <form class="account-name-form" id="accountNameForm">
          <input class="input" id="accountName" maxlength="24" value="${escapeHtml(user.display_name || "")}" aria-label="昵称">
          <button class="btn sm" type="submit">保存</button>
        </form>
      </div>

      <div class="setting-group">
        <h3>登录方式</h3>
        ${identityRow("phone", phone, user, config)}
        ${identityRow("email", email, user, config)}
        ${state.linkKind ? linkForm(state.linkKind) : ""}
        <p class="setting-note">手机号和邮箱可以绑定到同一个账号，绑定后任意一种都能登录。至少保留一种登录方式。</p>
        ${(!config.phone || !config.email) ? `<p class="setting-note">${!config.phone ? "手机号登录尚未配置。" : ""}${!config.email ? "邮箱登录尚未配置。" : ""}请联系部署者。</p>` : ""}
      </div>

      <div class="setting-group">
        <h3>账号</h3>
        ${settingRow("账号编号", String(user.id || "").slice(0, 8), true)}
        ${joined ? settingRow("注册时间", joined) : ""}
        <div class="account-actions">
          <button class="btn sm" type="button" id="accountSettings">${icon("settings")}应用设置</button>
          <button class="btn sm ghost" type="button" id="accountLogout">退出登录</button>
        </div>
      </div>
    `;
    updateLinkCooldown();
  }

  function updateLinkCooldown() {
    const button = $("#linkSendCode");
    if (!button) {
      if (state.linkTimer) {
        clearInterval(state.linkTimer);
        state.linkTimer = null;
      }
      return;
    }
    const left = Math.ceil((state.linkCooldownUntil - Date.now()) / 1000);
    if (left > 0) {
      button.disabled = true;
      button.textContent = `${left}s 后重发`;
    } else {
      button.disabled = false;
      button.textContent = "获取验证码";
    }
  }

  function startLinkCooldown(seconds) {
    if (state.linkTimer) {
      clearInterval(state.linkTimer);
      state.linkTimer = null;
    }
    const total = Math.max(0, Math.round(Number(seconds) || 0));
    state.linkCooldownUntil = total ? Date.now() + total * 1000 : 0;
    if (!total) {
      updateLinkCooldown();
      return;
    }
    const tick = () => {
      const button = $("#linkSendCode");
      if (!button) {
        clearInterval(state.linkTimer);
        state.linkTimer = null;
        return;
      }
      const left = Math.ceil((state.linkCooldownUntil - Date.now()) / 1000);
      if (left <= 0) {
        clearInterval(state.linkTimer);
        state.linkTimer = null;
        state.linkCooldownUntil = 0;
        button.disabled = false;
        button.textContent = "获取验证码";
        return;
      }
      button.disabled = true;
      button.textContent = `${left}s 后重发`;
    };
    tick();
    state.linkTimer = setInterval(tick, 1000);
  }

  async function sendLinkCode() {
    if (state.linkBusy || !state.linkKind) return;
    const kind = state.linkKind;
    const value = kind === "email" ? $("#linkValue").value.trim() : normalizePhoneInput($("#linkValue").value);
    if (!authValid(kind, value)) {
      toast(kind === "email" ? "请输入有效的邮箱地址。" : "请输入 11 位手机号。", true);
      return;
    }
    const button = $("#linkSendCode");
    state.linkBusy = true;
    button.disabled = true;
    button.textContent = "发送中…";
    try {
      const payload = await fetchJSON("/api/auth/link-code", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ kind, value }),
      });
      state.linkValue = value;
      toast(`验证码已发送至 ${payload.masked || value}`);
      if (payload.dev_code) {
        state.devCode = String(payload.dev_code);
        const input = $("#linkCode");
        if (input) input.value = payload.dev_code;
        toast(`开发模式验证码：${payload.dev_code}`);
      }
      startLinkCooldown(payload.resend_after || authConfig().resend_after || 60);
    } catch (error) {
      toast(error.message || "验证码发送失败，请稍后再试。", true);
      if (error.retryAfter) startLinkCooldown(Number(error.retryAfter));
      else {
        button.disabled = false;
        button.textContent = "获取验证码";
      }
    } finally {
      state.linkBusy = false;
      if (!state.linkCooldownUntil) {
        button.disabled = false;
        button.textContent = "获取验证码";
      }
    }
  }

  async function submitAccountLink(event) {
    event.preventDefault();
    if (state.linkBusy || !state.linkKind) return;
    const kind = state.linkKind;
    const value = kind === "email" ? $("#linkValue").value.trim() : normalizePhoneInput($("#linkValue").value);
    const code = $("#linkCode").value.replace(/\D/g, "").slice(0, 6);
    if (!authValid(kind, value)) {
      toast(kind === "email" ? "请输入有效的邮箱地址。" : "请输入 11 位手机号。", true);
      return;
    }
    if (code.length !== 6) {
      toast("请输入 6 位验证码。", true);
      return;
    }
    const button = $("#linkSubmit");
    state.linkBusy = true;
    button.disabled = true;
    button.textContent = "绑定中…";
    try {
      const payload = await fetchJSON("/api/auth/link", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ kind, value, code }),
      });
      state.user = payload.user || state.user;
      state.linkKind = "";
      state.linkCooldownUntil = 0;
      if (state.linkTimer) {
        clearInterval(state.linkTimer);
        state.linkTimer = null;
      }
      renderAccountButton();
      renderAccount();
      toast("绑定成功，两种方式都可以登录这个账号了。");
    } catch (error) {
      toast(error.message || "绑定失败，请稍后再试。", true);
    } finally {
      state.linkBusy = false;
      const still = $("#linkSubmit");
      if (still) {
        still.disabled = false;
        still.textContent = "确认绑定";
      }
    }
  }

  async function submitAccountName(event) {
    event.preventDefault();
    const input = $("#accountName");
    const name = input.value.trim();
    if (!name) {
      toast("昵称不能为空。", true);
      return;
    }
    try {
      const payload = await fetchJSON("/api/auth/profile", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ display_name: name }),
      });
      state.user = payload.user || state.user;
      renderAccountButton();
      renderAccount();
      toast("昵称已更新");
    } catch (error) {
      toast(error.message || "昵称保存失败。", true);
    }
  }

  async function unlinkIdentity(identityId, kind) {
    const label = kind === "phone" ? "手机号" : "邮箱";
    if (!window.confirm(`解绑后，这个${label}将不能再登录当前账号。确定解绑？`)) return;
    try {
      const payload = await fetchJSON("/api/auth/unlink", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ identity_id: identityId }),
      });
      state.user = payload.user || state.user;
      renderAccountButton();
      renderAccount();
      toast(`${label}已解绑`);
    } catch (error) {
      toast(error.message || "解绑失败。", true);
    }
  }

  function newChat() {
    if (state.sending) {
      toast("正在理解，请稍等。", true);
      return;
    }
    const jobStatus = state.activeJob && state.activeJob.job && state.activeJob.job.status;
    if (jobStatus === "queued" || jobStatus === "building") {
      if (!window.confirm("当前任务还在生成，开始新对话会失去进度显示。继续吗？")) return;
    }
    stopPolling();
    stopSpeaking();
    if (state.sceneEditor) closeSceneEditor({ silent: true });
    if (state.activeJob) closeViewer(state.activeJob);
    state.activeJob = null;
    state.turn += 1;
    state.sending = false;
    state.lastRun = null;
    state.lastDraft = null;
    state.history = [];
    state.pendingTemplate = "";
    $("#messages").innerHTML = "";
    $("#welcome").classList.remove("hidden");
    clearComposer();
    $("#chatScroll").scrollTop = 0;
    $("#promptInput").focus();
  }

  /* ------------------------------------------------------------------ */
  /* Event binding                                                       */
  /* ------------------------------------------------------------------ */

  function bind() {
    $("#newChatBtn").addEventListener("click", newChat);
    $("#skipLink").addEventListener("click", (event) => {
      event.preventDefault();
      const input = $("#promptInput");
      if (input) input.focus();
    });
    $("#settingsBtn").addEventListener("click", openSettings);
    $("#templateBtn").addEventListener("click", openTemplates);
    $("#paperChip").addEventListener("click", togglePaperPopover);
    $("#modelChip").addEventListener("click", toggleModelPopover);
    $$(".mode-option").forEach((button) => {
      button.addEventListener("click", () => toggleGenerationMode(button.dataset.mode));
    });
    applyGenerationModes();
    renderPaperChip();

    $("#sceneEditorClose").addEventListener("click", () => closeSceneEditor());
    $("#sceneEditorApply").addEventListener("click", applySceneEditor);
    $("#sceneUploadBtn").addEventListener("click", () => $("#sceneImageInput").click());
    $("#sceneImageInput").addEventListener("change", (event) => {
      const file = event.target.files && event.target.files[0];
      event.target.value = "";
      if (file) sceneRecognizeImage(file);
    });
    $("#sceneResetBtn").addEventListener("click", resetSceneEditor);
    $("#sceneInstructionBtn").addEventListener("click", sceneApplyInstruction);
    $("#sceneInstruction").addEventListener("keydown", (event) => {
      if (event.key !== "Enter" || event.isComposing) return;
      event.preventDefault();
      sceneApplyInstruction();
    });
    $("#scenePalette").addEventListener("click", (event) => {
      const button = event.target.closest("[data-scene-add]");
      if (button) sceneAddComponent(button.dataset.sceneAdd);
    });
    $("#sceneInspector").addEventListener("change", (event) => {
      const editor = state.sceneEditor;
      const component = sceneComponent();
      if (!editor || !component) return;
      if (event.target.matches("[data-scene-type]")) {
        const type = event.target.value;
        if (type && type !== component.type) sceneApplyOp({ type: "set_type", id: component.id, component_type: type });
        return;
      }
      if (event.target.matches("[data-scene-state]")) {
        sceneApplyOp({ type: "set_state", id: component.id, state: event.target.value });
        return;
      }
      if (event.target.matches("[data-scene-side]")) {
        sceneApplyOp({ type: "move_component", id: component.id, side: event.target.value, offset: component.offset });
        return;
      }
      if (event.target.matches("[data-scene-label]")) {
        const label = event.target.value.trim();
        if (label && label !== component.label_zh) sceneApplyOp({ type: "relabel", id: component.id, label_zh: label });
      }
    });
    $("#sceneInspector").addEventListener("click", (event) => {
      const component = sceneComponent();
      if (!component) return;
      const rotate = event.target.closest("[data-scene-rotate]");
      if (rotate) {
        sceneApplyOp({ type: "rotate_component", id: component.id, direction: rotate.dataset.sceneRotate });
        return;
      }
      if (event.target.closest("[data-scene-delete]")) {
        if (!window.confirm(`从回路中删除${component.label_zh || "这个元件"}？`)) return;
        sceneApplyOp({ type: "remove_component", id: component.id });
      }
    });

    $("#modelPopover").addEventListener("click", (event) => {
      /* Inner clicks can re-render the popover; stop here so the document-level
         outside-click handler never sees the now-detached original target. */
      event.stopPropagation();
      if (event.target.closest("[data-close-model]")) {
        closeModelPopover();
        return;
      }
      const model = event.target.closest("[data-model]");
      if (model) {
        chooseModel(model.dataset.model);
        return;
      }
      const effort = event.target.closest("[data-effort]");
      if (effort) {
        chooseEffort(effort.dataset.effort);
        return;
      }
      if (event.target.closest("[data-effort-view]")) {
        state.popoverView = "effort";
        renderModelPopover();
        return;
      }
      if (event.target.closest("[data-model-view]")) {
        state.popoverView = "models";
        renderModelPopover();
        return;
      }
      if (event.target.closest("[data-model-settings]")) {
        closeModelPopover();
        openSettings();
      }
    });
    $("#paperPopover").addEventListener("click", (event) => {
      event.stopPropagation();
      if (event.target.closest("[data-close-paper]")) {
        closePaperPopover();
        return;
      }
      if (event.target.closest("#paperCustomApply")) {
        applyCustomPaper();
        return;
      }
      const option = event.target.closest("[data-paper]");
      if (option) choosePaper(option.dataset.paper || "");
    });
    $("#paperPopover").addEventListener("keydown", (event) => {
      if (event.key !== "Enter") return;
      const id = event.target && event.target.id;
      if (id === "paperCustomW" || id === "paperCustomH" || id === "paperCustomT") {
        event.preventDefault();
        applyCustomPaper();
      }
    });
    document.addEventListener("click", (event) => {
      if (state.popoverOpen) {
        if (event.target.closest("#modelPopover") || event.target.closest("#modelChip")) return;
        closeModelPopover();
      }
      if (state.paperOpen) {
        if (event.target.closest("#paperPopover") || event.target.closest("#paperChip")) return;
        closePaperPopover();
      }
    });

    $("#composerForm").addEventListener("submit", handleSubmit);
    $("#attachBtn").addEventListener("click", () => $("#fileInput").click());
    $("#fileInput").addEventListener("change", (event) => {
      addFiles(event.target.files);
      event.target.value = "";
    });
    $("#promptInput").addEventListener("input", () => {
      updateSend();
      resizeComposer();
    });
    $("#promptInput").addEventListener("keydown", (event) => {
      if (event.key !== "Enter" || event.shiftKey || event.isComposing) return;
      event.preventDefault();
      $("#composerForm").requestSubmit();
    });
    $("#attachmentBar").addEventListener("click", (event) => {
      const button = event.target.closest("[data-remove-file]");
      if (!button) return;
      state.files.splice(Number(button.dataset.removeFile), 1);
      renderAttachments();
      updateSend();
    });

    const composer = $("#composerForm");
    ["dragenter", "dragover"].forEach((name) => {
      composer.addEventListener(name, (event) => {
        event.preventDefault();
        composer.classList.add("dragover");
      });
    });
    ["dragleave", "drop"].forEach((name) => {
      composer.addEventListener(name, (event) => {
        event.preventDefault();
        composer.classList.remove("dragover");
      });
    });
    composer.addEventListener("drop", (event) => addFiles(event.dataTransfer.files));
    composer.addEventListener("paste", (event) => {
      if (event.clipboardData && event.clipboardData.files && event.clipboardData.files.length) {
        addFiles(event.clipboardData.files);
      }
    });

    $("#welcome").addEventListener("click", (event) => {
      const button = event.target.closest(".suggestion");
      if (!button) return;
      if (button.dataset.action === "upload") {
        $("#fileInput").click();
        return;
      }
      if (button.dataset.action === "scene-editor") {
        openSceneEditor({
          templateId: button.dataset.template || "circuit",
          prompt: button.dataset.prompt || "",
        });
        return;
      }
      const prompt = button.dataset.prompt;
      if (prompt) prefillComposer(prompt);
    });

    $("#loginForm").addEventListener("submit", submitLogin);
    $("#loginSendCode").addEventListener("click", sendLoginCode);
    $$("[data-auth-tab]").forEach((tab) => {
      tab.addEventListener("click", () => {
        if (tab.disabled) return;
        $("#loginError").classList.add("hidden");
        showDevCode("");
        setAuthTab(tab.dataset.authTab, { focus: true });
      });
    });
    $("#loginPhone").addEventListener("input", (event) => {
      const digits = normalizePhoneInput(event.target.value);
      if (digits !== event.target.value) event.target.value = digits;
    });
    $("#loginCode").addEventListener("input", (event) => {
      const digits = event.target.value.replace(/\D/g, "").slice(0, 6);
      if (digits !== event.target.value) event.target.value = digits;
    });
    $("#loginDev").addEventListener("click", (event) => {
      if (!event.target.closest("[data-use-dev]") || !state.devCode) return;
      $("#loginCode").value = state.devCode;
      $("#loginCode").focus();
    });
    $("#accountBtn").addEventListener("click", () => {
      if (!state.user) {
        showLogin();
        return;
      }
      openAccount();
    });

    $$("[data-close-sheet]").forEach((button) => {
      button.addEventListener("click", closeSheets);
    });
    [$("#settingsSheet"), $("#templateSheet"), $("#accountSheet")].forEach((backdrop) => {
      backdrop.addEventListener("click", (event) => {
        if (event.target === backdrop) closeSheets();
      });
    });

    $("#accountBody").addEventListener("click", (event) => {
      if (event.target.closest("#accountLogin")) {
        closeSheets();
        showLogin();
        return;
      }
      const link = event.target.closest("[data-account-link]");
      if (link) {
        state.linkKind = link.dataset.accountLink;
        renderAccount();
        setTimeout(() => {
          const input = $("#linkValue");
          if (input) input.focus();
        }, 40);
        return;
      }
      if (event.target.closest("[data-link-cancel]")) {
        state.linkKind = "";
        renderAccount();
        return;
      }
      if (event.target.closest("#linkSendCode")) {
        sendLinkCode();
        return;
      }
      const unlink = event.target.closest("[data-account-unlink]");
      if (unlink) {
        unlinkIdentity(Number(unlink.dataset.accountUnlink), unlink.dataset.kind || "");
        return;
      }
      if (event.target.closest("#accountSettings")) {
        closeSheets();
        openSettings();
        return;
      }
      if (event.target.closest("#accountLogout")) {
        logout();
      }
    });
    $("#accountBody").addEventListener("submit", (event) => {
      if (event.target.id === "accountNameForm") {
        event.preventDefault();
        submitAccountName(event);
        return;
      }
      if (event.target.id === "linkForm") {
        event.preventDefault();
        submitAccountLink(event);
      }
    });
    $("#accountBody").addEventListener("input", (event) => {
      if (event.target.id === "linkValue" && state.linkKind === "phone") {
        const digits = normalizePhoneInput(event.target.value);
        if (digits !== event.target.value) event.target.value = digits;
      }
      if (event.target.id === "linkCode") {
        const digits = event.target.value.replace(/\D/g, "").slice(0, 6);
        if (digits !== event.target.value) event.target.value = digits;
      }
    });

    $("#templateList").addEventListener("click", (event) => {
      const button = event.target.closest("[data-template]");
      if (button) chooseTemplate(button.dataset.template);
    });

    $("#settingsBody").addEventListener("click", (event) => {
      const copy = event.target.closest("[data-copy]");
      if (copy) {
        copyText(copy.dataset.copy || "");
        return;
      }
      if (event.target.closest("#settingsAccount")) {
        closeSheets();
        openAccount();
        return;
      }
      if (event.target.closest("#settingsRefresh")) {
        refreshHealth().then(() => {
          loadProviders().then(() => renderSettings());
        });
        return;
      }
      if (event.target.closest("#settingsTemplates")) {
        closeSheets();
        openTemplates();
        return;
      }
      if (event.target.closest("#settingsModelPick")) {
        closeSheets();
        openModelPopover("models");
      }
    });

    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape") return;
      // Siri-like: the first Escape silences the voice before closing anything.
      if (window.touchlearnVoice && window.touchlearnVoice.isSpeaking && window.touchlearnVoice.isSpeaking()) {
        window.touchlearnVoice.stop();
        return;
      }
      if (state.paperOpen) {
        closePaperPopover();
        return;
      }
      if (state.popoverOpen) {
        closeModelPopover();
        return;
      }
      if (state.sceneEditor) {
        closeSceneEditor();
        return;
      }
      if (!$("#settingsSheet").classList.contains("hidden") || !$("#templateSheet").classList.contains("hidden") || !$("#accountSheet").classList.contains("hidden")) {
        closeSheets();
        return;
      }
      // 全屏时 Esc 只退出全屏，由 viewer 自己的监听处理；这里不要直接关掉。
      if (document.querySelector(".viewer-wrap.is-fullscreen")) return;
      if (state.activeJob && state.activeJob.viewer) closeViewer(state.activeJob);
    });
  }

  function boot() {
    bind();
    renderAttachments();
    resizeComposer();
    updateSend();
    refreshHealth();
    setInterval(refreshHealth, 45000);
  }

  boot();
})();
