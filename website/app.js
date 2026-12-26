(() => {
  // Interactive preview tabs
  document.querySelectorAll(".pw-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".pw-tab").forEach((b) => b.classList.toggle("active", b === btn));
      document.querySelectorAll(".pw-body").forEach((p) => p.classList.toggle("active", p.id === `pw-${btn.dataset.pw}`));
    });
  });

  // Tabbed install blocks
  document.querySelectorAll(".inst-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".inst-tab").forEach((b) => b.classList.toggle("active", b === btn));
      document.querySelectorAll(".inst-pane").forEach((p) => p.classList.toggle("active", p.id === `inst-${btn.dataset.inst}`));
    });
  });

  // Copy buttons
  document.querySelectorAll(".copy-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = document.getElementById(btn.dataset.copyTarget);
      if (!target) return;
      navigator.clipboard.writeText(target.textContent || "").then(() => {
        const old = btn.textContent;
        btn.textContent = "Copied!";
        setTimeout(() => (btn.textContent = old), 1400);
      });
    });
  });
})();
