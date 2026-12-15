"use strict";

const state = {
  parseId: null,
  provider: null,
  title: "",
  entries: [],
  stack: [{ id: null, name: "根目录" }],
  selected: new Map(),
  pushing: false,
};

const $ = (id) => document.getElementById(id);

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]
  ));
}

function formatSize(bytes) {
  let n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  const units = ["KiB", "MiB", "GiB", "TiB"];
  let i = -1;
  do {
    n /= 1024;
    i += 1;
  } while (n >= 1024 && i < units.length - 1);
  const digits = n >= 100 ? 0 : n >= 10 ? 1 : 2;
  return `${n.toFixed(digits)} ${units[i]}`;
}

function extractError(data, status) {
  if (!data) return `请求失败（HTTP ${status}）`;
  if (typeof data.error === "string" && data.error) return data.error;
  if (typeof data.detail === "string") return data.detail;
  if (Array.isArray(data.detail)) {
    return data.detail.map((item) => item.msg || JSON.stringify(item)).join("；");
  }
  return `请求失败（HTTP ${status}）`;
}

async function api(path, body) {
  const options = { method: "GET", headers: {} };
  if (body !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetch(path, options);
  } catch (err) {
    throw new Error(`无法连接本地服务：${err.message}`);
  }
  let data = null;
  try {
    data = await res.json();
  } catch (err) {
    data = null;
  }
  if (!res.ok || !data || data.ok === false) {
    throw new Error(extractError(data, res.status));
  }
  return data;
}

// ------------------------------------------------------------------ status
async function loadStatus() {
  const btn = $("refreshStatus");
  btn.disabled = true;
  btn.textContent = "检测中…";
  try {
    const data = await api("/api/status");
    const m = data.motrix || {};
    if (m.connected) {
      $("motrixStatus").innerHTML = `
        <span class="dot ok"></span>
        <div>
          <div class="stat-title">Motrix 已连接</div>
          <div class="stat-sub">aria2 ${esc(m.version || "")} · ${esc(m.rpc || "")}</div>
        </div>`;
    } else {
      $("motrixStatus").innerHTML = `
        <span class="dot bad"></span>
        <div>
          <div class="stat-title">Motrix 未连接</div>
          <div class="stat-sub">${esc(m.error || "请确认 Motrix 已启动")}</div>
        </div>`;
    }
    $("dirStatus").innerHTML = `
      <span class="dot ok"></span>
      <div>
        <div class="stat-title">下载保存目录</div>
        <div class="stat-sub">${esc(m.download_dir || "downloads")}</div>
      </div>`;
    const providers = data.providers || [];
    const allReady = providers.length > 0 && providers.every((p) => p.cookie_configured);
    const chips = providers.map((p) => `
      <span class="cookie-chip ${p.cookie_configured ? "ok" : "bad"}">${esc(p.label)} ${p.cookie_configured ? "已配置" : "未配置"}</span>
    `).join("");
    $("cookieStatus").innerHTML = `
      <span class="dot ${allReady ? "ok" : "bad"}"></span>
      <div>
        <div class="stat-title">账号 Cookie</div>
        <div class="stat-sub chip-row">${chips || "未知"}</div>
      </div>`;
  } catch (err) {
    $("motrixStatus").innerHTML = `
      <span class="dot bad"></span>
      <div>
        <div class="stat-title">状态获取失败</div>
        <div class="stat-sub">${esc(err.message)}</div>
      </div>`;
  } finally {
    btn.disabled = false;
    btn.textContent = "刷新状态";
  }
}

// ------------------------------------------------------------------- parse
function showParseError(message) {
  const box = $("parseError");
  box.textContent = message;
  box.classList.remove("hidden");
}

function showListError(message) {
  const box = $("listError");
  box.textContent = message;
  box.classList.remove("hidden");
}

async function handleParse() {
  const text = $("linkInput").value.trim();
  const passcode = $("pwdInput").value.trim();
  $("parseError").classList.add("hidden");
  $("listError").classList.add("hidden");
  $("pushResult").classList.add("hidden");
  if (!text) {
    showParseError("请先粘贴百度或夸克分享链接");
    return;
  }
  const btn = $("parseBtn");
  btn.disabled = true;
  btn.textContent = "解析中…";
  try {
    const data = await api("/api/parse", { url: text, passcode: passcode || null });
    state.parseId = data.parseId;
    state.provider = data.provider;
    state.title = data.title || "";
    state.entries = data.entries || [];
    state.stack = [{ id: null, name: "根目录" }];
    state.selected = new Map();
    state.pushing = false;

    const badge = $("providerBadge");
    badge.textContent = data.providerLabel || data.provider || "网盘";
    badge.className = `badge ${data.provider || ""}`;
    $("shareTitle").textContent = data.title || "分享内容";
    $("resultCard").classList.remove("hidden");
    $("listError").classList.add("hidden");
    $("pushResult").classList.add("hidden");
    renderCrumbs();
    renderEntries();
    updateSelectionUI();
    $("resultCard").scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (err) {
    state.parseId = null;
    $("resultCard").classList.add("hidden");
    showParseError(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "解析链接";
  }
}

// ------------------------------------------------------------- directories
function renderCrumbs() {
  const last = state.stack.length - 1;
  $("crumbs").innerHTML = state.stack.map((item, index) => {
    const sep = index > 0 ? `<span class="crumb-sep">›</span>` : "";
    if (index === last) {
      return `${sep}<span class="crumb current">${esc(item.name)}</span>`;
    }
    return `${sep}<button type="button" class="crumb" data-stack-index="${index}">${esc(item.name)}</button>`;
  }).join("");
}

async function loadDir(dirId) {
  $("listError").classList.add("hidden");
  const wrap = $("entries");
  wrap.classList.add("loading");
  try {
    const data = await api("/api/list", { parseId: state.parseId, dirId: dirId || null });
    state.entries = data.entries || [];
    if (data.title) {
      state.title = data.title;
      $("shareTitle").textContent = data.title;
    }
    renderEntries();
    updateSelectionUI();
  } catch (err) {
    showListError(err.message);
    throw err;
  } finally {
    wrap.classList.remove("loading");
  }
}

async function openDir(entry) {
  state.stack.push({ id: entry.id, name: entry.name });
  renderCrumbs();
  try {
    await loadDir(entry.id);
  } catch (err) {
    state.stack.pop();
    renderCrumbs();
  }
}

async function goToStack(index) {
  if (index === state.stack.length - 1) return;
  const previous = state.stack.slice();
  const target = state.stack[index];
  state.stack = state.stack.slice(0, index + 1);
  renderCrumbs();
  try {
    await loadDir(target.id);
  } catch (err) {
    state.stack = previous;
    renderCrumbs();
  }
}

// ---------------------------------------------------------------- entries
function renderEntries() {
  const wrap = $("entries");
  if (!state.entries.length) {
    wrap.innerHTML = `<div class="empty-state">这个目录里没有内容</div>`;
    return;
  }
  wrap.innerHTML = state.entries.map((entry) => {
    const checked = state.selected.has(entry.id) ? " checked" : "";
    const left = entry.is_dir
      ? `<span class="folder-ico" aria-hidden="true">📁</span>`
      : `<input type="checkbox" class="entry-checkbox" data-id="${esc(entry.id)}"${checked} aria-label="选择 ${esc(entry.name)}">`;
    const action = entry.is_dir
      ? `<button type="button" class="btn tiny" data-open="${esc(entry.id)}">打开 ›</button>`
      : "";
    return `
      <div class="entry${entry.is_dir ? " is-dir" : ""}">
        <div class="entry-check">${left}</div>
        <div class="entry-main">
          <div class="entry-name" title="${esc(entry.name)}">${esc(entry.name)}</div>
          <div class="entry-path" title="${esc(entry.path)}">${esc(entry.path)}</div>
        </div>
        <div class="entry-size">${entry.is_dir ? "文件夹" : esc(formatSize(entry.size))}</div>
        <div class="entry-action">${action}</div>
      </div>`;
  }).join("");
}

function updateSelectionUI() {
  const files = state.entries.filter((entry) => !entry.is_dir);
  const selectedInDir = files.filter((entry) => state.selected.has(entry.id)).length;
  const all = $("selectAll");
  all.disabled = files.length === 0;
  all.checked = files.length > 0 && selectedInDir === files.length;
  all.indeterminate = selectedInDir > 0 && selectedInDir < files.length;

  let total = 0;
  for (const entry of state.selected.values()) total += Number(entry.size) || 0;
  $("selectionInfo").textContent = `已选 ${state.selected.size} 个文件 · ${formatSize(total)}`;

  const pushBtn = $("pushBtn");
  pushBtn.disabled = state.selected.size === 0 || state.pushing;
  pushBtn.textContent = state.pushing ? "推送中…" : "推送到 Motrix";
}

// -------------------------------------------------------------------- push
async function pushSelected() {
  if (state.pushing || !state.parseId || state.selected.size === 0) return;
  state.pushing = true;
  updateSelectionUI();
  const box = $("pushResult");
  box.classList.add("hidden");
  box.innerHTML = "";

  const ids = Array.from(state.selected.keys());
  try {
    const data = await api("/api/push", { parseId: state.parseId, fileIds: ids });
    const tasks = data.tasks || [];
    const errors = data.errors || [];
    for (const task of tasks) state.selected.delete(task.fileId);

    let html = "";
    if (tasks.length) {
      html += `<div class="result-title">已推送到 Motrix，保存到 ${esc(data.downloadDir || "下载目录")}：</div>`;
      html += tasks.map((task) => `
        <div class="result-line">
          <span>✓</span>
          <span><b>${esc(task.name)}</b> <span class="muted">· gid ${esc(task.gid)}</span></span>
        </div>`).join("");
    }
    if (errors.length) {
      html += `<div class="result-title error-title">以下任务推送失败：</div>`;
      html += errors.map((item) => `
        <div class="result-line bad">
          <span>✗</span>
          <span><b>${esc(item.name)}</b> — ${esc(item.error)}</span>
        </div>`).join("");
    }
    box.className = `push-result${errors.length ? " has-errors" : ""}`;
    box.innerHTML = html || `<div class="result-line">任务已提交</div>`;
    box.classList.remove("hidden");
  } catch (err) {
    box.className = "push-result has-errors";
    box.innerHTML = `
      <div class="result-title error-title">推送失败</div>
      <div class="result-line bad"><span>✗</span><span>${esc(err.message)}</span></div>`;
    box.classList.remove("hidden");
  } finally {
    state.pushing = false;
    renderEntries();
    updateSelectionUI();
  }
}

// -------------------------------------------------------------------- init
function init() {
  $("refreshStatus").addEventListener("click", loadStatus);
  $("parseBtn").addEventListener("click", handleParse);
  $("pushBtn").addEventListener("click", pushSelected);
  $("linkInput").addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key === "Enter") handleParse();
  });

  $("crumbs").addEventListener("click", (event) => {
    const btn = event.target.closest("[data-stack-index]");
    if (!btn) return;
    goToStack(Number(btn.dataset.stackIndex));
  });

  $("entries").addEventListener("change", (event) => {
    const checkbox = event.target.closest(".entry-checkbox");
    if (!checkbox) return;
    const entry = state.entries.find((item) => item.id === checkbox.dataset.id);
    if (!entry) return;
    if (checkbox.checked) state.selected.set(entry.id, entry);
    else state.selected.delete(entry.id);
    updateSelectionUI();
  });

  $("entries").addEventListener("click", (event) => {
    const btn = event.target.closest("[data-open]");
    if (!btn) return;
    const entry = state.entries.find((item) => item.id === btn.dataset.open);
    if (entry && entry.is_dir) openDir(entry);
  });

  $("selectAll").addEventListener("change", () => {
    const files = state.entries.filter((entry) => !entry.is_dir);
    const check = $("selectAll").checked;
    for (const entry of files) {
      if (check) state.selected.set(entry.id, entry);
      else state.selected.delete(entry.id);
    }
    renderEntries();
    updateSelectionUI();
  });

  loadStatus();
}

init();
