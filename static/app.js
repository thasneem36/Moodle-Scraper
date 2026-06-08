/* ── State ──────────────────────────────────────────────────────────────────── */
let currentCourseId   = null;
let currentCourseName = "";
let currentCourseUrl  = "";
let allSections       = [];
let activeFilter      = "ALL";
let savePath          = "";
let downloadESS       = null;
let terminalESS       = null;
let totalDownloads    = 0;
let doneDownloads     = 0;
const downloadedPaths = new Map(); // url → saved file path
const failedFiles     = new Map(); // url → full file-info object (for retry)

/* ── Type → badge color ─────────────────────────────────────────────────────── */
const TYPE_COLORS = {
  PDF:  "#e53935", PPTX: "#fb8c00", PPT: "#fb8c00",
  DOCX: "#1e88e5", DOC:  "#1e88e5", XLSX:"#43a047", XLS: "#43a047",
  MP4:  "#8e24aa", MP3:  "#8e24aa", AVI: "#8e24aa", MOV: "#8e24aa", MKV: "#8e24aa",
  ZIP:  "#546e7a", RAR:  "#546e7a",
  PNG:  "#00897b", JPG:  "#00897b", GIF: "#00897b",
  REC:  "#d81b60",
  LINK: "#039be5",
  FILE: "#5c6bc0",
};

/* ── Course list (sidebar) ──────────────────────────────────────────────────── */

async function loadCourseList() {
  const list = document.getElementById("course-list");
  if (!list) return;

  try {
    const res  = await fetch("/api/courses");
    const data = await res.json();

    if (data.error || !data.courses || !data.courses.length) {
      list.innerHTML = '<div class="course-loading" style="color:var(--danger)">No courses found</div>';
      return;
    }

    list.innerHTML = data.courses.map(c => `
      <div class="course-item"
           data-id="${esc(c.id)}"
           data-url="${esc(c.url)}"
           data-name="${esc(c.name)}"
           onclick="courseClick(this)">
        <span class="course-dot"></span>
        <span class="course-name">${esc(c.name)}</span>
      </div>`
    ).join("");

    const pending = sessionStorage.getItem("pendingCourse");
    if (pending && document.getElementById("file-scroll")) {
      sessionStorage.removeItem("pendingCourse");
      const c = JSON.parse(pending);
      loadCourse(c.id, c.url, c.name);
    }
  } catch (err) {
    list.innerHTML = `<div class="course-loading" style="color:var(--danger)">Error loading courses</div>`;
  }
}

function courseClick(el) {
  if (document.getElementById("file-scroll")) {
    loadCourse(el.dataset.id, el.dataset.url, el.dataset.name);
  } else {
    sessionStorage.setItem("pendingCourse", JSON.stringify({
      id:   el.dataset.id,
      url:  el.dataset.url,
      name: el.dataset.name,
    }));
    window.location = "/dashboard";
  }
}

function highlightCourse(id) {
  document.querySelectorAll(".course-item").forEach(el => {
    el.classList.toggle("active", el.dataset.id === String(id));
  });
}

/* ── Load course ────────────────────────────────────────────────────────────── */
async function loadCourse(id, url, name) {
  currentCourseId   = id;
  currentCourseName = name;
  currentCourseUrl  = url;

  highlightCourse(id);
  setTitle(name, "Loading…");
  setLoading(true);
  clearFilterBar();
  document.getElementById("file-scroll").innerHTML =
    '<div class="empty-state"><span class="spinner"></span><p style="margin-top:8px">Scanning course…</p></div>';

  try {
    const res  = await fetch(
      `/api/course/${encodeURIComponent(id)}` +
      `?url=${encodeURIComponent(url)}&course_name=${encodeURIComponent(name)}`
    );
    const data = await res.json();
    if (data.error) throw new Error(data.error);
    allSections = data.sections || [];
    renderSections(allSections);
  } catch (err) {
    document.getElementById("file-scroll").innerHTML =
      `<div class="empty-state"><div class="empty-icon">⚠</div><p>${esc(err.message)}</p></div>`;
  } finally {
    setLoading(false);
  }
}

/* ── Render sections ────────────────────────────────────────────────────────── */
function renderSections(sections) {
  const scroll = document.getElementById("file-scroll");

  const typeCounts = {};
  let total = 0;
  sections.forEach(s => s.files.forEach(f => {
    const t = f.file_type || "FILE";
    typeCounts[t] = (typeCounts[t] || 0) + 1;
    total++;
  }));

  setTitle(currentCourseName, `${total} file${total !== 1 ? "s" : ""} · ${sections.length} section${sections.length !== 1 ? "s" : ""}`);
  buildFilterBar(typeCounts, total);

  const banner = document.getElementById("rec-banner");
  if (typeCounts["REC"]) banner.classList.add("visible");
  else                   banner.classList.remove("visible");

  if (total === 0) {
    scroll.innerHTML = '<div class="empty-state"><div class="empty-icon">📂</div><p>No downloadable files found in this course.</p></div>';
    return;
  }

  scroll.innerHTML = "";
  sections.forEach((sec, si) => {
    const block = document.createElement("div");
    block.className = "section-block";
    block.dataset.section = si;
    block.innerHTML = `
      <div class="section-header" onclick="toggleSection(${si})">
        <input type="checkbox" class="section-cb" id="scb-${si}"
               onclick="event.stopPropagation(); toggleSectionCheck(${si}, this.checked)">
        <span class="section-name">${esc(sec.section_name)}</span>
        <span class="section-count">${sec.files.length}</span>
        <button class="collapse-btn" id="cbtn-${si}">▾</button>
      </div>
      <div class="section-files" id="sfiles-${si}">
        ${sec.files.map((f, fi) => fileRowHTML(f, si, fi)).join("")}
      </div>`;
    scroll.appendChild(block);
  });

  applyFilter(activeFilter);
  updateSelectionCount();
}

/* ── File row HTML ──────────────────────────────────────────────────────────── */
function fileRowHTML(f, si, fi) {
  const ftype    = f.file_type || "FILE";
  const color    = TYPE_COLORS[ftype] || "#5c6bc0";
  const hasBadge = f.status && f.status !== "unknown" && f.status !== "pending";
  const isDone   = f.status === "done";
  const navBtns  = isDone ? _navBtnsHTML(f.url) : "";

  return `
    <div class="file-row" data-type="${esc(ftype)}" id="fr-${urlKey(f.url)}">
      <input type="checkbox" class="file-cb" data-si="${si}" data-fi="${fi}"
             onchange="updateSelectionCount()">
      <span class="type-badge" style="background:${color}22;color:${color}">${esc(ftype)}</span>
      <span class="file-name"  title="${esc(f.name)}">${esc(f.name)}</span>
      ${f.size_estimate
        ? `<span class="file-size">${esc(f.size_estimate)}</span>`
        : `<span class="file-size"></span>`}
      <span class="status-badge status-${esc(f.status || "pending")}"
            id="sb-${urlKey(f.url)}">${hasBadge ? statusLabel(f.status) : ""}</span>
      <div class="file-actions" id="fa-${urlKey(f.url)}">${navBtns}</div>
    </div>`;
}

function _navBtnsHTML(url) {
  const path = downloadedPaths.get(url) || "";
  if (!path) return "";
  const isVideo = /\.(mp4|mkv|avi|mov|webm|m4v|flv|wmv)$/i.test(path);
  const openLabel = isVideo ? "▶ Play" : "↗ Open";
  return `
    <button class="file-nav-btn" onclick="openFile('${esc(path)}','file')">${openLabel}</button>
    <button class="file-nav-btn" onclick="openFile('${esc(path)}','folder')">📁 Folder</button>`;
}

function _retryBtnHTML(url) {
  return `<button class="file-nav-btn file-retry-btn" onclick="retryFile('${esc(url)}')">↺ Retry</button>`;
}

/* ── Look up file info from the current section tree by URL ─────────────────── */
function _getFileInfo(url) {
  for (const sec of allSections) {
    for (const f of sec.files) {
      if (f.url === url) {
        return { ...f, course_name: currentCourseName, section_name: sec.section_name };
      }
    }
  }
  return null;
}

/* ── Retry a single failed file ─────────────────────────────────────────────── */
async function retryFile(url) {
  const info = failedFiles.get(url) || _getFileInfo(url);
  if (!info) { appendLog("Cannot retry — file info not found.", "log-fail"); return; }
  await _startRetry([info]);
}

/* ── Retry all currently failed files ──────────────────────────────────────── */
async function retryAllFailed() {
  const files = [...failedFiles.values()].filter(Boolean);
  if (!files.length) return;
  await _startRetry(files);
}

async function _startRetry(files) {
  if (!files.length) return;

  // Mark those rows as "pending" visually before starting
  files.forEach(f => updateFileStatus(f.url, "pending", ""));

  // Remove from failedFiles tracking (will be re-added if they fail again)
  files.forEach(f => failedFiles.delete(f.url));
  _updateRetryAllBtn();

  totalDownloads += files.length;
  setOverall(`${doneDownloads} of ${totalDownloads}`);

  // Reset cancel guard for this retry batch
  _cancelSent = false;
  const cancelBtn = document.getElementById("cancel-btn");
  if (cancelBtn) { cancelBtn.disabled = false; cancelBtn.textContent = "✕ Cancel"; }

  try {
    const res  = await fetch("/api/download/start", {
      method:  "POST",
      headers: { "Content-Type": "application/json" },
      body:    JSON.stringify({ files }),
    });
    const data = await res.json();
    if (data.error) { appendLog(`Retry error: ${data.error}`, "log-fail"); return; }
    connectSSE();   // reconnect SSE stream for new progress events
  } catch (err) {
    appendLog(`Retry failed: ${err.message}`, "log-fail");
  }
}

/* ── Show/hide the "Retry All Failed" footer button ────────────────────────── */
function _updateRetryAllBtn() {
  const btn = document.getElementById("retry-all-btn");
  if (!btn) return;
  btn.style.display = failedFiles.size > 0 ? "inline-flex" : "none";
  btn.textContent   = `↺ Retry Failed (${failedFiles.size})`;
}

/* ── Filter bar ─────────────────────────────────────────────────────────────── */
function buildFilterBar(typeCounts, total) {
  const bar = document.getElementById("filter-bar");
  bar.innerHTML = "";

  const addBtn = (label, key, count) => {
    const b = document.createElement("button");
    b.className = "filter-btn" + (key === activeFilter ? " active" : "");
    b.textContent = count !== null ? `${label} (${count})` : label;
    b.onclick = () => applyFilter(key);
    if (key !== "ALL" && activeFilter === key) b.style.background = TYPE_COLORS[key] || "#888";
    bar.appendChild(b);
  };

  addBtn("ALL", "ALL", total);
  Object.keys(typeCounts).sort().forEach(t => addBtn(t, t, typeCounts[t]));
}

function applyFilter(type) {
  activeFilter = type;
  document.querySelectorAll(".filter-btn").forEach(b => {
    const on = b.textContent.startsWith(type === "ALL" ? "ALL" : type + " ");
    b.classList.toggle("active", on);
    b.style.background = (on && type !== "ALL") ? (TYPE_COLORS[type] || "#888") : "";
  });
  document.querySelectorAll(".file-row").forEach(row => {
    row.classList.toggle("hidden", type !== "ALL" && row.dataset.type !== type);
  });
}

function clearFilterBar() {
  const bar = document.getElementById("filter-bar");
  if (bar) bar.innerHTML = "";
  const banner = document.getElementById("rec-banner");
  if (banner) banner.classList.remove("visible");
}

/* ── Selection ──────────────────────────────────────────────────────────────── */
function selectAll() {
  document.querySelectorAll(".file-cb:not(:disabled)").forEach(cb => cb.checked = true);
  document.querySelectorAll(".section-cb").forEach(cb => cb.checked = true);
  updateSelectionCount();
}

function deselectAll() {
  document.querySelectorAll(".file-cb, .section-cb").forEach(cb => cb.checked = false);
  updateSelectionCount();
}

function toggleSectionCheck(si, checked) {
  const div = document.getElementById(`sfiles-${si}`);
  if (div) div.querySelectorAll(".file-cb:not(:disabled)").forEach(cb => cb.checked = checked);
  updateSelectionCount();
}

function toggleSection(si) {
  const div = document.getElementById(`sfiles-${si}`);
  const btn = document.getElementById(`cbtn-${si}`);
  if (!div) return;
  const collapsed = div.style.display === "none";
  div.style.display = collapsed ? "" : "none";
  btn.classList.toggle("collapsed", !collapsed);
}

function updateSelectionCount() {
  const n  = document.querySelectorAll(".file-cb:checked").length;
  const el = document.getElementById("sel-count");
  if (el) el.textContent = n ? `${n} selected` : "";
  const btn = document.getElementById("dl-btn");
  if (btn) btn.disabled = n === 0;
}

function getSelectedFiles() {
  const selected = [];
  document.querySelectorAll(".file-cb:checked").forEach(cb => {
    const si = parseInt(cb.dataset.si);
    const fi = parseInt(cb.dataset.fi);
    const sec = allSections[si];
    const f   = sec && sec.files[fi];
    if (f) selected.push({ ...f, course_name: currentCourseName, section_name: sec.section_name });
  });
  return selected;
}

/* ── Download (with pre-check) ───────────────────────────────────────────────── */
async function startDownloads() {
  const files = getSelectedFiles();
  if (!files.length) return;

  // Mark all selected files as "exists" badge temporarily while checking
  const btn = document.getElementById("dl-btn");
  if (btn) btn.disabled = true;

  // Check which files already exist on disk
  let existingFiles = [];
  try {
    const res  = await fetch("/api/check-files", {
      method:  "POST",
      headers: { "Content-Type": "application/json" },
      body:    JSON.stringify({ files }),
    });
    const data = await res.json();
    existingFiles = (data.files || []).filter(f => f.exists);
  } catch (_) {
    // If check-files fails, proceed anyway
  }

  // If some files already exist, ask the user
  if (existingFiles.length > 0) {
    const action = await showExistsDialog(existingFiles);
    if (action === "cancel") {
      if (btn) btn.disabled = false;
      updateSelectionCount();
      return;
    }
    if (action === "skip") {
      // Deselect existing files
      const existingUrls = new Set(existingFiles.map(f => f.url));
      document.querySelectorAll(".file-cb:checked").forEach(cb => {
        const si = parseInt(cb.dataset.si);
        const fi = parseInt(cb.dataset.fi);
        const sec = allSections[si];
        const f   = sec && sec.files[fi];
        if (f && existingUrls.has(f.url)) cb.checked = false;
      });
      const remaining = getSelectedFiles();
      if (!remaining.length) {
        if (btn) { btn.disabled = false; updateSelectionCount(); }
        return;
      }
    }
    // "redownload" → keep all selected as-is
  }

  const finalFiles = getSelectedFiles();
  if (!finalFiles.length) {
    if (btn) btn.disabled = false;
    return;
  }

  totalDownloads = finalFiles.length;
  doneDownloads  = 0;

  // Mark selected files with "Exists" badge if they were in existing list
  existingFiles.forEach(ef => {
    const sb = document.getElementById(`sb-${urlKey(ef.url)}`);
    if (sb) { sb.className = "status-badge status-exists"; sb.textContent = "Exists"; }
  });

  // Reset cancel + retry state for this new download session
  _cancelSent = false;
  failedFiles.clear();
  const cancelBtn = document.getElementById("cancel-btn");
  if (cancelBtn) { cancelBtn.disabled = false; cancelBtn.textContent = "✕ Cancel"; }
  _updateRetryAllBtn();

  showProgressPanel();
  setProgressTitle("Preparing…");
  setProgressBar(0, false);
  clearLog();
  setOverall(`0 of ${totalDownloads}`);

  try {
    const res  = await fetch("/api/download/start", {
      method:  "POST",
      headers: { "Content-Type": "application/json" },
      body:    JSON.stringify({ files: finalFiles }),
    });
    const data = await res.json();
    if (data.error) throw new Error(data.error);
    connectSSE();
  } catch (err) {
    appendLog(`Error: ${err.message}`, "log-fail");
    if (btn) btn.disabled = false;
  }
}

/* ── Exists dialog ───────────────────────────────────────────────────────────── */
function showExistsDialog(existingFiles) {
  return new Promise(resolve => {
    const overlay = document.getElementById("exists-modal");
    const list    = document.getElementById("exists-modal-list");
    const btnRe   = document.getElementById("exists-redownload");
    const btnSkip = document.getElementById("exists-skip");
    const btnCanc = document.getElementById("exists-cancel");

    if (!overlay) { resolve("redownload"); return; }

    list.innerHTML = existingFiles.map(f => `<div>• ${esc(f.name)}</div>`).join("");
    overlay.classList.add("visible");

    const cleanup = (val) => {
      overlay.classList.remove("visible");
      btnRe.onclick = null;
      btnSkip.onclick = null;
      btnCanc.onclick = null;
      resolve(val);
    };

    btnRe.onclick   = () => cleanup("redownload");
    btnSkip.onclick = () => cleanup("skip");
    btnCanc.onclick = () => cleanup("cancel");
  });
}

/* ── SSE download progress ───────────────────────────────────────────────────── */
function connectSSE() {
  if (downloadESS) { downloadESS.close(); downloadESS = null; }
  downloadESS = new EventSource("/api/download/progress");

  downloadESS.onmessage = (e) => {
    const d = JSON.parse(e.data);

    if (d.type === "heartbeat") return;

    if (d.type === "resolving") {
      setProgressTitle(`Resolving: ${d.filename}`);
      setProgressBar(0, true);
      return;
    }

    if (d.type === "progress") {
      setProgressTitle(`Downloading: ${d.filename}`);
      setProgressBar(d.percent, false);
      const sp = document.getElementById("progress-speed");
      if (sp) sp.textContent = d.speed > 0 ? `${d.speed.toFixed(1)} MB/s` : "";
      return;
    }

    if (d.type === "complete") {
      doneDownloads++;
      setOverall(`${doneDownloads} of ${totalDownloads}`);
      updateFileStatus(d.url, d.status, d.saved_path || "");

      if (d.status === "done")            appendLog(`✓ ${d.filename}`, "log-ok");
      else if (d.status === "saved_link") appendLog(`⊙ ${d.filename}  (saved as link)`, "log-link");
      else {
        appendLog(`✗ ${d.filename}`, "log-fail");
        if (d.error) appendLog(`  ↳ ${d.error}`, "log-fail");
      }
      return;
    }

    if (d.type === "error") {
      appendLog(`Error: ${d.error}`, "log-fail");
    }

    if (d.done) {
      downloadESS.close();
      downloadESS = null;
      const failed = totalDownloads - doneDownloads;
      setProgressTitle(failed
        ? `Done — ${doneDownloads} succeeded, ${failed} failed`
        : "All downloads complete."
      );
      setProgressBar(100, false);
      const sp = document.getElementById("progress-speed");
      if (sp) sp.textContent = "";
      const btn = document.getElementById("dl-btn");
      if (btn) btn.disabled = false;
      // Re-enable cancel button ready for the next session
      _cancelSent = false;
      const cancelBtn = document.getElementById("cancel-btn");
      if (cancelBtn) { cancelBtn.disabled = false; cancelBtn.textContent = "✕ Cancel"; }
      if (d.save_path) savePath = d.save_path;
    }
  };

  downloadESS.onerror = () => {
    if (downloadESS) { downloadESS.close(); downloadESS = null; }
  };
}

let _cancelSent = false;   // guard: only one cancel request per session

async function cancelDownload() {
  if (_cancelSent) return;          // already cancelling — ignore extra clicks
  _cancelSent = true;

  // Immediately disable the button so rapid clicks can't queue more requests
  const btn = document.getElementById("cancel-btn");
  if (btn) { btn.disabled = true; btn.textContent = "Cancelling…"; }

  try {
    await fetch("/api/download/cancel", { method: "POST" });
    appendLog("Cancelling downloads…", "log-info");
  } catch (_) {
    // If the request itself fails the download thread will still time out
  }
}

async function openFolder() {
  await fetch(`/open-folder?path=${encodeURIComponent(savePath || "")}`);
}

async function openFile(path, type) {
  if (!path) return;
  await fetch(`/api/open-file?path=${encodeURIComponent(path)}&type=${type}`);
}

/* ── Progress panel helpers ─────────────────────────────────────────────────── */
function showProgressPanel()  { document.getElementById("progress-panel").classList.add("visible"); }
function hideProgressPanel()  { document.getElementById("progress-panel").classList.remove("visible"); }

function setProgressTitle(t) {
  const el = document.getElementById("progress-title");
  if (el) el.textContent = t;
}

function setProgressBar(pct, indeterminate) {
  const fill = document.getElementById("progress-fill");
  if (!fill) return;
  if (indeterminate) {
    fill.classList.add("indeterminate");
    fill.style.width = "40%";
  } else {
    fill.classList.remove("indeterminate");
    fill.style.width = `${Math.min(pct, 100)}%`;
  }
  const lbl = document.getElementById("progress-pct");
  if (lbl) lbl.textContent = indeterminate ? "" : `${Math.round(pct)}%`;
}

function setOverall(t) {
  const el = document.getElementById("progress-overall");
  if (el) el.textContent = t;
}

function appendLog(text, cls) {
  const log = document.getElementById("progress-log");
  if (!log) return;
  const line = document.createElement("div");
  line.className = cls;
  line.textContent = text;
  log.appendChild(line);
  log.scrollTop = log.scrollHeight;
}

function clearLog() {
  const log = document.getElementById("progress-log");
  if (log) log.innerHTML = "";
}

/* ── File status badge update ───────────────────────────────────────────────── */
function updateFileStatus(url, status, savedPath) {
  const key = urlKey(url);

  if (savedPath) downloadedPaths.set(url, savedPath);

  const sb = document.getElementById(`sb-${key}`);
  if (sb) {
    sb.className   = `status-badge status-${status}`;
    sb.textContent = statusLabel(status);
  }

  const fa = document.getElementById(`fa-${key}`);
  if (!fa) return;

  if (status === "done" || status === "saved_link") {
    fa.innerHTML = _navBtnsHTML(url);
    // File succeeded — remove from failed tracking if it was there
    failedFiles.delete(url);
    _updateRetryAllBtn();

  } else if (status === "failed") {
    // Store file info for retry and show the retry button on this row
    const info = _getFileInfo(url);
    if (info) failedFiles.set(url, info);
    fa.innerHTML = _retryBtnHTML(url);
    _updateRetryAllBtn();

  } else if (status === "pending") {
    fa.innerHTML = "";
  }
}

/* ── Terminal SSE ────────────────────────────────────────────────────────────── */
function connectTerminal() {
  const body = document.getElementById("terminal-body");
  if (!body) return;
  if (terminalESS) { terminalESS.close(); terminalESS = null; }

  terminalESS = new EventSource("/api/terminal/stream");

  terminalESS.onmessage = (e) => {
    const d = JSON.parse(e.data);
    if (d.type === "heartbeat") return;
    appendTerminal(d.type, d.message, d.timestamp);
  };

  terminalESS.onerror = () => {
    const dot = document.getElementById("terminal-dot");
    if (dot) dot.classList.add("inactive");
    // retry after 5s
    setTimeout(() => { if (document.getElementById("terminal-body")) connectTerminal(); }, 5000);
  };

  terminalESS.onopen = () => {
    const dot = document.getElementById("terminal-dot");
    if (dot) dot.classList.remove("inactive");
  };
}

function appendTerminal(type, message, ts) {
  const body = document.getElementById("terminal-body");
  if (!body) return;

  const typeUpper = (type || "INFO").toUpperCase();
  const line = document.createElement("div");
  line.className = `term-line term-${typeUpper.toLowerCase()}`;
  line.innerHTML = `
    <span class="term-ts">${esc(ts || "")}</span>
    <span class="term-type">[${esc(typeUpper)}]</span>
    <span class="term-msg">${esc(message || "")}</span>`;
  body.appendChild(line);

  // Enforce max 200 lines
  while (body.children.length > 200) body.removeChild(body.firstChild);

  body.scrollTop = body.scrollHeight;
}

function clearTerminal() {
  const body = document.getElementById("terminal-body");
  if (body) body.innerHTML = "";
}

function toggleTerminal() {
  const panel = document.getElementById("terminal-panel");
  if (panel) panel.classList.toggle("collapsed");
}

/* ── Refresh Chrome Cookies ─────────────────────────────────────────────────── */
async function refreshCookies() {
  const btn    = document.getElementById("refresh-cookies-btn");
  const badge  = document.getElementById("cookie-status");
  const status = document.getElementById("google-status");

  if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner"></span> Refreshing…'; }
  if (badge) { badge.style.display = "flex"; badge.className = "test-result-badge testing";
               badge.textContent = "Reading Chrome cookies…"; }

  try {
    const res  = await fetch("/api/refresh-google-cookies", { method: "POST" });
    const data = await res.json();
    if (data.success) {
      if (badge) {
        badge.className = "test-result-badge result-ok";
        badge.textContent = `✓ Cookies refreshed (${data.count} found)`;
      }
      if (status) {
        status.className = "scard-status-pill pill-ok";
        status.textContent = "● Cookies loaded";
      }
    } else {
      if (badge) {
        badge.className = "test-result-badge result-fail";
        badge.textContent = "Failed: " + (data.error || "Unknown error");
      }
    }
  } catch (err) {
    if (badge) {
      badge.className = "test-result-badge result-fail";
      badge.textContent = "Error: " + err.message;
    }
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "🔄 Refresh Chrome Cookies"; }
  }
}

/* ── Create Chrome debug shortcut ──────────────────────────────────────────── */
async function createChromeShortcut() {
  const btn    = document.getElementById("create-shortcut-btn");
  const badge  = document.getElementById("shortcut-result");

  if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner"></span> Creating…'; }
  if (badge) { badge.style.display = "flex"; badge.className = "test-result-badge testing";
               badge.textContent = "Creating shortcut…"; }

  try {
    const res  = await fetch("/api/create-chrome-shortcut", { method: "POST" });
    const data = await res.json();
    if (data.success) {
      if (badge) {
        badge.className = "test-result-badge result-ok";
        badge.textContent = `✓ Shortcut created: ${data.path}`;
      }
    } else {
      if (badge) {
        badge.className = "test-result-badge result-fail";
        badge.textContent = "Failed: " + (data.error || "Unknown error");
      }
    }
  } catch (err) {
    if (badge) {
      badge.className = "test-result-badge result-fail";
      badge.textContent = "Error: " + err.message;
    }
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "🖥 Create Desktop Shortcut"; }
  }
}

/* ── Test Moodle connection ─────────────────────────────────────────────────── */
async function testMoodleConnection() {
  const btn   = document.getElementById("test-moodle-btn");
  const badge = document.getElementById("moodle-test-result");

  if (btn)   { btn.disabled = true; btn.innerHTML = '<span class="spinner"></span> Testing…'; }
  if (badge) { badge.style.display = "flex"; badge.className = "test-result-badge testing";
               badge.textContent = "Navigating to Moodle dashboard…"; }

  try {
    const res  = await fetch("/api/test-moodle-connection");
    const data = await res.json();

    if (data.ok) {
      if (badge) {
        badge.className = "test-result-badge result-ok";
        badge.innerHTML = `✓ Connected &nbsp;<span class="result-detail">${esc(data.detail)}</span>`;
      }
    } else {
      if (badge) {
        badge.className = "test-result-badge result-fail";
        badge.innerHTML = `✗ Failed &nbsp;<span class="result-detail">${esc(data.detail)}</span>`;
      }
    }
  } catch (err) {
    if (badge) { badge.className = "test-result-badge result-fail";
                 badge.textContent = "✗ Request error: " + err.message; }
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "🧪 Test Moodle"; }
  }
}

/* ── Test Google Drive access ───────────────────────────────────────────────── */
async function testDriveAccess() {
  const btn   = document.getElementById("test-drive-btn");
  const badge = document.getElementById("drive-test-result");

  if (btn)   { btn.disabled = true; btn.innerHTML = '<span class="spinner"></span> Testing…'; }
  if (badge) { badge.style.display = "flex"; badge.className = "test-result-badge testing";
               badge.textContent = "Probing Drive download endpoint…"; }

  try {
    const res  = await fetch("/api/test-drive-access");
    const data = await res.json();

    if (data.ok) {
      if (badge) {
        badge.className = "test-result-badge result-ok";
        badge.innerHTML = `✓ Ready &nbsp;<span class="result-detail">${esc(data.detail)}</span>`;
      }
    } else {
      if (badge) {
        badge.className = "test-result-badge result-fail";
        badge.innerHTML = `✗ Failed &nbsp;<span class="result-detail">${esc(data.detail)}</span>`;
      }
    }
  } catch (err) {
    if (badge) { badge.className = "test-result-badge result-fail";
                 badge.textContent = "✗ Request error: " + err.message; }
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "🧪 Test Drive Access"; }
  }
}

/* ── Run all tests ──────────────────────────────────────────────────────────── */
async function runAllTests() {
  const btn  = document.getElementById("run-all-tests-btn");
  const wrap = document.getElementById("all-tests-result");

  if (btn)  { btn.disabled = true; btn.innerHTML = '<span class="spinner"></span> Running all tests…'; }
  if (wrap) { wrap.style.display = "block"; wrap.innerHTML =
    '<div class="test-result-badge testing" style="display:flex;">⏳ &nbsp;Running Moodle · Google Auth · Drive Access…</div>'; }

  try {
    const res  = await fetch("/api/run-all-tests");
    const data = await res.json();

    if (!wrap) return;
    const rows = [
      { key: "moodle",       label: "Moodle Session",   icon: "🎓" },
      { key: "google_auth",  label: "Google Auth",       icon: "🔑" },
      { key: "drive_access", label: "Drive Download",    icon: "📁" },
    ];

    const allOk = data.all_ok;
    let html = `<div class="all-tests-header ${allOk ? 'ok' : 'fail'}">
      ${allOk ? "✓ All systems operational" : "✗ One or more checks failed"}
    </div>`;

    rows.forEach(({ key, label, icon }) => {
      const sub = data[key] || {};
      const ok  = sub.ok;
      html += `
        <div class="all-tests-row">
          <span class="all-tests-icon">${icon}</span>
          <span class="all-tests-label">${label}</span>
          <span class="all-tests-status ${ok ? 'ok' : 'fail'}">${ok ? '✓ OK' : '✗ FAIL'}</span>
          <span class="all-tests-detail">${esc(sub.detail || '')}</span>
        </div>`;
    });

    wrap.innerHTML = html;
  } catch (err) {
    if (wrap) wrap.innerHTML =
      `<div class="test-result-badge result-fail" style="display:flex;">✗ ${esc(err.message)}</div>`;
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "▶ Run All Tests"; }
  }
}

/* ── Test Google connection ─────────────────────────────────────────────────── */
async function testGoogleConnection() {
  const btn    = document.getElementById("test-google-btn");
  const badge  = document.getElementById("google-test-result");

  if (btn)   { btn.disabled = true; btn.innerHTML = '<span class="spinner"></span> Testing…'; }
  if (badge) {
    badge.style.display = "flex";
    badge.className     = "test-result-badge testing";
    badge.textContent   = "Sending request to Google Drive…";
  }

  try {
    const res  = await fetch("/api/test-google-connection");
    const data = await res.json();

    if (data.ok) {
      if (badge) {
        badge.className   = "test-result-badge result-ok";
        badge.innerHTML   = `✓ Connected &nbsp;<span class="result-detail">${esc(data.detail)}</span>`;
      }
    } else {
      if (badge) {
        const icon = data.status === "cookie_missing" ? "⚠" : "✗";
        badge.className   = "test-result-badge result-fail";
        badge.innerHTML   = `${icon} Failed &nbsp;<span class="result-detail">${esc(data.detail)}</span>`;
      }
    }
  } catch (err) {
    if (badge) {
      badge.className = "test-result-badge result-fail";
      badge.textContent = "✗ Request error: " + err.message;
    }
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "🧪 Test Connection"; }
  }
}

/* ── UI helpers ─────────────────────────────────────────────────────────────── */
function setTitle(name, sub) {
  const t = document.getElementById("browser-title");
  const s = document.getElementById("browser-count");
  if (t) t.textContent = name || "";
  if (s) s.textContent = sub  || "";
}

function setLoading(on) {
  const btn = document.getElementById("dl-btn");
  if (btn) btn.disabled = on;
}

function statusLabel(s) {
  return {
    done:        "Downloaded",
    failed:      "Failed",
    downloading: "In progress",
    saved_link:  "Saved link",
    exists:      "Already Exists",
    pending:     "",
    unknown:     "",
  }[s] || s;
}

function urlKey(url) {
  let h = 0;
  for (let i = 0; i < url.length; i++) h = (Math.imul(31, h) + url.charCodeAt(i)) | 0;
  return Math.abs(h).toString(36);
}

function esc(str) {
  if (str === null || str === undefined) return "";
  return String(str)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function togglePw(id) {
  const el = document.getElementById(id);
  if (el) el.type = el.type === "password" ? "text" : "password";
}

/* ── Init ───────────────────────────────────────────────────────────────────── */
document.addEventListener("DOMContentLoaded", () => {
  loadCourseList();

  const sp = document.getElementById("save-path-data");
  if (sp) savePath = sp.dataset.path || "";

  // Start terminal SSE if on dashboard
  if (document.getElementById("terminal-body")) {
    connectTerminal();
  }

  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === "a" && document.getElementById("file-scroll")) {
      e.preventDefault();
      selectAll();
    }
  });
});
