(() => {
  const $ = (id) => document.getElementById(id);
  const Icons = window.ForgeIcons;
  const Render = window.ForgeRender;

  // Hydrate inline SVG icons
  document.querySelectorAll("[data-icon]").forEach((el) => {
    el.innerHTML = Icons.svg(el.dataset.icon, Number(el.dataset.size || 14));
  });

  // Theme (persisted)
  let ideCtrl = null;
  let terminalCtrl = null;
  let activeWalkthroughSessionId = "";
  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    localStorage.setItem("forge_theme", theme);
    $("theme-ico").innerHTML = Icons.svg(theme === "dark" ? "sun" : "moon", 14);
    if (ideCtrl) ideCtrl.setTheme(theme);
    if (terminalCtrl) terminalCtrl.setTheme(theme);
  }
  applyTheme(localStorage.getItem("forge_theme") || "dark");
  $("btn-theme").onclick = () => {
    applyTheme((document.documentElement.getAttribute("data-theme") || "dark") === "dark" ? "light" : "dark");
  };

  // State
  let allFiles = [];
  let gitMap = {};
  let gitBranches = [];
  let currentBranch = "main";
  let expandedDirs = new Set(["src", "src/forge"]);
  let fileCache = new Map(); // path -> {content, lang, truncated}
  let openTabs = []; // [{id, kind: 'file'|'diff'|'walkthrough'|'parallel'|'rules', title, path?}]
  let activeTabId = "";
  let contextChips = [];
  let streamEl = null;
  let streamBuffer = "";
  let streamRafId = null;
  const flushStreamRender = () => {
    streamRafId = null;
    if (!streamEl) return;
    streamEl.innerHTML = Render.renderMarkdown(streamBuffer);
    $("timeline").scrollTop = $("timeline").scrollHeight;
  };
  const resetStream = () => {
    if (streamRafId !== null) {
      cancelAnimationFrame(streamRafId);
      streamRafId = null;
    }
    if (streamEl && streamBuffer) {
      streamEl.innerHTML = Render.renderMarkdown(streamBuffer);
    }
    streamEl = null;
    streamBuffer = "";
  };
  let pendingApprovalId = "";
  let diffMode = "unified";
  let lastDiffHunks = [];
  let collapsedDiffFiles = new Set();
  let lastWalkthroughRaw = "";
  let paletteIdx = 0;
  let paletteItems = [];
  let currentMode = "edit";
  let currentSandbox = "host";
  let sandboxes = ["host"];
  let planGate = true;
  let editMode = false;
  let dirtyFiles = new Set();
  let parallelById = new Map();
  let overlayTimer = null;
  const MAX_HIGHLIGHT_LINES = 4000;

  const toast = (msg) => {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(toast._t);
    toast._t = setTimeout(() => el.classList.add("hidden"), 2800);
  };

  async function api(url, opts = {}) {
    const res = await fetch(url, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok && !data.error) data.error = `HTTP ${res.status}`;
    return { ok: res.ok, status: res.status, data };
  }

  // Custom popover menu (replaces native OS <select>)
  const popover = $("popover");
  function closePopover() { popover.classList.add("hidden"); }
  function showPopover(anchorEl, items, onPick, alignTop = false) {
    popover.innerHTML = "";
    items.forEach((it) => {
      const btn = document.createElement("button");
      btn.className = `pop-item ${it.selected ? "sel" : ""}`;
      btn.innerHTML = `<span>${Render.esc(it.label)}</span>${it.selected ? Icons.svg("check", 12) : ""}`;
      btn.onclick = (e) => {
        e.stopPropagation();
        closePopover();
        onPick(it.value);
      };
      popover.appendChild(btn);
    });
    popover.classList.remove("hidden");
    const r = anchorEl.getBoundingClientRect();
    const pr = popover.getBoundingClientRect();
    const left = Math.max(8, Math.min(window.innerWidth - pr.width - 8, r.left));
    const top = alignTop ? Math.max(8, r.top - pr.height - 6) : Math.min(window.innerHeight - pr.height - 8, r.bottom + 4);
    popover.style.left = `${left}px`;
    popover.style.top = `${top}px`;
  }
  document.addEventListener("click", (e) => {
    if (!popover.contains(e.target) && !e.target.closest(".pill-btn") && !e.target.closest("#btn-branch-pick")) {
      closePopover();
    }
  });

  // Delegated copy for markdown code blocks
  document.addEventListener("click", (e) => {
    const btn = e.target.closest(".md-copy-btn");
    if (!btn) return;
    const codeEl = document.getElementById(btn.dataset.copy);
    if (!codeEl) return;
    navigator.clipboard.writeText(codeEl.textContent || "").then(() => {
      const old = btn.textContent;
      btn.textContent = "Copied";
      setTimeout(() => (btn.textContent = old), 1200);
    });
  });

  // Sidebar & panel toggles
  function switchSide(name) {
    $("sidebar").classList.remove("hidden");
    $("split-left").classList.remove("hidden");
    $("btn-toggle-side").classList.add("active");
    document.querySelectorAll(".rail-btn[data-side]").forEach((b) => b.classList.toggle("active", b.dataset.side === name));
    document.querySelectorAll(".side-pane").forEach((p) => p.classList.toggle("active", p.id === `side-${name}`));
    if (name === "git") refreshGit();
    if (name === "sessions") refreshSessions();
  }
  document.querySelectorAll(".rail-btn[data-side]").forEach((b) => b.addEventListener("click", () => switchSide(b.dataset.side)));
  document.querySelectorAll(".rail-btn[data-open-special]").forEach((b) => b.addEventListener("click", () => openSpecialTab(b.dataset.openSpecial)));

  $("btn-toggle-side").onclick = () => {
    const hidden = $("sidebar").classList.toggle("hidden");
    $("split-left").classList.toggle("hidden", hidden);
    $("btn-toggle-side").classList.toggle("active", !hidden);
  };
  $("btn-toggle-agent").onclick = () => {
    const hidden = $("agent-panel").classList.toggle("hidden");
    $("split-right").classList.toggle("hidden", hidden);
    $("btn-toggle-agent").classList.toggle("active", !hidden);
  };

  // Resizable splitters
  function bindSplitter(handleId, targetEl, side, minW, maxW, key) {
    const saved = Number(localStorage.getItem(key));
    if (saved >= minW && saved <= maxW) targetEl.style.width = `${saved}px`;
    const handle = $(handleId);
    handle.addEventListener("mousedown", (e) => {
      e.preventDefault();
      handle.classList.add("dragging");
      const sx = e.clientX;
      const sw = targetEl.getBoundingClientRect().width;
      const onMove = (ev) => {
        const delta = side === "left" ? ev.clientX - sx : sx - ev.clientX;
        targetEl.style.width = `${Math.max(minW, Math.min(maxW, sw + delta))}px`;
      };
      const onUp = () => {
        handle.classList.remove("dragging");
        localStorage.setItem(key, String(Math.round(targetEl.getBoundingClientRect().width)));
        window.removeEventListener("mousemove", onMove);
        window.removeEventListener("mouseup", onUp);
      };
      window.addEventListener("mousemove", onMove);
      window.addEventListener("mouseup", onUp);
    });
  }
  bindSplitter("split-left", $("sidebar"), "left", 180, 440, "forge_side_w2");
  bindSplitter("split-right", $("agent-panel"), "right", 290, 580, "forge_agent_w2");

  // Real Open-File Multi-Tab Manager
  const specialMeta = {
    diff: { title: "Diff", icon: "diff" },
    walkthrough: { title: "Walkthrough", icon: "doc" },
    parallel: { title: "Parallel", icon: "layers" },
    rules: { title: "Rules", icon: "book" },
  };

  function renderTabs() {
    const bar = $("tabbar");
    bar.innerHTML = "";
    openTabs.forEach((t) => {
      const el = document.createElement("div");
      el.className = `open-tab ${t.id === activeTabId ? "active" : ""}`;
      const ico = t.kind === "file" ? Icons.fileIcon(t.title, 13) : Icons.svg(specialMeta[t.kind].icon, 13);
      const count = t.kind === "diff" && lastDiffHunks.length ? ` <span class="faint mono" style="font-size:10px">${lastDiffHunks.length}</span>` : "";
      const dirty = t.kind === "file" && dirtyFiles.has(t.path) ? `<span class="dirty-dot" title="Unsaved changes"></span>` : "";
      el.innerHTML = `${ico}<span class="tab-lbl" title="${Render.esc(t.path || t.title)}">${Render.esc(t.title)}${count}</span>${dirty}<span class="tab-x" data-close="${Render.esc(t.id)}">${Icons.svg("x", 11)}</span>`;
      el.onclick = (e) => {
        const closeBtn = e.target.closest(".tab-x");
        if (closeBtn) { e.stopPropagation(); closeTab(t.id); return; }
        activateTab(t.id);
      };
      bar.appendChild(el);
    });
  }

  function showView(kind) {
    document.querySelectorAll(".view-pane").forEach((p) => p.classList.toggle("active", p.id === `view-${kind}`));
  }

  async function refreshParallelStatus() {
    const { ok, data } = await api("/api/parallel/status");
    if (!ok) return;
    if ((data.results || []).length) {
      renderParallelResults(data.results);
    }
  }

  function activateTab(id) {
    activeTabId = id;
    const tab = openTabs.find((t) => t.id === id);
    if (!tab) {
      showView("empty");
      $("sb-file-info").textContent = "";
      renderTabs();
      renderTree($("file-filter").value);
      return;
    }
    if (tab.kind === "file") {
      if (fileCache.has(tab.path)) {
        renderFileContent(tab.path);
      } else {
        openFile(tab.path);
        return;
      }
      showView("code");
    } else {
      showView(tab.kind);
      $("sb-file-info").textContent = "";
      if (tab.kind === "diff") refreshDiff();
      if (tab.kind === "rules") refreshRules();
      if (tab.kind === "parallel") refreshParallelStatus();
    }
    renderTabs();
    renderTree($("file-filter").value);
  }

  function closeTab(id) {
    const idx = openTabs.findIndex((t) => t.id === id);
    if (idx === -1) return;
    openTabs.splice(idx, 1);
    if (activeTabId === id) {
      const next = openTabs[Math.min(idx, openTabs.length - 1)];
      activateTab(next ? next.id : "");
    } else {
      renderTabs();
    }
  }

  function openSpecialTab(kind) {
    const id = `special:${kind}`;
    if (!openTabs.some((t) => t.id === id)) {
      openTabs.push({ id, kind, title: specialMeta[kind].title });
    }
    activateTab(id);
  }

  function renderFileContent(rel) {
    const cached = fileCache.get(rel);
    if (!cached) return;
    const segs = rel.split("/");
    $("code-crumbs").innerHTML = segs
      .map((s, idx) => (idx === segs.length - 1 ? `<span class="cur">${Render.esc(s)}</span>` : `<span>${Render.esc(s)}</span>`))
      .join(` <span class="faint">›</span> `);
    $("code-lang").textContent = `${cached.lang}${cached.truncated ? " · truncated" : ""}`;
    const lines = cached.content.split("\n");
    $("code-table").querySelector("tbody").innerHTML = lines
      .map((ln, idx) => `<tr><td class="ln">${idx + 1}</td><td class="src">${Render.highlightLine(ln, cached.lang)}</td></tr>`)
      .join("");
    $("sb-file-info").textContent = `${cached.lang} · ${lines.length} lines`;
    $("code-editor").value = cached.content;
    if (window.ForgeCM6 && ideCtrl) {
      ideCtrl.ensureCM6(cached.content, cached.lang);
      ideCtrl.clearDiagnostics();
    } else {
      syncEditOverlay(true);
    }
    syncEditModeUI();
  }

  async function jumpToFileLine(rel, lineNo = 1, col = 0) {
    await openFile(rel);
    editMode = true;
    syncEditModeUI();
    if (ideCtrl) ideCtrl.jumpToLine(lineNo, col);
  }

  function getEditorValue() {
    return ideCtrl ? ideCtrl.getValue() : $("code-editor").value;
  }

  function syncEditOverlay(immediate = false) {
    const rel = getActiveFilePath();
    const lang = rel ? Icons.langFromPath(rel) : "text";
    const val = $("code-editor").value;
    const lines = val.split("\n");
    const gutter = $("code-edit-gutter");
    const hl = $("code-edit-hl");
    const ed = $("code-editor");
    // Always keep line-number gutter instant when newline count shifts.
    if (gutter.dataset.n !== String(lines.length)) {
      gutter.textContent = lines.map((_, i) => String(i + 1)).join("\n");
      gutter.dataset.n = String(lines.length);
    }
    if (lines.length > MAX_HIGHLIGHT_LINES) {
      // Plain high-speed mode for huge 4,000+ line files (zero keystroke lag).
      hl.textContent = "";
      ed.style.color = "var(--text)";
      return;
    }
    ed.style.color = "transparent";
    const render = () => {
      hl.innerHTML = lines.map((ln) => Render.highlightLine(ln, lang)).join("\n") + "\n";
    };
    clearTimeout(overlayTimer);
    if (immediate || lines.length <= 300) {
      render();
    } else {
      overlayTimer = setTimeout(render, 90);
    }
  }

  function syncEditModeUI() {
    const activePath = getActiveFilePath();
    const isDirty = Boolean(activePath && dirtyFiles.has(activePath));
    const useCM6 = Boolean(window.ForgeCM6);
    $("code-scroll").classList.toggle("hidden", editMode);
    $("cm6-host").classList.toggle("hidden", !editMode || !useCM6);
    $("code-edit-wrap").classList.toggle("hidden", !editMode || useCM6);
    $("btn-edit-mode").classList.toggle("on", editMode);
    $("btn-save-file").classList.toggle("hidden", !editMode && !isDirty);
  }

  async function saveActiveFile() {
    const rel = getActiveFilePath();
    if (!rel) return;
    const content = getEditorValue();
    const r = await api("/api/file/save", {
      method: "POST",
      body: JSON.stringify({ path: rel, content }),
    });
    if (!r.ok) return toast(r.data.error || "Save failed");
    fileCache.set(rel, {
      content,
      lang: Icons.langFromPath(rel),
      truncated: false,
    });
    dirtyFiles.delete(rel);
    renderFileContent(rel);
    renderTabs();
    refreshGit();
    refreshDiff();
    toast(`Saved ${rel}`);
    if (ideCtrl) ideCtrl.runDiagnostics(rel, true);
  }

  async function openFile(rel) {
    const id = `file:${rel}`;
    if (!fileCache.has(rel)) {
      const { ok, data } = await api(`/api/file?path=${encodeURIComponent(rel)}`);
      if (!ok) return toast(data.error || "Failed to read file");
      fileCache.set(rel, {
        content: data.content || "",
        lang: Icons.langFromPath(data.path),
        truncated: Boolean(data.truncated),
      });
    }
    if (!openTabs.some((t) => t.id === id)) {
      openTabs.push({ id, kind: "file", path: rel, title: rel.split("/").pop() });
    }
    activateTab(id);
  }

  function getActiveFilePath() {
    const t = openTabs.find((x) => x.id === activeTabId && x.kind === "file");
    return t ? t.path : "";
  }

  // Collapsible Explorer Tree with clean vector icons & git indicators
  function buildTree(paths) {
    const root = { dirs: new Map(), files: [] };
    paths.forEach((rel) => {
      const parts = rel.split("/");
      let node = root;
      for (let i = 0; i < parts.length - 1; i++) {
        const seg = parts[i];
        if (!node.dirs.has(seg)) node.dirs.set(seg, { dirs: new Map(), files: [] });
        node = node.dirs.get(seg);
      }
      node.files.push({ name: parts[parts.length - 1], path: rel });
    });
    return root;
  }

  function renderTree(filter = "") {
    const box = $("file-tree");
    box.innerHTML = "";
    const needle = filter.trim().toLowerCase();
    const list = allFiles.filter((f) => !needle || f.toLowerCase().includes(needle));
    if (!list.length) {
      box.innerHTML = `<div class="faint" style="padding:10px 12px;font-size:11.5px">No files match.</div>`;
      return;
    }
    const forceOpen = Boolean(needle);
    const activePath = getActiveFilePath();
    const tree = buildTree(list.slice(0, 600));
    const frag = document.createDocumentFragment();

    function dirHasStatus(prefix) {
      for (const p of Object.keys(gitMap)) {
        if (p.startsWith(prefix + "/")) return gitMap[p];
      }
      return "";
    }

    function walk(node, prefix, depth) {
      for (const dname of Array.from(node.dirs.keys()).sort()) {
        const full = prefix ? `${prefix}/${dname}` : dname;
        const open = forceOpen || expandedDirs.has(full);
        const st = dirHasStatus(full);
        const row = document.createElement("div");
        row.className = `tree-row is-dir ${st === "M" ? "has-mod" : st ? "has-add" : ""}`;
        row.style.paddingLeft = `${6 + depth * 12}px`;
        row.innerHTML =
          `<span class="tree-chev">${Icons.svg(open ? "chevronDown" : "chevronRight", 11)}</span>` +
          `<span class="tree-folder">${Icons.svg(open ? "folderOpen" : "folder", 14)}</span>` +
          `<span class="tree-label">${Render.esc(dname)}</span>`;
        row.onclick = () => {
          if (expandedDirs.has(full)) expandedDirs.delete(full);
          else expandedDirs.add(full);
          renderTree($("file-filter").value);
        };
        frag.appendChild(row);
        if (open) walk(node.dirs.get(dname), full, depth + 1);
      }
      node.files.sort((a, b) => a.name.localeCompare(b.name)).forEach((f) => {
        const g = gitMap[f.path] || "";
        const row = document.createElement("div");
        row.className = `tree-row ${f.path === activePath ? "active" : ""} ${g === "M" ? "has-mod" : g ? "has-add" : ""}`;
        row.style.paddingLeft = `${21 + depth * 12}px`;
        row.title = f.path;
        row.innerHTML =
          `${Icons.fileIcon(f.name, 14)}` +
          `<span class="tree-label">${Render.esc(f.name)}</span>` +
          (g ? `<span class="g-dot ${Render.esc(g)}">${Render.esc(g)}</span>` : "");
        row.onclick = () => openFile(f.path);
        frag.appendChild(row);
      });
    }
    walk(tree, "", 0);
    box.appendChild(frag);
  }

  async function loadFiles() {
    const { ok, data } = await api("/api/files");
    if (!ok) return;
    allFiles = data.files || [];
    renderTree($("file-filter").value);
  }

  // Collapsible Per-File Diff Viewer (delegated to forge/web/static/diff_view.js)
  function renderDiff() {
    window.ForgeDiff.renderDiff({
      box: $("diff-list"),
      summaryEl: $("diff-summary"),
      hunks: lastDiffHunks,
      diffMode,
      collapsedFiles: collapsedDiffFiles,
      Icons,
      Render,
      api,
      toast,
      onRenderTabs: renderTabs,
      onMutated: (fpath) => {
        fileCache.delete(fpath);
        refreshDiff();
        refreshGit();
      },
    });
  }

  async function refreshDiff() {
    const { ok, data } = await api("/api/git/diff");
    lastDiffHunks = ok ? (data.hunks || []) : [];
    renderDiff();
  }

  // Git & Status
  async function loadStatus() {
    const { ok, data } = await api("/api/status");
    if (!ok) return;
    const s = data.settings;
    $("repo-badge").textContent = s.repo_name;
    currentMode = s.mode || "edit";
    $("mode-label").textContent = currentMode[0].toUpperCase() + currentMode.slice(1);
    sandboxes = s.sandboxes || ["host"];
    if (!sandboxes.includes(currentSandbox)) currentSandbox = sandboxes[0];
    $("sandbox-label").textContent = currentSandbox;
    $("sb-sandbox").textContent = currentSandbox;
    $("info-version").textContent = `v${s.version}`;
    $("info-sandboxes").textContent = sandboxes.join(", ");

    const badges = $("provider-badges");
    badges.innerHTML = "";
    Object.entries(s.providers || {}).forEach(([k, v]) => {
      const sp = document.createElement("span");
      sp.className = `chip ${v ? "ok" : ""}`;
      sp.textContent = `${k}: ${v ? "ready" : "unset"}`;
      badges.appendChild(sp);
    });
    setRunning(Boolean(data.running));
    $("chat-turns-badge").textContent = data.chat_turns ? `${data.chat_turns} turn${data.chat_turns === 1 ? "" : "s"}` : "";
    if (s.ollama_embed_model && !$("set-ollama-embed").value) {
      $("set-ollama-embed").value = s.ollama_embed_model;
    }
    if (data.pending_plan) showPlanApproval(data.pending_plan);
    if (data.pending_approval) showApproval(data.pending_approval);
  }

  async function refreshGit() {
    const { ok, data } = await api("/api/git/status");
    if (!ok) return;
    currentBranch = data.branch || "no-git";
    gitBranches = data.branches || [];
    $("branch-text").textContent = currentBranch;
    $("git-branch-label").textContent = currentBranch;
    $("sb-branch-txt").textContent = currentBranch;

    const files = data.files || [];
    gitMap = {};
    files.forEach((f) => {
      gitMap[f.path] = f.xy.includes("?") ? "U" : f.xy.includes("D") ? "D" : f.xy.includes("A") ? "A" : "M";
    });
    $("git-files-count").textContent = String(files.length);
    $("sb-changes-txt").textContent = `${files.length} change${files.length === 1 ? "" : "s"}`;
    const rc = $("git-rail-count");
    rc.textContent = String(files.length);
    rc.classList.toggle("hidden", files.length === 0);

    const box = $("git-files");
    box.innerHTML = files.length ? "" : `<div class="faint" style="padding:6px;font-size:11.5px">No changes.</div>`;
    files.forEach((f) => {
      const code = gitMap[f.path] || "M";
      const row = document.createElement("div");
      row.className = "git-row";
      row.title = f.staged === "yes" ? "Staged — click to unstage" : "Unstaged — click to stage";
      row.innerHTML = `${Icons.fileIcon(f.path, 13)}<span class="gr-path">${Render.esc(f.path)}</span><span class="g-dot ${code}">${code}</span>`;
      row.onclick = async () => {
        await api("/api/git/stage", { method: "POST", body: JSON.stringify({ path: f.path, unstage: f.staged === "yes" }) });
        refreshGit(); refreshDiff();
      };
      box.appendChild(row);
    });
    renderTree($("file-filter").value);
  }

  // History & Walkthrough
  async function refreshSessions() {
    const { ok, data } = await api("/api/sessions");
    const box = $("session-list");
    box.innerHTML = "";
    const sessions = ok ? (data.sessions || []) : [];
    if (!sessions.length) {
      box.innerHTML = `<div class="faint" style="padding:8px;font-size:11.5px">No sessions yet.</div>`;
      return;
    }
    sessions.forEach((s) => {
      const cls = s.status === "DONE" || s.status === "VERIFIED_PASS" ? "ok" : s.status === "FAILED" ? "err" : "warn";
      const el = document.createElement("div");
      el.className = "hist-row";
      el.innerHTML =
        `<div class="hist-top"><span class="pill-mini ${cls}">${Render.esc(s.status)}</span><span class="faint">${Render.esc((s.id || "").slice(0, 13))}</span></div>` +
        `<div class="hist-task" title="${Render.esc(s.task)}">${Render.esc(s.task)}</div>`;
      el.onclick = () => loadWalkthrough(s.id);
      box.appendChild(el);
    });
  }

  function renderWalkthrough(md, title) {
    lastWalkthroughRaw = md || "";
    $("wt-title").innerHTML = `<span class="cur">${Render.esc(title || "Walkthrough")}</span>`;
    $("walkthrough-view").innerHTML = md
      ? Render.renderMarkdown(md)
      : `<div class="empty-editor"><div class="empty-glyph">${Icons.svg("doc", 32)}</div><span class="muted">No Walkthrough saved for this session yet.</span></div>`;
  }
  renderWalkthrough("", "Walkthrough");

  async function loadWalkthrough(sid) {
    activeWalkthroughSessionId = sid;
    const { ok, data } = await api(`/api/walkthrough?session_id=${encodeURIComponent(sid)}`);
    renderWalkthrough(ok ? data.markdown : "", `Walkthrough · ${sid}`);
    openSpecialTab("walkthrough");
  }

  $("btn-wt-logs").onclick = async () => {
    const sid = activeWalkthroughSessionId || "";
    if (!sid) return toast("Select a session from History first.");
    const { ok, data } = await api(`/api/logs?session_id=${encodeURIComponent(sid)}`);
    if (!ok) return toast(data.error || "Failed to load trace logs.");
    const events = data.events || [];
    const lines = events.length
      ? events.map((ev) => `${String(ev.ts || "").slice(11, 19)} [${ev.event || "ev"}] ${JSON.stringify(ev.data || {})}`).join("\n")
      : "(no trace events recorded)";
    $("wt-title").innerHTML = `<span class="cur">${Render.esc(`Logs · ${sid}`)}</span>`;
    $("walkthrough-view").innerHTML = `<pre class="md-pre">${Render.esc(lines)}</pre>`;
    openSpecialTab("walkthrough");
  };

  async function refreshRules() {
    const { ok, data } = await api("/api/rules");
    if (!ok) return;
    $("memory-editor").value = data.memory_md || "";
    $("agents-editor").value = data.agents_md || "";
  }

  // Timeline
  function hideAgentEmpty() {
    const e = $("agent-empty");
    if (e) e.classList.add("hidden");
  }
  function setRunning(running) {
    $("run-status").classList.toggle("running", running);
    $("run-status-txt").textContent = running ? "Running" : "Idle";
    $("btn-run").classList.toggle("hidden", running);
    $("btn-cancel").classList.toggle("hidden", !running);
    $("steer-row").classList.toggle("hidden", !running);
  }
  function appendUser(text) {
    hideAgentEmpty();
    const d = document.createElement("div");
    d.className = "msg-user";
    d.textContent = text;
    $("timeline").appendChild(d);
    $("timeline").scrollTop = $("timeline").scrollHeight;
  }
  function appendStep(state, reason) {
    hideAgentEmpty();
    const d = document.createElement("div");
    d.className = "step-row";
    d.innerHTML = `<span class="step-tag">${Render.esc(state)}</span><span>${Render.esc(reason || "")}</span>`;
    $("timeline").appendChild(d);
    $("timeline").scrollTop = $("timeline").scrollHeight;
  }
  function appendTool(name, ok, ms, detail) {
    hideAgentEmpty();
    const wrap = document.createElement("div");
    wrap.className = "tool-pill";
    const head = document.createElement("button");
    head.className = "tool-head";
    head.innerHTML =
      `<span style="color:${ok ? "var(--ok)" : "var(--err)"}">${Icons.svg(ok ? "check" : "x", 11)}</span>` +
      `<span class="tool-name">${Render.esc(name)}</span>` +
      `<span class="tool-ms">${ms}ms</span>`;
    const body = document.createElement("pre");
    body.className = "tool-body";
    body.textContent = detail || "(no output)";
    head.onclick = () => wrap.classList.toggle("open");
    wrap.append(head, body);
    $("timeline").appendChild(wrap);
    $("timeline").scrollTop = $("timeline").scrollHeight;
  }
  function appendVerdict(v) {
    hideAgentEmpty();
    const ok = v.status === "VERIFIED_PASS";
    const d = document.createElement("div");
    d.className = `verdict-row ${ok ? "ok" : v.status === "FAILED" ? "err" : ""}`;
    d.innerHTML =
      `<div class="row" style="justify-content:space-between">` +
      `<span class="pill-mini ${ok ? "ok" : v.status === "FAILED" ? "err" : "warn"}">${Render.esc(v.status)}</span>` +
      `<span class="faint mono" style="font-size:10.5px">${Number(v.total_tokens || 0)} tok · ${Number(v.wall_time_seconds || 0).toFixed(1)}s</span>` +
      `</div><div style="font-size:12px">${Render.esc(v.reason || "")}</div>`;
    if (v.session_id) {
      const btn = document.createElement("button");
      btn.className = "btn sm ghost";
      btn.style.alignSelf = "flex-start";
      btn.innerHTML = `${Icons.svg("doc", 11)}Walkthrough`;
      btn.onclick = () => loadWalkthrough(v.session_id);
      d.appendChild(btn);
    }
    $("timeline").appendChild(d);
    $("timeline").scrollTop = $("timeline").scrollHeight;
  }
  function showPlanApproval(p) {
    $("plan-summary").textContent = p.summary || "";
    $("plan-steps-edit").value = (p.steps || []).join("\n");
    $("plan-card").classList.remove("hidden");
  }
  function showApproval(a) {
    pendingApprovalId = a.id;
    $("approval-cmd").textContent = a.command;
    $("approval-reason").textContent = a.reason;
    $("approval-card").classList.remove("hidden");
  }
  function renderChips() {
    const box = $("context-chips");
    box.innerHTML = "";
    contextChips.forEach((c, i) => {
      const sp = document.createElement("span");
      sp.className = "chip rm";
      sp.innerHTML = `${Render.esc(c)} ${Icons.svg("x", 9)}`;
      sp.onclick = () => { contextChips.splice(i, 1); renderChips(); };
      box.appendChild(sp);
    });
  }

  // SSE
  function connectSSE() {
    const es = new EventSource("/api/events");
    es.addEventListener("run_started", (e) => {
      setRunning(true); resetStream();
      appendUser(JSON.parse(e.data).data.task);
    });
    es.addEventListener("state", (e) => {
      const d = JSON.parse(e.data).data;
      appendStep(d.state, d.reason);
    });
    es.addEventListener("token", (e) => {
      hideAgentEmpty();
      if (!streamEl) {
        streamEl = document.createElement("div");
        streamEl.className = "stream-prose";
        $("timeline").appendChild(streamEl);
      }
      streamBuffer += JSON.parse(e.data).data.delta;
      if (streamRafId === null) {
        streamRafId = requestAnimationFrame(flushStreamRender);
      }
    });
    es.addEventListener("tool", (e) => {
      resetStream();
      const d = JSON.parse(e.data).data;
      appendTool(d.name, d.ok, d.duration_ms, d.detail);
    });
    es.addEventListener("verify", (e) => {
      resetStream();
      const d = JSON.parse(e.data).data;
      appendTool(`verify (${d.status})`, d.status === "VERIFIED_PASS", 0, d.reason);
    });
    es.addEventListener("plan_approval_needed", (e) => showPlanApproval(JSON.parse(e.data).data));
    es.addEventListener("plan_approval_resolved", () => $("plan-card").classList.add("hidden"));
    es.addEventListener("approval_needed", (e) => showApproval(JSON.parse(e.data).data));
    es.addEventListener("approval_resolved", () => $("approval-card").classList.add("hidden"));
    es.addEventListener("verdict", (e) => {
      resetStream();
      const d = JSON.parse(e.data).data;
      appendVerdict(d);
      if (d.session_id) loadWalkthrough(d.session_id);
      refreshGit(); refreshDiff();
    });
    es.addEventListener("error", (e) => {
      if (e.data) appendTool("error", false, 0, JSON.parse(e.data).data.message);
    });
    es.addEventListener("run_finished", () => {
      resetStream();
      setRunning(false);
      $("plan-card").classList.add("hidden");
      $("approval-card").classList.add("hidden");
      loadStatus();
    });
    es.addEventListener("chat_reset", () => {
      resetStream();
      $("chat-turns-badge").textContent = "";
      const empty = $("agent-empty");
      $("timeline").innerHTML = "";
      if (empty) { $("timeline").appendChild(empty); empty.classList.remove("hidden"); }
    });
    es.addEventListener("parallel_started", (e) => {
      const d = JSON.parse(e.data).data;
      parallelById.clear();
      $("parallel-results").innerHTML = `<div class="muted">Running ${d.count} isolated worktree task(s)…</div>`;
    });
    es.addEventListener("parallel_progress", (e) => {
      const item = JSON.parse(e.data).data;
      parallelById.set(item.id, item);
      renderParallelResults(Array.from(parallelById.values()));
    });
    es.addEventListener("parallel_finished", (e) => {
      const d = JSON.parse(e.data).data;
      renderParallelResults(d.results || []);
      toast("Parallel worktree batch finished");
    });
  }

  function renderParallelResults(results) {
    const box = $("parallel-results");
    box.innerHTML = "";
    results.forEach((it) => {
      const ok = it.status === "VERIFIED_PASS";
      const d = document.createElement("div");
      d.className = `verdict-row ${ok ? "ok" : ""}`;
      d.innerHTML = `<div class="row" style="justify-content:space-between"><span class="row"><span class="pill-mini ${ok ? "ok" : "warn"}">${Render.esc(it.status)}</span><span class="mono">${Render.esc(it.id)}</span></span><span class="faint mono">${it.wall_time_seconds}s</span></div><div class="muted" style="font-size:12px">${Render.esc(it.task)} — ${Render.esc(it.reason)}</div>`;
      box.appendChild(d);
    });
  }

  // Command Palette
  const commands = [
    { label: "Toggle Dark / Light Theme", run: () => $("btn-theme").click() },
    { label: "Toggle Explorer Sidebar", run: () => $("btn-toggle-side").click() },
    { label: "Toggle Agent Panel", run: () => $("btn-toggle-agent").click() },
    { label: "Toggle Terminal", run: () => $("btn-terminal").click() },
    { label: "Open Diff & Hunks", run: () => openSpecialTab("diff") },
    { label: "Open Walkthrough", run: () => openSpecialTab("walkthrough") },
    { label: "Open Parallel Worktrees", run: () => openSpecialTab("parallel") },
    { label: "Open Rules & Memory", run: () => openSpecialTab("rules") },
    { label: "Open Settings", run: () => openSettings() },
    { label: "Check for Updates", run: () => $("btn-update").click() },
  ];

  function openPalette() {
    $("palette-modal").classList.remove("hidden");
    $("palette-input").value = "";
    paletteIdx = 0;
    renderPalette("");
    $("palette-input").focus();
  }
  function renderPalette(q) {
    const needle = q.trim().toLowerCase();
    const mc = commands.filter((c) => !needle || c.label.toLowerCase().includes(needle)).map((c) => ({ ...c, kind: "cmd" }));
    const mf = allFiles.filter((f) => !needle || f.toLowerCase().includes(needle)).slice(0, 28).map((f) => ({ label: f, kind: "file", run: () => openFile(f) }));
    paletteItems = [...mc, ...mf];
    if (paletteIdx >= paletteItems.length) paletteIdx = 0;
    const ul = $("palette-list");
    ul.innerHTML = "";
    paletteItems.forEach((it, idx) => {
      const li = document.createElement("li");
      if (idx === paletteIdx) li.className = "sel";
      const ico = it.kind === "cmd" ? Icons.svg("bolt", 13) : Icons.fileIcon(it.label.split("/").pop(), 13);
      li.innerHTML = `<span class="pal-l">${ico}<span>${Render.esc(it.label)}</span></span><span class="faint" style="font-size:10.5px">${it.kind === "cmd" ? "Command" : "File"}</span>`;
      li.onclick = () => { $("palette-modal").classList.add("hidden"); it.run(); };
      ul.appendChild(li);
    });
  }

  // Bindings
  $("cmd-trigger").onclick = openPalette;
  $("sc-palette").onclick = openPalette;
  $("sc-search").onclick = () => { switchSide("search"); $("search-input").focus(); };
  $("sc-diff").onclick = () => openSpecialTab("diff");
  $("sc-term").onclick = () => $("btn-terminal").click();
  $("tb-branch-btn").onclick = () => switchSide("git");
  $("sb-branch").onclick = () => switchSide("git");
  $("sb-changes").onclick = () => openSpecialTab("diff");
  $("btn-side-open-diff").onclick = () => openSpecialTab("diff");

  $("palette-input").addEventListener("input", (e) => { paletteIdx = 0; renderPalette(e.target.value); });
  $("palette-input").addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") { e.preventDefault(); paletteIdx = Math.min(paletteItems.length - 1, paletteIdx + 1); renderPalette($("palette-input").value); }
    if (e.key === "ArrowUp") { e.preventDefault(); paletteIdx = Math.max(0, paletteIdx - 1); renderPalette($("palette-input").value); }
    if (e.key === "Enter" && paletteItems[paletteIdx]) { $("palette-modal").classList.add("hidden"); paletteItems[paletteIdx].run(); }
  });
  $("palette-modal").onclick = (e) => { if (e.target.id === "palette-modal") $("palette-modal").classList.add("hidden"); };

  $("file-filter").addEventListener("input", (e) => renderTree(e.target.value));
  $("btn-collapse-tree").onclick = () => { expandedDirs.clear(); renderTree($("file-filter").value); };
  $("btn-refresh-files").onclick = loadFiles;
  $("btn-refresh-git").onclick = refreshGit;
  $("btn-refresh-sessions").onclick = refreshSessions;
  $("btn-refresh-diff").onclick = refreshDiff;
  $("diff-mode-unified").onclick = () => { diffMode = "unified"; $("diff-mode-unified").classList.add("active"); $("diff-mode-sbs").classList.remove("active"); renderDiff(); };
  $("diff-mode-sbs").onclick = () => { diffMode = "sbs"; $("diff-mode-sbs").classList.add("active"); $("diff-mode-unified").classList.remove("active"); renderDiff(); };

  const attachActive = () => {
    const p = getActiveFilePath();
    if (!p) return toast("Open a file first.");
    const ref = `@${p}`;
    if (!contextChips.includes(ref)) { contextChips.push(ref); renderChips(); toast(`Attached ${ref}`); }
  };
  $("btn-attach-active").onclick = attachActive;
  $("btn-add-chip").onclick = attachActive;
  $("btn-copy-file").onclick = () => {
    const p = getActiveFilePath();
    if (p && fileCache.has(p)) navigator.clipboard.writeText(fileCache.get(p).content).then(() => toast("Copied"));
  };
  $("btn-copy-wt").onclick = () => navigator.clipboard.writeText(lastWalkthroughRaw).then(() => toast("Copied Markdown"));
  $("btn-edit-mode").onclick = () => {
    if (!getActiveFilePath()) return toast("Open a file first.");
    editMode = !editMode;
    syncEditModeUI();
    if (editMode && ideCtrl) ideCtrl.focus();
  };
  $("btn-save-file").onclick = saveActiveFile;
  ideCtrl = window.ForgeIDE.initIDEFeatures({
    $,
    api,
    Render,
    toast,
    getActiveFilePath,
    onFileDirty: (rel) => {
      dirtyFiles.add(rel);
      syncEditModeUI();
      renderTabs();
    },
    onSaveFile: saveActiveFile,
    onJumpToFileLine: jumpToFileLine,
    onRenamed: (appliedFiles, oldName, newName, totalEdits) => {
      appliedFiles.forEach((p) => fileCache.delete(p));
      const active = getActiveFilePath();
      if (active && appliedFiles.includes(active)) openFile(active);
      refreshGit();
      refreshDiff();
      toast(`Renamed ${oldName} → ${newName} (${totalEdits} edits)`);
    },
  });
  $("code-editor").addEventListener("input", () => {
    const rel = getActiveFilePath();
    if (!rel) return;
    dirtyFiles.add(rel);
    syncEditOverlay();
    syncEditModeUI();
    renderTabs();
  });
  $("code-editor").addEventListener("scroll", () => {
    const ed = $("code-editor");
    $("code-edit-hl").scrollTop = ed.scrollTop;
    $("code-edit-hl").scrollLeft = ed.scrollLeft;
    $("code-edit-gutter").scrollTop = ed.scrollTop;
  });
  $("code-editor").addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
      e.preventDefault();
      saveActiveFile();
      return;
    }
    if (e.key === "Tab") {
      e.preventDefault();
      const ed = $("code-editor");
      const start = ed.selectionStart;
      const end = ed.selectionEnd;
      ed.value = ed.value.slice(0, start) + "    " + ed.value.slice(end);
      ed.selectionStart = ed.selectionEnd = start + 4;
      const rel = getActiveFilePath();
      if (!rel) return;
      dirtyFiles.add(rel);
      syncEditOverlay();
      syncEditModeUI();
      renderTabs();
    }
  });
  $("btn-new-chat").onclick = async () => {
    const emptyClone = $("agent-empty");
    await api("/api/chat/new", { method: "POST" });
    if (emptyClone) emptyClone.classList.remove("hidden");
    toast("Started new conversation");
  };

  // Custom composer dropdowns & toggles
  $("btn-mode-pick").onclick = (e) => {
    e.stopPropagation();
    showPopover(
      e.currentTarget,
      [
        { value: "edit", label: "Edit", selected: currentMode === "edit" },
        { value: "ask", label: "Ask (read-only)", selected: currentMode === "ask" },
        { value: "auto", label: "Auto", selected: currentMode === "auto" },
        { value: "plan_only", label: "Plan only", selected: currentMode === "plan_only" },
      ],
      (v) => {
        currentMode = v;
        $("mode-label").textContent = v === "plan_only" ? "Plan only" : v[0].toUpperCase() + v.slice(1);
      },
      true
    );
  };
  $("btn-sandbox-pick").onclick = (e) => {
    e.stopPropagation();
    showPopover(
      e.currentTarget,
      sandboxes.map((s) => ({ value: s, label: s, selected: currentSandbox === s })),
      (v) => {
        currentSandbox = v;
        $("sandbox-label").textContent = v;
        $("sb-sandbox").textContent = v;
      },
      true
    );
  };
  $("btn-plan-gate").onclick = () => {
    planGate = !planGate;
    $("btn-plan-gate").classList.toggle("on", planGate);
  };
  $("btn-toggle-verify").onclick = () => {
    const hidden = $("verify-row").classList.toggle("hidden");
    $("btn-toggle-verify").classList.toggle("on", !hidden);
    if (!hidden) $("verify-input").focus();
  };

  $("btn-branch-pick").onclick = (e) => {
    e.stopPropagation();
    if (!gitBranches.length) return toast("No branches found.");
    showPopover(
      e.currentTarget,
      gitBranches.map((b) => ({ value: b, label: b, selected: b === currentBranch })),
      async (branch) => {
        const r = await api("/api/git/checkout", { method: "POST", body: JSON.stringify({ branch }) });
        toast(r.data.ok ? `Switched to ${branch}` : r.data.output);
        fileCache.clear();
        refreshGit(); refreshDiff();
      },
      false
    );
  };

  document.querySelectorAll(".starter-item").forEach((b) => {
    b.onclick = () => {
      $("task-input").value = b.dataset.prompt || "";
      if (b.dataset.mode) {
        currentMode = b.dataset.mode;
        $("mode-label").textContent = currentMode[0].toUpperCase() + currentMode.slice(1);
      }
      startAgent(Boolean(b.dataset.plan));
    };
  });

  $("btn-do-search").onclick = async () => {
    const q = $("search-input").value.trim();
    if (!q) return;
    const { data } = await api(`/api/search?q=${encodeURIComponent(q)}`);
    const hits = data.matches || [];
    $("search-meta").textContent = `${hits.length} match${hits.length === 1 ? "" : "es"}${data.truncated ? " (truncated)" : ""}`;
    const box = $("search-results");
    box.innerHTML = "";
    hits.forEach((m) => {
      const el = document.createElement("div");
      el.className = "search-hit";
      el.innerHTML = `<span class="sh-path">${Render.esc(m.path)}:${m.line}</span><span class="sh-txt">${Render.esc(m.text)}</span>`;
      el.onclick = () => openFile(m.path);
      box.appendChild(el);
    });
  };
  $("search-input").addEventListener("keydown", (e) => { if (e.key === "Enter") $("btn-do-search").click(); });

  $("btn-do-semantic").onclick = async () => {
    const q = $("search-input").value.trim();
    if (!q) return;
    $("search-meta").textContent = "Searching…";
    const { data } = await api(`/api/semantic?q=${encodeURIComponent(q)}`);
    const hits = data.results || [];
    $("search-meta").textContent = `${hits.length} semantic hit${hits.length === 1 ? "" : "s"}`;
    const box = $("search-results");
    box.innerHTML = "";
    hits.forEach((r) => {
      const el = document.createElement("div");
      el.className = "search-hit";
      el.innerHTML = `<span class="sh-path">${Render.esc(r.path)}</span><span class="sh-txt">score ${r.score}</span>`;
      el.onclick = () => openFile(r.path);
      box.appendChild(el);
    });
  };

  async function startAgent(forcePlanOnly) {
    const task = $("task-input").value.trim();
    if (!task) return toast("Enter a task first.");
    const isPlanOnly = forcePlanOnly || currentMode === "plan_only";
    const r = await api("/api/run", {
      method: "POST",
      body: JSON.stringify({
        task,
        mode: currentMode === "plan_only" ? "edit" : currentMode,
        sandbox: currentSandbox,
        verify_command: $("verify-input").value.trim(),
        approve_plan: planGate,
        plan_only: isPlanOnly,
        context_refs: contextChips,
      }),
    });
    if (!r.ok) toast(r.data.error || r.data.message);
    else $("task-input").value = "";
  }
  $("btn-run").onclick = () => startAgent(false);
  $("btn-cancel").onclick = () => api("/api/cancel", { method: "POST" });
  $("task-input").addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); startAgent(false); }
  });
  $("btn-steer").onclick = async () => {
    const v = $("steer-input").value.trim();
    if (!v) return;
    await api("/api/steer", { method: "POST", body: JSON.stringify({ instruction: v }) });
    $("steer-input").value = "";
  };
  $("btn-approve-plan").onclick = async () => {
    const steps = $("plan-steps-edit").value.split("\n").map((s) => s.trim()).filter(Boolean);
    const r = await api("/api/plan/decision", { method: "POST", body: JSON.stringify({ approved: true, steps }) });
    if (!r.ok) toast((r.data && (r.data.error || r.data.message)) || "Failed to approve plan");
  };
  $("btn-reject-plan").onclick = async () => {
    const r = await api("/api/plan/decision", { method: "POST", body: JSON.stringify({ approved: false }) });
    if (!r.ok) toast((r.data && (r.data.error || r.data.message)) || "Failed to reject plan");
  };
  document.querySelectorAll(".apr-btn").forEach((b) => {
    b.onclick = async () => {
      const r = await api("/api/approval/decision", { method: "POST", body: JSON.stringify({ id: pendingApprovalId, decision: b.dataset.decision }) });
      if (!r.ok) toast((r.data && (r.data.error || r.data.message)) || "Failed to submit approval");
    };
  });

  $("btn-commit").onclick = async () => {
    const r = await api("/api/git/commit", { method: "POST", body: JSON.stringify({ message: $("commit-msg").value.trim() }) });
    toast(r.data.ok ? "Committed" : (r.data.output || r.data.error));
    if (r.data.ok) $("commit-msg").value = "";
    refreshGit();
  };
  $("btn-push").onclick = async () => {
    if (!confirm("Approve `git push -u origin HEAD`?")) return;
    const r = await api("/api/git/push", { method: "POST", body: JSON.stringify({ approved: true }) });
    toast(r.data.ok ? "Pushed" : (r.data.output || r.data.error));
  };
  $("btn-pr").onclick = async () => {
    const title = $("pr-title").value.trim();
    if (!title) return toast("Enter PR title.");
    if (!confirm(`Create GitHub PR: "${title}"?`)) return;
    const r = await api("/api/git/pr", { method: "POST", body: JSON.stringify({ title, body: "Created via Forge IDE.", approved: true }) });
    toast(r.data.ok ? "PR created" : (r.data.output || r.data.error));
  };
  const refreshConflicts = async () => {
    const { ok, data } = await api("/api/git/conflicts");
    const box = $("git-conflicts-box");
    const list = $("git-conflicts-list");
    const files = ok ? data.files || [] : [];
    box.classList.toggle("hidden", !files.length);
    list.innerHTML = "";
    files.forEach((fp) => {
      const row = document.createElement("div");
      row.className = "row";
      row.style.justifyContent = "space-between";
      row.innerHTML = `<span class="mono" style="font-size:10.5px;overflow:hidden;text-overflow:ellipsis">${Render.esc(fp)}</span><span class="row" style="gap:2px"><button class="btn sm ghost" data-strat="ours">Ours</button><button class="btn sm ghost" data-strat="theirs">Theirs</button></span>`;
      row.querySelectorAll("button").forEach((btn) => {
        btn.onclick = async () => {
          const strat = btn.dataset.strat;
          if (!confirm(`Resolve conflict in ${fp} using "${strat}"?`)) return;
          const res = await api("/api/git/conflict/resolve", { method: "POST", body: JSON.stringify({ path: fp, strategy: strat, approved: true }) });
          toast(res.data.output || res.data.error || "Updated");
          fileCache.delete(fp);
          refreshConflicts(); refreshGit(); refreshDiff();
        };
      });
      list.appendChild(row);
    });
  };
  $("btn-git-fetch").onclick = async () => {
    const r = await api("/api/git/fetch", { method: "POST" });
    toast(r.data.ok ? (r.data.output || "Fetched") : (r.data.output || r.data.error));
    refreshGit();
  };
  $("btn-git-pull").onclick = async () => {
    const r = await api("/api/git/pull", { method: "POST", body: JSON.stringify({ ff_only: true }) });
    toast(r.data.ok ? (r.data.output || "Pulled") : (r.data.output || r.data.error));
    fileCache.clear();
    refreshGit(); refreshDiff(); refreshConflicts();
  };
  $("btn-git-stash").onclick = async () => {
    const r = await api("/api/git/stash", { method: "POST", body: JSON.stringify({ action: "push", message: "forge-ide" }) });
    toast(r.data.ok ? (r.data.output || "Stashed") : (r.data.output || r.data.error));
    fileCache.clear();
    refreshGit(); refreshDiff();
  };
  $("btn-git-pop").onclick = async () => {
    const r = await api("/api/git/stash", { method: "POST", body: JSON.stringify({ action: "pop" }) });
    toast(r.data.ok ? (r.data.output || "Stash popped") : (r.data.output || r.data.error));
    fileCache.clear();
    refreshGit(); refreshDiff(); refreshConflicts();
  };
  $("btn-git-clone").onclick = async () => {
    const url = $("clone-url").value.trim();
    if (!url) return toast("Enter a GitHub https:// or git@ URL.");
    const r = await api("/api/git/clone", { method: "POST", body: JSON.stringify({ url }) });
    toast(r.data.ok ? r.data.output : (r.data.error || r.data.output));
    if (r.data.ok) $("clone-url").value = "";
  };
  const loadGitHubItems = async (kind) => {
    const box = $("gh-items-list");
    box.classList.remove("hidden");
    box.innerHTML = `<div class="faint" style="font-size:11px">Loading ${Render.esc(kind)}…</div>`;
    const { ok, data } = await api(`/api/github/list?kind=${encodeURIComponent(kind)}`);
    if (!ok || !data.ok) {
      box.innerHTML = `<div class="muted" style="font-size:11px">${Render.esc((data && data.error) || "gh unavailable")}</div>`;
      return;
    }
    const items = data.items || [];
    if (!items.length) {
      box.innerHTML = `<div class="faint" style="font-size:11px">No ${Render.esc(kind)} found.</div>`;
      return;
    }
    box.innerHTML = items.map((it) => {
      const label = kind === "runs"
        ? `${it.conclusion || it.status || "?"} · ${it.displayTitle || it.workflowName || "run"}`
        : `#${Number(it.number || 0)} ${it.title || ""}`;
      const href = String(it.url || "").startsWith("https://") ? Render.esc(it.url) : "#";
      return `<a href="${href}" target="_blank" rel="noreferrer" class="search-hit" style="text-decoration:none"><span class="sh-txt">${Render.esc(label)}</span></a>`;
    }).join("");
  };
  $("btn-gh-prs").onclick = () => loadGitHubItems("prs");
  $("btn-gh-issues").onclick = () => loadGitHubItems("issues");
  $("btn-gh-runs").onclick = () => loadGitHubItems("runs");

  $("btn-run-parallel").onclick = async () => {
    const lines = $("parallel-input").value.split("\n").map((s) => s.trim()).filter(Boolean);
    if (!lines.length) return toast("Add at least 1 task line.");
    const r = await api("/api/parallel", { method: "POST", body: JSON.stringify({ tasks: lines.map((t, i) => ({ id: `wt_${i + 1}`, task: t })) }) });
    if (!r.ok) return toast(r.data.message || r.data.error || "Failed to start parallel batch");
    toast(r.data.message || "Parallel batch started");
    $("parallel-results").innerHTML = `<div class="muted">Running ${lines.length} isolated worktree task(s)… streaming progress via SSE.</div>`;
  };

  $("btn-save-rules").onclick = async () => {
    const r1 = await api("/api/rules", { method: "POST", body: JSON.stringify({ target: "memory_md", content: $("memory-editor").value }) });
    const r2 = await api("/api/rules", { method: "POST", body: JSON.stringify({ target: "agents_md", content: $("agents-editor").value }) });
    if (!r1.ok || !r2.ok) {
      const err = (!r1.ok && r1.data && r1.data.error) || (!r2.ok && r2.data && r2.data.error) || "Failed to save rules";
      return toast(err);
    }
    toast("Saved rules & memory.");
  };

  // Terminal (delegated to forge/web/static/terminal_ui.js)
  terminalCtrl = window.ForgeTerminal.initTerminal($, api);

  // Settings
  const loadProviderStatus = async () => {
    const { ok, data } = await api("/api/providers/status");
    if (!ok) return;
    if (data.provider_order && !$("set-provider-order").value) {
      $("set-provider-order").value = data.provider_order.join(",");
    }
    if (data.default_model && !$("set-default-model").value) {
      $("set-default-model").value = data.default_model;
    }
    if (data.fast_model && !$("set-fast-model").value) {
      $("set-fast-model").value = data.fast_model;
    }
    const badges = $("provider-badges");
    const existing = badges.querySelector(".ollama-live-chip");
    if (existing) existing.remove();
    const chip = document.createElement("span");
    chip.className = `chip ollama-live-chip ${data.ollama_reachable ? "ok" : ""}`;
    chip.textContent = data.ollama_reachable
      ? `ollama server: online (${(data.ollama_models || []).length} models)`
      : "ollama server: offline";
    badges.appendChild(chip);
  };
  const openSettings = () => { loadStatus(); loadProviderStatus(); $("settings-modal").classList.remove("hidden"); };
  $("btn-settings").onclick = openSettings;
  $("rail-settings").onclick = openSettings;
  $("btn-close-settings").onclick = () => $("settings-modal").classList.add("hidden");
  $("settings-modal").onclick = (e) => { if (e.target.id === "settings-modal") $("settings-modal").classList.add("hidden"); };
  document.querySelectorAll(".set-nav-btn").forEach((b) => {
    b.onclick = () => {
      document.querySelectorAll(".set-nav-btn").forEach((x) => x.classList.toggle("active", x === b));
      document.querySelectorAll(".set-pane").forEach((p) => p.classList.toggle("active", p.id === `set-${b.dataset.set}`));
    };
  });
  $("btn-save-settings").onclick = async () => {
    const values = {
      GROQ_API_KEY: $("set-groq").value,
      GEMINI_API_KEY: $("set-gemini").value,
      OPENROUTER_API_KEY: $("set-openrouter").value,
      OPENAI_API_KEY: $("set-openai").value,
      ANTHROPIC_API_KEY: $("set-anthropic").value,
      OLLAMA_MODEL: $("set-ollama").value,
      OLLAMA_EMBED_MODEL: $("set-ollama-embed").value,
      PROVIDER_ORDER: $("set-provider-order").value,
      DEFAULT_MODEL: $("set-default-model").value,
      FAST_MODEL: $("set-fast-model").value,
    };
    const r = await api("/api/settings", { method: "POST", body: JSON.stringify({ values }) });
    $("settings-msg").textContent = r.data.ok ? `Saved: ${(r.data.updated_keys || []).join(", ")}` : (r.data.error || "No changes");
    if (r.data.ok) {
      loadStatus();
      ["set-groq", "set-gemini", "set-openrouter", "set-openai", "set-anthropic"].forEach((id) => ($(id).value = ""));
    }
  };

  $("btn-update").onclick = async () => {
    const { data } = await api("/api/update-check");
    $("update-dot").classList.toggle("hidden", !data.update_available);
    toast(data.update_available ? `Update available: v${data.latest_version}` : `Forge v${data.current_version} — ${data.note || "up to date"}`);
  };

  // Shortcuts
  window.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && (e.key.toLowerCase() === "k" || e.key.toLowerCase() === "p")) { e.preventDefault(); openPalette(); }
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "b") { e.preventDefault(); $("btn-toggle-side").click(); }
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "e" && getActiveFilePath()) { e.preventDefault(); $("btn-edit-mode").click(); }
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "i" && getActiveFilePath()) { e.preventDefault(); if (ideCtrl) ideCtrl.openInlineEdit(); }
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s" && editMode) { e.preventDefault(); saveActiveFile(); }
    if ((e.ctrlKey || e.metaKey) && e.shiftKey && e.key.toLowerCase() === "f") { e.preventDefault(); switchSide("search"); $("search-input").focus(); }
    if ((e.ctrlKey || e.metaKey) && e.key === "`") { e.preventDefault(); $("btn-terminal").click(); }
    if (e.key === "Escape") { $("palette-modal").classList.add("hidden"); $("settings-modal").classList.add("hidden"); $("rename-modal").classList.add("hidden"); $("inline-edit-modal").classList.add("hidden"); closePopover(); }
  });

  // Boot
  if (window.innerWidth <= 640) {
    $("sidebar").classList.add("hidden");
    $("split-left").classList.add("hidden");
    $("btn-toggle-side").classList.remove("active");
    $("agent-panel").classList.add("hidden");
    $("split-right").classList.add("hidden");
    $("btn-toggle-agent").classList.remove("active");
  }
  loadStatus();
  loadFiles();
  refreshGit();
  refreshConflicts();
  refreshDiff();
  refreshParallelStatus();
  connectSSE();
})();
