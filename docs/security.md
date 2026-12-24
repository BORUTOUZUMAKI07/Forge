# Forge Security & Threat Model

Forge is a local-first coding agent that runs inside a single-user git repository. This document states what is enforced, what is best-effort defense-in-depth, and what remains outside Forge's boundary.

## Core Security Controls

1. **Workspace Jail (`src/forge/safety/workspace.py`)**
   - Every file read, write, patch, search, and shell `cwd` resolves inside `repo_root`.
   - Blocks `..` traversal and symlink escapes (verified via `Path.resolve()`).

2. **Path Access Policy (`src/forge/safety/path_policy.py`)**
   - **Deny read:** `.env`, `.env.*` (except `.env.example`/`.env.sample`/`.env.template`), SSH/AWS/GPG dirs, private keys (`*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`), and credential files (`credentials.json`, `.netrc`, `.pypirc`, `.npmrc`, `secrets.*`).
   - **Deny write/patch/delete/restore:** `.git/**`, `.forge/**`, `.env*`, private keys, and lockfiles (`uv.lock`, `package-lock.json`, `pnpm-lock.yaml`, etc.) unless explicitly allowed.
   - Enforced across `read_file`, `list_files`, `search_text`, `apply_patch`, `write_file`, `git_restore`, `repo_map`, and `ContextAssembler`.

3. **Command Policy (`src/forge/safety/policy.py`)**
   - Classifies commands into `SAFE`, `ASK`, and `BLOCKED`.
   - **Blocked:** destructive deletes (`rm -rf /`), disk ops, shutdown/reboot, fork bombs, `curl|sh`, `git push`, `git clean -fdx`, `git restore .`, `env`/`printenv`, credential reads, `sudo`/`runas`, `rg --pre`, `find -exec/-delete`, `git -c` / `--ext-diff` / `core.hooksPath`, `xargs`, `eval`, package publishing, and curl/wget file exfiltration flags.
   - **ASK:** `python -c`, `node -e`, `ruby -e`, `perl -e`, nested shells (`cmd /c`, `powershell -Command`), dependency installs, mutating git ops, network commands, and unrecognized commands. Non-interactive runs default to **deny**.

4. **Subprocess Environment Sanitization (`src/forge/tools/shell.py`)**
   - Shell commands do **not** inherit the full secret-laden process environment by default.
   - Only safe OS/runtime essentials (`PATH`, `SYSTEMROOT`, `HOME`, `LANG`, `VIRTUAL_ENV`, etc.) are forwarded unless explicitly allowlisted.

5. **Session ID Validation (`src/forge/safety/path_policy.py`)**
   - Session IDs must match `^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$` before touching SQLite or trace file paths.

6. **Secret Redaction (`src/forge/safety/redact.py`)**
   - Masks registered `.env` secret literals, private key blocks, Authorization/Bearer headers, provider API key prefixes, URL query tokens, connection-string passwords, and JSON/env key-value secret fields before logs, traces, prompts, and errors.

7. **SSRF-Safe `web_fetch` (`src/forge/tools/web_fetch.py`)**
   - Disabled by default (`WEB_FETCH_ENABLED=false`).
   - Only allows `http`/`https` on ports `80`/`443` without embedded credentials.
   - Resolves DNS and rejects private, loopback, link-local, reserved, multicast, and metadata IPs on **every redirect hop** (max 5 redirects, total timeout cap, 512 KiB body cap).

## Limitations & Residual Risk

- Command policy is **defense-in-depth**, not an OS container or VM sandbox. Treat untrusted repositories with caution.
- Prompt injection via malicious repo files can still influence model outputs; Forge mitigates impact via patch-first edits, path policies, command policies, env sanitization, and explicit verification.
- `web_fetch` validates DNS before requesting, pins the TCP connection to the validated IP (preserving `Host` and TLS `sni_hostname`), and revalidates every redirect hop — preventing DNS-rebinding TOCTOU between validation and connect.
- `run_command` executes simple non-compound commands with `shell=False` (via `shlex.split` + executable lookup against sanitized `PATH`) and uses `shell=True` only for policy-allowed compound commands or shell builtins, where shell syntax differs between POSIX `sh`, Windows `cmd.exe`, and PowerShell. Arbitrary modifications to pre-existing files by shell commands are **not** auto-reverted by `RollbackManager` (only `apply_patch`, `write_file`, and `git_restore` targets are snapshotted); `ActionExecutor` diffs `git status` before/after `run_command` and emits a warning + audit event. Newly created untracked shell files are only removed on rollback when `ROLLBACK_CLEAN_UNTRACKED=true` is explicitly opted in.
- On Linux (`bwrap`) and macOS (`sandbox-exec`), `--sandbox os` wraps command execution inside OS-level isolation; Windows lacks an unprivileged equivalent, so `--sandbox os` fails closed (exit `5`). Opt-in container isolation is available via `--sandbox docker`.
- `verify_command` rejects `BLOCKED` commands via `classify_command()`, enforces `PermissionEngine` rules, and enforces `ASK` approval semantics inside `AgentRunner` (`--approve-ask` in `auto` mode, interactive confirmation in `edit` mode).
- All six configured provider adapters are wired: `groq`, `gemini`, `openrouter`, `openai`, `anthropic`, and `ollama`.
- `ForgeStore` validates `session_id` on every session-scoped method, and `PermissionEngine` / `ActionExecutor` honor custom `FORGE_DIR` paths.
