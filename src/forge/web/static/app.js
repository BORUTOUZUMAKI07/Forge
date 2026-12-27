(() => {
  const $ = (id) => document.getElementById(id);
  const Icons = window.ForgeIcons;
  const Render = window.ForgeRender;

  // Hydrate inline SVG icons
  document.querySelectorAll("[data-icon]").forEach((el) => {
    el.innerHTML = Icons.svg(el.dataset.icon, Number(el.dataset.size || 14));
  });

  // Theme (persisted)
  let cmEditor = null;
  let xtermInst = null;
  let termMode = "policy";
  let ptyPollTimer = null;
  let aiTabEnabled = false;
  let aiCompleteTimer = null;
  let aiCompleteSeq = 0;
  let renameTargetSym = "";
  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    localStorage.setItem("forge_theme", theme);
    $("theme-ico").innerHTML = Icons.svg(theme === "dark" ? "sun" : "moon", 14);
    if (cmEditor) cmEditor.setTheme(theme);
    if (xtermInst) xtermInst.setTheme(theme);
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
  let termHistory = [];
  let termHistIdx = -1;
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
    if (window.ForgeCM6) {
      ensureCM6(cached.content, cached.lang);
      cmEditor.setDiagnostics([]);
    } else {
      syncEditOverlay(true);
    }
    syncEditModeUI();
  }

  async function jumpToFileLine(rel, lineNo = 1, col = 0) {
    await openFile(rel);
    editMode = true;
    syncEditModeUI();
    if (cmEditor) cmEditor.jumpToLine(lineNo, col);
  }

  async function jumpToDefinition(sym) {
    const cur = getActiveFilePath();
    const { ok, data } = await api(
      `/api/ide/definition?name=${encodeURIComponent(sym)}&path=${encodeURIComponent(cur)}`
    );
    if (!ok || !data.definitions || !data.definitions.length) {
      return toast(`No definition found for ${sym}`);
    }
    const target = data.definitions[0];
    await jumpToFileLine(target.path, target.line, 0);
    toast(`${sym} → ${target.path}:${target.line}`);
  }

  async function showReferences(sym) {
    const strip = $("diag-strip");
    const { ok, data } = await api(`/api/ide/references?name=${encodeURIComponent(sym)}`);
    const refs = ok ? (data.references || []) : [];
    strip.classList.remove("hidden");
    if (!refs.length) {
      strip.innerHTML = `<div class="diag-row"><span class="diag-tag">REF</span><span>No references found for ${Render.esc(sym)}</span></div>`;
      return;
    }
    strip.innerHTML = refs
      .slice(0, 40)
      .map(
        (r) =>
          `<div class="diag-row ref-row" data-ref-path="${Render.esc(r.path)}" data-ref-line="${Number(r.line || 1)}" data-ref-col="${Number(r.col || 0)}">` +
          `<span class="diag-tag" style="color:${r.kind === "def" ? "var(--ok)" : "var(--accent)"}">${Render.esc((r.kind || "ref").toUpperCase())}</span>` +
          `<span>${Render.esc(r.path)}:${Number(r.line || 1)}</span>` +
          `</div>`
      )
      .join("");
    strip.querySelectorAll(".ref-row").forEach((row) => {
      row.onclick = () =>
        jumpToFileLine(row.dataset.refPath, Number(row.dataset.refLine || 1), Number(row.dataset.refCol || 0));
    });
  }

  function openRenameModal(sym) {
    renameTargetSym = sym;
    $("rename-old-label").textContent = sym;
    $("rename-new-input").value = sym;
    $("rename-preview").textContent = "Enter a new name and click Preview.";
    $("btn-rename-apply").disabled = true;
    $("rename-modal").classList.remove("hidden");
    $("rename-new-input").focus();
    $("rename-new-input").select();
  }

  function ensureCM6(content, lang) {
    if (!window.ForgeCM6) return null;
    if (!cmEditor) {
      cmEditor = window.ForgeCM6.createEditor($("cm6-host"), {
        doc: content,
        lang,
        theme: document.documentElement.getAttribute("data-theme") || "dark",
        onChange: () => {
          const rel = getActiveFilePath();
          if (!rel) return;
          dirtyFiles.add(rel);
          syncEditModeUI();
          renderTabs();
        },
        onSave: () => saveActiveFile(),
        onDefinition: (sym) => jumpToDefinition(sym),
        onReferences: (sym) => showReferences(sym),
        onRename: (sym) => openRenameModal(sym),
        onCompleteRequest: ({ prefix, suffix, pos }) => {
          if (!aiTabEnabled) return;
          clearTimeout(aiCompleteTimer);
          const seq = ++aiCompleteSeq;
          const rel = getActiveFilePath();
          if (!rel) return;
          aiCompleteTimer = setTimeout(async () => {
            const { ok, data } = await api("/api/ide/complete", {
              method: "POST",
              body: JSON.stringify({ path: rel, prefix, suffix }),
            });
            if (seq === aiCompleteSeq && ok && data.completion && cmEditor) {
              cmEditor.setGhostText(data.completion, pos);
            }
          }, 650);
        },
      });
    } else {
      cmEditor.setLang(lang);
      cmEditor.setValue(content);
    }
    return cmEditor;
  }

  function getEditorValue() {
    return cmEditor ? cmEditor.getValue() : $("code-editor").value;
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
    runDiagnostics(rel, true);
  }

  async function runDiagnostics(rel, quietOk = false) {
    const strip = $("diag-strip");
    if (!rel) return;
    const { ok, data } = await api(`/api/diagnostics?path=${encodeURIComponent(rel)}`);
    if (!ok) {
      strip.classList.remove("hidden");
      strip.innerHTML = `<div class="diag-row sev-1"><span class="diag-tag">ERR</span><span>${Render.esc(data.error || "Diagnostics failed")}</span></div>`;
      return;
    }
    const items = data.diagnostics || [];
    if (cmEditor) cmEditor.setDiagnostics(items);
    if (!items.length) {
      if (quietOk) { strip.classList.add("hidden"); return; }
      strip.classList.remove("hidden");
      strip.innerHTML = `<div class="diag-row"><span class="diag-tag" style="color:var(--ok)">OK</span><span>0 issues (${Render.esc(data.engine || "lsp")}${data.server ? " · " + Render.esc(data.server) : ""})</span></div>`;
      return;
    }
    strip.classList.remove("hidden");
    strip.innerHTML = items.slice(0, 20).map((d) =>
      `<div class="diag-row sev-${Number(d.severity || 1)}"><span class="diag-tag">L${Number(d.line || 1)}</span><span>${Render.esc(d.message)}</span><span class="faint">${Render.esc(d.source || "")}</span></div>`
    ).join("");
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

  // Collapsible Per-File Diff Viewer (GitHub / Zed / Cursor calm style)
  function renderDiff() {
    const box = $("diff-list");
    box.innerHTML = "";
    renderTabs();
    const totalAdds = lastDiffHunks.reduce((a, h) => a + h.lines.filter((l) => l.startsWith("+") && !l.startsWith("+++")).length, 0);
    const totalDels = lastDiffHunks.reduce((a, h) => a + h.lines.filter((l) => l.startsWith("-") && !l.startsWith("---")).length, 0);
    $("diff-summary").innerHTML = lastDiffHunks.length
      ? `${lastDiffHunks.length} hunk${lastDiffHunks.length === 1 ? "" : "s"} · <span style="color:var(--ok)">+${totalAdds}</span> <span style="color:var(--err)">−${totalDels}</span>`
      : "Working tree clean";

    if (!lastDiffHunks.length) {
      box.innerHTML = `<div class="empty-editor"><div class="empty-glyph">${Icons.svg("check", 32)}</div><span class="muted">No unstaged diff hunks.</span></div>`;
      return;
    }

    const byFile = new Map();
    lastDiffHunks.forEach((h) => {
      if (!byFile.has(h.path)) byFile.set(h.path, []);
      byFile.get(h.path).push(h);
    });

    for (const [fpath, hunks] of byFile.entries()) {
      const adds = hunks.reduce((a, h) => a + h.lines.filter((l) => l.startsWith("+") && !l.startsWith("+++")).length, 0);
      const dels = hunks.reduce((a, h) => a + h.lines.filter((l) => l.startsWith("-") && !l.startsWith("---")).length, 0);
      const fileCard = document.createElement("div");
      const collapsed = collapsedDiffFiles.has(fpath);
      fileCard.className = `diff-file ${collapsed ? "collapsed" : ""}`;

      const fhead = document.createElement("div");
      fhead.className = "diff-file-head";
      fhead.innerHTML =
        `<span class="tree-chev">${Icons.svg(collapsed ? "chevronRight" : "chevronDown", 11)}</span>` +
        `${Icons.fileIcon(fpath, 14)}` +
        `<span class="diff-file-path">${Render.esc(fpath)}</span>` +
        `<span class="diff-stat"><span class="p">+${adds}</span><span class="m">−${dels}</span></span>`;
      fhead.onclick = () => {
        if (collapsedDiffFiles.has(fpath)) collapsedDiffFiles.delete(fpath);
        else collapsedDiffFiles.add(fpath);
        renderDiff();
      };
      fileCard.appendChild(fhead);

      const fbody = document.createElement("div");
      fbody.className = "diff-file-body";
      hunks.forEach((h) => {
        const hb = document.createElement("div");
        hb.className = "hunk-block";
        const hbar = document.createElement("div");
        hbar.className = "hunk-bar";
        hbar.innerHTML = `<span>${h.untracked ? `<span class="pill-mini ok" style="margin-right:6px">NEW</span>` : ""}${Render.esc(h.header)}</span>`;
        const btns = document.createElement("div");
        btns.className = "row";
        const acc = document.createElement("button");
        acc.className = "btn sm ghost";
        acc.style.color = "var(--ok)";
        acc.textContent = h.untracked ? "Stage" : "Accept";
        acc.onclick = async () => {
          const r = await api("/api/git/hunk", { method: "POST", body: JSON.stringify({ id: h.id, reverse: false }) });
          toast(r.data.ok ? "Hunk staged" : (r.data.output || r.data.error));
          fileCache.delete(h.path);
          refreshDiff(); refreshGit();
        };
        const rej = document.createElement("button");
        rej.className = "btn sm ghost";
        rej.style.color = "var(--err)";
        rej.textContent = h.untracked ? "Delete" : "Reject";
        rej.onclick = async () => {
          if (h.untracked && !confirm(`Delete untracked file ${h.path}?`)) return;
          const r = await api("/api/git/hunk", { method: "POST", body: JSON.stringify({ id: h.id, reverse: true }) });
          toast(r.data.ok ? (h.untracked ? "Deleted" : "Hunk reverted") : (r.data.output || r.data.error));
          fileCache.delete(h.path);
          refreshDiff(); refreshGit();
        };
        btns.append(acc, rej);
        hbar.appendChild(btns);
        hb.appendChild(hbar);

        const m = h.header.match(/@@ -(\d+)(?:,\d+)? \+(\d+)/);
        let oldNo = m ? Number(m[1]) : 1;
        let newNo = m ? Number(m[2]) : 1;

        if (diffMode === "unified") {
          const sc = document.createElement("div");
          sc.className = "hunk-scroll";
          const tbl = document.createElement("table");
          tbl.className = "u-diff";
          tbl.innerHTML = h.lines
            .map((ln) => {
              if (ln.startsWith("+")) return `<tr class="add"><td class="ln"></td><td class="ln">${newNo++}</td><td>${Render.esc(ln)}</td></tr>`;
              if (ln.startsWith("-")) return `<tr class="del"><td class="ln">${oldNo++}</td><td class="ln"></td><td>${Render.esc(ln)}</td></tr>`;
              return `<tr><td class="ln">${oldNo++}</td><td class="ln">${newNo++}</td><td>${Render.esc(ln)}</td></tr>`;
            })
            .join("");
          sc.appendChild(tbl);
          hb.appendChild(sc);
        } else {
          const sc = document.createElement("div");
          sc.className = "hunk-scroll";
          const tbl = document.createElement("table");
          tbl.className = "sbs-tbl";
          const lefts = [];
          const rights = [];
          h.lines.forEach((ln) => {
            if (ln.startsWith("-")) lefts.push({ cls: "del", ln: oldNo++, txt: ln.slice(1) });
            else if (ln.startsWith("+")) rights.push({ cls: "add", ln: newNo++, txt: ln.slice(1) });
            else {
              while (lefts.length < rights.length) lefts.push({ cls: "emp", ln: "", txt: "" });
              while (rights.length < lefts.length) rights.push({ cls: "emp", ln: "", txt: "" });
              lefts.push({ cls: "", ln: oldNo++, txt: ln.slice(1) });
              rights.push({ cls: "", ln: newNo++, txt: ln.slice(1) });
            }
          });
          while (lefts.length < rights.length) lefts.push({ cls: "emp", ln: "", txt: "" });
          while (rights.length < lefts.length) rights.push({ cls: "emp", ln: "", txt: "" });
          tbl.innerHTML = lefts
            .map((l, i) => {
              const r = rights[i];
              return `<tr>` +
                `<td class="l ${l.cls}"><div class="sbs-row"><span class="sbs-ln">${l.ln}</span><span class="sbs-tx">${Render.esc(l.txt)}</span></div></td>` +
                `<td class="${r.cls}"><div class="sbs-row"><span class="sbs-ln">${r.ln}</span><span class="sbs-tx">${Render.esc(r.txt)}</span></div></td>` +
                `</tr>`;
            })
            .join("");
          sc.appendChild(tbl);
          hb.appendChild(sc);
        }
        fbody.appendChild(hb);
      });
      fileCard.appendChild(fbody);
      box.appendChild(fileCard);
    }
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
    const { ok, data } = await api(`/api/walkthrough?session_id=${encodeURIComponent(sid)}`);
    renderWalkthrough(ok ? data.markdown : "", `Walkthrough · ${sid}`);
    openSpecialTab("walkthrough");
  }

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
      setRunning(true); streamEl = null; streamBuffer = "";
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
      streamEl.innerHTML = Render.renderMarkdown(streamBuffer);
      $("timeline").scrollTop = $("timeline").scrollHeight;
    });
    es.addEventListener("tool", (e) => {
      streamEl = null; streamBuffer = "";
      const d = JSON.parse(e.data).data;
      appendTool(d.name, d.ok, d.duration_ms, d.detail);
    });
    es.addEventListener("verify", (e) => {
      streamEl = null; streamBuffer = "";
      const d = JSON.parse(e.data).data;
      appendTool(`verify (${d.status})`, d.status === "VERIFIED_PASS", 0, d.reason);
    });
    es.addEventListener("plan_approval_needed", (e) => showPlanApproval(JSON.parse(e.data).data));
    es.addEventListener("plan_approval_resolved", () => $("plan-card").classList.add("hidden"));
    es.addEventListener("approval_needed", (e) => showApproval(JSON.parse(e.data).data));
    es.addEventListener("approval_resolved", () => $("approval-card").classList.add("hidden"));
    es.addEventListener("verdict", (e) => {
      const d = JSON.parse(e.data).data;
      appendVerdict(d);
      if (d.session_id) loadWalkthrough(d.session_id);
      refreshGit(); refreshDiff();
    });
    es.addEventListener("error", (e) => {
      if (e.data) appendTool("error", false, 0, JSON.parse(e.data).data.message);
    });
    es.addEventListener("run_finished", () => {
      setRunning(false);
      $("plan-card").classList.add("hidden");
      $("approval-card").classList.add("hidden");
      loadStatus();
    });
    es.addEventListener("chat_reset", () => {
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
    if (editMode) {
      if (cmEditor) cmEditor.focus();
      else $("code-editor").focus();
    }
  };
  $("btn-save-file").onclick = saveActiveFile;
  $("btn-check-diags").onclick = () => {
    const rel = getActiveFilePath();
    if (!rel) return toast("Open a file first.");
    runDiagnostics(rel, false);
  };
  $("btn-ai-tab").onclick = () => {
    aiTabEnabled = !aiTabEnabled;
    $("btn-ai-tab").classList.toggle("on", aiTabEnabled);
    if (!aiTabEnabled && cmEditor) cmEditor.setGhostText("");
    toast(aiTabEnabled ? "AI Tab autocomplete enabled (Tab to accept)" : "AI Tab autocomplete paused");
  };
  $("btn-close-rename").onclick = () => $("rename-modal").classList.add("hidden");
  $("rename-modal").onclick = (e) => { if (e.target.id === "rename-modal") $("rename-modal").classList.add("hidden"); };
  $("btn-rename-preview").onclick = async () => {
    const nextName = $("rename-new-input").value.trim();
    const { ok, data } = await api("/api/ide/rename", {
      method: "POST",
      body: JSON.stringify({ old_name: renameTargetSym, new_name: nextName, dry_run: true }),
    });
    if (!ok) {
      $("rename-preview").textContent = data.error || "Preview failed.";
      $("btn-rename-apply").disabled = true;
      return;
    }
    if (!data.total_edits) {
      $("rename-preview").textContent = "No indexed occurrences found.";
      $("btn-rename-apply").disabled = true;
      return;
    }
    $("rename-preview").innerHTML =
      `<div style="color:var(--text);margin-bottom:4px">${data.total_edits} edit(s) across ${data.file_count} file(s):</div>` +
      (data.files || [])
        .map((f) => `<div class="mono" style="font-size:11px">${Render.esc(f.path)} (${f.count} · L${f.lines.slice(0, 5).join(",")})</div>`)
        .join("");
    $("btn-rename-apply").disabled = false;
  };
  $("btn-rename-apply").onclick = async () => {
    const nextName = $("rename-new-input").value.trim();
    const { ok, data } = await api("/api/ide/rename", {
      method: "POST",
      body: JSON.stringify({ old_name: renameTargetSym, new_name: nextName, dry_run: false, approved: true }),
    });
    if (!ok) return toast(data.error || "Rename failed");
    (data.applied_files || []).forEach((p) => fileCache.delete(p));
    $("rename-modal").classList.add("hidden");
    const active = getActiveFilePath();
    if (active && (data.applied_files || []).includes(active)) {
      openFile(active);
    }
    refreshGit();
    refreshDiff();
    toast(`Renamed ${renameTargetSym} → ${nextName} (${data.total_edits} edits)`);
  };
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
      dirtyFiles.add(getActiveFilePath());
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
  $("btn-approve-plan").onclick = () => {
    const steps = $("plan-steps-edit").value.split("\n").map((s) => s.trim()).filter(Boolean);
    api("/api/plan/decision", { method: "POST", body: JSON.stringify({ approved: true, steps }) });
  };
  $("btn-reject-plan").onclick = () => api("/api/plan/decision", { method: "POST", body: JSON.stringify({ approved: false }) });
  document.querySelectorAll(".apr-btn").forEach((b) => {
    b.onclick = () => api("/api/approval/decision", { method: "POST", body: JSON.stringify({ id: pendingApprovalId, decision: b.dataset.decision }) });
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

  $("btn-run-parallel").onclick = async () => {
    const lines = $("parallel-input").value.split("\n").map((s) => s.trim()).filter(Boolean);
    if (!lines.length) return toast("Add at least 1 task line.");
    const r = await api("/api/parallel", { method: "POST", body: JSON.stringify({ tasks: lines.map((t, i) => ({ id: `wt_${i + 1}`, task: t })) }) });
    if (!r.ok) return toast(r.data.message || r.data.error || "Failed to start parallel batch");
    toast(r.data.message || "Parallel batch started");
    $("parallel-results").innerHTML = `<div class="muted">Running ${lines.length} isolated worktree task(s)… streaming progress via SSE.</div>`;
  };

  $("btn-save-rules").onclick = async () => {
    await api("/api/rules", { method: "POST", body: JSON.stringify({ target: "memory_md", content: $("memory-editor").value }) });
    await api("/api/rules", { method: "POST", body: JSON.stringify({ target: "agents_md", content: $("agents-editor").value }) });
    toast("Saved rules & memory.");
  };

  // Terminal (Policy-gated + optional interactive VT100 PTY via offline xterm.js)
  const useXterm = () => Boolean(window.ForgeXterm);
  const stopPTYPoll = () => {
    if (ptyPollTimer) { clearInterval(ptyPollTimer); ptyPollTimer = null; }
  };
  const fitAndResizePTY = () => {
    if (!xtermInst || termMode !== "pty" || $("terminal-drawer").classList.contains("hidden")) return;
    const dims = xtermInst.fit();
    api("/api/pty/resize", { method: "POST", body: JSON.stringify(dims) });
  };
  const ensureXterm = () => {
    if (!useXterm()) return null;
    if (!xtermInst) {
      xtermInst = window.ForgeXterm.createTerminal($("pty-xterm-host"), {
        theme: document.documentElement.getAttribute("data-theme") || "dark",
        onData: (data) => {
          if (termMode === "pty") {
            api("/api/pty/write", { method: "POST", body: JSON.stringify({ data }) });
          }
        },
      });
    }
    return xtermInst;
  };
  const syncTermUI = (mode) => {
    const isPty = mode === "pty";
    const xtermActive = isPty && useXterm();
    $("term-mode-policy").classList.toggle("active", !isPty);
    $("term-mode-pty").classList.toggle("active", isPty);
    $("btn-pty-ctrlc").classList.toggle("hidden", !isPty);
    $("btn-pty-stop").classList.toggle("hidden", !isPty);
    $("term-output").classList.toggle("hidden", xtermActive);
    $("term-bar").classList.toggle("hidden", xtermActive);
    $("pty-xterm-host").classList.toggle("hidden", !xtermActive);
  };
  const pollPTY = async () => {
    const rawFlag = useXterm() ? "1" : "0";
    const { ok, data } = await api(`/api/pty/read?raw=${rawFlag}`);
    if (!ok) return;
    if (data.output) {
      if (xtermInst && useXterm()) {
        xtermInst.write(data.output);
      } else {
        const out = $("term-output");
        out.textContent += data.output;
        out.scrollTop = out.scrollHeight;
      }
    }
  };
  const setTermMode = async (mode) => {
    termMode = mode;
    syncTermUI(mode);
    if (mode === "pty") {
      const inst = ensureXterm();
      const dims = inst ? inst.fit() : { cols: 120, rows: 30 };
      const r = await api("/api/pty/start", { method: "POST", body: JSON.stringify(dims) });
      if (!r.ok) {
        const msg = `[pty unavailable] ${r.data.error || "failed"}`;
        if (inst) inst.write(`\r\n${msg}\r\n`);
        else { $("term-output").textContent += `\n${msg}\n`; }
        setTermMode("policy");
        return;
      }
      if (inst) {
        inst.focus();
        setTimeout(fitAndResizePTY, 60);
      } else {
        $("term-output").textContent += `\n[interactive PTY active]\n`;
        $("term-output").scrollTop = $("term-output").scrollHeight;
      }
      stopPTYPoll();
      ptyPollTimer = setInterval(pollPTY, useXterm() ? 80 : 220);
      pollPTY();
    } else {
      stopPTYPoll();
    }
  };
  window.addEventListener("resize", fitAndResizePTY);
  $("term-mode-policy").onclick = () => setTermMode("policy");
  $("term-mode-pty").onclick = () => setTermMode("pty");
  $("btn-pty-ctrlc").onclick = () => api("/api/pty/write", { method: "POST", body: JSON.stringify({ data: "\x03" }) });
  $("btn-pty-stop").onclick = async () => {
    stopPTYPoll();
    await api("/api/pty/stop", { method: "POST" });
    if (xtermInst) xtermInst.write("\r\n[PTY stopped]\r\n");
    else $("term-output").textContent += "\n[PTY stopped]\n";
    setTermMode("policy");
  };
  $("btn-terminal").onclick = () => {
    const hidden = $("terminal-drawer").classList.toggle("hidden");
    $("btn-terminal").classList.toggle("active", !hidden);
    if (!hidden) {
      if (termMode === "pty" && xtermInst) {
        fitAndResizePTY();
        xtermInst.focus();
        if (!ptyPollTimer) ptyPollTimer = setInterval(pollPTY, 80);
      } else {
        $("term-input").focus();
        if (termMode === "pty" && !ptyPollTimer) ptyPollTimer = setInterval(pollPTY, 220);
      }
    } else {
      stopPTYPoll();
    }
  };
  $("btn-close-terminal").onclick = () => {
    stopPTYPoll();
    $("terminal-drawer").classList.add("hidden");
    $("btn-terminal").classList.remove("active");
  };
  $("btn-clear-terminal").onclick = () => {
    if (termMode === "pty" && xtermInst) xtermInst.clear();
    else $("term-output").textContent = "";
  };
  const runTerm = async () => {
    const cmd = $("term-input").value.trim();
    if (!cmd) return;
    termHistory.push(cmd);
    termHistIdx = termHistory.length;
    $("term-input").value = "";
    const out = $("term-output");
    if (termMode === "pty") {
      const r = await api("/api/pty/write", { method: "POST", body: JSON.stringify({ data: cmd + "\r" }) });
      if (!r.ok) {
        out.textContent += `\n[pty error] ${r.data.error || "write failed"}\n`;
        out.scrollTop = out.scrollHeight;
      }
      setTimeout(pollPTY, 120);
      return;
    }
    out.textContent += `\n${$("term-cwd").textContent} ❯ ${cmd}\n`;
    const r = await api("/api/terminal", { method: "POST", body: JSON.stringify({ command: cmd }) });
    if (r.data.cwd) $("term-cwd").textContent = r.data.cwd;
    out.textContent += r.data.execution
      ? (r.data.execution.combined_tail || `(exit ${r.data.execution.exit_code})`) + "\n"
      : `[blocked] ${r.data.error}\n`;
    out.scrollTop = out.scrollHeight;
  };
  $("btn-term-run").onclick = runTerm;
  $("term-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { runTerm(); return; }
    if (e.key === "ArrowUp" && termHistory.length) {
      e.preventDefault();
      termHistIdx = Math.max(0, termHistIdx - 1);
      $("term-input").value = termHistory[termHistIdx] || "";
    }
    if (e.key === "ArrowDown" && termHistory.length) {
      e.preventDefault();
      termHistIdx = Math.min(termHistory.length, termHistIdx + 1);
      $("term-input").value = termHistory[termHistIdx] || "";
    }
  });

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
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s" && editMode) { e.preventDefault(); saveActiveFile(); }
    if ((e.ctrlKey || e.metaKey) && e.shiftKey && e.key.toLowerCase() === "f") { e.preventDefault(); switchSide("search"); $("search-input").focus(); }
    if ((e.ctrlKey || e.metaKey) && e.key === "`") { e.preventDefault(); $("btn-terminal").click(); }
    if (e.key === "Escape") { $("palette-modal").classList.add("hidden"); $("settings-modal").classList.add("hidden"); $("rename-modal").classList.add("hidden"); closePopover(); }
  });

  // Boot
  loadStatus();
  loadFiles();
  refreshGit();
  refreshDiff();
  connectSSE();
})();
