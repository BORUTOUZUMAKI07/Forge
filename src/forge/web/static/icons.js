/* Minimal monochrome-tinted SVG icon set + file-type glyphs (100% offline, zero CDN) */
window.ForgeIcons = (() => {
  const paths = {
    forge:
      '<path d="M12 2.5L20 7v10l-8 4.5L4 17V7l8-4.5z" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/>' +
      '<path d="M12 21.5V12M20 7l-8 5-8-5" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/>' +
      '<circle cx="12" cy="12" r="1.6" fill="currentColor"/>',
    files: '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
    search: '<circle cx="11" cy="11" r="6.5"/><path d="m19.5 19.5-3.6-3.6"/>',
    git: '<circle cx="6" cy="6" r="2.2"/><circle cx="18" cy="6" r="2.2"/><circle cx="6" cy="18" r="2.2"/><path d="M6 8.2v7.6M18 8.2c0 3.8-5.5 2.5-12 6.8"/>',
    history: '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/><path d="M12 7.5V12l3 1.8"/>',
    code: '<path d="m8 7-5 5 5 5M16 7l5 5-5 5M13.5 5l-3 14"/>',
    diff: '<path d="M5 12h14M12 5v14" stroke-opacity="0"/><rect x="4" y="4" width="16" height="16" rx="2.5"/><path d="M8.5 9.5h7M12 6v7M8.5 16.5h7"/>',
    doc: '<path d="M14 2.5H6.5a2 2 0 0 0-2 2v15a2 2 0 0 0 2 2h11a2 2 0 0 0 2-2V8z"/><path d="M14 2.5V8h5.5M8.5 13h7M8.5 16.5h5"/>',
    layers: '<path d="m12 3 8.5 4.6L12 12.2 3.5 7.6 12 3z"/><path d="m3.5 12 8.5 4.6 8.5-4.6"/><path d="m3.5 16.4 8.5 4.6 8.5-4.6"/>',
    shield: '<path d="M12 2.5 4.5 5.4v6c0 5.1 3.1 9.1 7.5 10.6 4.4-1.5 7.5-5.5 7.5-10.6v-6L12 2.5z"/>',
    terminal: '<path d="m5.5 7.5 4.5 4.5-4.5 4.5M12 16.5h6.5"/>',
    settings: '<circle cx="12" cy="12" r="2.8"/><path d="M19.4 15a1.6 1.6 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.6 1.6 0 0 0-1.8-.3 1.6 1.6 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.6 1.6 0 0 0-1-1.5 1.6 1.6 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.6 1.6 0 0 0 .3-1.8 1.6 1.6 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.6 1.6 0 0 0 1.5-1 1.6 1.6 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.6 1.6 0 0 0 1.8.3H9a1.6 1.6 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.6 1.6 0 0 0 1 1.5 1.6 1.6 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.6 1.6 0 0 0-.3 1.8V9a1.6 1.6 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.6 1.6 0 0 0-1.5 1z"/>',
    sun: '<circle cx="12" cy="12" r="3.8"/><path d="M12 2.5v2M12 19.5v2M5.3 5.3l1.4 1.4M17.3 17.3l1.4 1.4M2.5 12h2M19.5 12h2M5.3 18.7l1.4-1.4M17.3 6.7l1.4-1.4"/>',
    moon: '<path d="M20.5 13A8.5 8.5 0 1 1 11 3.5a6.6 6.6 0 0 0 9.5 9.5z"/>',
    bell: '<path d="M18 8.5a6 6 0 0 0-12 0c0 6.5-2.8 8.5-2.8 8.5h17.6S18 15 18 8.5"/><path d="M13.6 20.5a2 2 0 0 1-3.2 0"/>',
    arrowUp: '<path d="M12 18.5V5.5M6.5 11 12 5.5 17.5 11"/>',
    stop: '<rect x="6.5" y="6.5" width="11" height="11" rx="2" fill="currentColor" stroke="none"/>',
    check: '<path d="m19.5 6.5-10 10.5L5 12.5"/>',
    x: '<path d="M17.5 6.5 6.5 17.5M6.5 6.5l11 11"/>',
    plus: '<path d="M12 5v14M5 12h14"/>',
    chevronRight: '<path d="m9.5 17.5 5.5-5.5-5.5-5.5"/>',
    chevronDown: '<path d="m6.5 9.5 5.5 5.5 5.5-5.5"/>',
    copy: '<rect x="9" y="9" width="11.5" height="11.5" rx="2"/><path d="M5.5 15H4.8A1.8 1.8 0 0 1 3 13.2V4.8A1.8 1.8 0 0 1 4.8 3h8.4A1.8 1.8 0 0 1 15 4.8v.7"/>',
    refresh: '<path d="M20.5 12a8.5 8.5 0 0 1-14.6 5.9L3.5 15.5M3.5 12a8.5 8.5 0 0 1 14.6-5.9L20.5 8.5"/><path d="M20.5 3.5v5h-5M3.5 20.5v-5h5"/>',
    sparkles: '<path d="m12 3.5 1.7 5.3 5.3 1.7-5.3 1.7L12 17.5l-1.7-5.3L5 10.5l5.3-1.7z"/>',
    folder: '<path d="M3.5 7.2a1.8 1.8 0 0 1 1.8-1.8h4l1.8 1.8h7.6a1.8 1.8 0 0 1 1.8 1.8v8a1.8 1.8 0 0 1-1.8 1.8H5.3a1.8 1.8 0 0 1-1.8-1.8z"/>',
    folderOpen: '<path d="M3.5 7.2a1.8 1.8 0 0 1 1.8-1.8h4l1.8 1.8h7.4a1.8 1.8 0 0 1 1.8 1.8v1.2H5.6L3.5 17.5z"/><path d="M3.5 17.5 5.6 10.2h14.9l-2 7.3a1.5 1.5 0 0 1-1.5 1.1H4.8a1.3 1.3 0 0 1-1.3-1.1z"/>',
    file: '<path d="M14 2.8H6.5a1.8 1.8 0 0 0-1.8 1.8v14.8a1.8 1.8 0 0 0 1.8 1.8h11a1.8 1.8 0 0 0 1.8-1.8V8z"/><path d="M14 2.8V8h5.3"/>',
    branch: '<circle cx="6.5" cy="6" r="2"/><circle cx="17.5" cy="6" r="2"/><circle cx="6.5" cy="18" r="2"/><path d="M6.5 8v8M17.5 8c0 3.6-5.2 2.4-11 6.4"/>',
    upload: '<path d="M20.5 15v3.5a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2V15M16.5 8.5 12 4 7.5 8.5M12 4v11.5"/>',
    wrench: '<path d="M14.7 6.3a3.8 3.8 0 0 0-5.2 5.2L3.5 17.5l3 3 6-6a3.8 3.8 0 0 0 5.2-5.2l-2.8 2.8-2-2z"/>',
    send: '<path d="M21.5 2.5 11 13M21.5 2.5 14.5 21l-3.8-8-8.2-3.5z"/>',
    collapse: '<path d="m7.5 15 4.5 4.5 4.5-4.5M7.5 9 12 4.5 16.5 9"/>',
    at: '<circle cx="12" cy="12" r="3.8"/><path d="M15.8 8.2v4.6a2.8 2.8 0 0 0 5.6 0v-.8A9.4 9.4 0 1 0 16.3 20"/>',
    book: '<path d="M4.5 19.2A2.3 2.3 0 0 1 6.8 17H19.5"/><path d="M6.8 3H19.5v18H6.8A2.3 2.3 0 0 1 4.5 18.7V5.3A2.3 2.3 0 0 1 6.8 3z"/>',
    bolt: '<path d="M13 2.5 4 13.5h7l-1 8 9-11h-7z"/>',
    panelLeft: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/>',
    panelRight: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M15 4v16"/>',
    dot: '<circle cx="12" cy="12" r="4" fill="currentColor" stroke="none"/>',
  };

  // Quiet muted file-type colors matching Zed / Linear Dark
  const extStyles = {
    py:   { color: "#76a9cf", glyph: "py" },
    pyi:  { color: "#76a9cf", glyph: "py" },
    ts:   { color: "#6899d0", glyph: "ts" },
    tsx:  { color: "#6899d0", glyph: "ts" },
    js:   { color: "#c9b36b", glyph: "js" },
    jsx:  { color: "#c9b36b", glyph: "js" },
    mjs:  { color: "#c9b36b", glyph: "js" },
    cjs:  { color: "#c9b36b", glyph: "js" },
    json: { color: "#c69c6d", glyph: "braces" },
    yaml: { color: "#b67e8c", glyph: "config" },
    yml:  { color: "#b67e8c", glyph: "config" },
    toml: { color: "#9c87b8", glyph: "config" },
    ini:  { color: "#858894", glyph: "config" },
    cfg:  { color: "#858894", glyph: "config" },
    md:   { color: "#8c92a4", glyph: "md" },
    html: { color: "#c7866b", glyph: "code" },
    htm:  { color: "#c7866b", glyph: "code" },
    css:  { color: "#6baab8", glyph: "style" },
    sh:   { color: "#7ab085", glyph: "term" },
    bash: { color: "#7ab085", glyph: "term" },
    ps1:  { color: "#76a9cf", glyph: "term" },
    go:   { color: "#68b0bf", glyph: "code" },
    rs:   { color: "#c2866b", glyph: "code" },
    sql:  { color: "#76b39d", glyph: "doc" },
    lock: { color: "#6a6d76", glyph: "lock" },
    txt:  { color: "#7c7f88", glyph: "file" },
  };

  const fileGlyphs = {
    py: '<path d="M9.5 6.2C9.5 4.9 10.5 4 12 4s2.5.9 2.5 2.2v3.3H9c-1.7 0-3 1.2-3 2.8v1.2c0 1.4 1 2.4 2.3 2.5V14c0-1.4 1.1-2.5 2.5-2.5h3.7c1.6 0 3-1.2 3-2.8V7.2"/><path d="M14.5 17.8c0 1.3-1 2.2-2.5 2.2s-2.5-.9-2.5-2.2v-3.3H15c1.7 0 3-1.2 3-2.8v-1.2"/><circle cx="11.2" cy="6.6" r=".6" fill="currentColor" stroke="none"/><circle cx="12.8" cy="17.4" r=".6" fill="currentColor" stroke="none"/>',
    ts: '<rect x="3.5" y="3.5" width="17" height="17" rx="3"/><path d="M7.5 10.5h4.2M9.6 10.5v6M16.5 11.4a1.6 1.6 0 0 0-2.6.6c0 1.4 2.8 1.2 2.8 2.8a1.7 1.7 0 0 1-3 .9"/>',
    js: '<rect x="3.5" y="3.5" width="17" height="17" rx="3"/><path d="M10 10.5v4.6a1.4 1.4 0 0 1-2.4 1M16.5 11.4a1.6 1.6 0 0 0-2.6.6c0 1.4 2.8 1.2 2.8 2.8a1.7 1.7 0 0 1-3 .9"/>',
    braces: '<path d="M8.5 5c-1.6 0-2.3.8-2.3 2.2v2.4c0 1.1-.6 1.9-1.7 2.4 1.1.5 1.7 1.3 1.7 2.4v2.4c0 1.4.7 2.2 2.3 2.2M15.5 5c1.6 0 2.3.8 2.3 2.2v2.4c0 1.1.6 1.9 1.7 2.4-1.1.5-1.7 1.3-1.7 2.4v2.4c0 1.4-.7 2.2-2.3 2.2"/>',
    config: '<path d="M4 7h10M18 7h2M4 12h4M12 12h8M4 17h12M20 17h0"/><circle cx="16" cy="7" r="1.8"/><circle cx="10" cy="12" r="1.8"/><circle cx="18" cy="17" r="1.8"/>',
    md: '<rect x="3" y="5.5" width="18" height="13" rx="2"/><path d="M6.5 14.5V9.5l2.2 2.8 2.2-2.8v5M16 9.5v5M14.2 12.7l1.8 1.8 1.8-1.8"/>',
    code: '<path d="m8.5 8-4 4 4 4M15.5 8l4 4-4 4M13.2 6.5l-2.4 11"/>',
    style: '<path d="M9.5 4.5 7 19.5M16.5 4.5 14 19.5M5 9h14.5M4.5 15H19"/>',
    term: '<path d="m5.5 7.5 4.5 4.5-4.5 4.5M12 16.5h6.5"/>',
    lock: '<rect x="5" y="10.5" width="14" height="10" rx="2"/><path d="M8 10.5V7.8a4 4 0 0 1 8 0v2.7"/>',
    git: '<circle cx="12" cy="12" r="3"/><path d="M3 12h6M15 12h6"/>',
    doc: paths.doc,
    file: paths.file,
  };

  function svg(name, size = 14, cls = "") {
    const inner = paths[name] || paths.file;
    const isBrand = name === "forge";
    const attrs = isBrand
      ? `viewBox="0 0 24 24" width="${size}" height="${size}" class="ico ${cls}"`
      : `viewBox="0 0 24 24" width="${size}" height="${size}" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" class="ico ${cls}"`;
    return `<svg ${attrs} aria-hidden="true">${inner}</svg>`;
  }

  function fileIcon(filename, size = 14) {
    const lower = (filename || "").toLowerCase();
    let style = null;
    if (lower.startsWith(".git")) style = { color: "#8c8f99", glyph: "git" };
    else if (lower.startsWith(".env")) style = { color: "#c29b61", glyph: "lock" };
    else {
      const parts = lower.split(".");
      const ext = parts.length > 1 ? parts.pop() : "";
      style = extStyles[ext] || { color: "#7c7f88", glyph: "file" };
    }
    const inner = fileGlyphs[style.glyph] || fileGlyphs.file;
    return (
      `<svg viewBox="0 0 24 24" width="${size}" height="${size}" fill="none" ` +
      `stroke="${style.color}" stroke-width="1.6" stroke-linecap="round" ` +
      `stroke-linejoin="round" class="ico file-svg" aria-hidden="true">${inner}</svg>`
    );
  }

  function langFromPath(path) {
    const ext = (path.split(".").pop() || "").toLowerCase();
    const map = {
      py: "python", pyi: "python", ts: "ts", tsx: "ts", js: "js", jsx: "js", mjs: "js",
      json: "json", yml: "yaml", yaml: "yaml", toml: "toml", md: "md",
      html: "html", htm: "html", css: "css", sh: "sh", bash: "sh", ps1: "sh",
      diff: "diff", patch: "diff",
    };
    return map[ext] || "text";
  }

  return { svg, fileIcon, fileBadge: fileIcon, langFromPath };
})();
