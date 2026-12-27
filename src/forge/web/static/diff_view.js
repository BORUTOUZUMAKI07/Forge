(() => {
  function renderDiff(opts) {
    const {
      box,
      summaryEl,
      hunks,
      diffMode,
      collapsedFiles,
      Icons,
      Render,
      api,
      toast,
      onMutated,
      onRenderTabs,
    } = opts;

    box.innerHTML = "";
    if (onRenderTabs) onRenderTabs();

    const totalAdds = hunks.reduce(
      (a, h) => a + h.lines.filter((l) => l.startsWith("+") && !l.startsWith("+++")).length,
      0
    );
    const totalDels = hunks.reduce(
      (a, h) => a + h.lines.filter((l) => l.startsWith("-") && !l.startsWith("---")).length,
      0
    );
    summaryEl.innerHTML = hunks.length
      ? `${hunks.length} hunk${hunks.length === 1 ? "" : "s"} · <span style="color:var(--ok)">+${totalAdds}</span> <span style="color:var(--err)">−${totalDels}</span>`
      : "Working tree clean";

    if (!hunks.length) {
      box.innerHTML = `<div class="empty-editor"><div class="empty-glyph">${Icons.svg("check", 32)}</div><span class="muted">No unstaged diff hunks.</span></div>`;
      return;
    }

    const byFile = new Map();
    hunks.forEach((h) => {
      if (!byFile.has(h.path)) byFile.set(h.path, []);
      byFile.get(h.path).push(h);
    });

    for (const [fpath, fileHunks] of byFile.entries()) {
      const adds = fileHunks.reduce(
        (a, h) => a + h.lines.filter((l) => l.startsWith("+") && !l.startsWith("+++")).length,
        0
      );
      const dels = fileHunks.reduce(
        (a, h) => a + h.lines.filter((l) => l.startsWith("-") && !l.startsWith("---")).length,
        0
      );
      const fileCard = document.createElement("div");
      const collapsed = collapsedFiles.has(fpath);
      fileCard.className = `diff-file ${collapsed ? "collapsed" : ""}`;

      const fhead = document.createElement("div");
      fhead.className = "diff-file-head";
      fhead.innerHTML =
        `<span class="tree-chev">${Icons.svg(collapsed ? "chevronRight" : "chevronDown", 11)}</span>` +
        `${Icons.fileIcon(fpath, 14)}` +
        `<span class="diff-file-path">${Render.esc(fpath)}</span>` +
        `<span class="diff-stat"><span class="p">+${adds}</span><span class="m">−${dels}</span></span>`;
      fhead.onclick = () => {
        if (collapsedFiles.has(fpath)) collapsedFiles.delete(fpath);
        else collapsedFiles.add(fpath);
        renderDiff(opts);
      };
      fileCard.appendChild(fhead);

      const fbody = document.createElement("div");
      fbody.className = "diff-file-body";
      fileHunks.forEach((h) => {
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
          const r = await api("/api/git/hunk", {
            method: "POST",
            body: JSON.stringify({ id: h.id, reverse: false }),
          });
          toast(r.data.ok ? "Hunk staged" : r.data.output || r.data.error);
          onMutated(h.path);
        };
        const rej = document.createElement("button");
        rej.className = "btn sm ghost";
        rej.style.color = "var(--err)";
        rej.textContent = h.untracked ? "Delete" : "Reject";
        rej.onclick = async () => {
          if (h.untracked && !confirm(`Delete untracked file ${h.path}?`)) return;
          const r = await api("/api/git/hunk", {
            method: "POST",
            body: JSON.stringify({ id: h.id, reverse: true }),
          });
          toast(r.data.ok ? (h.untracked ? "Deleted" : "Hunk reverted") : r.data.output || r.data.error);
          onMutated(h.path);
        };
        btns.append(acc, rej);
        hbar.appendChild(btns);
        hb.appendChild(hbar);

        const m = h.header.match(/@@ -(\d+)(?:,\d+)? \+(\d+)/);
        let oldNo = m ? Number(m[1]) : 1;
        let newNo = m ? Number(m[2]) : 1;
        const sc = document.createElement("div");
        sc.className = "hunk-scroll";
        const tbl = document.createElement("table");

        if (diffMode === "unified") {
          tbl.className = "u-diff";
          tbl.innerHTML = h.lines
            .map((ln) => {
              if (ln.startsWith("+"))
                return `<tr class="add"><td class="ln"></td><td class="ln">${newNo++}</td><td>${Render.esc(ln)}</td></tr>`;
              if (ln.startsWith("-"))
                return `<tr class="del"><td class="ln">${oldNo++}</td><td class="ln"></td><td>${Render.esc(ln)}</td></tr>`;
              return `<tr><td class="ln">${oldNo++}</td><td class="ln">${newNo++}</td><td>${Render.esc(ln)}</td></tr>`;
            })
            .join("");
        } else {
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
              return (
                `<tr>` +
                `<td class="l ${l.cls}"><div class="sbs-row"><span class="sbs-ln">${l.ln}</span><span class="sbs-tx">${Render.esc(l.txt)}</span></div></td>` +
                `<td class="${r.cls}"><div class="sbs-row"><span class="sbs-ln">${r.ln}</span><span class="sbs-tx">${Render.esc(r.txt)}</span></div></td>` +
                `</tr>`
              );
            })
            .join("");
        }
        sc.appendChild(tbl);
        hb.appendChild(sc);
        fbody.appendChild(hb);
      });
      fileCard.appendChild(fbody);
      box.appendChild(fileCard);
    }
  }

  window.ForgeDiff = { renderDiff };
})();
