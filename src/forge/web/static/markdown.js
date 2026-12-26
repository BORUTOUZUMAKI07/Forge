/* Offline lightweight Markdown renderer + syntax highlighter (zero external CDN, XSS-safe) */
window.ForgeRender = (() => {
  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  const PY_KW = new Set([
    "def", "class", "return", "import", "from", "as", "if", "elif", "else",
    "for", "while", "try", "except", "finally", "with", "raise", "pass",
    "break", "continue", "and", "or", "not", "in", "is", "lambda", "yield",
    "async", "await", "True", "False", "None", "assert", "del", "global", "nonlocal",
  ]);
  const JS_KW = new Set([
    "function", "const", "let", "var", "return", "import", "export", "from",
    "if", "else", "for", "while", "try", "catch", "finally", "throw", "new",
    "class", "extends", "async", "await", "true", "false", "null", "undefined",
    "typeof", "instanceof", "interface", "type", "readonly", "default", "switch", "case",
  ]);
  const SH_KW = new Set([
    "if", "then", "else", "fi", "for", "do", "done", "export", "echo", "exit",
    "cd", "git", "uv", "python", "pytest", "npm", "forge", "ruff", "mypy",
  ]);

  function highlightLine(rawLine, lang) {
    if (lang === "diff") {
      const e = esc(rawLine);
      if (rawLine.startsWith("+++") || rawLine.startsWith("---")) return `<span class="tk-meta">${e}</span>`;
      if (rawLine.startsWith("@@")) return `<span class="tk-hunk">${e}</span>`;
      if (rawLine.startsWith("+")) return `<span class="tk-add">${e}</span>`;
      if (rawLine.startsWith("-")) return `<span class="tk-del">${e}</span>`;
      return e;
    }
    if (lang === "md") {
      const e = esc(rawLine);
      if (/^#{1,6}\s/.test(rawLine)) return `<span class="tk-kw">${e}</span>`;
      if (/^\s*[-*]\s/.test(rawLine)) return e.replace(/^(\s*[-*])/, '<span class="tk-op">$1</span>');
      return e.replace(/`([^`]+)`/g, '<span class="tk-str">`$1`</span>');
    }
    if (lang === "text") return esc(rawLine);

    const kws = lang === "python" ? PY_KW : (lang === "ts" || lang === "js") ? JS_KW : lang === "sh" ? SH_KW : new Set();
    const isHashComment = lang === "python" || lang === "yaml" || lang === "toml" || lang === "sh";
    const isSlashComment = lang === "ts" || lang === "js" || lang === "css";

    let out = "";
    let i = 0;
    const n = rawLine.length;

    while (i < n) {
      const ch = rawLine[i];
      if (isHashComment && ch === "#") {
        out += `<span class="tk-com">${esc(rawLine.slice(i))}</span>`;
        break;
      }
      if (isSlashComment && ch === "/" && rawLine[i + 1] === "/") {
        out += `<span class="tk-com">${esc(rawLine.slice(i))}</span>`;
        break;
      }
      if (lang === "html" && rawLine.slice(i, i + 4) === "<!--") {
        const end = rawLine.indexOf("-->", i + 4);
        const slice = end === -1 ? rawLine.slice(i) : rawLine.slice(i, end + 3);
        out += `<span class="tk-com">${esc(slice)}</span>`;
        i += slice.length;
        continue;
      }
      if (ch === '"' || ch === "'" || ch === "`") {
        let j = i + 1;
        while (j < n) {
          if (rawLine[j] === "\\") { j += 2; continue; }
          if (rawLine[j] === ch) { j += 1; break; }
          j += 1;
        }
        const tok = rawLine.slice(i, j);
        // JSON/YAML object keys look nicer as properties.
        if ((lang === "json") && rawLine.slice(j).trimStart().startsWith(":")) {
          out += `<span class="tk-prop">${esc(tok)}</span>`;
        } else {
          out += `<span class="tk-str">${esc(tok)}</span>`;
        }
        i = j;
        continue;
      }
      if (lang === "python" && ch === "@" && (i === 0 || /^\s+$/.test(rawLine.slice(0, i)))) {
        let j = i + 1;
        while (j < n && /[A-Za-z0-9_.]/.test(rawLine[j])) j++;
        out += `<span class="tk-fn">${esc(rawLine.slice(i, j))}</span>`;
        i = j;
        continue;
      }
      if (/[0-9]/.test(ch) && (i === 0 || !/[A-Za-z0-9_]/.test(rawLine[i - 1]))) {
        let j = i;
        while (j < n && /[0-9._xXa-fA-F]/.test(rawLine[j])) j++;
        out += `<span class="tk-num">${esc(rawLine.slice(i, j))}</span>`;
        i = j;
        continue;
      }
      if (/[A-Za-z_]/.test(ch)) {
        let j = i;
        while (j < n && /[A-Za-z0-9_-]/.test(rawLine[j])) j++;
        const word = rawLine.slice(i, j);
        if (kws.has(word)) {
          out += `<span class="tk-kw">${esc(word)}</span>`;
        } else if (rawLine[j] === "(") {
          out += `<span class="tk-fn">${esc(word)}</span>`;
        } else if (/^[A-Z][A-Za-z0-9_]+$/.test(word) && lang !== "yaml" && lang !== "toml") {
          out += `<span class="tk-type">${esc(word)}</span>`;
        } else if ((lang === "yaml" || lang === "toml") && rawLine.slice(j).trimStart().startsWith(":")) {
          out += `<span class="tk-prop">${esc(word)}</span>`;
        } else if (lang === "html" && i > 0 && (rawLine[i - 1] === "<" || (rawLine[i - 1] === "/" && rawLine[i - 2] === "<"))) {
          out += `<span class="tk-kw">${esc(word)}</span>`;
        } else {
          out += esc(word);
        }
        i = j;
        continue;
      }
      if (/[+\-*/%=!<>&|^~:]/.test(ch)) {
        out += `<span class="tk-op">${esc(ch)}</span>`;
        i++;
        continue;
      }
      out += esc(ch);
      i++;
    }
    return out;
  }

  function highlightCode(text, lang) {
    return String(text ?? "").split("\n").map((ln) => highlightLine(ln, lang)).join("\n");
  }

  function renderInline(raw) {
    let s = esc(raw);
    s = s.replace(/`([^`]+)`/g, '<code class="md-code">$1</code>');
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/\*([^*]+)\*/g, "<em>$1</em>");
    s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noreferrer">$1</a>');
    return s;
  }

  function renderMarkdown(md) {
    const lines = String(md ?? "").replace(/\r\n/g, "\n").split("\n");
    const out = [];
    let i = 0;
    let codeBlockCount = 0;

    while (i < lines.length) {
      const line = lines[i];

      // Fenced code block
      const fence = line.match(/^```(\w*)/);
      if (fence) {
        const lang = (fence[1] || "text").toLowerCase();
        const codeLines = [];
        i++;
        while (i < lines.length && !lines[i].startsWith("```")) {
          codeLines.push(lines[i]);
          i++;
        }
        i++; // skip closing fence
        const rawCode = codeLines.join("\n");
        const bid = `cb_${++codeBlockCount}`;
        out.push(
          `<div class="md-pre-wrap" data-lang="${esc(lang)}">` +
            `<div class="md-pre-head"><span>${esc(lang)}</span>` +
            `<button class="md-copy-btn" data-copy="${esc(bid)}">Copy</button></div>` +
            `<pre class="md-pre"><code id="${bid}">${highlightCode(rawCode, lang)}</code></pre>` +
          `</div>`
        );
        continue;
      }

      // Headings
      const h = line.match(/^(#{1,4})\s+(.*)$/);
      if (h) {
        const lvl = h[1].length;
        out.push(`<h${lvl} class="md-h${lvl}">${renderInline(h[2])}</h${lvl}>`);
        i++;
        continue;
      }

      // Horizontal rule
      if (/^---+$/.test(line.trim())) {
        out.push('<hr class="md-hr" />');
        i++;
        continue;
      }

      // Blockquote
      if (line.startsWith(">")) {
        const bq = [];
        while (i < lines.length && lines[i].startsWith(">")) {
          bq.push(lines[i].replace(/^>\s?/, ""));
          i++;
        }
        out.push(`<blockquote class="md-bq">${bq.map(renderInline).join("<br/>")}</blockquote>`);
        continue;
      }

      // Table
      if (line.includes("|") && i + 1 < lines.length && /^\|?[\s:-]+\|/.test(lines[i + 1])) {
        const parseRow = (r) => r.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
        const head = parseRow(line);
        i += 2;
        const bodyRows = [];
        while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
          bodyRows.push(parseRow(lines[i]));
          i++;
        }
        out.push(
          `<div class="md-table-wrap"><table class="md-table"><thead><tr>${head.map((c) => `<th>${renderInline(c)}</th>`).join("")}</tr></thead>` +
          `<tbody>${bodyRows.map((r) => `<tr>${r.map((c) => `<td>${renderInline(c)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`
        );
        continue;
      }

      // Unordered list
      if (/^\s*[-*]\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
          const text = lines[i].replace(/^\s*[-*]\s+/, "");
          const badge = text.match(/^\[?(PASS|FAIL|VERIFIED_PASS|FAILED|UNVERIFIED)\]?\s*(.*)$/);
          if (badge) {
            const cls = badge[1].includes("PASS") ? "ok" : badge[1].includes("FAIL") ? "err" : "warn";
            items.push(`<li><span class="pill-mini ${cls}">${esc(badge[1])}</span> ${renderInline(badge[2])}</li>`);
          } else {
            items.push(`<li>${renderInline(text)}</li>`);
          }
          i++;
        }
        out.push(`<ul class="md-list">${items.join("")}</ul>`);
        continue;
      }

      // Ordered list
      if (/^\s*\d+\.\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
          items.push(`<li>${renderInline(lines[i].replace(/^\s*\d+\.\s+/, ""))}</li>`);
          i++;
        }
        out.push(`<ol class="md-list">${items.join("")}</ol>`);
        continue;
      }

      if (!line.trim()) {
        i++;
        continue;
      }

      out.push(`<p class="md-p">${renderInline(line)}</p>`);
      i++;
    }
    return out.join("\n");
  }

  return { esc, highlightCode, highlightLine, renderMarkdown };
})();
