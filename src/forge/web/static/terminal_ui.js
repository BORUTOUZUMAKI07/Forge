(() => {
  function initTerminal($, api) {
    let xtermInst = null;
    let termMode = "policy";
    let ptyPollTimer = null;
    let termHistory = [];
    let termHistIdx = -1;

    const useXterm = () => Boolean(window.ForgeXterm);
    const stopPTYPoll = () => {
      if (ptyPollTimer) {
        clearInterval(ptyPollTimer);
        ptyPollTimer = null;
      }
    };
    const fitAndResizePTY = () => {
      if (!xtermInst || termMode !== "pty" || $("terminal-drawer").classList.contains("hidden")) {
        return;
      }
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
      if (!ok || !data.output) return;
      if (xtermInst && useXterm()) {
        xtermInst.write(data.output);
      } else {
        const out = $("term-output");
        out.textContent += data.output;
        out.scrollTop = out.scrollHeight;
      }
    };
    const setTermMode = async (mode) => {
      termMode = mode;
      syncTermUI(mode);
      if (mode === "pty") {
        const inst = ensureXterm();
        const dims = inst ? inst.fit() : { cols: 120, rows: 30 };
        const r = await api("/api/pty/start", { method: "POST", body: JSON.stringify(dims) });
        if (termMode !== "pty") return;
        if (!r.ok) {
          const msg = `[pty unavailable] ${r.data.error || "failed"}`;
          if (inst) inst.write(`\r\n${msg}\r\n`);
          else $("term-output").textContent += `\n${msg}\n`;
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
    $("btn-pty-ctrlc").onclick = () =>
      api("/api/pty/write", { method: "POST", body: JSON.stringify({ data: "\x03" }) });
    $("btn-pty-stop").onclick = async () => {
      stopPTYPoll();
      await api("/api/pty/stop", { method: "POST" });
      if (xtermInst) xtermInst.write("\r\n[PTY stopped]\r\n");
      else $("term-output").textContent += "\n[PTY stopped]\n";
      setTermMode("policy");
    };
    const refreshPtyStatus = async () => {
      const { ok, data } = await api("/api/pty/status");
      if (!ok) return;
      const btn = $("term-mode-pty");
      btn.title = data.available
        ? data.running
          ? "Interactive PTY (running)"
          : "Interactive PTY (available)"
        : "Interactive PTY unavailable on this host";
      btn.classList.toggle("on", Boolean(data.running));
    };

    $("btn-terminal").onclick = () => {
      const hidden = $("terminal-drawer").classList.toggle("hidden");
      $("btn-terminal").classList.toggle("active", !hidden);
      if (!hidden) {
        refreshPtyStatus();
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
        const r = await api("/api/pty/write", {
          method: "POST",
          body: JSON.stringify({ data: cmd + "\r" }),
        });
        if (!r.ok) {
          out.textContent += `\n[pty error] ${r.data.error || "write failed"}\n`;
          out.scrollTop = out.scrollHeight;
        }
        setTimeout(pollPTY, 120);
        return;
      }
      out.textContent += `\n${$("term-cwd").textContent} ❯ ${cmd}\n`;
      const r = await api("/api/terminal", {
        method: "POST",
        body: JSON.stringify({ command: cmd }),
      });
      if (r.data.cwd) $("term-cwd").textContent = r.data.cwd;
      out.textContent += r.data.execution
        ? (r.data.execution.combined_tail || `(exit ${r.data.execution.exit_code})`) + "\n"
        : `[blocked] ${r.data.error}\n`;
      out.scrollTop = out.scrollHeight;
    };
    $("btn-term-run").onclick = runTerm;
    $("term-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        runTerm();
        return;
      }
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

    return {
      setTheme(theme) {
        if (xtermInst) xtermInst.setTheme(theme);
      },
    };
  }

  window.ForgeTerminal = { initTerminal };
})();
