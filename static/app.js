/* TestMind AI 企业级前端控制器（零外网依赖，纯原生 JS + SVG 图表 + JWT/RBAC） */
(() => {
  const TOKEN_KEY = "tm_token";
  const PROJECT_KEY = "tm_project_id";
  const ENV_KEY = "tm_env_id";

  const state = {
    token: localStorage.getItem(TOKEN_KEY) || "",
    user: null,
    projects: [],
    projectId: Number(localStorage.getItem(PROJECT_KEY) || 0) || null,
    environments: [],
    envId: Number(localStorage.getItem(ENV_KEY) || 0) || null,
    effectiveRole: "viewer",
    settings: { sut_version: "v1.0", ai_mode: "local" },
    models: [],
    presets: [],
    pendingGenerated: [],
    cases: [],
    selectedCaseIds: new Set(),
    runs: [],
    latestRun: null,
    latestResults: [],
    defects: [],
    schedules: [],
    webhooks: [],
    users: [],
    auditPage: 1,
    auditTotal: 0,
    view: "dashboard",
    authMode: "login",
    needsSetup: false,
    pollTimer: null,
  };

  const VIEW_META = {
    dashboard: ["测试效能总览与日常引导", "多项目隔离 · 接口导入 · 并发异步执行 · AI 根因诊断"],
    projects: ["项目与测试环境管理", "管理多项目空间、成员权限与加密环境鉴权配置"],
    cases: ["接口导入与 AI 用例工坊", "支持 OpenAPI 3.0 / Swagger 2.0 / Postman 导入与多维断言编辑"],
    runner: ["执行中心、定时调度与 CI/CD", "支持同步/异步并发执行、变量传递、定时巡检、Webhook 与多格式报告"],
    defects: ["AI 缺陷根因诊断台", "结合报错上下文与堆栈输出 P0/P1/P2 缺陷单与修复代码 Diff"],
    settings: ["多模型配置、权限与运维中心", "管理全局与项目模型、RBAC 用户角色、审计日志及完整备份迁移"],
  };

  const $ = (id) => document.getElementById(id);

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function showToast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(el._timer);
    el._timer = setTimeout(() => el.classList.remove("show"), 2800);
  }

  function formatJson(str) {
    if (str == null || str === "") return "";
    if (typeof str === "object") return JSON.stringify(str, null, 2);
    try {
      return JSON.stringify(JSON.parse(str), null, 2);
    } catch {
      return String(str);
    }
  }

  function parseJsonInput(str, label, expectType = "any") {
    const text = String(str || "").trim();
    if (!text) return expectType === "array" ? [] : {};
    let parsed;
    try {
      parsed = JSON.parse(text);
    } catch (e) {
      throw new Error(`${label} JSON 格式无效：${e.message}`);
    }
    if (expectType === "object" && (typeof parsed !== "object" || parsed === null || Array.isArray(parsed))) {
      throw new Error(`${label} 必须是 JSON 对象 {}`);
    }
    if (expectType === "array" && !Array.isArray(parsed)) {
      throw new Error(`${label} 必须是 JSON 数组 []`);
    }
    return parsed;
  }

  function canWriteProject() {
    if (!state.user) return false;
    if (state.user.role === "admin") return true;
    if (state.user.role === "viewer") return false;
    return state.effectiveRole === "admin" || state.effectiveRole === "member";
  }

  function isProjectAdmin() {
    if (!state.user) return false;
    if (state.user.role === "admin") return true;
    if (state.user.role === "viewer") return false;
    return state.effectiveRole === "admin";
  }

  function isSystemAdmin() {
    return Boolean(state.user && state.user.role === "admin");
  }

  function openModal(id) {
    $(id).classList.remove("hidden");
  }

  function closeModal(id) {
    $(id).classList.add("hidden");
  }

  /* ---------------- 核心 HTTP & 下载封装 ---------------- */
  async function api(url, opts = {}) {
    const headers = { ...(opts.headers || {}) };
    if (!(opts.body instanceof FormData) && !headers["Content-Type"]) {
      headers["Content-Type"] = "application/json";
    }
    if (state.token && !opts.skipAuth) {
      headers["Authorization"] = `Bearer ${state.token}`;
    }

    const res = await fetch(url, { ...opts, headers });
    const data = await res.json().catch(() => ({}));
    if (res.status === 401 && !opts.skipAuthHandle) {
      clearSession();
      await openAuthGate();
      throw new Error(data.error || "登录状态已失效，请重新登录");
    }
    if (!res.ok) {
      throw new Error(data.error || `请求失败 (${res.status})`);
    }
    return data;
  }

  async function downloadWithAuth(url, filename) {
    try {
      const headers = state.token ? { Authorization: `Bearer ${state.token}` } : {};
      const res = await fetch(url, { headers });
      if (res.status === 401) {
        clearSession();
        await openAuthGate();
        return;
      }
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.error || `下载失败 (${res.status})`);
      }
      const blob = await res.blob();
      const objUrl = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = objUrl;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(objUrl), 2000);
    } catch (e) {
      showToast(e.message);
    }
  }

  function saveToken(token) {
    state.token = token || "";
    if (state.token) localStorage.setItem(TOKEN_KEY, state.token);
    else localStorage.removeItem(TOKEN_KEY);
  }

  function clearSession() {
    stopAsyncPolling();
    saveToken("");
    state.user = null;
    state.projects = [];
    state.environments = [];
    state.cases = [];
    state.runs = [];
    state.defects = [];
    state.models = [];
    $("userBadgeName").textContent = "未登录";
    $("userBadgeRole").textContent = "-";
  }

  /* ---------------- 认证与首启零配置引导 ---------------- */
  async function openAuthGate() {
    try {
      const bs = await api("/api/auth/bootstrap-status", { skipAuth: true, skipAuthHandle: true });
      state.needsSetup = Boolean(bs.needs_setup);
    } catch {
      state.needsSetup = false;
    }

    $("authError").textContent = "";
    $("authPassword").value = "";
    if (state.needsSetup) {
      $("authSetupBanner").classList.remove("hidden");
      setAuthTab("register");
      $("authModalTitle").textContent = "初始化本地管理员账号";
      $("tabAuthLogin").classList.add("hidden");
      $("btnAuthSubmit").textContent = "创建管理员并立即进入";
    } else {
      $("authSetupBanner").classList.add("hidden");
      $("tabAuthLogin").classList.remove("hidden");
      setAuthTab("login");
      $("authModalTitle").textContent = "登录 TestMind AI 工作台";
    }
    openModal("authModal");
  }

  function setAuthTab(mode) {
    state.authMode = mode;
    $("tabAuthLogin").classList.toggle("active", mode === "login");
    $("tabAuthRegister").classList.toggle("active", mode === "register");
    $("authDisplayNameWrap").classList.toggle("hidden", mode !== "register");
    $("btnAuthSubmit").textContent =
      mode === "register"
        ? state.needsSetup
          ? "创建管理员并立即进入"
          : "注册并登录工作台"
        : "登录并进入工作台";
    $("authError").textContent = "";
  }

  async function handleAuthSubmit() {
    const username = $("authUsername").value.trim();
    const password = $("authPassword").value;
    const displayName = $("authDisplayName").value.trim();
    $("authError").textContent = "";

    if (username.length < 2) {
      $("authError").textContent = "用户名至少需要 2 个字符";
      return;
    }
    if (password.length < 6) {
      $("authError").textContent = "密码长度至少需要 6 位";
      return;
    }

    const endpoint = state.authMode === "register" ? "/api/auth/register" : "/api/auth/login";
    const payload =
      state.authMode === "register"
        ? { username, password, display_name: displayName || username }
        : { username, password };

    try {
      const data = await api(endpoint, {
        method: "POST",
        body: JSON.stringify(payload),
        skipAuth: true,
        skipAuthHandle: true,
      });
      saveToken(data.token);
      closeModal("authModal");
      await bootstrapWorkspace();
      showToast(`欢迎回来，${data.user.display_name || data.user.username}`);
    } catch (e) {
      $("authError").textContent = e.message;
    }
  }

  /* ---------------- 工作台初始化与上下文切换 ---------------- */
  async function bootstrapWorkspace() {
    if (!state.token) {
      await openAuthGate();
      return;
    }
    try {
      const me = await api("/api/auth/me");
      state.user = me.user;
      state.projects = me.projects || [];
      syncUserUI();
      syncProjectSelector();
      await loadProjectContext();
      await loadPresets();
      switchView(state.view || "dashboard");
    } catch (e) {
      console.error(e);
    }
  }

  function syncUserUI() {
    if (!state.user) return;
    const role = state.user.role || "member";
    $("userBadgeName").textContent = state.user.display_name || state.user.username;
    const roleEl = $("userBadgeRole");
    roleEl.textContent = role;
    roleEl.className = `role-tag role-${role}`;

    const admin = isSystemAdmin();
    document.querySelectorAll(".admin-only-el").forEach((el) => {
      el.classList.toggle("hidden", !admin);
    });
    $("btnSutV1").disabled = !admin;
    $("btnSutV2").disabled = !admin;
    $("legacySettingsCard").querySelectorAll("input, select, button").forEach((el) => {
      if (el.id !== "btnTestLlm") el.disabled = !admin;
      else el.disabled = !admin;
    });
  }

  function syncProjectSelector() {
    const sel = $("topProjectSelect");
    const hasProjects = state.projects.length > 0;
    $("noProjectBannerWrap").classList.toggle("hidden", hasProjects);

    if (!hasProjects) {
      sel.innerHTML = '<option value="">暂无项目</option>';
      state.projectId = null;
      state.effectiveRole = isSystemAdmin() ? "admin" : "viewer";
      return;
    }

    if (!state.projectId || !state.projects.some((p) => Number(p.id) === Number(state.projectId))) {
      state.projectId = Number(state.projects[0].id);
      localStorage.setItem(PROJECT_KEY, String(state.projectId));
    }

    sel.innerHTML = state.projects
      .map((p) => `<option value="${p.id}">${esc(p.project_code)} · ${esc(p.name)}</option>`)
      .join("");
    sel.value = String(state.projectId);

    const activePrj = state.projects.find((p) => Number(p.id) === Number(state.projectId));
    state.effectiveRole = isSystemAdmin()
      ? "admin"
      : state.user?.role === "viewer"
      ? "viewer"
      : activePrj?.member_role || "member";
  }

  async function loadProjectContext() {
    if (!state.projectId) {
      state.environments = [];
      state.models = [];
      syncEnvironmentSelectors();
      syncModelSelectors();
      return;
    }

    try {
      const [prjDetail, envsRes, modelsRes] = await Promise.all([
        api(`/api/projects/${state.projectId}`),
        api(`/api/environments?project_id=${state.projectId}`),
        api(`/api/models?project_id=${state.projectId}`),
      ]);
      state.effectiveRole = prjDetail.effective_role || state.effectiveRole;
      state.environments = envsRes.environments || [];
      state.models = modelsRes.models || [];
      syncEnvironmentSelectors();
      syncModelSelectors();
      updateWriteButtonsAccess();
    } catch (e) {
      showToast("加载项目上下文失败：" + e.message);
    }
  }

  function updateWriteButtonsAccess() {
    const writable = canWriteProject();
    const canCreatePrj = Boolean(state.user && state.user.role !== "viewer");
    $("btnNewProject").disabled = !canCreatePrj;
    $("btnQuickCreateProject").disabled = !canCreatePrj;
    $("btnNewEnv").disabled = !writable;
    $("btnNewCase").disabled = !writable;
    $("btnImportSpec").disabled = !writable;
    $("btnGenerate").disabled = !writable;
    $("btnGenAllSuite").disabled = !writable;
    $("btnRunTests").disabled = !writable;
    $("btnNewSchedule").disabled = !writable;
    $("btnCreateWebhook").disabled = !writable;
    $("btnDiagnoseSelected").disabled = !writable;
  }

  function syncEnvironmentSelectors() {
    const envs = state.environments;
    if (!envs.length) {
      state.envId = null;
      ["topEnvSelect", "runnerEnvSelect", "whEnvSelect", "schedEnvId"].forEach((id) => {
        if ($(id)) $(id).innerHTML = '<option value="">默认环境</option>';
      });
      return;
    }
    const defEnv = envs.find((e) => e.is_default) || envs[0];
    if (!state.envId || !envs.some((e) => Number(e.id) === Number(state.envId))) {
      state.envId = Number(defEnv.id);
      localStorage.setItem(ENV_KEY, String(state.envId));
    }

    const optsHtml = envs
      .map((e) => `<option value="${e.id}">${esc(e.name)}${e.is_default ? " (默认)" : ""}</option>`)
      .join("");
    ["topEnvSelect", "runnerEnvSelect", "whEnvSelect", "schedEnvId"].forEach((id) => {
      if ($(id)) {
        $(id).innerHTML = optsHtml;
        $(id).value = String(state.envId);
      }
    });
  }

  function syncModelSelectors() {
    const enabledModels = (state.models || []).filter((m) => m.is_enabled);
    const opts =
      '<option value="">自动（项目默认 → 全局默认 → 本地引擎）</option>' +
      enabledModels
        .map(
          (m) =>
            `<option value="${m.id}">${esc(m.name)} (${esc(m.model_name)}${m.project_id ? " · 项目" : " · 全局"})</option>`
        )
        .join("");
    if ($("genModelSelect")) $("genModelSelect").innerHTML = opts;
    if ($("diagModelSelect")) $("diagModelSelect").innerHTML = opts;

    const badgeText = $("engineBadgeText");
    const activeDefault = enabledModels.find((m) => m.is_default);
    if (activeDefault && activeDefault.has_api_key) {
      badgeText.textContent = `模型 · ${activeDefault.model_name}`;
    } else if (state.settings.ai_mode === "llm" && state.settings.has_api_key) {
      badgeText.textContent = `兜底 LLM · ${state.settings.llm_model || "在线"}`;
    } else {
      badgeText.textContent = "本地智能引擎 · 离线";
    }
  }

  function syncSettingsUI(settings) {
    if (!settings) return;
    state.settings = settings;
    const isV1 = settings.sut_version === "v1.0";
    $("btnSutV1").classList.toggle("active", isV1);
    $("btnSutV2").classList.toggle("active", !isV1);
    $("runnerVersionHint").textContent = isV1
      ? "内置靶场：v1.0（待测缺陷版）"
      : "内置靶场：v1.1（AI 修复回归版）";

    $("cfgSutVersion").value = settings.sut_version || "v1.0";
    $("cfgAiMode").value = settings.ai_mode || "local";
    $("cfgBaseUrl").value = settings.llm_base_url || "https://api.deepseek.com/v1";
    $("cfgModel").value = settings.llm_model || "deepseek-chat";
    $("cfgApiKey").value = "";
    $("cfgApiKey").placeholder = settings.has_api_key
      ? `已配置 (${settings.api_key_masked || "****"})，留空不覆盖`
      : "未设置（输入新密钥以保存）";
    $("cfgClearApiKey").checked = false;
    syncModelSelectors();
  }

  /* ---------------- 导航视图切换 ---------------- */
  function switchView(viewName) {
    state.view = viewName;
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.view === viewName);
    });
    document.querySelectorAll(".view").forEach((v) => {
      v.classList.toggle("active", v.id === `view-${viewName}`);
    });
    const [title, sub] = VIEW_META[viewName] || VIEW_META.dashboard;
    $("pageTitle").textContent = title;
    $("pageSubtitle").textContent = sub;

    if (viewName === "dashboard") loadDashboard();
    if (viewName === "projects") loadProjectsView();
    if (viewName === "cases") loadCases();
    if (viewName === "runner") loadRunnerView();
    if (viewName === "defects") loadDefectsView();
    if (viewName === "settings") loadSettingsView();
  }

  /* ---------------- 视图 1：总览与日常引导 ---------------- */
  async function loadDashboard() {
    try {
      const qs = state.projectId ? `?project_id=${state.projectId}` : "";
      const data = await api(`/api/dashboard${qs}`);
      syncSettingsUI(data.settings);
      const k = data.kpis || {};
      $("kpiTotalCases").textContent = k.total_cases ?? 0;
      $("kpiPassRate").textContent = `${k.latest_pass_rate ?? 0}%`;
      $("kpiDefects").textContent = k.total_defects ?? 0;
      $("kpiOpenDefects").textContent = `待修复：${k.open_defects ?? 0} 个`;
      $("kpiMethodCoverage").textContent = k.method_coverage || "0%";
      $("kpiMethodFoot").textContent = `已覆盖 ${k.covered_methods || 0} / 4 类测试方法`;
      $("navDefectBadge").textContent = k.open_defects ?? 0;

      updateOnboardingChecklist(data);
      renderTrendChart(data.trend || []);
      renderDistributionCharts(data.category_dist || {}, data.severity_dist || {});
      renderRecentRuns(data.recent_runs || []);
    } catch (e) {
      showToast("加载看板失败：" + e.message);
    }
  }

  function updateOnboardingChecklist(dash) {
    const k = dash.kpis || {};
    const hasPrj = Boolean(state.projectId && state.projects.length > 0);
    const hasConfiguredEnv = state.environments.some(
      (e) => (e.base_url && e.base_url.trim() !== "") || e.auth_type !== "none" || state.environments.length > 1
    );
    const hasCases = Number(k.total_cases || 0) > 0;
    const realRuns = (dash.recent_runs || []).filter((r) => !String(r.run_code || "").startsWith("RUN-BASE"));
    const hasRun = realRuns.length > 0;
    const hasDefectOrComplete = Number(k.total_defects || 0) > 0 || (hasRun && Number(k.latest_pass_rate || 0) >= 100);

    const steps = [
      { el: "obStep1", st: "obStep1Status", done: hasPrj, ok: "已就绪", todo: "待创建" },
      { el: "obStep2", st: "obStep2Status", done: hasPrj && (hasConfiguredEnv || state.environments.length > 0), ok: `${state.environments.length} 个环境`, todo: "待配置" },
      { el: "obStep3", st: "obStep3Status", done: hasCases, ok: `${k.total_cases || 0} 条用例`, todo: "待添加" },
      { el: "obStep4", st: "obStep4Status", done: hasRun, ok: `已执行 ${realRuns.length} 次`, todo: "待执行" },
      { el: "obStep5", st: "obStep5Status", done: hasDefectOrComplete, ok: "闭环完成", todo: "待查看" },
    ];
    let doneCount = 0;
    steps.forEach((s) => {
      if (s.done) doneCount += 1;
      $(s.el).classList.toggle("done", s.done);
      $(s.st).textContent = s.done ? `✓ ${s.ok}` : s.todo;
    });
    $("onboardingProgressPill").textContent = `已完成 ${doneCount} / 5 步`;
  }

  function renderTrendChart(trend) {
    const box = $("trendChart");
    if (!trend.length) {
      box.innerHTML = '<div class="muted-text">暂无执行趋势数据</div>';
      return;
    }
    const W = 520, H = 200, padL = 40, padR = 20, padT = 20, padB = 34;
    const innerW = W - padL - padR;
    const innerH = H - padT - padB;
    const barW = Math.min(44, innerW / trend.length - 16);

    const bars = trend.map((item, i) => {
      const x = padL + (innerW / trend.length) * i + (innerW / trend.length - barW) / 2;
      const h = Math.max(4, (item.pass_rate / 100) * innerH);
      const y = padT + innerH - h;
      const color = item.pass_rate >= 95 ? "#10B981" : item.pass_rate >= 70 ? "#D97706" : "#E11D48";
      return `
        <rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${h.toFixed(1)}" rx="6" fill="${color}" opacity="0.9"></rect>
        <text x="${(x + barW / 2).toFixed(1)}" y="${(y - 6).toFixed(1)}" text-anchor="middle" font-size="11" font-weight="700" fill="#1E293B">${item.pass_rate}%</text>
        <text x="${(x + barW / 2).toFixed(1)}" y="${H - 12}" text-anchor="middle" font-size="10" fill="#64748B">${esc(item.run_code)}</text>
      `;
    }).join("");

    box.innerHTML = `
      <svg viewBox="0 0 ${W} ${H}" width="100%" height="200">
        <line x1="${padL}" y1="${padT}" x2="${W - padR}" y2="${padT}" stroke="#E2E8F0" stroke-dasharray="3 3"/>
        <line x1="${padL}" y1="${padT + innerH / 2}" x2="${W - padR}" y2="${padT + innerH / 2}" stroke="#E2E8F0" stroke-dasharray="3 3"/>
        <line x1="${padL}" y1="${padT + innerH}" x2="${W - padR}" y2="${padT + innerH}" stroke="#CBD5E1"/>
        <text x="8" y="${padT + 4}" font-size="10" fill="#94A3B8">100%</text>
        <text x="14" y="${padT + innerH / 2 + 4}" font-size="10" fill="#94A3B8">50%</text>
        <text x="20" y="${padT + innerH + 4}" font-size="10" fill="#94A3B8">0%</text>
        ${bars}
      </svg>
    `;
  }

  function renderDistributionCharts(catDist, sevDist) {
    const box = $("categoryChart");
    const sevHtml = `
      <div style="display:flex;gap:10px;flex-wrap:wrap;padding-bottom:10px;border-bottom:1px solid #E2E8F0;">
        <span class="badge badge-p0">P0 严重：${sevDist.P0 || 0}</span>
        <span class="badge badge-p1">P1 重要：${sevDist.P1 || 0}</span>
        <span class="badge badge-p2">P2 一般：${sevDist.P2 || 0}</span>
      </div>
    `;
    const entries = Object.entries(catDist);
    if (!entries.length) {
      box.innerHTML = sevHtml + '<div class="muted-text" style="text-align:center;padding:24px 0;">暂无用例分布，请导入文档或生成用例</div>';
      return;
    }
    const colors = { "等价类划分": "#0D9488", "边界值分析": "#4F46E5", "异常流测试": "#D97706", "安全性测试": "#E11D48" };
    const total = entries.reduce((s, [, v]) => s + v, 0) || 1;
    box.innerHTML =
      sevHtml +
      `<div style="display:flex;flex-direction:column;gap:10px;">
        ${entries.map(([k, v]) => {
          const pct = Math.round((v / total) * 100);
          const col = colors[k] || "#64748B";
          return `
            <div>
              <div style="display:flex;justify-content:space-between;font-size:12.5px;margin-bottom:3px;">
                <strong>${esc(k)}</strong>
                <span style="color:#64748B;">${v} 条 (${pct}%)</span>
              </div>
              <div style="height:8px;background:#F1F5F9;border-radius:999px;overflow:hidden;">
                <div style="height:100%;width:${pct}%;background:${col};border-radius:999px;"></div>
              </div>
            </div>
          `;
        }).join("")}
      </div>`;
  }

  function renderRecentRuns(runs) {
    const body = $("recentRunsBody");
    if (!runs.length) {
      body.innerHTML = '<tr><td colspan="8" class="empty-cell">暂无执行记录</td></tr>';
      return;
    }
    body.innerHTML = runs.map((r) => `
      <tr>
        <td><strong>${esc(r.run_code)}</strong></td>
        <td>
          <span>${esc(r.env_name || "默认环境")}</span>
          <span class="badge ${r.sut_version === "v1.0" ? "badge-v1" : "badge-v2"}">${esc(r.sut_version)}</span>
        </td>
        <td><span class="badge badge-cat">${esc(r.trigger_type || "manual")}</span></td>
        <td>${esc(r.module)}</td>
        <td><span style="color:#059669;font-weight:700;">${r.passed}</span> / <span style="color:#E11D48;font-weight:700;">${r.failed}</span></td>
        <td><strong>${r.pass_rate}%</strong></td>
        <td>${r.duration_ms} ms</td>
        <td class="muted-text">${esc(r.created_at)}</td>
      </tr>
    `).join("");
  }

  /* ---------------- 视图 2：项目与环境管理 ---------------- */
  async function loadProjectsView() {
    try {
      const prjRes = await api("/api/projects");
      state.projects = prjRes.projects || [];
      syncProjectSelector();
      renderProjectsTable();

      if (state.projectId) {
        const envsRes = await api(`/api/environments?project_id=${state.projectId}`);
        state.environments = envsRes.environments || [];
        syncEnvironmentSelectors();
        renderEnvsTable();
        await loadProjectMembers();
      } else {
        $("envsTableBody").innerHTML = '<tr><td colspan="5" class="empty-cell">请先创建或选择项目</td></tr>';
        $("projectMembersBody").innerHTML = '<tr><td colspan="4" class="empty-cell">暂无项目</td></tr>';
      }
    } catch (e) {
      showToast("加载项目与环境失败：" + e.message);
    }
  }

  function renderProjectsTable() {
    const body = $("projectsTableBody");
    if (!state.projects.length) {
      body.innerHTML = '<tr><td colspan="4" class="empty-cell">暂无项目，请点击右上角「+ 新建项目」</td></tr>';
      return;
    }
    body.innerHTML = state.projects.map((p) => {
      const active = Number(p.id) === Number(state.projectId);
      const roleLabel = isSystemAdmin() ? "admin" : (state.user?.role === "viewer" ? "viewer" : p.member_role || "member");
      const canEdit = isSystemAdmin() || (state.user?.role !== "viewer" && p.member_role === "admin");
      return `
        <tr style="${active ? "background:#F0FDFA;" : ""}">
          <td>
            <strong>${esc(p.project_code)}</strong> · ${esc(p.name)}
            ${active ? '<span class="badge badge-pass" style="margin-left:6px;">当前</span>' : ""}
          </td>
          <td class="muted-text">${esc(p.description || "-")}</td>
          <td><span class="badge badge-cat">${esc(roleLabel)}</span></td>
          <td>
            <div style="display:flex;gap:6px;flex-wrap:wrap;">
              ${!active ? `<button class="btn-teal btn-sm" data-select-prj="${p.id}" type="button">切换</button>` : ""}
              ${canEdit ? `<button class="btn-ghost btn-sm" data-edit-prj="${p.id}" type="button">编辑</button>` : ""}
              ${canEdit && Number(p.id) !== 1 ? `<button class="btn-rose btn-sm" data-del-prj="${p.id}" type="button">删除</button>` : ""}
            </div>
          </td>
        </tr>
      `;
    }).join("");
  }

  async function loadProjectMembers() {
    if (!state.projectId) return;
    const activePrj = state.projects.find((p) => Number(p.id) === Number(state.projectId));
    $("membersProjectLabel").textContent = activePrj ? `${activePrj.project_code} · ${activePrj.name}` : "-";
    const pAdmin = isProjectAdmin();
    $("memberAddBar").classList.toggle("hidden", !pAdmin);

    try {
      const res = await api(`/api/projects/${state.projectId}/members`);
      const members = res.members || [];
      if (pAdmin && isSystemAdmin()) {
        const usersRes = await api("/api/users");
        state.users = usersRes.users || [];
        $("memberUserSelect").classList.remove("hidden");
        $("memberUserIdInput").classList.add("hidden");
        $("memberUserSelect").innerHTML = state.users
          .map((u) => `<option value="${u.id}">${esc(u.username)} (${esc(u.role)})</option>`)
          .join("");
      } else if (pAdmin) {
        $("memberUserSelect").classList.add("hidden");
        $("memberUserIdInput").classList.remove("hidden");
      }

      const body = $("projectMembersBody");
      if (!members.length) {
        body.innerHTML = '<tr><td colspan="4" class="empty-cell">暂无显式成员记录（系统管理员全局可见）</td></tr>';
        return;
      }
      body.innerHTML = members.map((m) => `
        <tr>
          <td><strong>${esc(m.username)}</strong> <span class="muted-text">(ID:${m.user_id})</span></td>
          <td><span class="badge badge-cat">${esc(m.global_role)}</span></td>
          <td><span class="badge badge-p2">${esc(m.role)}</span></td>
          <td>
            ${pAdmin ? `<button class="btn-ghost btn-sm" data-del-member="${m.user_id}" type="button">移除</button>` : "-"}
          </td>
        </tr>
      `).join("");
    } catch (e) {
      $("projectMembersBody").innerHTML = `<tr><td colspan="4" class="empty-cell">${esc(e.message)}</td></tr>`;
    }
  }

  function renderEnvsTable() {
    const body = $("envsTableBody");
    const writable = canWriteProject();
    if (!state.environments.length) {
      body.innerHTML = '<tr><td colspan="5" class="empty-cell">暂无环境配置</td></tr>';
      return;
    }
    body.innerHTML = state.environments.map((e) => {
      const preview = e.auth_preview || {};
      let authText = "无鉴权";
      if (e.auth_type === "bearer") {
        authText = `Bearer (${preview.has_secret ? esc(preview.token_masked || "已配置") : "未设密钥"})`;
      } else if (e.auth_type === "basic") {
        authText = `Basic (${esc(preview.username || "-")}, ${preview.has_secret ? esc(preview.password_masked || "****") : "无密码"})`;
      } else if (e.auth_type === "apikey") {
        authText = `APIKey [${esc(preview.in || "header")}:${esc(preview.name || "X-API-Key")}] (${preview.has_secret ? esc(preview.value_masked || "****") : "未设"})`;
      }
      const varCount = Object.keys(e.variables || {}).length;
      const hdrCount = Object.keys(e.headers || {}).length;
      return `
        <tr>
          <td>
            <strong>${esc(e.name)}</strong>
            ${e.is_default ? '<span class="badge badge-pass" style="margin-left:6px;">默认</span>' : ""}
          </td>
          <td><code>${esc(e.base_url || "(内置靶场 / 相对路径)")}</code></td>
          <td>${authText}</td>
          <td class="muted-text">变量 ${varCount} 个 · 请求头 ${hdrCount} 个</td>
          <td>
            <div style="display:flex;gap:6px;">
              ${writable ? `<button class="btn-ghost btn-sm" data-edit-env="${e.id}" type="button">编辑</button>` : ""}
              ${writable ? `<button class="btn-rose btn-sm" data-del-env="${e.id}" type="button">删除</button>` : ""}
            </div>
          </td>
        </tr>
      `;
    }).join("");
  }

  function openProjectModal(prj = null) {
    $("prjEditId").value = prj ? String(prj.id) : "";
    $("projectModalTitle").textContent = prj ? `编辑项目 ${prj.project_code}` : "新建测试项目";
    $("prjName").value = prj ? prj.name : "";
    $("prjDesc").value = prj ? prj.description || "" : "";
    if (prj && state.environments.length) {
      $("prjDefaultEnvRow").classList.remove("hidden");
      $("prjDefaultEnv").innerHTML = state.environments
        .map((e) => `<option value="${e.id}">${esc(e.name)}</option>`)
        .join("");
      if (prj.default_env_id) $("prjDefaultEnv").value = String(prj.default_env_id);
    } else {
      $("prjDefaultEnvRow").classList.add("hidden");
    }
    openModal("projectModal");
  }

  async function saveProjectModal() {
    const id = $("prjEditId").value;
    const name = $("prjName").value.trim();
    const description = $("prjDesc").value.trim();
    if (!name) {
      showToast("项目名称不能为空");
      return;
    }
    try {
      if (id) {
        const body = { name, description };
        if (!$("prjDefaultEnvRow").classList.contains("hidden") && $("prjDefaultEnv").value) {
          body.default_env_id = Number($("prjDefaultEnv").value);
        }
        await api(`/api/projects/${id}`, { method: "PUT", body: JSON.stringify(body) });
        showToast("项目已更新");
      } else {
        const res = await api("/api/projects", { method: "POST", body: JSON.stringify({ name, description }) });
        state.projectId = Number(res.project.id);
        localStorage.setItem(PROJECT_KEY, String(state.projectId));
        showToast(`项目 ${res.project.project_code} 创建成功`);
      }
      closeModal("projectModal");
      await loadProjectsView();
      await loadProjectContext();
    } catch (e) {
      showToast(e.message);
    }
  }

  function renderEnvAuthFields(authType, preview = {}) {
    const box = $("envAuthFields");
    if (authType === "bearer") {
      const ph = preview.has_secret ? `已保存 (${preview.token_masked || "****"})，留空不覆盖` : "输入 Bearer Token";
      box.innerHTML = `
        <div class="form-row" style="grid-column:span 2;">
          <label for="envAuthToken">Bearer Token</label>
          <input id="envAuthToken" type="password" placeholder="${esc(ph)}" />
        </div>
      `;
    } else if (authType === "basic") {
      const ph = preview.has_secret ? `已保存 (${preview.password_masked || "****"})，留空不覆盖` : "输入密码";
      box.innerHTML = `
        <div class="form-row">
          <label for="envAuthUser">Basic 用户名</label>
          <input id="envAuthUser" type="text" value="${esc(preview.username || "")}" placeholder="username" />
        </div>
        <div class="form-row">
          <label for="envAuthPass">Basic 密码</label>
          <input id="envAuthPass" type="password" placeholder="${esc(ph)}" />
        </div>
      `;
    } else if (authType === "apikey") {
      const ph = preview.has_secret ? `已保存 (${preview.value_masked || "****"})，留空不覆盖` : "输入 API Key 值";
      box.innerHTML = `
        <div class="form-row">
          <label for="envAuthKeyIn">传递位置 (in)</label>
          <select id="envAuthKeyIn">
            <option value="header" ${preview.in === "query" ? "" : "selected"}>HTTP Header</option>
            <option value="query" ${preview.in === "query" ? "selected" : ""}>URL Query 参数</option>
          </select>
        </div>
        <div class="form-row">
          <label for="envAuthKeyName">参数名 (name)</label>
          <input id="envAuthKeyName" type="text" value="${esc(preview.name || "X-API-Key")}" />
        </div>
        <div class="form-row" style="grid-column:span 2;">
          <label for="envAuthKeyVal">API Key 值</label>
          <input id="envAuthKeyVal" type="password" placeholder="${esc(ph)}" />
        </div>
      `;
    } else {
      box.innerHTML = "";
    }
  }

  function openEnvModal(env = null) {
    $("envEditId").value = env ? String(env.id) : "";
    $("envModalTitle").textContent = env ? `编辑环境：${env.name}` : "新建测试环境";
    $("envName").value = env ? env.name : "";
    $("envBaseUrl").value = env ? env.base_url || "" : "";
    const authType = env ? env.auth_type || "none" : "none";
    $("envAuthType").value = authType;
    $("envIsDefault").checked = env ? Boolean(env.is_default) : false;
    $("envClearAuth").checked = false;
    $("envClearAuthRow").classList.toggle("hidden", !env);
    $("envVarsJson").value = formatJson(env ? env.variables || {} : {});
    $("envHeadersJson").value = formatJson(env ? env.headers || {} : {});
    renderEnvAuthFields(authType, env ? env.auth_preview || {} : {});
    openModal("envModal");
  }

  async function saveEnvModal() {
    if (!state.projectId) return;
    const id = $("envEditId").value;
    const name = $("envName").value.trim();
    const base_url = $("envBaseUrl").value.trim();
    const auth_type = $("envAuthType").value;
    const is_default = $("envIsDefault").checked;
    const clear_auth = $("envClearAuth").checked;

    if (!name) {
      showToast("环境名称不能为空");
      return;
    }
    let variables, headers;
    try {
      variables = parseJsonInput($("envVarsJson").value, "环境变量", "object");
      headers = parseJsonInput($("envHeadersJson").value, "公共请求头", "object");
    } catch (e) {
      showToast(e.message);
      return;
    }

    const auth_config = {};
    if (auth_type === "bearer") {
      const tok = $("envAuthToken")?.value.trim() || "";
      if (tok && !tok.includes("****")) auth_config.token = tok;
    } else if (auth_type === "basic") {
      auth_config.username = $("envAuthUser")?.value.trim() || "";
      const pwd = $("envAuthPass")?.value.trim() || "";
      if (pwd && !pwd.includes("****")) auth_config.password = pwd;
    } else if (auth_type === "apikey") {
      auth_config.in = $("envAuthKeyIn")?.value || "header";
      auth_config.name = $("envAuthKeyName")?.value.trim() || "X-API-Key";
      const val = $("envAuthKeyVal")?.value.trim() || "";
      if (val && !val.includes("****")) auth_config.value = val;
    }

    const payload = {
      project_id: state.projectId,
      name,
      base_url,
      variables,
      headers,
      auth_type,
      auth_config,
      is_default,
      clear_auth,
    };

    try {
      if (id) {
        await api(`/api/environments/${id}`, { method: "PUT", body: JSON.stringify(payload) });
        showToast("环境已更新");
      } else {
        await api("/api/environments", { method: "POST", body: JSON.stringify(payload) });
        showToast("环境已创建");
      }
      closeModal("envModal");
      await loadProjectsView();
    } catch (e) {
      showToast(e.message);
    }
  }

  /* ---------------- 视图 3：接口导入与用例工坊 ---------------- */
  async function loadPresets() {
    try {
      const data = await api("/api/presets");
      state.presets = data.presets || [];
      $("presetBar").innerHTML = state.presets
        .map((p, idx) => `<button class="preset-btn ${idx === 0 ? "active" : ""}" data-preset="${idx}" type="button">示例 ${idx + 1}：${esc(p.module)}</button>`)
        .join("");
      if (state.presets.length) applyPreset(0);
    } catch {
      /* ignore */
    }
  }

  function applyPreset(idx) {
    const p = state.presets[idx];
    if (!p) return;
    $("reqModule").value = p.module;
    $("reqText").value = p.content;
    document.querySelectorAll(".preset-btn").forEach((b, i) => b.classList.toggle("active", i === idx));
  }

  function syncDynamicModuleFilters(casesList) {
    const mods = new Set(["用户认证", "优惠券核销", "订单管理"]);
    (casesList || []).forEach((c) => {
      if (c.module) mods.add(c.module);
    });
    const opts = ['<option value="全部模块">全部模块</option>']
      .concat(Array.from(mods).map((m) => `<option value="${esc(m)}">${esc(m)}</option>`))
      .join("");
    ["filterCaseModule", "runnerModuleSelect", "whModuleSelect", "schedModule"].forEach((id) => {
      const el = $(id);
      if (!el) return;
      const prev = el.value;
      el.innerHTML = opts;
      if (Array.from(el.options).some((o) => o.value === prev)) el.value = prev;
    });
  }

  async function loadCases() {
    if (!state.projectId) {
      state.cases = [];
      renderCasesTable([], false);
      return;
    }
    const mod = $("filterCaseModule").value;
    const cat = $("filterCaseCategory").value;
    try {
      const allRes = await api(`/api/cases?project_id=${state.projectId}`);
      syncDynamicModuleFilters(allRes.cases || []);
      const filteredRes = await api(
        `/api/cases?project_id=${state.projectId}&module=${encodeURIComponent(mod)}&category=${encodeURIComponent(cat)}`
      );
      state.cases = filteredRes.cases || [];
      renderCasesTable(state.cases, false);
    } catch (e) {
      showToast(e.message);
    }
  }

  function renderCasesTable(list, isPreview) {
    const body = $("casesTableBody");
    const writable = canWriteProject();
    $("caseCountLabel").textContent = isPreview
      ? `预览刚解析/生成的 ${list.length} 条用例（点击上方按钮保存入库）`
      : `当前项目用例库共 ${list.length} 条`;

    if (!list.length) {
      body.innerHTML = '<tr><td colspan="5" class="empty-cell">暂无用例，请导入 OpenAPI/Postman、AI 生成或新建用例</td></tr>';
      return;
    }

    body.innerHTML = list.map((c, idx) => {
      const rawPri = String(c.priority || "P1").toLowerCase();
      const safePri = ["p0", "p1", "p2"].includes(rawPri) ? rawPri : "p1";
      const pClass = `badge-${safePri}`;
      let assertCount = 0;
      try {
        const parsed = typeof c.assertions_json === "string" ? JSON.parse(c.assertions_json || "[]") : c.assertions_json || [];
        assertCount = Array.isArray(parsed) ? parsed.length : 0;
      } catch {}
      let extractCount = 0;
      try {
        const parsed = typeof c.extract_rules_json === "string" ? JSON.parse(c.extract_rules_json || "[]") : c.extract_rules_json || [];
        extractCount = Array.isArray(parsed) ? parsed.length : 0;
      } catch {}

      return `
        <tr>
          <td>
            <div class="muted-text">#${c.sort_order ?? idx + 1}</div>
            <strong>${esc(c.case_code || `NEW-${idx + 1}`)}</strong>
          </td>
          <td>
            <div style="font-weight:600;">${esc(c.title)}</div>
            <div class="muted-text">${esc(c.module)} ${extractCount ? `· 提取变量 ${extractCount} 项` : ""}</div>
          </td>
          <td>
            <span class="badge badge-cat">${esc(c.category)}</span>
            <span class="badge ${esc(pClass)}">${esc(c.priority)}</span>
          </td>
          <td>
            <code>${esc(c.method)} ${esc(c.endpoint)}</code>
            <div class="muted-text">预期 HTTP ${c.expected_status}${assertCount ? ` · ${assertCount} 条多维断言` : ""}</div>
          </td>
          <td>
            ${isPreview
              ? '<span class="pill-indigo">待入库</span>'
              : `<div style="display:flex;gap:6px;">
                  ${writable ? `<button class="btn-ghost btn-sm" data-edit-case="${c.id}" type="button">编辑</button>` : ""}
                  ${writable ? `<button class="btn-rose btn-sm" data-del-case="${c.id}" type="button">删除</button>` : ""}
                </div>`}
          </td>
        </tr>
      `;
    }).join("");
  }

  async function handleImportSpec() {
    if (!state.projectId) return showToast("请先选择或创建项目");
    const content = $("importContent").value.trim();
    if (!content) return showToast("请上传接口文档文件或粘贴文档内容");

    const fmt = $("importFormat").value;
    const generate_negative_cases = $("importGenNeg").checked;
    const auto_save = $("importAutoSave").checked;

    try {
      const data = await api("/api/import/spec", {
        method: "POST",
        body: JSON.stringify({
          project_id: state.projectId,
          format: fmt,
          content,
          auto_save,
          generate_negative_cases,
        }),
      });
      const sum = $("importSummary");
      sum.classList.remove("hidden");
      sum.innerHTML = `解析成功 [${esc(data.spec_type)}] <strong>${esc(data.title || "")}</strong>：共生成 <strong>${data.cases.length}</strong> 条用例${auto_save ? `，已保存 <strong>${data.saved_count}</strong> 条入库` : "（预览模式）"}。`;

      if (auto_save) {
        state.pendingGenerated = [];
        $("btnSaveGenerated").classList.add("hidden");
        await loadCases();
      } else {
        state.pendingGenerated = data.cases || [];
        $("btnSaveGenerated").classList.toggle("hidden", !state.pendingGenerated.length);
        renderCasesTable(state.pendingGenerated, true);
      }
      showToast(`导入解析完成（${data.cases.length} 条用例）`);
    } catch (e) {
      showToast("导入失败：" + e.message);
    }
  }

  async function handleGenerateCases() {
    if (!state.projectId) return showToast("请先选择或创建项目");
    const requirement = $("reqText").value.trim();
    const module = $("reqModule").value.trim();
    const model_id = $("genModelSelect").value || null;
    const rawSpec = $("reqEndpointSpec").value.trim();
    let endpoint_spec = null;
    if (rawSpec) {
      try {
        endpoint_spec = parseJsonInput(rawSpec, "结构化接口定义", "object");
      } catch (e) {
        return showToast(e.message);
      }
    }
    const techniques = Array.from(document.querySelectorAll("#techChecks input:checked")).map((i) => i.value);
    if (!requirement) return showToast("请输入需求描述");

    const prog = $("genProgress");
    prog.classList.remove("hidden");
    try {
      const data = await api("/api/ai/generate", {
        method: "POST",
        body: JSON.stringify({
          project_id: state.projectId,
          requirement,
          module,
          techniques,
          model_id,
          endpoint_spec,
          auto_save: false,
        }),
      });
      state.pendingGenerated = data.cases || [];
      $("btnSaveGenerated").classList.toggle("hidden", !state.pendingGenerated.length);
      const cov = data.coverage || {};
      const covEl = $("coverageSummary");
      covEl.classList.remove("hidden");
      covEl.innerHTML = `
        <strong>AI 生成完成（${esc(data.engine_used)}）</strong>：共生成 <strong>${cov.total || 0}</strong> 条用例，
        P0 核心 <strong>${cov.p0_count || 0}</strong> 条，覆盖度 <strong>${cov.score || 100}%</strong>
        ${data.fallback_reason ? `<div class="muted-text" style="margin-top:4px;">引擎说明：${esc(data.fallback_reason)}</div>` : ""}
      `;
      renderCasesTable(state.pendingGenerated, true);
      showToast(`已生成 ${state.pendingGenerated.length} 条测试用例`);
    } catch (e) {
      showToast("生成失败：" + e.message);
    } finally {
      prog.classList.add("hidden");
    }
  }

  async function handleSaveGenerated() {
    if (!state.projectId || !state.pendingGenerated.length) return;
    try {
      const data = await api("/api/cases/batch-save", {
        method: "POST",
        body: JSON.stringify({ project_id: state.projectId, cases: state.pendingGenerated }),
      });
      state.pendingGenerated = [];
      $("btnSaveGenerated").classList.add("hidden");
      showToast(`成功保存 ${data.saved_count} 条用例`);
      await loadCases();
    } catch (e) {
      showToast(e.message);
    }
  }

  function openCaseModal(c = null) {
    $("caseEditId").value = c ? String(c.id) : "";
    $("caseModalTitle").textContent = c ? `编辑用例 ${c.case_code}` : "新建测试用例";
    $("caseTitle").value = c ? c.title : "";
    $("caseModule").value = c ? c.module : "通用模块";
    $("caseCategory").value = c ? c.category : "等价类划分";
    $("casePriority").value = c ? c.priority : "P1";
    $("caseMethod").value = c ? c.method : "POST";
    $("caseEndpoint").value = c ? c.endpoint : "/sut/api/auth/login";
    $("caseExpectedStatus").value = c ? c.expected_status : 200;
    $("caseExpectedContains").value = c ? c.expected_contains || "" : "";
    $("caseSortOrder").value = c ? c.sort_order ?? 0 : 0;
    $("caseTimeoutMs").value = c ? c.timeout_ms ?? 10000 : 10000;
    $("casePayloadJson").value = formatJson(c ? c.payload_json : "{}");
    $("caseHeadersJson").value = formatJson(c ? c.headers_json : "{}");
    $("caseAuthOverrideJson").value = formatJson(c ? c.auth_override_json : "{}");
    $("caseExtractRulesJson").value = formatJson(c ? c.extract_rules_json : "[]");
    $("caseAssertionsJson").value = formatJson(c ? c.assertions_json : "[]");
    openModal("caseModal");
  }

  async function saveCaseModal() {
    if (!state.projectId) return;
    const id = $("caseEditId").value;
    const title = $("caseTitle").value.trim();
    const endpoint = $("caseEndpoint").value.trim();
    if (!title || !endpoint) return showToast("标题和接口路径不能为空");

    let payload_json, headers_json, auth_override_json, extract_rules_json, assertions_json;
    try {
      payload_json = parseJsonInput($("casePayloadJson").value, "Payload");
      headers_json = parseJsonInput($("caseHeadersJson").value, "Headers", "object");
      auth_override_json = parseJsonInput($("caseAuthOverrideJson").value, "Auth Override", "object");
      extract_rules_json = parseJsonInput($("caseExtractRulesJson").value, "Extract Rules", "array");
      assertions_json = parseJsonInput($("caseAssertionsJson").value, "Assertions", "array");
    } catch (e) {
      return showToast(e.message);
    }

    const body = {
      project_id: state.projectId,
      title,
      module: $("caseModule").value.trim() || "通用模块",
      category: $("caseCategory").value,
      priority: $("casePriority").value,
      method: $("caseMethod").value,
      endpoint,
      expected_status: Number($("caseExpectedStatus").value || 200),
      expected_contains: $("caseExpectedContains").value.trim(),
      sort_order: Number($("caseSortOrder").value || 0),
      timeout_ms: Number($("caseTimeoutMs").value || 10000),
      payload_json,
      headers_json,
      auth_override_json,
      extract_rules_json,
      assertions_json,
    };

    try {
      if (id) {
        await api(`/api/cases/${id}`, { method: "PUT", body: JSON.stringify(body) });
        showToast("用例已更新");
      } else {
        await api("/api/cases", { method: "POST", body: JSON.stringify(body) });
        showToast("用例已创建");
      }
      closeModal("caseModal");
      await loadCases();
    } catch (e) {
      showToast(e.message);
    }
  }

  /* ---------------- 视图 4：执行中心、调度与 CI/CD ---------------- */
  async function loadRunnerView() {
    if (!state.projectId) return;
    try {
      const [casesRes, runsRes, schedRes, whRes] = await Promise.all([
        api(`/api/cases?project_id=${state.projectId}`),
        api(`/api/runs?project_id=${state.projectId}&limit=30`),
        api(`/api/schedules?project_id=${state.projectId}`),
        api(`/api/webhooks?project_id=${state.projectId}`),
      ]);
      state.cases = casesRes.cases || [];
      syncDynamicModuleFilters(state.cases);
      renderCasePicker();

      state.runs = runsRes.runs || [];
      renderRunHistoryTable();
      syncReportRunSelect();

      state.schedules = schedRes.schedules || [];
      renderSchedulesTable();

      state.webhooks = whRes.webhooks || [];
      renderWebhooksTable();

      const activePrj = state.projects.find((p) => Number(p.id) === Number(state.projectId));
      const pCode = activePrj ? activePrj.project_code : "PRJ-001";
      const envObj = state.environments.find((e) => Number(e.id) === Number(state.envId));
      const envName = envObj ? envObj.name : "默认环境";
      $("cliSnippetBox").textContent =
        `# 1. 运行自动化测试并导出报告（存在失败返回退出码 1）\n` +
        `python cli.py run --project ${pCode} --env "${envName}" --concurrency 2 --format html --output report.html --fail-on-error\n\n` +
        `# 2. 导入 OpenAPI / Postman 文档\n` +
        `python cli.py import-spec --project ${pCode} --file openapi.yaml\n\n` +
        `# 3. 导出指定批次多格式报告 (html|json|md|xlsx)\n` +
        `python cli.py export-report --run-id <RUN_ID> --format xlsx --output report.xlsx`;
    } catch (e) {
      showToast("加载执行中心失败：" + e.message);
    }
  }

  function renderCasePicker() {
    const box = $("runnerCasePicker");
    if (!state.cases.length) {
      box.innerHTML = '<span class="muted-text">当前项目暂无用例</span>';
      return;
    }
    box.innerHTML = state.cases
      .map(
        (c) => `
      <label class="check-chip">
        <input type="checkbox" class="runner-case-cb" value="${c.id}" ${state.selectedCaseIds.has(c.id) ? "checked" : ""} />
        ${esc(c.case_code)} ${esc(c.title)}
      </label>`
      )
      .join("");
    $("btnToggleCasePicker").textContent = state.selectedCaseIds.size
      ? `已选 ${state.selectedCaseIds.size} 条用例`
      : "指定用例 (全部)";
  }

  function stopAsyncPolling() {
    if (state.pollTimer) {
      clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
  }

  async function handleRunTests() {
    if (!state.projectId) return showToast("请先选择或创建项目");
    stopAsyncPolling();

    const env_id = $("runnerEnvSelect").value ? Number($("runnerEnvSelect").value) : state.envId;
    const module = $("runnerModuleSelect").value || "全部模块";
    const concurrency = Math.max(1, Math.min(10, Number($("runnerConcurrency").value || 1)));
    const asyncMode = $("runnerAsyncToggle").checked;
    const case_ids = state.selectedCaseIds.size ? Array.from(state.selectedCaseIds) : undefined;

    $("resultInspector").classList.add("hidden");
    $("runResultsBody").innerHTML = '<tr><td colspan="7" class="empty-cell">正在准备发起测试请求...</td></tr>';

    try {
      const payload = { project_id: state.projectId, env_id, module, concurrency, async: asyncMode };
      if (case_ids) payload.case_ids = case_ids;

      const data = await api("/api/runner/execute", {
        method: "POST",
        body: JSON.stringify(payload),
      });

      if (asyncMode && data.run_id) {
        $("asyncProgressWrap").classList.remove("hidden");
        $("asyncProgressLabel").textContent = `批次 ${data.run?.run_code || data.run_id} 正在后台执行...`;
        $("asyncProgressCount").textContent = `0 / ${data.run?.progress_total || "?"}`;
        $("asyncProgressFill").style.width = "5%";
        await pollRunProgress(data.run_id);
      } else {
        $("asyncProgressWrap").classList.add("hidden");
        state.latestRun = data.run;
        state.latestResults = data.results || [];
        renderRunResults(data.run, state.latestResults);
        await loadRunnerRunsOnly();
        showToast(`执行完成：通过 ${data.run.passed}/${data.run.total}（${data.run.pass_rate}%）`);
      }
    } catch (e) {
      $("asyncProgressWrap").classList.add("hidden");
      $("runResultsBody").innerHTML = `<tr><td colspan="7" class="empty-cell">${esc(e.message)}</td></tr>`;
      showToast(e.message);
    }
  }

  async function pollRunProgress(runId) {
    try {
      const st = await api(`/api/runs/${runId}/status`);
      const total = Math.max(1, Number(st.progress_total || 1));
      const done = Number(st.progress_done || 0);
      const pct = Math.min(100, Math.round((done / total) * 100));
      $("asyncProgressCount").textContent = `${done} / ${st.progress_total || 0} (${pct}%)`;
      $("asyncProgressFill").style.width = `${Math.max(8, pct)}%`;

      if (st.status === "completed" || st.status === "failed") {
        stopAsyncPolling();
        $("asyncProgressWrap").classList.add("hidden");
        const detail = await api(`/api/runs/${runId}`);
        state.latestRun = detail.run;
        state.latestResults = detail.results || [];
        renderRunResults(detail.run, state.latestResults);
        await loadRunnerRunsOnly();
        if (st.status === "failed") {
          showToast(`执行异常结束：${st.error_message || "请检查运行日志"}`);
        } else {
          showToast(`异步执行完成：通过 ${detail.run.passed}/${detail.run.total}（${detail.run.pass_rate}%）`);
        }
        return;
      }
      state.pollTimer = setTimeout(() => pollRunProgress(runId), 450);
    } catch (e) {
      stopAsyncPolling();
      $("asyncProgressWrap").classList.add("hidden");
      showToast("进度轮询中断：" + e.message);
    }
  }

  async function loadRunnerRunsOnly() {
    if (!state.projectId) return;
    const runsRes = await api(`/api/runs?project_id=${state.projectId}&limit=30`);
    state.runs = runsRes.runs || [];
    renderRunHistoryTable();
    syncReportRunSelect();
  }

  function renderRunResults(run, results) {
    const bar = $("runSummaryBar");
    bar.classList.remove("hidden");
    const rateCol = run.pass_rate >= 95 ? "#059669" : "#E11D48";
    bar.innerHTML = `
      <span>批次：<strong>${esc(run.run_code)}</strong></span>
      <span>环境：<strong>${esc(run.env_name || "默认环境")}</strong></span>
      <span class="badge ${run.sut_version === "v1.0" ? "badge-v1" : "badge-v2"}">${esc(run.sut_version)}</span>
      <span>总计 <strong>${run.total}</strong> · 通过 <strong style="color:#059669;">${run.passed}</strong> · 失败 <strong style="color:#E11D48;">${run.failed}</strong></span>
      <span>通过率：<strong style="color:${rateCol};font-size:15px;">${run.pass_rate}%</strong></span>
      <span>耗时：<strong>${run.duration_ms} ms</strong></span>
      ${run.error_message ? `<span class="badge badge-warn">${esc(run.error_message)}</span>` : ""}
      <div style="margin-left:auto;display:flex;gap:6px;flex-wrap:wrap;">
        <button class="btn-teal btn-sm" data-open-report="${run.id}" type="button">HTML 报告</button>
        <button class="btn-ghost btn-sm" data-dl-report="json:${run.id}" type="button">JSON</button>
        <button class="btn-ghost btn-sm" data-dl-report="md:${run.id}" type="button">MD</button>
        <button class="btn-ghost btn-sm" data-dl-report="xlsx:${run.id}" type="button">XLSX</button>
      </div>
    `;

    $("btnDiagnoseAllFailed").classList.toggle("hidden", !(run.failed > 0 && canWriteProject()));

    const body = $("runResultsBody");
    if (!results.length) {
      body.innerHTML = '<tr><td colspan="7" class="empty-cell">该批次暂无明细结果（可能为预置基线记录）</td></tr>';
      return;
    }
    const writable = canWriteProject();
    body.innerHTML = results.map((r, idx) => {
      const ok = r.passed === 1;
      return `
        <tr>
          <td><strong>${esc(r.case_code)}</strong></td>
          <td>
            <div style="font-weight:600;">${esc(r.case_title)}</div>
            <div class="muted-text">${esc(r.category)} · ${esc(r.priority)}</div>
          </td>
          <td><code>${esc(r.method)} ${esc(r.endpoint)}</code></td>
          <td>${r.expected_status} / <strong style="color:${ok ? "#059669" : "#E11D48"}">${r.actual_status}</strong></td>
          <td>${r.latency_ms} ms</td>
          <td><span class="badge ${ok ? "badge-pass" : "badge-fail"}">${ok ? "通过 PASS" : "失败 FAIL"}</span></td>
          <td>
            <button class="btn-ghost btn-sm" data-inspect="${idx}" type="button">详情</button>
            ${!ok && writable ? `<button class="btn-rose btn-sm" data-diag-result="${r.id}" type="button">AI 诊断</button>` : ""}
          </td>
        </tr>
      `;
    }).join("");
  }

  function inspectResult(idx) {
    const r = state.latestResults[idx];
    if (!r) return;
    $("resultInspector").classList.remove("hidden");
    $("inspectorTitle").textContent = `${r.case_code} · ${r.case_title}`;
    $("inspectorReqHeaders").textContent = formatJson(r.request_headers_json || "{}");
    $("inspectorReq").textContent = formatJson(r.request_json);
    $("inspectorRespHeaders").textContent = formatJson(r.response_headers_json || "{}");
    $("inspectorResp").textContent = formatJson(r.response_json);
    $("inspectorExtracted").textContent = formatJson(r.extracted_vars_json || "{}");
    $("inspectorErrorLog").textContent = r.error_log || "(无异常日志)";

    let details = [];
    try {
      details = JSON.parse(r.assertion_details_json || "[]");
    } catch {}
    $("inspectorAssertions").innerHTML = details.length
      ? details
          .map(
            (a) => `
          <div class="assertion-item">
            <span class="badge ${a.passed ? "badge-pass" : "badge-fail"}">${a.passed ? "PASS" : "FAIL"}</span>
            <strong>[${esc(a.type)}]</strong>
            <span>${esc(a.message || "")}</span>
          </div>`
          )
          .join("")
      : '<div class="muted-text">无逐条断言明细</div>';

    const ok = r.passed === 1;
    const box = $("inspectorAssert");
    box.className = `assert-box ${ok ? "ok" : "err"}`;
    box.textContent = ok
      ? `断言全部通过：预期 HTTP ${r.expected_status}，实际 HTTP ${r.actual_status}（耗时 ${r.latency_ms} ms）`
      : `失败原因：${r.failure_reason}`;
  }

  function renderRunHistoryTable() {
    const body = $("runHistoryBody");
    if (!state.runs.length) {
      body.innerHTML = '<tr><td colspan="8" class="empty-cell">暂无执行历史</td></tr>';
      return;
    }
    body.innerHTML = state.runs.map((r) => `
      <tr>
        <td><strong>${esc(r.run_code)}</strong></td>
        <td>${esc(r.env_name || "-")} <span class="badge ${r.sut_version === "v1.0" ? "badge-v1" : "badge-v2"}">${esc(r.sut_version)}</span></td>
        <td><span class="badge ${r.status === "failed" ? "badge-fail" : r.status === "completed" ? "badge-pass" : "badge-warn"}">${esc(r.status || "completed")}</span></td>
        <td class="muted-text">${esc(r.trigger_type || "manual")} (${esc(r.triggered_by || "-")})</td>
        <td>${r.passed} / ${r.total}</td>
        <td><strong>${r.pass_rate}%</strong></td>
        <td class="muted-text">${esc(r.created_at)}</td>
        <td>
          <div style="display:flex;gap:5px;flex-wrap:wrap;">
            <button class="btn-ghost btn-sm" data-load-run="${r.id}" type="button">明细</button>
            <button class="btn-ghost btn-sm" data-dl-report="json:${r.id}" type="button">JSON</button>
            <button class="btn-ghost btn-sm" data-dl-report="md:${r.id}" type="button">MD</button>
            <button class="btn-ghost btn-sm" data-dl-report="xlsx:${r.id}" type="button">XLSX</button>
          </div>
        </td>
      </tr>
    `).join("");
  }

  async function loadRunDetailById(runId) {
    try {
      const data = await api(`/api/runs/${runId}`);
      state.latestRun = data.run;
      state.latestResults = data.results || [];
      $("resultInspector").classList.add("hidden");
      renderRunResults(data.run, state.latestResults);
    } catch (e) {
      showToast(e.message);
    }
  }

  function syncReportRunSelect() {
    const sel = $("reportRunSelect");
    const diagSel = $("diagRunSelect");
    const opts = state.runs.length
      ? state.runs.map((r) => `<option value="${r.id}">${esc(r.run_code)} · ${esc(r.env_name || "-")} · 通过率 ${r.pass_rate}% (${esc(r.created_at)})</option>`).join("")
      : '<option value="">暂无执行记录</option>';
    if (sel) sel.innerHTML = opts;
    if (diagSel) {
      diagSel.innerHTML =
        '<option value="">自动选择最近存在失败的批次</option>' +
        state.runs
          .filter((r) => r.failed > 0)
          .map((r) => `<option value="${r.id}">${esc(r.run_code)} · 失败 ${r.failed} 条 (${esc(r.created_at)})</option>`)
          .join("");
    }
    if (state.runs.length) previewReport(state.runs[0].id);
    else $("reportPreviewFrame").srcdoc = "<p style='font-family:sans-serif;padding:24px;color:#64748B;'>暂无执行记录可预览</p>";
  }

  async function previewReport(runId) {
    if (!runId) return;
    try {
      const headers = state.token ? { Authorization: `Bearer ${state.token}` } : {};
      const res = await fetch(`/api/export/report/${runId}.html`, { headers });
      if (!res.ok) return;
      const html = await res.text();
      $("reportPreviewFrame").srcdoc = html;
    } catch {}
  }

  /* ---------------- 定时调度 & Webhook ---------------- */
  function renderSchedulesTable() {
    const body = $("schedulesTableBody");
    const writable = canWriteProject();
    if (!state.schedules.length) {
      body.innerHTML = '<tr><td colspan="6" class="empty-cell">暂无定时调度任务</td></tr>';
      return;
    }
    body.innerHTML = state.schedules.map((s) => {
      const rule = s.schedule_type === "cron" ? `Cron: ${s.cron_expr}` : `每 ${s.interval_seconds} 秒`;
      return `
        <tr>
          <td><strong>${esc(s.name)}</strong></td>
          <td>${esc(s.module)} · 并发 ${s.concurrency}</td>
          <td><code>${esc(rule)}</code></td>
          <td><span class="badge ${s.is_enabled ? "badge-pass" : "badge-cat"}">${s.is_enabled ? "启用" : "停用"}</span></td>
          <td class="muted-text">上次：${esc(s.last_run_at || "-")}<br/>下次：${esc(s.next_run_at || "-")}</td>
          <td>
            <div style="display:flex;gap:6px;flex-wrap:wrap;">
              ${writable ? `<button class="btn-teal btn-sm" data-trig-sched="${s.id}" type="button">立即触发</button>` : ""}
              ${writable ? `<button class="btn-ghost btn-sm" data-edit-sched="${s.id}" type="button">编辑</button>` : ""}
              ${writable ? `<button class="btn-rose btn-sm" data-del-sched="${s.id}" type="button">删除</button>` : ""}
            </div>
          </td>
        </tr>
      `;
    }).join("");
  }

  function openScheduleModal(sched = null) {
    $("schedEditId").value = sched ? String(sched.id) : "";
    $("scheduleModalTitle").textContent = sched ? `编辑定时任务：${sched.name}` : "新建定时巡检任务";
    $("schedName").value = sched ? sched.name : "";
    if (sched && sched.env_id) $("schedEnvId").value = String(sched.env_id);
    $("schedModule").value = sched ? sched.module || "全部模块" : "全部模块";
    $("schedType").value = sched ? sched.schedule_type || "interval" : "interval";
    $("schedInterval").value = sched ? sched.interval_seconds || 3600 : 3600;
    $("schedCron").value = sched ? sched.cron_expr || "" : "*/30 * * * *";
    $("schedConcurrency").value = sched ? sched.concurrency || 1 : 1;
    $("schedEnabled").checked = sched ? Boolean(sched.is_enabled) : true;
    toggleScheduleTypeInputs();
    openModal("scheduleModal");
  }

  function toggleScheduleTypeInputs() {
    const isCron = $("schedType").value === "cron";
    $("schedIntervalRow").classList.toggle("hidden", isCron);
    $("schedCronRow").classList.toggle("hidden", !isCron);
  }

  async function saveScheduleModal() {
    if (!state.projectId) return;
    const id = $("schedEditId").value;
    const body = {
      project_id: state.projectId,
      env_id: $("schedEnvId").value ? Number($("schedEnvId").value) : null,
      name: $("schedName").value.trim() || "定时巡检任务",
      module: $("schedModule").value || "全部模块",
      schedule_type: $("schedType").value,
      interval_seconds: Number($("schedInterval").value || 3600),
      cron_expr: $("schedCron").value.trim(),
      concurrency: Math.max(1, Math.min(10, Number($("schedConcurrency").value || 1))),
      is_enabled: $("schedEnabled").checked ? 1 : 0,
    };
    try {
      if (id) {
        await api(`/api/schedules/${id}`, { method: "PUT", body: JSON.stringify(body) });
        showToast("定时任务已更新");
      } else {
        await api("/api/schedules", { method: "POST", body: JSON.stringify(body) });
        showToast("定时任务已创建");
      }
      closeModal("scheduleModal");
      const res = await api(`/api/schedules?project_id=${state.projectId}`);
      state.schedules = res.schedules || [];
      renderSchedulesTable();
    } catch (e) {
      showToast(e.message);
    }
  }

  function renderWebhooksTable() {
    const body = $("webhooksTableBody");
    const writable = canWriteProject();
    if (!state.webhooks.length) {
      body.innerHTML = '<tr><td colspan="5" class="empty-cell">暂无 Webhook 令牌</td></tr>';
      return;
    }
    body.innerHTML = state.webhooks.map((w) => `
      <tr>
        <td><strong>${esc(w.name)}</strong></td>
        <td><code>${esc(w.token_prefix)}...</code></td>
        <td>${esc(w.module)} · 并发 ${w.concurrency}</td>
        <td class="muted-text">${esc(w.last_triggered_at || "从未触发")}</td>
        <td>
          ${writable ? `<button class="btn-rose btn-sm" data-del-wh="${w.id}" type="button">吊销</button>` : "-"}
        </td>
      </tr>
    `).join("");
  }

  async function handleCreateWebhook() {
    if (!state.projectId) return;
    const body = {
      project_id: state.projectId,
      name: $("whName").value.trim() || "CI/CD Webhook",
      env_id: $("whEnvSelect").value ? Number($("whEnvSelect").value) : null,
      module: $("whModuleSelect").value || "全部模块",
      concurrency: Math.max(1, Math.min(10, Number($("whConcurrency").value || 1))),
    };
    try {
      const res = await api("/api/webhooks", { method: "POST", body: JSON.stringify(body) });
      const rawToken = res.token;
      const origin = window.location.origin;
      $("whOnceTokenText").value = rawToken;
      $("whOnceCurlText").textContent =
        `curl -X POST "${origin}/api/webhooks/trigger/${rawToken}" \\\n` +
        `  -H "Content-Type: application/json" \\\n` +
        `  -d '{"module": "${body.module}", "concurrency": ${body.concurrency}}'`;
      openModal("webhookTokenModal");
      $("whName").value = "";
      const listRes = await api(`/api/webhooks?project_id=${state.projectId}`);
      state.webhooks = listRes.webhooks || [];
      renderWebhooksTable();
    } catch (e) {
      showToast(e.message);
    }
  }

  /* ---------------- 视图 5：AI 缺陷诊断台 ---------------- */
  async function loadDefectsView() {
    if (!state.projectId) return;
    try {
      const status = $("defectsFilterStatus").value;
      const [defRes, runsRes] = await Promise.all([
        api(`/api/defects?project_id=${state.projectId}${status ? `&status=${encodeURIComponent(status)}` : ""}`),
        api(`/api/runs?project_id=${state.projectId}&limit=20`),
      ]);
      state.defects = defRes.defects || [];
      state.runs = runsRes.runs || [];
      syncReportRunSelect();

      const openCnt = state.defects.filter((d) => d.status === "open").length;
      $("navDefectBadge").textContent = openCnt;

      const list = $("defectsList");
      if (!state.defects.length) {
        list.innerHTML = '<div class="empty-cell">暂无缺陷记录。若执行中有失败用例，可选择批次并点击「AI 执行根因诊断」。</div>';
        return;
      }

      const writable = canWriteProject();
      list.innerHTML = state.defects.map((d) => {
        const rawSev = String(d.severity || "P1").toLowerCase();
        const safeSev = ["p0", "p1", "p2"].includes(rawSev) ? rawSev : "p1";
        const sevCls = `badge-${safeSev}`;
        const verified = d.status === "verified";
        const diffHtml = (d.fix_code_diff || "").split("\n").map((line) => {
          const cls = line.startsWith("+") ? "diff-add" : line.startsWith("-") ? "diff-del" : "diff-ctx";
          return `<span class="${cls}">${esc(line)}</span>`;
        }).join("");

        return `
          <article class="defect-card">
            <div class="defect-top">
              <span class="badge ${esc(sevCls)}">${esc(d.severity)}</span>
              <span class="badge ${verified ? "badge-pass" : "badge-fail"}">${verified ? "已验证 (verified)" : "待修复 (open)"}</span>
              <span class="defect-title">${esc(d.bug_code)} · ${esc(d.title)}</span>
              <span class="pill-indigo">${esc(d.bug_type)}</span>
              <span class="defect-meta">关联用例：${esc(d.case_code)} ｜ ${esc(d.created_at)}</span>
              ${writable
                ? `<button class="btn-ghost btn-sm" data-toggle-defect="${d.id}:${verified ? "open" : "verified"}" type="button">
                    ${verified ? "重开为 open" : "标记为已验证"}
                  </button>`
                : ""}
            </div>
            <div class="defect-grid">
              <div class="defect-sec">
                <h4>复现步骤与错误上下文</h4>
                <p>${esc(d.repro_steps)}${d.error_context ? `\n\n[上下文日志]\n${esc(d.error_context)}` : ""}</p>
              </div>
              <div class="defect-sec">
                <h4>AI 根因剖析与修复建议</h4>
                <p><strong>根因：</strong>${esc(d.root_cause)}\n<strong>建议：</strong>${esc(d.fix_suggestion)}</p>
              </div>
            </div>
            <div class="code-label">AI 建议修复代码 Diff</div>
            <pre class="diff-block">${diffHtml}</pre>
          </article>
        `;
      }).join("");
    } catch (e) {
      showToast("加载缺陷台失败：" + e.message);
    }
  }

  async function triggerDiagnose(extra = {}) {
    if (!state.projectId) return showToast("请先选择项目");
    const payload = {
      project_id: state.projectId,
      error_context: $("diagErrorContext")?.value.trim() || undefined,
      model_id: $("diagModelSelect")?.value ? Number($("diagModelSelect").value) : undefined,
      ...extra,
    };
    if (!payload.run_id && !payload.result_id && $("diagRunSelect")?.value) {
      payload.run_id = Number($("diagRunSelect").value);
    }
    try {
      showToast("AI 正在分析失败详情与错误上下文...");
      const data = await api("/api/ai/diagnose", { method: "POST", body: JSON.stringify(payload) });
      showToast(`已生成 ${data.diagnosed_count} 条根因诊断单`);
      switchView("defects");
    } catch (e) {
      showToast(e.message);
    }
  }

  /* ---------------- 视图 6：多模型、权限、审计与备份 ---------------- */
  async function loadSettingsView() {
    try {
      const qs = state.projectId ? `?project_id=${state.projectId}` : "";
      const [modelsRes, setRes] = await Promise.all([api(`/api/models${qs}`), api("/api/settings")]);
      state.models = modelsRes.models || [];
      syncSettingsUI(setRes.settings);
      renderModelsTable();

      if (isSystemAdmin()) {
        await Promise.all([loadUsersTable(), loadAuditLogs()]);
      }
    } catch (e) {
      showToast("加载设置中心失败：" + e.message);
    }
  }

  function renderModelsTable() {
    const body = $("modelsTableBody");
    if (!state.models.length) {
      body.innerHTML = '<tr><td colspan="5" class="empty-cell">暂无自定义模型，当前使用系统兜底配置或本地引擎</td></tr>';
      return;
    }
    body.innerHTML = state.models.map((m) => {
      const isGlobal = m.project_id === null || m.project_id === undefined;
      const canManage = isGlobal ? isSystemAdmin() : canWriteProject();
      return `
        <tr>
          <td>
            <strong>${esc(m.name)}</strong>
            <span class="badge ${isGlobal ? "badge-p2" : "badge-cat"}" style="margin-left:6px;">${isGlobal ? "全局模型" : "项目模型"}</span>
          </td>
          <td><code>${esc(m.model_name)}</code><div class="muted-text">${esc(m.base_url)}</div></td>
          <td>${m.has_api_key ? `<code>${esc(m.api_key_masked || "****")}</code>` : '<span class="muted-text">未配置密钥</span>'}</td>
          <td>
            ${m.is_default ? '<span class="badge badge-pass">默认</span>' : ""}
            <span class="badge ${m.is_enabled ? "badge-pass" : "badge-cat"}">${m.is_enabled ? "启用" : "禁用"}</span>
          </td>
          <td>
            <div style="display:flex;gap:6px;flex-wrap:wrap;">
              ${canManage ? `<button class="btn-secondary btn-sm" data-test-model="${m.id}" type="button">测连通</button>` : ""}
              ${canManage ? `<button class="btn-ghost btn-sm" data-edit-model="${m.id}" type="button">编辑</button>` : ""}
              ${canManage ? `<button class="btn-rose btn-sm" data-del-model="${m.id}" type="button">删除</button>` : ""}
            </div>
          </td>
        </tr>
      `;
    }).join("");
  }

  function openModelModal(m = null) {
    $("modelEditId").value = m ? String(m.id) : "";
    $("modelModalTitle").textContent = m ? `编辑模型：${m.name}` : "新增 AI 模型配置";
    $("modelNameInput").value = m ? m.name : "";
    $("modelScope").value = m ? (m.project_id === null ? "global" : "project") : isSystemAdmin() && !state.projectId ? "global" : "project";
    $("modelScope").disabled = !isSystemAdmin();
    $("modelBaseUrl").value = m ? m.base_url : "https://api.deepseek.com/v1";
    $("modelModelName").value = m ? m.model_name : "deepseek-chat";
    $("modelProvider").value = m ? m.provider || "openai_compatible" : "openai_compatible";
    $("modelApiKey").value = "";
    $("modelApiKey").placeholder = m && m.has_api_key ? `已加密保存 (${m.api_key_masked || "****"})，留空不覆盖` : "sk-...";
    $("modelIsDefault").checked = m ? Boolean(m.is_default) : false;
    $("modelIsEnabled").checked = m ? Boolean(m.is_enabled) : true;
    $("modelClearKey").checked = false;
    $("modelClearKeyWrap").classList.toggle("hidden", !m);
    openModal("modelModal");
  }

  async function saveModelModal() {
    const id = $("modelEditId").value;
    const scope = $("modelScope").value;
    const base_url = $("modelBaseUrl").value.trim();
    const model_name = $("modelModelName").value.trim();
    if (!base_url || !model_name) return showToast("请填写 Base URL 和 Model ID");

    const body = {
      name: $("modelNameInput").value.trim() || model_name,
      project_id: scope === "global" ? null : state.projectId,
      provider: $("modelProvider").value,
      base_url,
      model_name,
      is_default: $("modelIsDefault").checked ? 1 : 0,
      is_enabled: $("modelIsEnabled").checked ? 1 : 0,
      clear_api_key: $("modelClearKey").checked,
    };
    const rawKey = $("modelApiKey").value.trim();
    if (rawKey && !rawKey.includes("****")) body.api_key = rawKey;

    try {
      if (id) {
        await api(`/api/models/${id}`, { method: "PUT", body: JSON.stringify(body) });
        showToast("模型配置已更新");
      } else {
        await api("/api/models", { method: "POST", body: JSON.stringify(body) });
        showToast("模型配置已创建");
      }
      closeModal("modelModal");
      await loadProjectContext();
      await loadSettingsView();
    } catch (e) {
      showToast(e.message);
    }
  }

  async function loadUsersTable() {
    try {
      const res = await api("/api/users");
      state.users = res.users || [];
      $("usersTableBody").innerHTML = state.users.map((u) => `
        <tr>
          <td>#${u.id} · <strong>${esc(u.username)}</strong></td>
          <td>${esc(u.display_name || "-")}</td>
          <td><span class="role-tag role-${esc(u.role)}">${esc(u.role)}</span></td>
          <td><span class="badge ${u.is_active ? "badge-pass" : "badge-fail"}">${u.is_active ? "活跃" : "禁用"}</span></td>
          <td class="muted-text">${esc(u.last_login_at || "从未登录")}</td>
          <td>
            <div style="display:flex;gap:6px;">
              <button class="btn-ghost btn-sm" data-edit-user="${u.id}" type="button">编辑</button>
              <button class="btn-rose btn-sm" data-del-user="${u.id}" type="button">删除</button>
            </div>
          </td>
        </tr>
      `).join("");
    } catch (e) {
      $("usersTableBody").innerHTML = `<tr><td colspan="6" class="empty-cell">${esc(e.message)}</td></tr>`;
    }
  }

  function openUserModal(u = null) {
    $("userEditId").value = u ? String(u.id) : "";
    $("userModalTitle").textContent = u ? `编辑用户：${u.username}` : "新建系统用户";
    $("userUsername").value = u ? u.username : "";
    $("userUsername").disabled = Boolean(u);
    $("userDisplayName").value = u ? u.display_name || "" : "";
    $("userPassword").value = "";
    $("userRole").value = u ? u.role : "member";
    $("userActive").checked = u ? Boolean(u.is_active) : true;
    openModal("userModal");
  }

  async function saveUserModal() {
    const id = $("userEditId").value;
    const body = {
      display_name: $("userDisplayName").value.trim(),
      role: $("userRole").value,
      is_active: $("userActive").checked ? 1 : 0,
    };
    const pwd = $("userPassword").value;
    if (pwd) body.password = pwd;

    try {
      if (id) {
        await api(`/api/users/${id}`, { method: "PUT", body: JSON.stringify(body) });
        showToast("用户信息已更新");
      } else {
        body.username = $("userUsername").value.trim();
        await api("/api/users", { method: "POST", body: JSON.stringify(body) });
        showToast("用户已创建");
      }
      closeModal("userModal");
      await loadUsersTable();
    } catch (e) {
      showToast(e.message);
    }
  }

  async function loadAuditLogs() {
    try {
      const action = $("auditFilterAction").value.trim();
      const username = $("auditFilterUsername").value.trim();
      const qs = new URLSearchParams({ page: String(state.auditPage), page_size: "20" });
      if (action) qs.set("action", action);
      if (username) qs.set("username", username);
      const data = await api(`/api/audit-logs?${qs.toString()}`);
      state.auditTotal = data.total || 0;
      const totalPages = Math.max(1, Math.ceil(state.auditTotal / 20));
      $("auditPageInfo").textContent = `第 ${state.auditPage} / ${totalPages} 页（共 ${state.auditTotal} 条）`;
      $("btnAuditPrev").disabled = state.auditPage <= 1;
      $("btnAuditNext").disabled = state.auditPage >= totalPages;

      const logs = data.logs || [];
      $("auditLogsBody").innerHTML = logs.length
        ? logs
            .map(
              (l) => `
          <tr>
            <td class="muted-text">${esc(l.created_at)}</td>
            <td><strong>${esc(l.username)}</strong> <span class="muted-text">${esc(l.role || "")}</span></td>
            <td><code>${esc(l.action)}</code></td>
            <td>${esc(l.resource_type || "-")} ${esc(l.resource_id || "")}</td>
            <td><span class="badge ${l.status_code >= 400 ? "badge-fail" : "badge-pass"}">${l.status_code}</span></td>
            <td><code style="font-size:11px;">${esc((l.detail_json || "{}").slice(0, 120))}</code></td>
          </tr>`
            )
            .join("")
        : '<tr><td colspan="6" class="empty-cell">暂无匹配的审计日志</td></tr>';
    } catch (e) {
      $("auditLogsBody").innerHTML = `<tr><td colspan="6" class="empty-cell">${esc(e.message)}</td></tr>`;
    }
  }

  async function handleBackupImport() {
    const raw = $("backupJsonInput").value.trim();
    if (!raw) return showToast("请先选择或粘贴备份 JSON 内容");
    if (!window.confirm("恢复备份将覆盖当前数据库内容（原子事务，失败自动回滚），确认继续吗？")) return;
    let payload;
    try {
      payload = JSON.parse(raw);
    } catch (e) {
      $("backupMsg").style.color = "#E11D48";
      $("backupMsg").textContent = `JSON 格式错误：${e.message}`;
      return;
    }
    try {
      const res = await api("/api/backup/import", { method: "POST", body: JSON.stringify(payload) });
      $("backupMsg").style.color = "#059669";
      $("backupMsg").textContent = `备份恢复成功！已恢复表记录：${JSON.stringify(res.restored_counts || res)}`;
      showToast("数据备份恢复成功，即将刷新工作台");
      await bootstrapWorkspace();
    } catch (e) {
      $("backupMsg").style.color = "#E11D48";
      $("backupMsg").textContent = e.message;
    }
  }

  /* ---------------- 汇报演示快捷与系统设置 ---------------- */
  async function setSutVersion(ver) {
    try {
      const data = await api("/api/settings", { method: "POST", body: JSON.stringify({ sut_version: ver }) });
      syncSettingsUI(data.settings);
      showToast(ver === "v1.0" ? "已切回靶场 v1.0（缺陷版）" : "已切换至靶场 v1.1（修复版）");
    } catch (e) {
      showToast(e.message);
    }
  }

  async function handleSaveSettings() {
    const payload = {
      sut_version: $("cfgSutVersion").value,
      ai_mode: $("cfgAiMode").value,
      llm_base_url: $("cfgBaseUrl").value.trim(),
      llm_model: $("cfgModel").value.trim(),
      clear_api_key: $("cfgClearApiKey").checked,
    };
    const keyVal = $("cfgApiKey").value.trim();
    if (keyVal && !keyVal.includes("****")) payload.llm_api_key = keyVal;

    try {
      const data = await api("/api/settings", { method: "POST", body: JSON.stringify(payload) });
      syncSettingsUI(data.settings);
      $("settingsMsg").style.color = "#059669";
      $("settingsMsg").textContent = "系统全局配置已保存。";
      showToast("系统配置已保存");
    } catch (e) {
      $("settingsMsg").style.color = "#E11D48";
      $("settingsMsg").textContent = e.message;
    }
  }

  async function handleTestLlm() {
    $("settingsMsg").style.color = "#4F46E5";
    $("settingsMsg").textContent = "正在探测连通性...";
    const body = {
      llm_base_url: $("cfgBaseUrl").value.trim(),
      llm_model: $("cfgModel").value.trim(),
    };
    const keyVal = $("cfgApiKey").value.trim();
    if (keyVal && !keyVal.includes("****")) body.llm_api_key = keyVal;

    try {
      const data = await api("/api/settings/test-llm", { method: "POST", body: JSON.stringify(body) });
      $("settingsMsg").style.color = data.ok ? "#059669" : "#E11D48";
      $("settingsMsg").textContent = `${data.message}${data.latency_ms ? `（耗时 ${data.latency_ms} ms）` : ""}`;
    } catch (e) {
      $("settingsMsg").style.color = "#E11D48";
      $("settingsMsg").textContent = e.message;
    }
  }

  async function handleInitDemoSuite() {
    if (!state.projectId) return showToast("请先选择或创建项目");
    try {
      const data = await api("/api/demo/init-suite", {
        method: "POST",
        body: JSON.stringify({ project_id: state.projectId }),
      });
      state.pendingGenerated = [];
      $("btnSaveGenerated").classList.add("hidden");
      showToast(data.message);
      if (state.view === "dashboard") await loadDashboard();
      if (state.view === "cases") await loadCases();
      if (state.view === "runner") await loadRunnerView();
    } catch (e) {
      showToast(e.message);
    }
  }

  /* ---------------- 事件绑定 ---------------- */
  function bindEvents() {
    // 模态框关闭
    document.querySelectorAll("[data-close-modal]").forEach((btn) => {
      btn.addEventListener("click", () => closeModal(btn.dataset.closeModal));
    });

    // 认证
    $("tabAuthLogin").addEventListener("click", () => setAuthTab("login"));
    $("tabAuthRegister").addEventListener("click", () => setAuthTab("register"));
    $("btnAuthSubmit").addEventListener("click", handleAuthSubmit);
    $("authPassword").addEventListener("keydown", (e) => {
      if (e.key === "Enter") handleAuthSubmit();
    });
    $("btnLogout").addEventListener("click", () => {
      clearSession();
      openAuthGate();
    });
    $("btnChangePwd").addEventListener("click", () => {
      $("cpOldPwd").value = "";
      $("cpNewPwd").value = "";
      $("cpMsg").textContent = "";
      openModal("changePwdModal");
    });
    $("btnSavePwd").addEventListener("click", async () => {
      try {
        const res = await api("/api/auth/change-password", {
          method: "POST",
          body: JSON.stringify({ old_password: $("cpOldPwd").value, new_password: $("cpNewPwd").value }),
        });
        closeModal("changePwdModal");
        showToast(res.message || "密码已修改");
      } catch (e) {
        $("cpMsg").style.color = "#E11D48";
        $("cpMsg").textContent = e.message;
      }
    });

    // 导航与顶部切换器
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });
    document.querySelectorAll("[data-goto]").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.goto));
    });

    $("topProjectSelect").addEventListener("change", async (e) => {
      const val = Number(e.target.value);
      if (!val) return;
      stopAsyncPolling();
      state.projectId = val;
      localStorage.setItem(PROJECT_KEY, String(val));
      state.selectedCaseIds.clear();
      state.latestRun = null;
      state.latestResults = [];
      $("runSummaryBar").classList.add("hidden");
      $("resultInspector").classList.add("hidden");
      $("runResultsBody").innerHTML = '<tr><td colspan="7" class="empty-cell">已切换项目，请选择环境后点击执行。</td></tr>';
      await loadProjectContext();
      switchView(state.view);
    });

    $("topEnvSelect").addEventListener("change", (e) => {
      const val = Number(e.target.value);
      if (!val) return;
      state.envId = val;
      localStorage.setItem(ENV_KEY, String(val));
      if ($("runnerEnvSelect")) $("runnerEnvSelect").value = String(val);
    });

    $("btnSutV1").addEventListener("click", () => setSutVersion("v1.0"));
    $("btnSutV2").addEventListener("click", () => setSutVersion("v1.1"));
    $("btnEngineBadge").addEventListener("click", () => switchView("settings"));

    // 项目与环境
    $("btnNewProject").addEventListener("click", () => openProjectModal(null));
    $("btnQuickCreateProject").addEventListener("click", () => openProjectModal(null));
    $("btnSaveProject").addEventListener("click", saveProjectModal);
    $("projectsTableBody").addEventListener("click", async (e) => {
      const selBtn = e.target.closest("[data-select-prj]");
      if (selBtn) {
        $("topProjectSelect").value = selBtn.dataset.selectPrj;
        $("topProjectSelect").dispatchEvent(new Event("change"));
        return;
      }
      const editBtn = e.target.closest("[data-edit-prj]");
      if (editBtn) {
        const p = state.projects.find((x) => String(x.id) === editBtn.dataset.editPrj);
        if (p) openProjectModal(p);
        return;
      }
      const delBtn = e.target.closest("[data-del-prj]");
      if (delBtn && window.confirm("确定删除该项目及全部关联数据吗？")) {
        try {
          await api(`/api/projects/${delBtn.dataset.delPrj}`, { method: "DELETE" });
          showToast("项目已删除");
          await loadProjectsView();
          await loadProjectContext();
        } catch (err) {
          showToast(err.message);
        }
      }
    });

    $("btnAddMember").addEventListener("click", async () => {
      if (!state.projectId) return;
      const uid = !$("memberUserSelect").classList.contains("hidden")
        ? Number($("memberUserSelect").value)
        : Number($("memberUserIdInput").value);
      if (!uid) return showToast("请选择或输入有效用户 ID");
      try {
        await api(`/api/projects/${state.projectId}/members`, {
          method: "POST",
          body: JSON.stringify({ user_id: uid, role: $("memberRoleSelect").value }),
        });
        showToast("成员权限已更新");
        await loadProjectMembers();
      } catch (e) {
        showToast(e.message);
      }
    });

    $("projectMembersBody").addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-del-member]");
      if (!btn || !state.projectId) return;
      try {
        await api(`/api/projects/${state.projectId}/members/${btn.dataset.delMember}`, { method: "DELETE" });
        showToast("成员已移除");
        await loadProjectMembers();
      } catch (err) {
        showToast(err.message);
      }
    });

    $("btnNewEnv").addEventListener("click", () => openEnvModal(null));
    $("envAuthType").addEventListener("change", () => renderEnvAuthFields($("envAuthType").value, {}));
    $("btnSaveEnv").addEventListener("click", saveEnvModal);
    $("envsTableBody").addEventListener("click", async (e) => {
      const editBtn = e.target.closest("[data-edit-env]");
      if (editBtn) {
        const env = state.environments.find((x) => String(x.id) === editBtn.dataset.editEnv);
        if (env) openEnvModal(env);
        return;
      }
      const delBtn = e.target.closest("[data-del-env]");
      if (delBtn && window.confirm("确定删除该测试环境吗？")) {
        try {
          await api(`/api/environments/${delBtn.dataset.delEnv}`, { method: "DELETE" });
          showToast("环境已删除");
          await loadProjectsView();
        } catch (err) {
          showToast(err.message);
        }
      }
    });

    // 用例工坊与导入
    $("tabCaseImport").addEventListener("click", () => {
      $("tabCaseImport").classList.add("active");
      $("tabCaseAiGen").classList.remove("active");
      $("panelCaseImport").classList.add("active");
      $("panelCaseAiGen").classList.remove("active");
    });
    $("tabCaseAiGen").addEventListener("click", () => {
      $("tabCaseAiGen").classList.add("active");
      $("tabCaseImport").classList.remove("active");
      $("panelCaseAiGen").classList.add("active");
      $("panelCaseImport").classList.remove("active");
    });
    $("importFile").addEventListener("change", (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = () => { $("importContent").value = String(reader.result || ""); };
      reader.readAsText(file);
    });
    $("btnImportSpec").addEventListener("click", handleImportSpec);
    $("presetBar").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-preset]");
      if (btn) applyPreset(Number(btn.dataset.preset));
    });
    $("btnGenerate").addEventListener("click", handleGenerateCases);
    $("btnGenAllSuite").addEventListener("click", handleInitDemoSuite);
    $("btnSaveGenerated").addEventListener("click", handleSaveGenerated);
    $("filterCaseModule").addEventListener("change", loadCases);
    $("filterCaseCategory").addEventListener("change", loadCases);
    $("btnNewCase").addEventListener("click", () => openCaseModal(null));
    $("btnSaveCase").addEventListener("click", saveCaseModal);
    $("btnExportCasesXlsx").addEventListener("click", () => {
      if (!state.projectId) return;
      const mod = $("filterCaseModule").value;
      downloadWithAuth(`/api/export/cases.xlsx?project_id=${state.projectId}&module=${encodeURIComponent(mod)}`, "TestMind_Cases.xlsx");
    });
    $("btnExportCasesMd").addEventListener("click", () => {
      if (!state.projectId) return;
      const mod = $("filterCaseModule").value;
      downloadWithAuth(`/api/export/cases.md?project_id=${state.projectId}&module=${encodeURIComponent(mod)}`, "TestMind_Cases.md");
    });
    $("casesTableBody").addEventListener("click", async (e) => {
      const editBtn = e.target.closest("[data-edit-case]");
      if (editBtn) {
        const c = state.cases.find((x) => String(x.id) === editBtn.dataset.editCase);
        if (c) openCaseModal(c);
        return;
      }
      const delBtn = e.target.closest("[data-del-case]");
      if (delBtn) {
        try {
          await api(`/api/cases/${delBtn.dataset.delCase}`, { method: "DELETE" });
          showToast("用例已删除");
          await loadCases();
        } catch (err) {
          showToast(err.message);
        }
      }
    });

    // 执行中心、调度、Webhook、报告
    document.querySelectorAll("[data-runner-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const tab = btn.dataset.runnerTab;
        document.querySelectorAll("[data-runner-tab]").forEach((b) => b.classList.toggle("active", b === btn));
        ["execute", "schedules", "webhooks", "reportPreview"].forEach((t) => {
          $(`runnerPanel-${t}`).classList.toggle("active", t === tab);
        });
      });
    });
    $("btnToggleCasePicker").addEventListener("click", () => {
      $("runnerCasePickerWrap").classList.toggle("hidden");
    });
    $("btnClearCasePicker").addEventListener("click", () => {
      state.selectedCaseIds.clear();
      renderCasePicker();
    });
    $("runnerCasePicker").addEventListener("change", (e) => {
      if (!e.target.classList.contains("runner-case-cb")) return;
      const cid = Number(e.target.value);
      if (e.target.checked) state.selectedCaseIds.add(cid);
      else state.selectedCaseIds.delete(cid);
      $("btnToggleCasePicker").textContent = state.selectedCaseIds.size
        ? `已选 ${state.selectedCaseIds.size} 条用例`
        : "指定用例 (全部)";
    });
    $("btnRunTests").addEventListener("click", handleRunTests);
    $("btnRefreshRuns").addEventListener("click", loadRunnerRunsOnly);
    $("btnCloseInspector").addEventListener("click", () => $("resultInspector").classList.add("hidden"));
    $("btnDiagnoseAllFailed").addEventListener("click", () => {
      if (state.latestRun) triggerDiagnose({ run_id: state.latestRun.id });
    });

    $("runResultsBody").addEventListener("click", (e) => {
      const insp = e.target.closest("[data-inspect]");
      if (insp) inspectResult(Number(insp.dataset.inspect));
      const diag = e.target.closest("[data-diag-result]");
      if (diag) triggerDiagnose({ result_id: Number(diag.dataset.diagResult) });
    });

    $("view-runner").addEventListener("click", (e) => {
      const loadBtn = e.target.closest("[data-load-run]");
      if (loadBtn) loadRunDetailById(Number(loadBtn.dataset.loadRun));

      const openRpt = e.target.closest("[data-open-report]");
      if (openRpt) {
        const rid = openRpt.dataset.openReport;
        document.querySelector('[data-runner-tab="reportPreview"]').click();
        $("reportRunSelect").value = rid;
        previewReport(rid);
      }

      const dlBtn = e.target.closest("[data-dl-report]");
      if (dlBtn) {
        const [fmt, rid] = dlBtn.dataset.dlReport.split(":");
        downloadWithAuth(`/api/export/report/${rid}.${fmt}`, `TestMind_Report_${rid}.${fmt}`);
      }
    });

    $("reportRunSelect").addEventListener("change", (e) => previewReport(e.target.value));
    $("btnDownloadHtmlReport").addEventListener("click", () => {
      const rid = $("reportRunSelect").value;
      if (!rid) return;
      window.open(`/api/export/report/${rid}.html?token=${encodeURIComponent(state.token)}`, "_blank");
    });
    $("btnPreviewRunJson").addEventListener("click", () => {
      const rid = $("reportRunSelect").value;
      if (rid) downloadWithAuth(`/api/export/report/${rid}.json`, `TestMind_Report_${rid}.json`);
    });
    $("btnPreviewRunMd").addEventListener("click", () => {
      const rid = $("reportRunSelect").value;
      if (rid) downloadWithAuth(`/api/export/report/${rid}.md`, `TestMind_Report_${rid}.md`);
    });
    $("btnPreviewRunXlsx").addEventListener("click", () => {
      const rid = $("reportRunSelect").value;
      if (rid) downloadWithAuth(`/api/export/report/${rid}.xlsx`, `TestMind_Report_${rid}.xlsx`);
    });

    // 定时任务
    $("btnNewSchedule").addEventListener("click", () => openScheduleModal(null));
    $("schedType").addEventListener("change", toggleScheduleTypeInputs);
    $("btnSaveSchedule").addEventListener("click", saveScheduleModal);
    $("schedulesTableBody").addEventListener("click", async (e) => {
      const trigBtn = e.target.closest("[data-trig-sched]");
      if (trigBtn) {
        try {
          const res = await api(`/api/schedules/${trigBtn.dataset.trigSched}/trigger`, { method: "POST" });
          showToast(`任务已触发，通过率 ${res.run?.pass_rate ?? "-"}%`);
          await loadRunnerView();
        } catch (err) {
          showToast(err.message);
        }
        return;
      }
      const editBtn = e.target.closest("[data-edit-sched]");
      if (editBtn) {
        const s = state.schedules.find((x) => String(x.id) === editBtn.dataset.editSched);
        if (s) openScheduleModal(s);
        return;
      }
      const delBtn = e.target.closest("[data-del-sched]");
      if (delBtn && window.confirm("确定删除该定时任务吗？")) {
        try {
          await api(`/api/schedules/${delBtn.dataset.delSched}`, { method: "DELETE" });
          showToast("定时任务已删除");
          const res = await api(`/api/schedules?project_id=${state.projectId}`);
          state.schedules = res.schedules || [];
          renderSchedulesTable();
        } catch (err) {
          showToast(err.message);
        }
      }
    });

    // Webhooks
    $("btnCreateWebhook").addEventListener("click", handleCreateWebhook);
    $("btnCopyWhToken").addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText($("whOnceTokenText").value);
        showToast("Webhook 令牌已复制");
      } catch {
        showToast("请手动选中输入框复制");
      }
    });
    $("btnCopyWhCurl").addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText($("whOnceCurlText").textContent);
        showToast("cURL 命令已复制");
      } catch {
        showToast("请手动选中文本复制");
      }
    });
    $("webhooksTableBody").addEventListener("click", async (e) => {
      const delBtn = e.target.closest("[data-del-wh]");
      if (delBtn && window.confirm("确定吊销该 Webhook 令牌吗？")) {
        try {
          await api(`/api/webhooks/${delBtn.dataset.delWh}`, { method: "DELETE" });
          showToast("Webhook 令牌已吊销");
          const res = await api(`/api/webhooks?project_id=${state.projectId}`);
          state.webhooks = res.webhooks || [];
          renderWebhooksTable();
        } catch (err) {
          showToast(err.message);
        }
      }
    });

    // 缺陷诊断台
    $("btnDiagnoseSelected").addEventListener("click", () => triggerDiagnose());
    $("defectsFilterStatus").addEventListener("change", loadDefectsView);
    $("defectsList").addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-toggle-defect]");
      if (!btn) return;
      const [id, nextStatus] = btn.dataset.toggleDefect.split(":");
      try {
        await api(`/api/defects/${id}`, { method: "PUT", body: JSON.stringify({ status: nextStatus }) });
        showToast(`缺陷状态已更新为 ${nextStatus}`);
        await loadDefectsView();
      } catch (err) {
        showToast(err.message);
      }
    });
    $("btnSwitchToV2AndRerun").addEventListener("click", async () => {
      if (isSystemAdmin()) await setSutVersion("v1.1");
      switchView("runner");
      await handleRunTests();
    });

    // 设置、模型、用户、审计、备份
    document.querySelectorAll("[data-settings-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const tab = btn.dataset.settingsTab;
        document.querySelectorAll("[data-settings-tab]").forEach((b) => b.classList.toggle("active", b === btn));
        ["models", "users", "audit", "backup"].forEach((t) => {
          $(`settingsPanel-${t}`).classList.toggle("active", t === tab);
        });
      });
    });

    $("btnNewModel").addEventListener("click", () => openModelModal(null));
    $("btnSaveModel").addEventListener("click", saveModelModal);
    $("modelsTableBody").addEventListener("click", async (e) => {
      const testBtn = e.target.closest("[data-test-model]");
      if (testBtn) {
        try {
          showToast("正在测试模型连通性...");
          const res = await api(`/api/models/${testBtn.dataset.testModel}/test`, { method: "POST", body: "{}" });
          showToast(`${res.ok ? "连通成功" : "连通失败"}：${res.message}`);
        } catch (err) {
          showToast(err.message);
        }
        return;
      }
      const editBtn = e.target.closest("[data-edit-model]");
      if (editBtn) {
        const m = state.models.find((x) => String(x.id) === editBtn.dataset.editModel);
        if (m) openModelModal(m);
        return;
      }
      const delBtn = e.target.closest("[data-del-model]");
      if (delBtn && window.confirm("确定删除该模型配置吗？")) {
        try {
          await api(`/api/models/${delBtn.dataset.delModel}`, { method: "DELETE" });
          showToast("模型配置已删除");
          await loadProjectContext();
          await loadSettingsView();
        } catch (err) {
          showToast(err.message);
        }
      }
    });

    $("btnSaveSettings").addEventListener("click", handleSaveSettings);
    $("btnTestLlm").addEventListener("click", handleTestLlm);

    $("btnNewUser").addEventListener("click", () => openUserModal(null));
    $("btnSaveUser").addEventListener("click", saveUserModal);
    $("usersTableBody").addEventListener("click", async (e) => {
      const editBtn = e.target.closest("[data-edit-user]");
      if (editBtn) {
        const u = state.users.find((x) => String(x.id) === editBtn.dataset.editUser);
        if (u) openUserModal(u);
        return;
      }
      const delBtn = e.target.closest("[data-del-user]");
      if (delBtn && window.confirm("确定删除该用户吗？")) {
        try {
          await api(`/api/users/${delBtn.dataset.delUser}`, { method: "DELETE" });
          showToast("用户已删除");
          await loadUsersTable();
        } catch (err) {
          showToast(err.message);
        }
      }
    });

    $("btnSearchAudit").addEventListener("click", () => {
      state.auditPage = 1;
      loadAuditLogs();
    });
    $("btnAuditPrev").addEventListener("click", () => {
      if (state.auditPage > 1) {
        state.auditPage -= 1;
        loadAuditLogs();
      }
    });
    $("btnAuditNext").addEventListener("click", () => {
      state.auditPage += 1;
      loadAuditLogs();
    });

    $("btnBackupExport").addEventListener("click", () => {
      downloadWithAuth("/api/backup/export", "testmind_backup.json");
    });
    $("backupFile").addEventListener("change", (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = () => { $("backupJsonInput").value = String(reader.result || ""); };
      reader.readAsText(file);
    });
    $("btnBackupImport").addEventListener("click", handleBackupImport);
  }

  bindEvents();
  bootstrapWorkspace();
})();
