(() => {
  const $ = (id) => document.getElementById(id);
  let allFiles = [];
  let activeFile = "";
  let contextChips = [];
  let streamCard = null;
  let pendingApprovalId = "";

  const toast = (msg) => {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    setTimeout(() => el.classList.add("hidden"), 3200);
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

  function addEvent(type, text, cls = "") {
    const div = document.createElement("div");
    div.className = `ev ${cls}`;
    const tag = document.createElement("span");
    tag.className = "ev-type";
    tag.textContent = type;
    div.appendChild(tag);
    div.appendChild(document.createTextNode(text));
    const tl = $("timeline");
    tl.appendChild(div);
    tl.scrollTop = tl.scrollHeight;
  }

  function switchSide(name) {
    document.querySelectorAll(".side-tab").forEach((b) => b.classList.toggle("active", b.dataset.side === name));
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

  document.querySelectorAll(".side-tab").forEach((b) => b.addEventListener("click", () => switchSide(b.dataset.side)));
  document.querySelectorAll(".ed-tab").forEach((b) => b.addEventListener("click", () => switchTab(b.dataset.tab)));

  async function loadStatus() {
    const { ok, data } = await api("/api/status");
    if (!ok) return;
    const s = data.settings;
    $("repo-badge").textContent = s.repo_name;
    $("mode-select").value = s.mode;
    const sb = $("sandbox-select");
    sb.innerHTML = "";
    (s.sandboxes || ["host"]).forEach((opt) => {
      const o = document.createElement("option");
      o.value = opt;
      o.textContent = `sandbox: ${opt}`;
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

  async function loadFiles() {
    const { ok, data } = await api("/api/files");
    if (!ok) return;
    allFiles = data.files || [];
    renderFileList($("file-filter").value);
  }

  function renderFileList(filter = "") {
    const ul = $("file-list");
    ul.innerHTML = "";
    const needle = filter.trim().toLowerCase();
    allFiles.filter((f) => !needle || f.toLowerCase().includes(needle)).slice(0, 300).forEach((rel) => {
      const li = document.createElement("li");
      li.textContent = rel;
      li.title = rel;
      li.onclick = () => openFile(rel);
      ul.appendChild(li);
    });
  }

  async function openFile(rel) {
    const { ok, data } = await api(`/api/file?path=${encodeURIComponent(rel)}`);
    if (!ok) return toast(data.error || "Failed to read file");
    activeFile = data.path;
    $("code-header").textContent = `${data.path}${data.truncated ? " (truncated)" : ""}`;
    const numbered = data.content.split("\n").map((ln, idx) => `${String(idx + 1).padStart(4, " ")} | ${ln}`).join("\n");
    $("code-view").textContent = numbered;
    switchTab("code");
  }

  async function refreshDiff() {
    const { ok, data } = await api("/api/git/diff");
    const box = $("diff-hunks");
    box.innerHTML = "";
    if (!ok || !data.hunks || data.hunks.length === 0) {
      box.innerHTML = `<div class="dim">No unstaged git diff hunks.</div>`;
      return;
    }
    data.hunks.forEach((h) => {
      const card = document.createElement("div");
      card.className = "hunk-card";
      const head = document.createElement("div");
      head.className = "hunk-head";
      head.innerHTML = `<span>${h.path} ${h.header}</span>`;
      const btns = document.createElement("div");
      btns.className = "row";
      const acc = document.createElement("button");
      acc.className = "btn-sm ok";
      acc.textContent = "Accept (Stage)";
      acc.onclick = async () => {
        const r = await api("/api/git/hunk", { method: "POST", body: JSON.stringify({ patch: h.patch, reverse: false }) });
        toast(r.data.ok ? "Hunk staged" : (r.data.output || r.data.error));
        refreshDiff();
        refreshGit();
      };
      const rej = document.createElement("button");
      rej.className = "btn-sm warn";
      rej.textContent = "Reject (Revert)";
      rej.onclick = async () => {
        const r = await api("/api/git/hunk", { method: "POST", body: JSON.stringify({ patch: h.patch, reverse: true }) });
        toast(r.data.ok ? "Hunk reverted" : (r.data.output || r.data.error));
        refreshDiff();
        refreshGit();
      };
      btns.append(acc, rej);
      head.appendChild(btns);
      const pre = document.createElement("pre");
      pre.className = "hunk-lines";
      h.lines.forEach((ln) => {
        const sp = document.createElement("span");
        sp.className = ln.startsWith("+") ? "diff-add" : ln.startsWith("-") ? "diff-del" : "";
        sp.textContent = ln;
        pre.appendChild(sp);
        pre.appendChild(document.createTextNode("\n"));
      });
      card.append(head, pre);
      box.appendChild(card);
    });
  }

  async function refreshGit() {
    const { ok, data } = await api("/api/git/status");
    if (!ok) return;
    $("branch-badge").textContent = data.branch || "no-git";
    const sel = $("branch-select");
    sel.innerHTML = "";
    (data.branches || []).forEach((b) => {
      const o = document.createElement("option");
      o.value = b;
      o.textContent = b;
      o.selected = b === data.branch;
      sel.appendChild(o);
    });
    const ul = $("git-files");
    ul.innerHTML = "";
    (data.files || []).forEach((f) => {
      const li = document.createElement("li");
      li.textContent = `[${f.xy}] ${f.path}`;
      li.title = "Click to stage/unstage";
      li.onclick = async () => {
        await api("/api/git/stage", { method: "POST", body: JSON.stringify({ path: f.path, unstage: f.staged === "yes" }) });
        refreshGit();
        refreshDiff();
      };
      ul.appendChild(li);
    });
  }

  async function refreshSessions() {
    const { ok, data } = await api("/api/sessions");
    const ul = $("session-list");
    ul.innerHTML = "";
    if (!ok) return;
    (data.sessions || []).forEach((s) => {
      const li = document.createElement("li");
      li.textContent = `${s.status} | ${s.id} — ${s.task.slice(0, 32)}`;
      li.onclick = () => loadWalkthrough(s.id);
      ul.appendChild(li);
    });
  }

  async function loadWalkthrough(sid) {
    const { ok, data } = await api(`/api/walkthrough?session_id=${encodeURIComponent(sid)}`);
    $("wt-title").textContent = `Walkthrough — ${sid}`;
    $("walkthrough-view").textContent = (ok && data.markdown) ? data.markdown : "No walkthrough markdown saved for this session yet.";
    switchTab("walkthrough");
  }

  async function refreshRules() {
    const { ok, data } = await api("/api/rules");
    if (!ok) return;
    $("memory-editor").value = data.memory_md || "";
    $("agents-editor").value = data.agents_md || "";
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
      sp.className = "chip";
      sp.textContent = `${c} ×`;
      sp.style.cursor = "pointer";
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
      addEvent("run", `${d.mode}/${d.sandbox}: ${d.task}`);
    });
    es.addEventListener("state", (e) => {
      const d = JSON.parse(e.data).data;
      addEvent("state", `${d.state}${d.reason ? " — " + d.reason : ""}`);
    });
    es.addEventListener("plan", (e) => {
      const d = JSON.parse(e.data).data;
      addEvent("plan", (d.steps || []).map((s, i) => `${i + 1}. ${s}`).join(" | "));
    });
    es.addEventListener("token", (e) => {
      const d = JSON.parse(e.data).data;
      if (!streamCard) {
        streamCard = document.createElement("div");
        streamCard.className = "ev stream";
        $("timeline").appendChild(streamCard);
      }
      streamCard.textContent += d.delta;
      $("timeline").scrollTop = $("timeline").scrollHeight;
    });
    es.addEventListener("tool", (e) => {
      streamCard = null;
      const d = JSON.parse(e.data).data;
      addEvent("tool", `${d.name} (${d.duration_ms}ms) ${d.detail}`, d.ok ? "ok" : "err");
    });
    es.addEventListener("verify", (e) => {
      streamCard = null;
      const d = JSON.parse(e.data).data;
      addEvent("verify", `${d.status}: ${d.reason}`, d.status === "VERIFIED_PASS" ? "ok" : "err");
    });
    es.addEventListener("plan_approval_needed", (e) => showPlanApproval(JSON.parse(e.data).data));
    es.addEventListener("plan_approval_resolved", () => $("plan-card").classList.add("hidden"));
    es.addEventListener("approval_needed", (e) => showApprovalModal(JSON.parse(e.data).data));
    es.addEventListener("approval_resolved", () => $("approval-card").classList.add("hidden"));
    es.addEventListener("verdict", (e) => {
      const d = JSON.parse(e.data).data;
      addEvent("verdict", `${d.status} — ${d.reason}`, d.status === "VERIFIED_PASS" ? "ok" : "err");
      if (d.session_id) loadWalkthrough(d.session_id);
      refreshGit();
      refreshDiff();
    });
    es.addEventListener("error", (e) => {
      if (e.data) addEvent("error", JSON.parse(e.data).data.message, "err");
    });
    es.addEventListener("run_finished", () => {
      setRunning(false);
      $("plan-card").classList.add("hidden");
      $("approval-card").classList.add("hidden");
    });
  }

  // Event bindings
  $("file-filter").addEventListener("input", (e) => renderFileList(e.target.value));
  $("btn-do-search").onclick = async () => {
    const q = $("search-input").value.trim();
    if (!q) return;
    const { data } = await api(`/api/search?q=${encodeURIComponent(q)}`);
    const ul = $("search-results");
    ul.innerHTML = "";
    (data.matches || []).forEach((m) => {
      const li = document.createElement("li");
      li.textContent = `${m.path}:${m.line} ${m.text}`;
      li.onclick = () => openFile(m.path);
      ul.appendChild(li);
    });
  };
  $("btn-do-semantic").onclick = async () => {
    const q = $("search-input").value.trim();
    if (!q) return;
    const { data } = await api(`/api/semantic?q=${encodeURIComponent(q)}`);
    const ul = $("search-results");
    ul.innerHTML = "";
    (data.results || []).forEach((r) => {
      const li = document.createElement("li");
      li.textContent = `[${r.score}] ${r.path}`;
      li.onclick = () => openFile(r.path);
      ul.appendChild(li);
    });
  };

  $("btn-add-chip").onclick = () => {
    if (!activeFile) return toast("Open a file first.");
    const ref = `@${activeFile}`;
    if (!contextChips.includes(ref)) { contextChips.push(ref); renderChips(); }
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
  }
  $("btn-run").onclick = () => startAgent(false);
  $("btn-plan-only").onclick = () => startAgent(true);
  $("btn-cancel").onclick = () => api("/api/cancel", { method: "POST" });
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

  $("btn-refresh-diff").onclick = refreshDiff;
  $("btn-refresh-sessions").onclick = refreshSessions;
  $("btn-checkout").onclick = async () => {
    const r = await api("/api/git/checkout", { method: "POST", body: JSON.stringify({ branch: $("branch-select").value }) });
    toast(r.data.ok ? "Switched branch" : r.data.output);
    refreshGit();
  };
  $("btn-commit").onclick = async () => {
    const msg = $("commit-msg").value.trim();
    const r = await api("/api/git/commit", { method: "POST", body: JSON.stringify({ message: msg }) });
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
    box.innerHTML = `<div class="dim">Running ${lines.length} isolated worktree task(s)...</div>`;
    const r = await api("/api/parallel", { method: "POST", body: JSON.stringify({ tasks: lines.map((t, i) => ({ id: `wt_${i + 1}`, task: t })) }) });
    box.innerHTML = "";
    (r.data.results || []).forEach((item) => {
      const card = document.createElement("div");
      card.className = "hunk-card";
      card.innerHTML = `<div class="hunk-head"><span>${item.id}: ${item.status}</span><span>${item.wall_time_seconds}s</span></div><pre class="hunk-lines">${item.task}\n${item.reason}</pre>`;
      box.appendChild(card);
    });
  };

  $("btn-save-rules").onclick = async () => {
    await api("/api/rules", { method: "POST", body: JSON.stringify({ target: "memory_md", content: $("memory-editor").value }) });
    await api("/api/rules", { method: "POST", body: JSON.stringify({ target: "agents_md", content: $("agents-editor").value }) });
    toast("Saved project rules & memory.");
  };

  $("btn-terminal").onclick = () => $("terminal-drawer").classList.toggle("hidden");
  $("btn-close-terminal").onclick = () => $("terminal-drawer").classList.add("hidden");
  $("btn-term-run").onclick = async () => {
    const cmd = $("term-input").value.trim();
    if (!cmd) return;
    const out = $("term-output");
    out.textContent += `\n$ ${cmd}\n`;
    const r = await api("/api/terminal", { method: "POST", body: JSON.stringify({ command: cmd }) });
    if (r.data.execution) {
      out.textContent += (r.data.execution.combined_tail || `(exit ${r.data.execution.exit_code})`) + "\n";
    } else {
      out.textContent += `[blocked] ${r.data.error}\n`;
    }
    out.scrollTop = out.scrollHeight;
  };

  $("btn-settings").onclick = () => { loadStatus(); $("settings-modal").classList.remove("hidden"); };
  $("btn-close-settings").onclick = () => $("settings-modal").classList.add("hidden");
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
    if (r.data.ok) { loadStatus(); ["set-groq", "set-gemini", "set-openrouter", "set-openai", "set-anthropic"].forEach((id) => ($(id).value = "")); }
  };

  $("btn-update").onclick = async () => {
    const { data } = await api("/api/update-check");
    toast(data.update_available ? `Update available: v${data.latest_version}` : `Forge v${data.current_version} — ${data.note || "up to date"}`);
  };

  function openQuickOpen() {
    $("quick-modal").classList.remove("hidden");
    $("quick-input").value = "";
    renderQuick("");
    $("quick-input").focus();
  }
  function renderQuick(q) {
    const ul = $("quick-list");
    ul.innerHTML = "";
    allFiles.filter((f) => f.toLowerCase().includes(q.toLowerCase())).slice(0, 40).forEach((rel) => {
      const li = document.createElement("li");
      li.textContent = rel;
      li.onclick = () => { $("quick-modal").classList.add("hidden"); openFile(rel); };
      ul.appendChild(li);
    });
  }
  $("btn-quick-open").onclick = openQuickOpen;
  $("btn-search-focus").onclick = () => { switchSide("search"); $("search-input").focus(); };
  $("quick-input").addEventListener("input", (e) => renderQuick(e.target.value));
  $("quick-modal").onclick = (e) => { if (e.target.id === "quick-modal") $("quick-modal").classList.add("hidden"); };
  window.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "p") { e.preventDefault(); openQuickOpen(); }
    if ((e.ctrlKey || e.metaKey) && e.shiftKey && e.key.toLowerCase() === "f") { e.preventDefault(); switchSide("search"); $("search-input").focus(); }
    if (e.key === "Escape") { $("quick-modal").classList.add("hidden"); $("settings-modal").classList.add("hidden"); }
  });

  // Boot
  loadStatus();
  loadFiles();
  refreshGit();
  connectSSE();
})();
