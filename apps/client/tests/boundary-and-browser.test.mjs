import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import test from "node:test";

const CLIENT_ROOT = path.resolve(import.meta.dirname, "..");
const VALID_TOKEN = "sd_test_host_token_9f2a";

function findFreePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const addr = srv.address();
      if (!addr || typeof addr === "string") {
        srv.close(() => reject(new Error("Failed to bind ephemeral loopback port.")));
        return;
      }
      const { port } = addr;
      srv.close((err) => (err ? reject(err) : resolve(port)));
    });
  });
}

function resolveChromeBinary() {
  const candidates = [
    process.env.CHROME_BIN,
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "google-chrome",
    "chromium",
    "chromium-browser",
  ].filter(Boolean);
  for (const bin of candidates) {
    if (path.isAbsolute(bin)) {
      if (fs.existsSync(bin)) {
        return bin;
      }
      continue;
    }
    const check = spawnSync("which", [bin], { encoding: "utf8" });
    if (check.status === 0 && check.stdout.trim()) {
      return check.stdout.trim();
    }
  }
  throw new Error("Headless Chrome/Chromium binary required for live browser verification.");
}

async function waitForUrl(url, timeoutMs = 15_000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(url);
      if (res.ok) {
        return res;
      }
    } catch {
      // Retry until ready.
    }
    await new Promise((r) => setTimeout(r, 150));
  }
  throw new Error(`Timed out waiting for ${url}`);
}

function createControlPlaneStub() {
  const proposalSha = "a".repeat(64);
  const reconcileSha = "b".repeat(64);
  const state = {
    status: "active",
    pauseReason: null,
    failResumeOnce: false,
    failApproveOnce: true,
    resolvedBodies: [],
    proposals: [
      {
        proposal_id: "prp_01",
        work_id: null,
        run_id: null,
        agent_id: null,
        external_action_id: null,
        dedup_key: null,
        stop_kind: "financial_threshold",
        action_kind: "decision",
        title: "Approve monthly threshold",
        summary: "Company-level stop with nullable work_id",
        payload_json: '{"amount_micros":250000000}',
        payload_sha256: proposalSha,
        status: "pending",
        resolution_note: null,
        fulfillment_status: "none",
        created_at: "2026-12-18T16:00:00Z",
        resolved_at: null,
      },
      {
        proposal_id: "prp_02",
        work_id: "wrk_02",
        run_id: "run_02",
        agent_id: "agt_01",
        external_action_id: "act_02",
        dedup_key: null,
        stop_kind: "unresolvable_deadlock",
        action_kind: "external_action",
        title: "Reconcile uncertain vendor post",
        summary: "Query-first probe returned inconclusive status",
        payload_json: '{"reconcile_probe_status":"inconclusive","external_action_id":"act_02"}',
        payload_sha256: reconcileSha,
        status: "pending",
        resolution_note: null,
        fulfillment_status: "none",
        created_at: "2026-12-18T16:05:00Z",
        resolved_at: null,
      },
    ],
  };

  function buildBriefing() {
    return {
      company_id: "cmp_01",
      company_name: "Acme Autonomous",
      status: state.status,
      pause_reason: state.pauseReason,
      presence: state.proposals.length > 0 ? "waiting_on_you" : "working",
      pending_proposals: state.proposals,
      completed_work: [
        { work_id: "wrk_01", title: "Daily close", completed_at: "2026-12-18T15:00:00Z" },
      ],
      counts: { running: 1, waiting: 2, open_board: 0 },
      spend: {
        day_key: "2026-12-18",
        month_key: "2026-12",
        daily_spent_micros: 1_500_000,
        monthly_spent_micros: 12_340_000,
        financial_committed_micros: 250_000_000,
      },
    };
  }

  function writeJson(res, statusCode, body) {
    res.writeHead(statusCode, { "Content-Type": "application/json" });
    res.end(JSON.stringify(body));
  }

  function handlePause(res, bodyText) {
    const parsed = JSON.parse(bodyText || "{}");
    state.status = "paused";
    state.pauseReason = typeof parsed.reason === "string" ? parsed.reason : "Founder pause";
    writeJson(res, 200, { status: state.status });
  }

  function handleResume(res) {
    if (state.failResumeOnce) {
      state.failResumeOnce = false;
      writeJson(res, 500, {
        error: { code: "resume_failed", message: "Simulated transient resume outage." },
      });
      return;
    }
    state.status = "active";
    state.pauseReason = null;
    writeJson(res, 200, { status: state.status });
  }

  function handleResolveProposal(proposalId, res, bodyText) {
    const body = JSON.parse(bodyText || "{}");
    state.resolvedBodies.push({ proposalId, ...body });
    const prop = state.proposals.find((p) => p.proposal_id === proposalId);
    if (!prop || body.expected_payload_sha256 !== prop.payload_sha256) {
      writeJson(res, 409, { error: { code: "cas_mismatch", message: "Payload hash mismatch." } });
      return;
    }
    if (proposalId === "prp_01" && state.failApproveOnce) {
      state.failApproveOnce = false;
      writeJson(res, 409, {
        error: { code: "stale_payload_sha256", message: "Proposal revision changed." },
      });
      return;
    }
    const statusMap = {
      approve: "approved",
      steer: "steered",
      reject: "rejected",
      reconcile: "reconciled",
    };
    const updated = {
      ...prop,
      status: statusMap[body.action] ?? "rejected",
      resolution_note: body.resolution_note ?? null,
      fulfillment_status: body.reconcile_outcome === "failed" ? "failed" : "completed",
      resolved_at: "2026-12-18T16:20:00Z",
    };
    state.proposals = state.proposals.filter((p) => p.proposal_id !== proposalId);
    writeJson(res, 200, updated);
  }

  function handleAuthorized(req, res, bodyText) {
    if (req.method === "GET" && req.url === "/api/v1/briefing") {
      writeJson(res, 200, buildBriefing());
      return;
    }
    if (req.method === "POST" && req.url === "/api/v1/company/pause") {
      handlePause(res, bodyText);
      return;
    }
    if (req.method === "POST" && req.url === "/api/v1/company/resume") {
      handleResume(res);
      return;
    }
    const resolveMatch =
      req.method === "POST" && req.url?.match(/^\/api\/v1\/proposals\/([^/]+)\/resolve$/);
    if (resolveMatch?.[1]) {
      handleResolveProposal(resolveMatch[1], res, bodyText);
      return;
    }
    writeJson(res, 404, { error: { code: "not_found", message: "Unknown endpoint." } });
  }

  const server = http.createServer((req, res) => {
    if (req.url === "/healthz") {
      writeJson(res, 200, { status: "ok" });
      return;
    }
    if (req.headers.authorization !== `Bearer ${VALID_TOKEN}`) {
      writeJson(res, 401, {
        error: { code: "unauthorized", message: "Invalid host Bearer token." },
      });
      return;
    }
    let body = "";
    req.on("data", (chunk) => {
      body += chunk;
    });
    req.on("end", () => handleAuthorized(req, res, body));
  });

  return { server, state };
}

class CdpSession {
  constructor(wsUrl) {
    this.ws = new WebSocket(wsUrl);
    this.nextId = 1;
    this.pending = new Map();
    this.consoleErrors = [];
    this.pageErrors = [];
  }

  async open() {
    await new Promise((resolve, reject) => {
      this.ws.addEventListener("open", resolve, { once: true });
      this.ws.addEventListener("error", reject, { once: true });
    });
    this.ws.addEventListener("message", (event) => {
      const msg = JSON.parse(String(event.data));
      if (msg.id !== undefined) {
        const entry = this.pending.get(msg.id);
        if (!entry) {
          return;
        }
        this.pending.delete(msg.id);
        if (msg.error) {
          entry.reject(new Error(msg.error.message ?? "CDP error"));
        } else {
          entry.resolve(msg.result);
        }
        return;
      }
      this.recordEvent(msg);
    });
  }

  recordEvent(msg) {
    if (msg.method === "Runtime.exceptionThrown") {
      const text = msg.params?.exceptionDetails?.text ?? "Unhandled exception";
      this.pageErrors.push(text);
      return;
    }
    if (msg.method === "Runtime.consoleAPICalled" && msg.params?.type === "error") {
      const text = (msg.params.args ?? []).map((a) => a.value ?? a.description ?? "").join(" ");
      this.consoleErrors.push(text);
    }
  }

  send(method, params = {}) {
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }

  async evalJson(expression) {
    const result = await this.send("Runtime.evaluate", {
      expression,
      returnByValue: true,
      awaitPromise: true,
    });
    if (result.exceptionDetails) {
      throw new Error(result.exceptionDetails.text ?? "Page evaluation failed.");
    }
    return result.result?.value;
  }

  async waitForText(needle, timeoutMs = 10_000) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const text = await this.evalJson("document.body?.innerText ?? ''");
      if (typeof text === "string" && text.includes(needle)) {
        return text;
      }
      await new Promise((r) => setTimeout(r, 100));
    }
    const finalText = await this.evalJson("document.body?.innerText ?? ''");
    throw new Error(`Timed out waiting for '${needle}'. Body:\n${finalText}`);
  }

  close() {
    this.ws.close();
  }
}

async function submitToken(cdp, tokenValue) {
  await cdp.evalJson(`(() => {
    const input = document.getElementById("sd-host-token");
    if (!(input instanceof HTMLInputElement)) throw new Error("Missing token input");
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
    setter?.call(input, ${JSON.stringify(tokenValue)});
    input.dispatchEvent(new Event("input", { bubbles: true }));
    const btn = [...document.querySelectorAll("button")].find((b) =>
      b.textContent?.includes("Connect to Briefing"),
    );
    if (!btn) throw new Error("Missing connect button");
    btn.click();
  })()`);
}

async function clickButton(cdp, label) {
  await cdp.evalJson(`(() => {
    const btn = [...document.querySelectorAll("button")].find((b) =>
      b.textContent?.includes(${JSON.stringify(label)}),
    );
    if (!btn) throw new Error("Missing button: " + ${JSON.stringify(label)});
    btn.click();
  })()`);
}

async function holdButton(cdp, label, holdMs = 1_400) {
  const pos = await cdp.evalJson(`(() => {
    const btn = [...document.querySelectorAll("button")].find((b) =>
      b.textContent?.includes(${JSON.stringify(label)}),
    );
    if (!btn) throw new Error("Missing button: " + ${JSON.stringify(label)});
    btn.scrollIntoView({ block: "center" });
    const r = btn.getBoundingClientRect();
    return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
  })()`);
  await cdp.send("Input.dispatchMouseEvent", {
    type: "mousePressed",
    x: pos.x,
    y: pos.y,
    button: "left",
    clickCount: 1,
  });
  await new Promise((r) => setTimeout(r, holdMs));
  await cdp.send("Input.dispatchMouseEvent", {
    type: "mouseReleased",
    x: pos.x,
    y: pos.y,
    button: "left",
    clickCount: 1,
  });
}

test("vite.config.ts enforces loopback proxy allowlist, cors: false, and zero injected auth", () => {
  const rejected = spawnSync(
    process.execPath,
    [
      "--experimental-strip-types",
      "-e",
      "import('./vite.config.ts').then(() => process.exit(1)).catch(() => process.exit(0))",
    ],
    {
      cwd: CLIENT_ROOT,
      env: { ...process.env, SOURDOUGH_API_URL: "https://attacker.example" },
    },
  );
  assert.equal(rejected.status, 0);

  const inspected = spawnSync(
    process.execPath,
    [
      "--experimental-strip-types",
      "-e",
      [
        "import cfg from './vite.config.ts';",
        "console.log(JSON.stringify({",
        "  serverCors: cfg.server?.cors,",
        "  previewCors: cfg.preview?.cors,",
        "  apiHeaders: cfg.server?.proxy?.['/api']?.headers ?? null,",
        "}));",
      ].join("\n"),
    ],
    {
      cwd: CLIENT_ROOT,
      env: { ...process.env, SOURDOUGH_API_URL: "http://127.0.0.1:4310" },
      encoding: "utf8",
    },
  );
  assert.equal(inspected.status, 0);
  assert.deepEqual(JSON.parse(inspected.stdout.trim()), {
    serverCors: false,
    previewCors: false,
    apiHeaders: null,
  });
});

test("live browser supervision flow, accessibility landmarks, and zero console/page errors", async () => {
  const distIndex = path.join(CLIENT_ROOT, "dist", "index.html");
  assert.equal(fs.existsSync(distIndex), true, "Run `npm run build` before browser verification.");

  const chromeBin = resolveChromeBinary();
  const apiPort = await findFreePort();
  const previewPort = await findFreePort();
  const cdpPort = await findFreePort();
  const userDataDir = fs.mkdtempSync(path.join(os.tmpdir(), "sd-client-chrome-"));

  const { server: apiServer, state } = createControlPlaneStub();
  await new Promise((resolve) => apiServer.listen(apiPort, "127.0.0.1", resolve));

  const previewProc = spawn(
    "npx",
    [
      "--no-install",
      "vite",
      "preview",
      "--host",
      "127.0.0.1",
      "--port",
      String(previewPort),
      "--strictPort",
    ],
    {
      cwd: CLIENT_ROOT,
      env: { ...process.env, SOURDOUGH_API_URL: `http://127.0.0.1:${apiPort}` },
      stdio: "ignore",
    },
  );
  const chromeProc = spawn(
    chromeBin,
    [
      "--headless=new",
      "--disable-gpu",
      "--no-first-run",
      "--no-default-browser-check",
      `--remote-debugging-port=${cdpPort}`,
      `--user-data-dir=${userDataDir}`,
      "about:blank",
    ],
    { stdio: "ignore" },
  );

  let cdp = null;
  try {
    await waitForUrl(`http://127.0.0.1:${previewPort}/`);
    const targetsRes = await waitForUrl(`http://127.0.0.1:${cdpPort}/json/list`);
    const targets = await targetsRes.json();
    const pageTarget = targets.find((t) => t.type === "page" && t.webSocketDebuggerUrl);
    assert.ok(pageTarget, "Chrome did not expose a debuggable page target.");

    cdp = new CdpSession(pageTarget.webSocketDebuggerUrl);
    await cdp.open();
    await cdp.send("Page.enable");
    await cdp.send("Runtime.enable");
    await cdp.send("Emulation.setDeviceMetricsOverride", {
      width: 1440,
      height: 900,
      deviceScaleFactor: 1,
      mobile: false,
    });
    await cdp.send("Page.navigate", { url: `http://127.0.0.1:${previewPort}/` });

    await cdp.waitForText("Connect to Sourdough Control Plane");
    await submitToken(cdp, "wrong-token");
    await cdp.waitForText("Invalid host Bearer token.");

    await submitToken(cdp, VALID_TOKEN);
    const briefingText = await cdp.waitForText("Acme Autonomous");
    assert.match(briefingText, /Waiting on you/);
    assert.match(briefingText, /Company-wide/);
    assert.match(briefingText, /\$1\.50/);
    assert.match(briefingText, /\$12\.34/);
    assert.match(briefingText, /\$250\.00/);

    const desktopCheck = await cdp.evalJson(`({
      hasMain: Boolean(document.querySelector("main")),
      hasNav: Boolean(document.querySelector("nav[aria-label='Briefing controls']")),
      hasHeading: Boolean(document.querySelector("h1")),
      overflow: document.documentElement.scrollWidth > window.innerWidth,
    })`);
    assert.deepEqual(desktopCheck, {
      hasMain: true,
      hasNav: true,
      hasHeading: true,
      overflow: false,
    });

    await holdButton(cdp, "Approve action");
    const after409 = await cdp.waitForText("Proposal revision changed.");
    assert.doesNotMatch(after409, /Recorded approved on revision/);

    await holdButton(cdp, "Approve action");
    await cdp.waitForText("Recorded approved on revision");
    assert.equal(state.resolvedBodies[1]?.expected_payload_sha256, "a".repeat(64));

    const reconcileText = await cdp.waitForText("Reconcile as failed");
    assert.doesNotMatch(reconcileText, /Steer with note/);
    await clickButton(cdp, "Reconcile as failed");
    await cdp.waitForText("Recorded reconciled on revision");
    assert.equal(state.resolvedBodies[2]?.action, "reconcile");
    assert.equal(state.resolvedBodies[2]?.reconcile_outcome, "failed");

    await clickButton(cdp, "0ms Pause");
    await cdp.waitForText("Trigger 0ms Company Pause");
    await clickButton(cdp, "Pause company now");
    await cdp.waitForText("Company paused at 0ms boundary");

    state.failResumeOnce = true;
    await clickButton(cdp, "Resume company");
    await cdp.waitForText("Simulated transient resume outage.");

    await clickButton(cdp, "Resume company");
    await cdp.waitForText("Working autonomously");

    await cdp.send("Emulation.setDeviceMetricsOverride", {
      width: 390,
      height: 844,
      deviceScaleFactor: 2,
      mobile: true,
    });
    const mobileOverflow = await cdp.evalJson(
      "document.documentElement.scrollWidth > window.innerWidth",
    );
    assert.equal(mobileOverflow, false);

    await clickButton(cdp, "Sign out");
    const signedOutText = await cdp.waitForText("Connect to Sourdough Control Plane");
    assert.doesNotMatch(signedOutText, /Connection required/);
    const storageCheck = await cdp.evalJson(`({
      localKeys: Object.keys(window.localStorage).length,
      sessionKeys: Object.keys(window.sessionStorage).length,
      cookies: document.cookie.length,
    })`);
    assert.deepEqual(storageCheck, { localKeys: 0, sessionKeys: 0, cookies: 0 });
    assert.deepEqual(cdp.consoleErrors, []);
    assert.deepEqual(cdp.pageErrors, []);
  } finally {
    cdp?.close();
    const stopChild = (proc) =>
      new Promise((resolve) => {
        if (proc.exitCode !== null || proc.killed) {
          resolve();
          return;
        }
        proc.once("exit", resolve);
        proc.kill("SIGTERM");
        setTimeout(() => {
          if (proc.exitCode === null) {
            proc.kill("SIGKILL");
          }
          resolve();
        }, 2_000).unref();
      });
    await Promise.all([stopChild(chromeProc), stopChild(previewProc)]);
    await new Promise((resolve) => apiServer.close(resolve));
    fs.rmSync(userDataDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
  }
});
