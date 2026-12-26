(() => {
  const $ = (id) => document.getElementById(id);
  const Icons = window.ForgeIcons;
  const Render = window.ForgeRender;

  // Hydrate all static data-icon placeholders
  document.querySelectorAll("[data-icon]").forEach((el) => {
    el.innerHTML = Icons.svg(el.dataset.icon, Number(el.dataset.size || 15));
  });

  // Theme init (persisted)
  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    localStorage.setItem("forge_theme", theme);
    $("theme-ico").innerHTML = Icons.svg(theme === "dark" ? "sun" : "moon", 15);
  }
  applyTheme(localStorage.getItem("forge_theme") || "dark");
  $("btn-theme").onclick = () => {
    const cur = document.documentElement.getAttribute("data-theme") || "dark";
    applyTheme(cur === "dark" ? "light" : "dark");
  };

  // App state
  let allFiles = [];
  let gitMap = {};
  let expandedDirs = new Set(["src", "src/forge", "tests", "docs"]);
  let activeFile = "";
  let activeFileRaw = "";
  let contextChips = [];
  let streamCard = null;
  let streamBuffer = "";
  let pendingApprovalId = "";
  let diffMode = "unified";
  let lastDiffHunks = [];
  let lastWalkthroughRaw = "";
  let paletteIdx = 0;
  let paletteItems = [];

  const toast = (msg) => {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(toast._t);
    toast._t = setTimeout(() => el.classList.add("hidden"), 3200);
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

  function hideWelcome() {
    const w = $("welcome-view");
    if (w) w.classList.add("hidden");
  }

  // Copy helper delegated for Markdown fenced blocks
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

  // Switchers
  function switchSide(name) {
    document.querySelectorAll(".rail-btn[data-side]").forEach((b) => b.classList.toggle("active", b.dataset.side === name));
    document.querySelectorAll(".side-pane").forEach((p) => p.classList.toggle("active", p.id === `side-${name}`));
    if (name === "git") refreshGit();
    if (name === "sessions") refreshSessions();
  }
  function switchTab(name) {
    document.querySelectorAll(".ed-tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
    document.querySelectorAll(".ed-pane").forEach((p) => p.classList.toggle("active", p.id === `tab-${name}`));
    if (name === "diff") refreshDiff();
    if (name === "rules") refreshRules();
  }
  document.querySelectorAll(".rail-btn[data-side]").forEach((b) => b.addEventListener("click", () => switchSide(b.dataset.side)));
  document.querySelectorAll(".ed-tab").forEach((b) => b.addEventListener("click", () => switchTab(b.dataset.tab)));

  // Resizable split panes
  function bindSplitter(handleId, targetEl, side, minW, maxW, storageKey) {
    const saved = Number(localStorage.getItem(storageKey));
    if (saved >= minW && saved <= maxW) targetEl.style.width = `${saved}px`;
    const handle = $(handleId);
    let dragging = false;
    handle.addEventListener("mousedown", (e) => {
      e.preventDefault();
      dragging = true;
      handle.classList.add("dragging");
      const startX = e.clientX;
      const startW = targetEl.getBoundingClientRect().width;
      const onMove = (ev) => {
        if (!dragging) return;
        const delta = side === "left" ? ev.clientX - startX : startX - ev.clientX;
        const next = Math.max(minW, Math.min(maxW, startW + delta));
        targetEl.style.width = `${next}px`;
      };
      const onUp = () => {
        dragging = false;
        handle.classList.remove("dragging");
        localStorage.setItem(storageKey, String(Math.round(targetEl.getBoundingClientRect().width)));
        window.removeEventListener("mousemove", onMove);
        window.removeEventListener("mouseup", onUp);
      };
      window.addEventListener("mousemove", onMove);
      window.addEventListener("mouseup", onUp);
    });
  }
  bindSplitter("split-left", $("sidebar"), "left", 185, 460, "forge_side_w");
  bindSplitter("split-right", $("agent-panel"), "right", 300, 600, "forge_agent_w");

  // Status & settings
  async function loadStatus() {
    const { ok, data } = await api("/api/status");
    if (!ok) return;
    const s = data.settings;
    $("repo-badge").textContent = s.repo_name;
    $("mode-select").value = s.mode;
    $("info-version").textContent = `v${s.version}`;
    $("info-sandboxes").textContent = (s.sandboxes || ["host"]).join(", ");
    const sb = $("sandbox-select");
    sb.innerHTML = "";
    (s.sandboxes || ["host"]).forEach((opt) => {
      const o = document.createElement("option");
      o.value = opt;
      o.textContent = opt;
      sb.appendChild(o);
    });
    const badges = $("provider-badges");
    badges.innerHTML = "";
    Object.entries(s.providers || {}).forEach(([k, v]) => {
      const sp = document.createElement("span");
      sp.className = `chip ${v ? "ok" : ""}`;
      sp.textContent = `${k}: ${v ? "ready" : "unset"}`;
      badges.appendChild(sp);
    });
    setRunning(Boolean(data.running));
    if (data.pending_plan) showPlanApproval(data.pending_plan);
    if (data.pending_approval) showApprovalModal(data.pending_approval);
  }

  function setRunning(running) {
    const pill = $("run-status");
    pill.textContent = running ? "RUNNING" : "IDLE";
    pill.className = `status-pill ${running ? "running" : "idle"}`;
    $("btn-run").classList.toggle("hidden", running);
    $("btn-plan-only").classList.toggle("hidden", running);
    $("btn-cancel").classList.toggle("hidden", !running);
    $("steer-row").classList.toggle("hidden", !running);
  }

  // Collapsible Folder Tree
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
    const container = $("file-tree");
    container.innerHTML = "";
    const needle = filter.trim().toLowerCase();
    const filtered = allFiles.filter((f) => !needle || f.toLowerCase().includes(needle));
    if (!filtered.length) {
      container.innerHTML = `<div class="dim" style="padding:10px">No matching files.</div>`;
      return;
    }
    const forceExpand = Boolean(needle);
    const tree = buildTree(filtered.slice(0, 600));
    const frag = document.createDocumentFragment();

    function walk(node, prefix, depth) {
      const dirNames = Array.from(node.dirs.keys()).sort();
      for (const dname of dirNames) {
        const fullDir = prefix ? `${prefix}/${dname}` : dname;
        const open = forceExpand || expandedDirs.has(fullDir);
        const row = document.createElement("div");
        row.className = "tree-row";
        row.style.paddingLeft = `${6 + depth * 12}px`;
        row.innerHTML =
          `<span class="tree-chev">${Icons.svg(open ? "chevronDown" : "chevronRight", 12)}</span>` +
          `<span class="tree-folder-ico">${Icons.svg("folder", 13)}</span>` +
          `<span class="tree-label">${Render.esc(dname)}</span>`;
        row.onclick = () => {
          if (expandedDirs.has(fullDir)) expandedDirs.delete(fullDir);
          else expandedDirs.add(fullDir);
          renderTree($("file-filter").value);
        };
        frag.appendChild(row);
        if (open) walk(node.dirs.get(dname), fullDir, depth + 1);
      }
      node.files.sort((a, b) => a.name.localeCompare(b.name)).forEach((f) => {
        const row = document.createElement("div");
        row.className = `tree-row ${f.path === activeFile ? "active" : ""}`;
        row.style.paddingLeft = `${20 + depth * 12}px`;
        row.title = f.path;
        const gCode = gitMap[f.path] || "";
        const gHtml = gCode ? `<span class="git-badge ${Render.esc(gCode)}">${Render.esc(gCode)}</span>` : "";
        row.innerHTML = `${Icons.fileBadge(f.name)}<span class="tree-label">${Render.esc(f.name)}</span>${gHtml}`;
        row.onclick = () => openFile(f.path);
        frag.appendChild(row);
      });
    }
    walk(tree, "", 0);
    container.appendChild(frag);
  }

  async function loadFiles() {
    const { ok, data } = await api("/api/files");
    if (!ok) return;
    allFiles = data.files || [];
    renderTree($("file-filter").value);
  }

  // Syntax-highlighted Code Viewer
  async function openFile(rel) {
    const { ok, data } = await api(`/api/file?path=${encodeURIComponent(rel)}`);
    if (!ok) return toast(data.error || "Failed to read file");
    activeFile = data.path;
    activeFileRaw = data.content || "";
    const lang = Icons.langFromPath(data.path);
    const segs = data.path.split("/");
    $("code-crumbs").innerHTML = segs
      .map((s, idx) => (idx === segs.length - 1 ? `<span class="cur">${Render.esc(s)}</span>` : `<span>${Render.esc(s)}</span>`))
      .join(` <span class="dim">/</span> `);
    $("code-lang").textContent = `${lang}${data.truncated ? " · truncated" : ""}`;

    const tbody = $("code-table").querySelector("tbody");
    const lines = activeFileRaw.split("\n");
    const rows = lines.map(
      (ln, idx) => `<tr><td class="ln">${idx + 1}</td><td class="src">${Render.highlightLine(ln, lang)}</td></tr>`
    );
    tbody.innerHTML = rows.join("");
    $("code-empty").classList.add("hidden");
    $("code-bar").classList.remove("hidden");
    $("code-scroll").classList.remove("hidden");
    renderTree($("file-filter").value);
    switchTab("code");
  }

  // Diff Viewer (Unified & Side-by-Side)
  function renderDiffHunks() {
    const box = $("diff-hunks");
    box.innerHTML = "";
    $("diff-tab-count").textContent = String(lastDiffHunks.length);
    if (!lastDiffHunks.length) {
      box.innerHTML = `
        <div class="empty-state">
          <div class="empty-ico">${Icons.svg("check", 22)}</div>
          <h3>Working tree is clean</h3>
          <p>No unstaged git diff hunks found. Run an agent task or modify a file to review diffs per hunk.</p>
        </div>`;
      return;
    }
    lastDiffHunks.forEach((h) => {
      const adds = h.lines.filter((l) => l.startsWith("+") && !l.startsWith("+++")).length;
      const dels = h.lines.filter((l) => l.startsWith("-") && !l.startsWith("---")).length;
      const card = document.createElement("div");
      card.className = "hunk-card";
      const head = document.createElement("div");
      head.className = "hunk-head";
      head.innerHTML = `
        <div style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">
          <span class="hunk-path">${Render.esc(h.path)}</span>
          <span class="hunk-meta">${Render.esc(h.header)}</span>
          <span class="hunk-stat"><span class="plus">+${adds}</span><span class="minus">-${dels}</span></span>
        </div>`;
      const btns = document.createElement("div");
      btns.className = "row";
      const acc = document.createElement("button");
      acc.className = "btn sm ok";
      acc.innerHTML = `${Icons.svg("check", 12)}Accept`;
      acc.onclick = async () => {
        const r = await api("/api/git/hunk", { method: "POST", body: JSON.stringify({ patch: h.patch, reverse: false }) });
        toast(r.data.ok ? "Hunk accepted (staged)" : (r.data.output || r.data.error));
        refreshDiff(); refreshGit();
      };
      const rej = document.createElement("button");
      rej.className = "btn sm danger";
      rej.innerHTML = `${Icons.svg("x", 12)}Reject`;
      rej.onclick = async () => {
        const r = await api("/api/git/hunk", { method: "POST", body: JSON.stringify({ patch: h.patch, reverse: true }) });
        toast(r.data.ok ? "Hunk rejected (reverted)" : (r.data.output || r.data.error));
        refreshDiff(); refreshGit();
      };
      btns.append(acc, rej);
      head.appendChild(btns);
      card.appendChild(head);

      const m = h.header.match(/@@ -(\d+)(?:,\d+)? \+(\d+)/);
      let oldNo = m ? Number(m[1]) : 1;
      let newNo = m ? Number(m[2]) : 1;

      if (diffMode === "unified") {
        const scroll = document.createElement("div");
        scroll.className = "hunk-body-scroll";
        const tbl = document.createElement("table");
        tbl.className = "diff-table";
        tbl.innerHTML = h.lines
          .map((ln) => {
            if (ln.startsWith("+")) return `<tr class="add"><td class="gln"></td><td class="gln">${newNo++}</td><td>${Render.esc(ln)}</td></tr>`;
            if (ln.startsWith("-")) return `<tr class="del"><td class="gln">${oldNo++}</td><td class="gln"></td><td>${Render.esc(ln)}</td></tr>`;
            return `<tr><td class="gln">${oldNo++}</td><td class="gln">${newNo++}</td><td>${Render.esc(ln)}</td></tr>`;
          })
          .join("");
        scroll.appendChild(tbl);
        card.appendChild(scroll);
      } else {
        const tbl = document.createElement("table");
        tbl.className = "sbs-table";
        const lefts = [];
        const rights = [];
        h.lines.forEach((ln) => {
          if (ln.startsWith("-")) lefts.push({ cls: "del", ln: oldNo++, txt: ln.slice(1) });
          else if (ln.startsWith("+")) rights.push({ cls: "add", ln: newNo++, txt: ln.slice(1) });
          else {
            while (lefts.length < rights.length) lefts.push({ cls: "empty", ln: "", txt: "" });
            while (rights.length < lefts.length) rights.push({ cls: "empty", ln: "", txt: "" });
            lefts.push({ cls: "", ln: oldNo++, txt: ln.slice(1) });
            rights.push({ cls: "", ln: newNo++, txt: ln.slice(1) });
          }
        });
        while (lefts.length < rights.length) lefts.push({ cls: "empty", ln: "", txt: "" });
        while (rights.length < lefts.length) rights.push({ cls: "empty", ln: "", txt: "" });
        const bodyRows = lefts
          .map((l, i) => {
            const r = rights[i];
            return `<tr>` +
              `<td class="sbs-left ${l.cls}"><div class="sbs-line"><span class="sbs-ln">${l.ln}</span><span class="sbs-code">${Render.esc(l.txt)}</span></div></td>` +
              `<td class="${r.cls}"><div class="sbs-line"><span class="sbs-ln">${r.ln}</span><span class="sbs-code">${Render.esc(r.txt)}</span></div></td>` +
              `</tr>`;
          })
          .join("");
        tbl.innerHTML = `<thead><tr><th>Before</th><th>After</th></tr></thead><tbody>${bodyRows}</tbody>`;
        card.appendChild(tbl);
      }
      box.appendChild(card);
    });
  }

  async function refreshDiff() {
    const { ok, data } = await api("/api/git/diff");
    lastDiffHunks = ok ? (data.hunks || []) : [];
    renderDiffHunks();
  }

  // Git & GitHub
  async function refreshGit() {
    const { ok, data } = await api("/api/git/status");
    if (!ok) return;
    $("branch-text").textContent = data.branch || "no-git";
    const sel = $("branch-select");
    sel.innerHTML = "";
    (data.branches || []).forEach((b) => {
      const o = document.createElement("option");
      o.value = b; o.textContent = b; o.selected = b === data.branch;
      sel.appendChild(o);
    });
    const files = data.files || [];
    gitMap = {};
    files.forEach((f) => {
      gitMap[f.path] = f.xy.includes("?") ? "U" : f.xy.includes("D") ? "D" : f.xy.includes("A") ? "A" : "M";
    });
    $("git-files-count").textContent = String(files.length);
    const rc = $("git-rail-count");
    rc.textContent = String(files.length);
    rc.classList.toggle("hidden", files.length === 0);

    const box = $("git-files");
    box.innerHTML = files.length ? "" : `<div class="dim" style="padding:6px">No pending changes.</div>`;
    files.forEach((f) => {
      const row = document.createElement("div");
      row.className = "git-item";
      const code = gitMap[f.path] || "M";
      row.innerHTML = `${Icons.fileBadge(f.path)}<span class="gi-path" title="${Render.esc(f.path)}">${Render.esc(f.path)}</span><span class="git-badge ${code}">${code}</span>`;
      row.title = f.staged === "yes" ? "Staged — click to unstage" : "Unstaged — click to stage";
      row.onclick = async () => {
        await api("/api/git/stage", { method: "POST", body: JSON.stringify({ path: f.path, unstage: f.staged === "yes" }) });
        refreshGit(); refreshDiff();
      };
      box.appendChild(row);
    });
    renderTree($("file-filter").value);
  }

  // Sessions & Rendered Walkthrough
  async function refreshSessions() {
    const { ok, data } = await api("/api/sessions");
    const box = $("session-list");
    box.innerHTML = "";
    const sessions = ok ? (data.sessions || []) : [];
    if (!sessions.length) {
      box.innerHTML = `<div class="dim" style="padding:8px">No sessions yet. Run a task to generate traces &amp; Walkthroughs.</div>`;
      return;
    }
    sessions.forEach((s) => {
      const cls = s.status === "DONE" || s.status === "VERIFIED_PASS" ? "ok" : s.status === "FAILED" ? "err" : "warn";
      const el = document.createElement("div");
      el.className = "hist-item";
      el.innerHTML =
        `<div class="hist-top"><span class="pill-mini ${cls}">${Render.esc(s.status)}</span><span class="dim">${Render.esc((s.id || "").slice(0, 14))}</span></div>` +
        `<div class="hist-task" title="${Render.esc(s.task)}">${Render.esc(s.task)}</div>`;
      el.onclick = () => loadWalkthrough(s.id);
      box.appendChild(el);
    });
  }

  function renderWalkthrough(md, title) {
    lastWalkthroughRaw = md || "";
    $("wt-title").innerHTML = `<span class="cur">${Render.esc(title || "Walkthrough")}</span>`;
    const view = $("walkthrough-view");
    if (!md) {
      view.innerHTML = `
        <div class="empty-state">
          <div class="empty-ico">${Icons.svg("doc", 22)}</div>
          <h3>No Walkthrough yet</h3>
          <p>Run a task or select a past session from History to inspect its rendered Markdown Walkthrough.</p>
        </div>`;
      return;
    }
    view.innerHTML = Render.renderMarkdown(md);
  }
  renderWalkthrough("", "Walkthrough");

  async function loadWalkthrough(sid) {
    const { ok, data } = await api(`/api/walkthrough?session_id=${encodeURIComponent(sid)}`);
    renderWalkthrough(ok ? data.markdown : "", `Walkthrough · ${sid}`);
    switchTab("walkthrough");
  }

  async function refreshRules() {
    const { ok, data } = await api("/api/rules");
    if (!ok) return;
    $("memory-editor").value = data.memory_md || "";
    $("agents-editor").value = data.agents_md || "";
  }

  // Timeline & SSE rendering
  function appendUserBubble(text) {
    hideWelcome();
    const d = document.createElement("div");
    d.className = "msg-user";
    d.textContent = text;
    $("timeline").appendChild(d);
    $("timeline").scrollTop = $("timeline").scrollHeight;
  }

  function appendStepRow(state, reason) {
    hideWelcome();
    const d = document.createElement("div");
    d.className = "step-row";
    d.innerHTML = `<span class="step-chip">${Render.esc(state)}</span><span>${Render.esc(reason || "")}</span>`;
    $("timeline").appendChild(d);
    $("timeline").scrollTop = $("timeline").scrollHeight;
  }

  function appendToolCard(name, ok, ms, detail) {
    hideWelcome();
    const card = document.createElement("div");
    card.className = `tool-card ${ok ? "ok" : "err"}`;
    const head = document.createElement("button");
    head.className = "tool-head";
    head.innerHTML =
      `<span style="color:${ok ? "var(--ok)" : "var(--err)"}">${Icons.svg(ok ? "check" : "x", 12)}</span>` +
      `<span class="tool-name">${Render.esc(name)}</span>` +
      `<span class="tool-ms">${ms}ms</span>`;
    const body = document.createElement("pre");
    body.className = "tool-body";
    body.textContent = detail || "(no output)";
    head.onclick = () => card.classList.toggle("open");
    card.append(head, body);
    $("timeline").appendChild(card);
    $("timeline").scrollTop = $("timeline").scrollHeight;
  }

  function appendVerdictCard(v) {
    hideWelcome();
    const ok = v.status === "VERIFIED_PASS";
    const card = document.createElement("div");
    card.className = `verdict-card ${ok ? "ok" : v.status === "FAILED" ? "err" : ""}`;
    card.innerHTML =
      `<div class="row" style="justify-content:space-between">` +
        `<span class="pill-mini ${ok ? "ok" : v.status === "FAILED" ? "err" : "warn"}">${Render.esc(v.status)}</span>` +
        `<span class="dim mono">${Number(v.total_tokens || 0)} tok · ${Number(v.wall_time_seconds || 0).toFixed(1)}s</span>` +
      `</div>` +
      `<div style="font-size:12px;color:var(--text)">${Render.esc(v.reason || "")}</div>`;
    if (v.session_id) {
      const btn = document.createElement("button");
      btn.className = "btn sm";
      btn.style.alignSelf = "flex-start";
      btn.innerHTML = `${Icons.svg("doc", 12)}Open Walkthrough`;
      btn.onclick = () => loadWalkthrough(v.session_id);
      card.appendChild(btn);
    }
    $("timeline").appendChild(card);
    $("timeline").scrollTop = $("timeline").scrollHeight;
  }

  function showPlanApproval(p) {
    $("plan-summary").textContent = p.summary || "";
    $("plan-steps-edit").value = (p.steps || []).join("\n");
    $("plan-card").classList.remove("hidden");
  }
  function showApprovalModal(a) {
    pendingApprovalId = a.id;
    $("approval-cmd").textContent = a.command;
    $("approval-reason").textContent = a.reason;
    $("approval-card").classList.remove("hidden");
  }
  function renderChips() {
    const box = $("context-chips");
    box.innerHTML = "";
    contextChips.forEach((c, idx) => {
      const sp = document.createElement("span");
      sp.className = "chip rm";
      sp.innerHTML = `${Render.esc(c)} ${Icons.svg("x", 10)}`;
      sp.onclick = () => { contextChips.splice(idx, 1); renderChips(); };
      box.appendChild(sp);
    });
  }

  function connectSSE() {
    const es = new EventSource("/api/events");
    es.addEventListener("run_started", (e) => {
      const d = JSON.parse(e.data).data;
      setRunning(true);
      streamCard = null;
      streamBuffer = "";
      appendUserBubble(d.task);
    });
    es.addEventListener("state", (e) => {
      const d = JSON.parse(e.data).data;
      appendStepRow(d.state, d.reason);
    });
    es.addEventListener("token", (e) => {
      hideWelcome();
      const d = JSON.parse(e.data).data;
      if (!streamCard) {
        streamCard = document.createElement("div");
        streamCard.className = "stream-card";
        $("timeline").appendChild(streamCard);
      }
      streamBuffer += d.delta;
      streamCard.innerHTML = Render.renderMarkdown(streamBuffer);
      $("timeline").scrollTop = $("timeline").scrollHeight;
    });
    es.addEventListener("tool", (e) => {
      streamCard = null; streamBuffer = "";
      const d = JSON.parse(e.data).data;
      appendToolCard(d.name, d.ok, d.duration_ms, d.detail);
    });
    es.addEventListener("verify", (e) => {
      streamCard = null; streamBuffer = "";
      const d = JSON.parse(e.data).data;
      appendToolCard(`verify (${d.status})`, d.status === "VERIFIED_PASS", 0, d.reason);
    });
    es.addEventListener("plan_approval_needed", (e) => showPlanApproval(JSON.parse(e.data).data));
    es.addEventListener("plan_approval_resolved", () => $("plan-card").classList.add("hidden"));
    es.addEventListener("approval_needed", (e) => showApprovalModal(JSON.parse(e.data).data));
    es.addEventListener("approval_resolved", () => $("approval-card").classList.add("hidden"));
    es.addEventListener("verdict", (e) => {
      const d = JSON.parse(e.data).data;
      appendVerdictCard(d);
      if (d.session_id) loadWalkthrough(d.session_id);
      refreshGit(); refreshDiff();
    });
    es.addEventListener("error", (e) => {
      if (e.data) appendToolCard("error", false, 0, JSON.parse(e.data).data.message);
    });
    es.addEventListener("run_finished", () => {
      setRunning(false);
      $("plan-card").classList.add("hidden");
      $("approval-card").classList.add("hidden");
    });
  }

  // Unified Command Palette (Ctrl+K / Ctrl+P)
  const commands = [
    { label: "Toggle Dark / Light Theme", kind: "cmd", run: () => $("btn-theme").click() },
    { label: "Toggle Integrated Terminal", kind: "cmd", run: () => $("btn-terminal").click() },
    { label: "Open Diff & Hunks", kind: "cmd", run: () => switchTab("diff") },
    { label: "Open Walkthrough", kind: "cmd", run: () => switchTab("walkthrough") },
    { label: "Open Parallel Worktrees", kind: "cmd", run: () => switchTab("parallel") },
    { label: "Open Rules & Memory", kind: "cmd", run: () => switchTab("rules") },
    { label: "Open Settings & Providers", kind: "cmd", run: () => $("btn-settings").click() },
    { label: "Check for Updates", kind: "cmd", run: () => $("btn-update").click() },
    { label: "Refresh Git Status", kind: "cmd", run: () => { switchSide("git"); refreshGit(); } },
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
    const matchedCmds = commands.filter((c) => !needle || c.label.toLowerCase().includes(needle));
    const matchedFiles = allFiles
      .filter((f) => !needle || f.toLowerCase().includes(needle))
      .slice(0, 30)
      .map((f) => ({ label: f, kind: "file", run: () => openFile(f) }));
    paletteItems = [...matchedCmds, ...matchedFiles];
    if (paletteIdx >= paletteItems.length) paletteIdx = 0;
    const ul = $("palette-list");
    ul.innerHTML = "";
    paletteItems.forEach((item, idx) => {
      const li = document.createElement("li");
      li.className = idx === paletteIdx ? "sel" : "";
      const ico = item.kind === "cmd" ? Icons.svg("bolt", 13) : Icons.fileBadge(item.label.split("/").pop());
      li.innerHTML = `<span class="palette-item-left">${ico}<span>${Render.esc(item.label)}</span></span><span class="dim">${item.kind === "cmd" ? "Command" : "File"}</span>`;
      li.onclick = () => { $("palette-modal").classList.add("hidden"); item.run(); };
      ul.appendChild(li);
    });
  }

  // Bindings
  $("cmd-trigger").onclick = openPalette;
  $("empty-open-palette").onclick = openPalette;
  $("empty-open-diff").onclick = () => switchTab("diff");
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
  $("diff-mode-unified").onclick = () => { diffMode = "unified"; $("diff-mode-unified").classList.add("active"); $("diff-mode-sbs").classList.remove("active"); renderDiffHunks(); };
  $("diff-mode-sbs").onclick = () => { diffMode = "sbs"; $("diff-mode-sbs").classList.add("active"); $("diff-mode-unified").classList.remove("active"); renderDiffHunks(); };

  const attachActive = () => {
    if (!activeFile) return toast("Open a file first.");
    const ref = `@${activeFile}`;
    if (!contextChips.includes(ref)) { contextChips.push(ref); renderChips(); toast(`Attached ${ref}`); }
  };
  $("btn-add-chip").onclick = attachActive;
  $("btn-attach-active").onclick = attachActive;
  $("btn-copy-file").onclick = () => navigator.clipboard.writeText(activeFileRaw).then(() => toast("Copied file contents"));
  $("btn-copy-wt").onclick = () => navigator.clipboard.writeText(lastWalkthroughRaw).then(() => toast("Copied Walkthrough Markdown"));

  document.querySelectorAll(".starter-card").forEach((c) => {
    c.onclick = () => {
      $("task-input").value = c.dataset.prompt || "";
      if (c.dataset.mode) $("mode-select").value = c.dataset.mode;
      startAgent(Boolean(c.dataset.plan));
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
    $("search-meta").textContent = "Searching local embeddings…";
    const { data } = await api(`/api/semantic?q=${encodeURIComponent(q)}`);
    const hits = data.results || [];
    $("search-meta").textContent = `${hits.length} semantic hit${hits.length === 1 ? "" : "s"}`;
    const box = $("search-results");
    box.innerHTML = "";
    hits.forEach((r) => {
      const el = document.createElement("div");
      el.className = "search-hit";
      el.innerHTML = `<span class="sh-path">${Render.esc(r.path)}</span><span class="sh-txt">cosine ${r.score} · ${Render.esc(r.backend)}</span>`;
      el.onclick = () => openFile(r.path);
      box.appendChild(el);
    });
  };

  async function startAgent(planOnly) {
    const task = $("task-input").value.trim();
    if (!task) return toast("Enter a task first.");
    const r = await api("/api/run", {
      method: "POST",
      body: JSON.stringify({
        task,
        mode: $("mode-select").value,
        sandbox: $("sandbox-select").value,
        verify_command: $("verify-input").value.trim(),
        approve_plan: $("chk-approve-plan").checked,
        plan_only: planOnly,
        context_refs: contextChips,
      }),
    });
    if (!r.ok) toast(r.data.error || r.data.message);
    else $("task-input").value = "";
  }
  $("btn-run").onclick = () => startAgent(false);
  $("btn-plan-only").onclick = () => startAgent(true);
  $("btn-cancel").onclick = () => api("/api/cancel", { method: "POST" });
  $("task-input").addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); startAgent(false); }
  });
  $("btn-steer").onclick = async () => {
    const val = $("steer-input").value.trim();
    if (!val) return;
    await api("/api/steer", { method: "POST", body: JSON.stringify({ instruction: val }) });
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

  $("btn-checkout").onclick = async () => {
    const r = await api("/api/git/checkout", { method: "POST", body: JSON.stringify({ branch: $("branch-select").value }) });
    toast(r.data.ok ? "Switched branch" : r.data.output);
    refreshGit();
  };
  $("btn-commit").onclick = async () => {
    const r = await api("/api/git/commit", { method: "POST", body: JSON.stringify({ message: $("commit-msg").value.trim() }) });
    toast(r.data.ok ? "Committed" : (r.data.output || r.data.error));
    if (r.data.ok) $("commit-msg").value = "";
    refreshGit();
  };
  $("btn-push").onclick = async () => {
    if (!confirm("Explicitly approve `git push -u origin HEAD`?")) return;
    const r = await api("/api/git/push", { method: "POST", body: JSON.stringify({ approved: true }) });
    toast(r.data.ok ? "Pushed to GitHub" : (r.data.output || r.data.error));
  };
  $("btn-pr").onclick = async () => {
    const title = $("pr-title").value.trim();
    if (!title) return toast("Enter PR title.");
    if (!confirm(`Explicitly approve creating GitHub PR: "${title}"?`)) return;
    const r = await api("/api/git/pr", { method: "POST", body: JSON.stringify({ title, body: "Created via Forge Local Web IDE.", approved: true }) });
    toast(r.data.ok ? "PR created" : (r.data.output || r.data.error));
  };

  $("btn-run-parallel").onclick = async () => {
    const lines = $("parallel-input").value.split("\n").map((s) => s.trim()).filter(Boolean);
    if (!lines.length) return toast("Add at least 1 task line.");
    const box = $("parallel-results");
    box.innerHTML = `<div class="dim">Running ${lines.length} isolated worktree task(s)…</div>`;
    const r = await api("/api/parallel", { method: "POST", body: JSON.stringify({ tasks: lines.map((t, i) => ({ id: `wt_${i + 1}`, task: t })) }) });
    box.innerHTML = "";
    (r.data.results || []).forEach((item) => {
      const ok = item.status === "VERIFIED_PASS";
      const card = document.createElement("div");
      card.className = "hunk-card";
      card.innerHTML =
        `<div class="hunk-head"><span class="row"><span class="pill-mini ${ok ? "ok" : "warn"}">${Render.esc(item.status)}</span><span class="hunk-path">${Render.esc(item.id)}</span></span><span class="dim mono">${item.wall_time_seconds}s</span></div>` +
        `<div style="padding:10px 12px;font-size:12px;color:var(--text-soft)"><strong>${Render.esc(item.task)}</strong><div class="dim" style="margin-top:4px">${Render.esc(item.reason)}</div></div>`;
      box.appendChild(card);
    });
  };

  $("btn-save-rules").onclick = async () => {
    await api("/api/rules", { method: "POST", body: JSON.stringify({ target: "memory_md", content: $("memory-editor").value }) });
    await api("/api/rules", { method: "POST", body: JSON.stringify({ target: "agents_md", content: $("agents-editor").value }) });
    toast("Saved project rules & memory.");
  };

  // Terminal
  $("btn-terminal").onclick = () => {
    $("terminal-drawer").classList.toggle("hidden");
    $("btn-terminal").classList.toggle("active", !$("terminal-drawer").classList.contains("hidden"));
    if (!$("terminal-drawer").classList.contains("hidden")) $("term-input").focus();
  };
  $("btn-close-terminal").onclick = () => { $("terminal-drawer").classList.add("hidden"); $("btn-terminal").classList.remove("active"); };
  $("btn-clear-terminal").onclick = () => ($("term-output").textContent = "");
  const runTerm = async () => {
    const cmd = $("term-input").value.trim();
    if (!cmd) return;
    $("term-input").value = "";
    const out = $("term-output");
    out.textContent += `\n❯ ${cmd}\n`;
    const r = await api("/api/terminal", { method: "POST", body: JSON.stringify({ command: cmd }) });
    out.textContent += r.data.execution
      ? (r.data.execution.combined_tail || `(exit ${r.data.execution.exit_code})`) + "\n"
      : `[blocked] ${r.data.error}\n`;
    out.scrollTop = out.scrollHeight;
  };
  $("btn-term-run").onclick = runTerm;
  $("term-input").addEventListener("keydown", (e) => { if (e.key === "Enter") runTerm(); });

  // Settings
  const openSettings = () => { loadStatus(); $("settings-modal").classList.remove("hidden"); };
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

  // Global shortcuts
  window.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && (e.key.toLowerCase() === "k" || e.key.toLowerCase() === "p")) { e.preventDefault(); openPalette(); }
    if ((e.ctrlKey || e.metaKey) && e.shiftKey && e.key.toLowerCase() === "f") { e.preventDefault(); switchSide("search"); $("search-input").focus(); }
    if ((e.ctrlKey || e.metaKey) && e.key === "`") { e.preventDefault(); $("btn-terminal").click(); }
    if (e.key === "Escape") { $("palette-modal").classList.add("hidden"); $("settings-modal").classList.add("hidden"); }
  });

  // Boot
  loadStatus();
  loadFiles();
  refreshGit();
  refreshDiff();
  connectSSE();
})();
