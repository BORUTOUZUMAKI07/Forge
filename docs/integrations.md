# Local Integrations (VS Code, CI, Python API)

Forge stays local-first and single-user by design (no hosted SaaS server or auth layer). You can still embed Forge cleanly into editors, scripts, and CI pipelines using `forge exec --json` or the Python `AgentRunner` API.

## 1. Machine-Readable CLI (`forge exec --json`)

`forge exec --json` emits newline-delimited JSONL events (`ForgeEvent`) suitable for editor extensions, scripts, and CI logs:

```bash
forge exec "Fix failing unit test in tests/test_math.py" --repo . --mode auto --json
```

Exit codes match the CLI contract:
- `0`: `VERIFIED_PASS`
- `2`: `FAILED`
- `3`: `UNVERIFIED` or `CANCELLED`
- `4`: `BUDGET_HIT`
- `5`: config or safety policy error

Use `--sandbox win-restricted` (Windows Low-IL Restricted Token), `--sandbox os` (Linux `bwrap` / macOS `sandbox-exec`), `--sandbox docker`, or `--sandbox worktree` to isolate execution.

## 2. VS Code Task (`.vscode/tasks.json`)

```json
{
  "version": "2.0.0",
  "tasks": [
    {
      "label": "Forge: Fix Task (Worktree)",
      "type": "shell",
      "command": "forge",
      "args": ["run", "${input:forgeTask}", "--repo", "${workspaceFolder}", "--worktree"],
      "problemMatcher": []
    },
    {
      "label": "Forge: Review Git Diff",
      "type": "shell",
      "command": "forge",
      "args": ["review", "--repo", "${workspaceFolder}"],
      "problemMatcher": []
    }
  ],
  "inputs": [
    {
      "id": "forgeTask",
      "type": "promptString",
      "description": "Describe the coding task for Forge"
    }
  ]
}
```

## 3. Direct Python API (`AgentRunner`)

```python
from pathlib import Path
from forge.agent.loop import AgentRunner
from forge.config import load_config
from forge.types import RunMode

repo = Path(".").resolve()
config = load_config(repo_root=repo)
runner = AgentRunner(config=config, repo_root=repo)
try:
    verdict = runner.run(
        "Add edge-case guard for empty input in parser.py",
        mode=RunMode.EDIT,
        verify_command="pytest -q",
    )
    print(verdict.status.value, verdict.reason, verdict.changed_files)
finally:
    runner.close()
```

## 4. External LSP Servers (Full Compiler Diagnostics)

Forge uses pure-Python indexing by default and automatically connects to external LSP servers when installed on `PATH`:
- Python: `npm install -g pyright` (`pyright-langserver`)
- TypeScript / JavaScript: `npm install -g typescript typescript-language-server`
- Go: `go install golang.org/x/tools/gopls@latest`
- Rust: `rustup component add rust-analyzer`

Forge auto-discovers both workspace-local (`node_modules/typescript/lib`) and global npm `typescript/lib` installations for `typescript-language-server`.

## 5. Sandbox Options by Platform

| Flag | Platform | Mechanism |
| --- | --- | --- |
| `--sandbox host` | All | Sanitized env + workspace jail + command policy + `shell=False` chains/pipelines |
| `--sandbox worktree` | All | Isolated temporary git worktree (supports `--apply-worktree`) |
| `--sandbox win-restricted` | Windows | Pure-Python Win32 Low-Integrity (`S-1-16-4096`) Restricted Token (blocks medium-IL writes) |
| `--sandbox os` | Linux / macOS | `bwrap` (Linux / WSL2 Ubuntu) or `sandbox-exec` (macOS) |
| `--sandbox docker` | All (Docker daemon) | Ephemeral container (`--network none`, `--read-only`, `--cap-drop ALL`) |
