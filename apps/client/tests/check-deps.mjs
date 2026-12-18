import { spawnSync } from "node:child_process";
import path from "node:path";

const CLIENT_ROOT = path.resolve(import.meta.dirname, "..");
const LOCKFILE = path.join(CLIENT_ROOT, "package-lock.json");

function runScanner(cmd, args) {
  return spawnSync(cmd, args, { cwd: CLIENT_ROOT, stdio: "inherit" });
}

const osv = runScanner("osv-scanner", ["scan", "source", `--lockfile=${LOCKFILE}`]);
if (osv.error === undefined) {
  process.exit(osv.status ?? 1);
}

const audit = runScanner("npm", ["audit", "--package-lock-only", "--audit-level=moderate"]);
if (audit.error !== undefined) {
  process.stderr.write(`Dependency scan failed to start: ${audit.error.message}\n`);
  process.exit(1);
}
process.exit(audit.status ?? 1);
