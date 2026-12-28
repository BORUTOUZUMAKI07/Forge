(() => {
  function initIDEFeatures(opts) {
    const {
      $,
      api,
      Render,
      toast,
      getActiveFilePath,
      onFileDirty,
      onSaveFile,
      onJumpToFileLine,
      onRenamed,
    } = opts;

    let cmEditor = null;
    let aiTabEnabled = false;
    let aiCompleteTimer = null;
    let aiCompleteSeq = 0;
    let renameTargetSym = "";
    let inlineRange = null; // {from, to, text, before, after, path}
    let inlineProposed = "";

    function getSelectionRange() {
      const rel = getActiveFilePath();
      if (!rel) return null;
      if (cmEditor && cmEditor.view) {
        const st = cmEditor.view.state;
        const sel = st.selection.main;
        const docStr = st.doc.toString();
        const from = sel.from;
        const to = sel.to;
        if (from === to) return null;
        return {
          path: rel,
          from,
          to,
          text: st.doc.sliceString(from, to),
          before: docStr.slice(Math.max(0, from - 1000), from),
          after: docStr.slice(to, Math.min(docStr.length, to + 1000)),
        };
      }
      const ed = $("code-editor");
      if (!ed || ed.selectionStart === ed.selectionEnd) return null;
      const from = ed.selectionStart;
      const to = ed.selectionEnd;
      const docStr = ed.value;
      return {
        path: rel,
        from,
        to,
        text: docStr.slice(from, to),
        before: docStr.slice(Math.max(0, from - 1000), from),
        after: docStr.slice(to, Math.min(docStr.length, to + 1000)),
      };
    }

    async function showOutline() {
      const rel = getActiveFilePath();
      if (!rel) return toast("Open a file first.");
      const strip = $("diag-strip");
      const { ok, data } = await api(`/api/ide/outline?path=${encodeURIComponent(rel)}`);
      strip.classList.remove("hidden");
      const syms = ok ? data.symbols || [] : [];
      if (!ok || !syms.length) {
        strip.innerHTML = `<div class="diag-row"><span class="diag-tag">SYM</span><span>${Render.esc(ok ? "No symbols found in " + rel : data.error || "Outline failed")}</span></div>`;
        return;
      }
      strip.innerHTML = syms
        .slice(0, 50)
        .map(
          (s) =>
            `<div class="diag-row ref-row" data-out-line="${Number(s.line || 1)}">` +
            `<span class="diag-tag" style="color:var(--accent)">${Render.esc((s.kind || "sym").toUpperCase())}</span>` +
            `<span class="mono">${Render.esc(s.qualname || s.name)}</span>` +
            `<span class="faint" style="margin-left:auto">L${Number(s.line || 1)}</span>` +
            `</div>`
        )
        .join("");
      strip.querySelectorAll("[data-out-line]").forEach((row) => {
        row.onclick = () => onJumpToFileLine(rel, Number(row.dataset.outLine || 1), 0);
      });
    }

    function openInlineEdit() {
      const range = getSelectionRange();
      if (!range) return toast("Select code in Edit mode first (Ctrl+E).");
      inlineRange = range;
      inlineProposed = "";
      $("inline-edit-meta").textContent = `${range.path} · ${range.text.length} chars selected`;
      $("inline-edit-prompt").value = "";
      $("inline-edit-preview").textContent = "Describe the change and click Preview Diff.";
      $("btn-inline-edit-apply").disabled = true;
      $("inline-edit-modal").classList.remove("hidden");
      $("inline-edit-prompt").focus();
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
      await onJumpToFileLine(target.path, target.line, 0);
      toast(`${sym} → ${target.path}:${target.line}`);
    }

    async function showReferences(sym) {
      const strip = $("diag-strip");
      const { ok, data } = await api(`/api/ide/references?name=${encodeURIComponent(sym)}`);
      const refs = ok ? data.references || [] : [];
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
          onJumpToFileLine(
            row.dataset.refPath,
            Number(row.dataset.refLine || 1),
            Number(row.dataset.refCol || 0)
          );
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
            if (rel) onFileDirty(rel);
          },
          onSave: () => onSaveFile(),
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
        if (quietOk) {
          strip.classList.add("hidden");
          return;
        }
        strip.classList.remove("hidden");
        strip.innerHTML = `<div class="diag-row"><span class="diag-tag" style="color:var(--ok)">OK</span><span>0 issues (${Render.esc(data.engine || "lsp")}${data.server ? " · " + Render.esc(data.server) : ""})</span></div>`;
        return;
      }
      strip.classList.remove("hidden");
      strip.innerHTML = items
        .slice(0, 20)
        .map(
          (d) =>
            `<div class="diag-row sev-${Number(d.severity || 1)}"><span class="diag-tag">L${Number(d.line || 1)}</span><span>${Render.esc(d.message)}</span><span class="faint">${Render.esc(d.source || "")}</span></div>`
        )
        .join("");
    }

    $("btn-outline").onclick = () => showOutline();
    $("btn-inline-edit").onclick = () => openInlineEdit();
    $("btn-close-inline-edit").onclick = () => $("inline-edit-modal").classList.add("hidden");
    $("inline-edit-modal").onclick = (e) => {
      if (e.target.id === "inline-edit-modal") $("inline-edit-modal").classList.add("hidden");
    };
    $("btn-inline-edit-preview").onclick = async () => {
      if (!inlineRange) return;
      const instruction = $("inline-edit-prompt").value.trim();
      if (!instruction) return toast("Enter an edit instruction.");
      const btn = $("btn-inline-edit-preview");
      btn.disabled = true;
      $("inline-edit-preview").textContent = "Generating preview…";
      try {
        const { ok, data } = await api("/api/ide/edit-selection", {
          method: "POST",
          body: JSON.stringify({
            path: inlineRange.path,
            selection: inlineRange.text,
            instruction,
            before: inlineRange.before,
            after: inlineRange.after,
          }),
        });
        if (!ok || !data.ok) {
          inlineProposed = "";
          $("inline-edit-preview").textContent = data.error || "Inline edit failed.";
          $("btn-inline-edit-apply").disabled = true;
          return;
        }
        inlineProposed = data.proposed || "";
        $("inline-edit-preview").textContent =
          data.diff || "(no textual difference returned)";
        $("btn-inline-edit-apply").disabled = !inlineProposed;
      } finally {
        btn.disabled = false;
      }
    };
    $("btn-inline-edit-apply").onclick = () => {
      if (!inlineRange || !inlineProposed) return;
      if (cmEditor && cmEditor.view) {
        cmEditor.view.dispatch({
          changes: { from: inlineRange.from, to: inlineRange.to, insert: inlineProposed },
        });
      } else {
        const ed = $("code-editor");
        ed.value =
          ed.value.slice(0, inlineRange.from) + inlineProposed + ed.value.slice(inlineRange.to);
      }
      onFileDirty(inlineRange.path);
      $("inline-edit-modal").classList.add("hidden");
      toast("Applied inline edit (press Ctrl+S to save)");
    };
    $("btn-check-diags").onclick = () => {
      const rel = getActiveFilePath();
      if (!rel) return toast("Open a file first.");
      runDiagnostics(rel, false);
    };
    $("btn-ai-tab").onclick = () => {
      aiTabEnabled = !aiTabEnabled;
      $("btn-ai-tab").classList.toggle("on", aiTabEnabled);
      if (!aiTabEnabled && cmEditor) cmEditor.setGhostText("");
      toast(
        aiTabEnabled
          ? "AI Tab autocomplete enabled (Tab to accept)"
          : "AI Tab autocomplete paused"
      );
    };
    $("btn-close-rename").onclick = () => $("rename-modal").classList.add("hidden");
    $("rename-modal").onclick = (e) => {
      if (e.target.id === "rename-modal") $("rename-modal").classList.add("hidden");
    };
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
        `<div style="color:var(--text);margin-bottom:4px">${Number(data.total_edits)} edit(s) across ${Number(data.file_count)} file(s):</div>` +
        (data.files || [])
          .map(
            (f) =>
              `<div class="mono" style="font-size:11px">${Render.esc(f.path)} (${Number(f.count)} · L${f.lines.slice(0, 5).map(Number).join(",")})</div>`
          )
          .join("");
      $("btn-rename-apply").disabled = false;
    };
    $("btn-rename-apply").onclick = async () => {
      const btn = $("btn-rename-apply");
      if (btn.disabled) return;
      const nextName = $("rename-new-input").value.trim();
      btn.disabled = true;
      try {
        const { ok, data } = await api("/api/ide/rename", {
          method: "POST",
          body: JSON.stringify({
            old_name: renameTargetSym,
            new_name: nextName,
            dry_run: false,
            approved: true,
          }),
        });
        if (!ok) return toast(data.error || "Rename failed");
        $("rename-modal").classList.add("hidden");
        onRenamed(data.applied_files || [], renameTargetSym, nextName, Number(data.total_edits || 0));
      } finally {
        btn.disabled = false;
      }
    };

    return {
      ensureCM6,
      runDiagnostics,
      openInlineEdit,
      showOutline,
      getValue() {
        return cmEditor ? cmEditor.getValue() : $("code-editor").value;
      },
      clearDiagnostics() {
        if (cmEditor) cmEditor.setDiagnostics([]);
      },
      jumpToLine(lineNo, col = 0) {
        if (cmEditor) cmEditor.jumpToLine(lineNo, col);
      },
      focus() {
        if (cmEditor) cmEditor.focus();
        else $("code-editor").focus();
      },
      setTheme(theme) {
        if (cmEditor) cmEditor.setTheme(theme);
      },
    };
  }

  window.ForgeIDE = { initIDEFeatures };
})();
