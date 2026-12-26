"use strict";

const vscode = require("vscode");
const { spawn } = require("child_process");

function getWorkspaceRoot() {
  const folders = vscode.workspace.workspaceFolders;
  return folders && folders.length ? folders[0].uri.fsPath : process.cwd();
}

function runForge(args, title) {
  const channel = vscode.window.createOutputChannel("Forge");
  channel.show(true);
  channel.appendLine(`==> [${title}] forge ${args.join(" ")}`);
  const proc = spawn("forge", args, { cwd: getWorkspaceRoot(), shell: false });
  proc.stdout.on("data", (buf) => channel.append(buf.toString()));
  proc.stderr.on("data", (buf) => channel.append(buf.toString()));
  proc.on("error", (err) => {
    vscode.window.showErrorMessage(`Failed to start forge: ${err.message}. Install forge globally first.`);
  });
  proc.on("close", (code) => {
    channel.appendLine(`\n==> Exited with code ${code}`);
    if (code === 0) {
      vscode.window.showInformationMessage(`Forge ${title} completed (VERIFIED_PASS).`);
    } else {
      vscode.window.showWarningMessage(`Forge ${title} finished with exit code ${code}. See Forge output.`);
    }
  });
}

function activate(context) {
  context.subscriptions.push(
    vscode.commands.registerCommand("forge.runTask", async () => {
      const task = await vscode.window.showInputBox({ prompt: "Task for Forge to solve and verify" });
      if (!task) return;
      runForge(["exec", task, "--repo", getWorkspaceRoot(), "--mode", "edit", "--json"], "Run Task");
    }),
    vscode.commands.registerCommand("forge.planTask", async () => {
      const task = await vscode.window.showInputBox({ prompt: "Task for Forge to plan (read-only)" });
      if (!task) return;
      runForge(["plan", task, "--repo", getWorkspaceRoot()], "Plan Task");
    }),
    vscode.commands.registerCommand("forge.reviewDiff", () => {
      runForge(["review", "--repo", getWorkspaceRoot()], "Review Diff");
    }),
    vscode.commands.registerCommand("forge.openWebIde", () => {
      const term = vscode.window.createTerminal("Forge Web IDE");
      term.show();
      term.sendText(`forge web --repo "${getWorkspaceRoot()}"`);
    })
  );
}

function deactivate() {}

module.exports = { activate, deactivate };
