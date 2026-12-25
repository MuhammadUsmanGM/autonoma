#!/usr/bin/env node

const fs = require("fs");
const path = require("path");
const { execSync } = require("child_process");

const ROOT = path.resolve(__dirname, "..");
const dashboard = path.join(ROOT, "dashboard");
const buildOptions = { cwd: dashboard, stdio: ["ignore", 2, 2] };

if (!fs.existsSync(path.join(dashboard, "node_modules", "vite", "package.json"))) {
  execSync("npm ci --include=dev", buildOptions);
}
execSync("npm run build", buildOptions);

function walk(dir, fn) {
  let entries;
  try {
    entries = fs.readdirSync(dir, { withFileTypes: true });
  } catch {
    return;
  }
  for (const e of entries) {
    const full = path.join(dir, e.name);
    if (e.isDirectory()) {
      fn(full, true);
      walk(full, fn);
    } else {
      fn(full, false);
    }
  }
}

let removed = 0;
walk(path.join(ROOT, "autonoma"), (p, isDir) => {
  const base = path.basename(p);
  if (isDir && base === "__pycache__") {
    fs.rmSync(p, { recursive: true, force: true });
    removed++;
    return;
  }
  if (!isDir && (p.endsWith(".pyc") || p.endsWith(".pyo"))) {
    try {
      fs.unlinkSync(p);
      removed++;
    } catch {}
  }
});

console.error(`[autonoma prepack] cleaned ${removed} pycache entries`);
