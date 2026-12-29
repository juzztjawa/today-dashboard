// Today dashboard (F3) → VS Code: resume a Claude Code session in this window's terminal.
// F3 writes ~/.cache/today/vscode-resume/<sid>.json {sid, cwd, title, at} and runs `code <cwd>`
// (opens or focuses the window for that folder). The window whose workspace folder equals cwd
// claims the request (rename: only one window wins) and opens a terminal running `claude --resume`.
const vscode = require("vscode");
const fs = require("fs");
const path = require("path");
const os = require("os");

const DIR = path.join(os.homedir(), ".cache", "today", "vscode-resume");
const MAX_AGE_MS = 120 * 1000;

function scan() {
  const mine = (vscode.workspace.workspaceFolders || []).map((f) => path.resolve(f.uri.fsPath));
  if (!mine.length) return;
  let names;
  try { names = fs.readdirSync(DIR); } catch { return; }
  for (const n of names) {
    if (!n.endsWith(".json")) continue;
    const f = path.join(DIR, n);
    let req;
    try { req = JSON.parse(fs.readFileSync(f, "utf8")); } catch { continue; }
    if (!req || Date.now() - req.at * 1000 > MAX_AGE_MS) { try { fs.unlinkSync(f); } catch {} continue; }
    if (!mine.includes(path.resolve(req.cwd || ""))) continue;
    const claimed = `${f}.claimed-${process.pid}`;
    try { fs.renameSync(f, claimed); } catch { continue; }   // another window got it first
    try { fs.unlinkSync(claimed); } catch {}
    if (!/^[0-9a-f-]{36}$/.test(req.sid || "")) continue;
    const t = vscode.window.createTerminal({ name: `Claude · ${req.title || req.sid.slice(0, 8)}`, cwd: req.cwd });
    t.show();
    t.sendText(`claude --resume ${req.sid}`);
  }
}

function activate(ctx) {
  try { fs.mkdirSync(DIR, { recursive: true }); } catch {}
  scan();
  try {
    let timer;
    const w = fs.watch(DIR, () => { clearTimeout(timer); timer = setTimeout(scan, 150); });
    ctx.subscriptions.push({ dispose: () => w.close() });
  } catch {}
  ctx.subscriptions.push(vscode.workspace.onDidChangeWorkspaceFolders(scan));
}

module.exports = { activate, deactivate() {} };
