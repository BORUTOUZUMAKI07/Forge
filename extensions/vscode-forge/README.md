# Forge VS Code Extension (Local `.vsix`)

Lightweight, zero-telemetry VS Code wrapper around your locally installed `forge` CLI (`forge exec --json`, `forge plan`, `forge review`, and `forge web`).

## Package & Install Locally (Free)

```bash
npm install -g @vscode/vsce
cd extensions/vscode-forge
vsce package
code --install-extension forge-coding-agent-0.1.0.vsix
```
