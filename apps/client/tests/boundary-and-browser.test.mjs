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
const PROPOSAL_SHA = "a".repeat(64);
const RECONCILE_SHA = "b".repeat(64);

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

function writeJson(res, statusCode, body) {
  res.writeHead(statusCode, { "Content-Type": "application/json" });
  res.end(JSON.stringify(body));
}

function createControlPlaneStub() {
  const state = {
    status: "active",
    pauseReason: null,
    failResumeOnce: false,
    failApproveOnce: true,
    resolvedBodies: [],
    steeredNotes: [],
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
        payload_json: '{"amount_micros":9007199254740993}',
        payload_sha256: PROPOSAL_SHA,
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
        payload_sha256: RECONCILE_SHA,
        status: "pending",
        resolution_note: null,
        fulfillment_status: "none",
        created_at: "2026-12-18T16:05:00Z",
        resolved_at: null,
      },
    ],
    workItems: [
      {
        work_id: "wrk_01",
        title: "Daily close",
        status: "done",
        agent_id: "agt_01",
        priority: 2,
        updated_at: "2026-12-18T15:00:00Z",
        completed_at: "2026-12-18T15:00:00Z",
      },
    ],
    agents: [
      {
        agent_id: "agt_01",
        slug: "analyst",
        name: "Analyst",
        status: "active",
        harness: "codex",
        model: "gpt-6-luna",
      },
    ],
  };
  const sseClients = new Set();

  function buildBriefing() {
    return {
      company_id: "cmp_01",
      company_name: "Acme Autonomous",
      status: state.status,
      pause_reason: state.pauseReason,
      presence: state.proposals.length > 0 ? "waiting_on_you" : "working",
      pending_proposals: state.proposals,
      completed_work: state.workItems
        .filter((w) => w.status === "done")
        .map((w) => ({ work_id: w.work_id, title: w.title, completed_at: w.completed_at })),
      counts: {
        running: state.workItems.filter((w) => w.status === "running").length,
        waiting: state.workItems.filter((w) => w.status === "waiting").length,
        open_board: state.workItems.filter((w) => w.status === "queued" && w.agent_id === null)
          .length,
      },
      spend: {
        day_key: "2026-12-18",
        month_key: "2026-12",
        daily_spent_micros: 1_500_000,
        monthly_spent_micros: 12_340_000,
        financial_committed_micros: 250_000_000,
      },
    };
  }

  function handleSse(req, res) {
    assert.equal(req.url, "/api/v1/events", "SSE URL must never carry tokens.");
    res.writeHead(200, {
      "Content-Type": "text/event-stream",
      "Cache-Control": "no-cache",
      Connection: "keep-alive",
    });
    const payload = JSON.stringify({
      event_type: "work.queued",
      occurred_at: "2026-12-18T16:15:00Z",
      payload: { work_id: "wrk_01", origin: "founder" },
    });
    res.write(`id: 101\nevent: work.queued\ndata: ${payload}\n\n`);
    sseClients.add(res);
    req.on("close", () => sseClients.delete(res));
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

  function handleWorkMutation(req, res, bodyText) {
    const body = JSON.parse(bodyText || "{}");
    if (req.url === "/api/v1/work") {
      const created = {
        work_id: "wrk_02",
        title: String(body.title ?? "Untitled"),
        status: "queued",
        agent_id: body.agent_slug === "analyst" ? "agt_01" : null,
        priority: 2,
        updated_at: "2026-12-18T16:25:00Z",
        completed_at: null,
      };
      state.workItems = [created, ...state.workItems];
      writeJson(res, 201, created);
      return true;
    }
    if (req.url === "/api/v1/work/wrk_02/steer") {
      state.steeredNotes.push(String(body.note ?? ""));
      writeJson(res, 200, { ok: true });
      return true;
    }
    if (req.url === "/api/v1/work/wrk_02/cancel") {
      state.workItems = state.workItems.map((w) =>
        w.work_id === "wrk_02" ? { ...w, status: "cancelled" } : w,
      );
      writeJson(res, 200, { cancelled_work_ids: ["wrk_02"] });
      return true;
    }
    return false;
  }

  function handlePost(req, res, bodyText) {
    if (req.url === "/api/v1/company/pause") {
      const parsed = JSON.parse(bodyText || "{}");
      state.status = "paused";
      state.pauseReason = typeof parsed.reason === "string" ? parsed.reason : "Founder pause";
      writeJson(res, 200, { status: state.status });
      return;
    }
    if (req.url === "/api/v1/company/resume") {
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
      return;
    }
    const resolveMatch = req.url?.match(/^\/api\/v1\/proposals\/([^/]+)\/resolve$/);
    if (resolveMatch?.[1]) {
      handleResolveProposal(resolveMatch[1], res, bodyText);
      return;
    }
    if (!handleWorkMutation(req, res, bodyText)) {
      writeJson(res, 404, { error: { code: "not_found", message: "Unknown endpoint." } });
    }
  }

  function handleGet(req, res) {
    if (req.url === "/api/v1/briefing") {
      writeJson(res, 200, buildBriefing());
    } else if (req.url?.startsWith("/api/v1/work")) {
      const parsed = new URL(req.url, "http://127.0.0.1");
      const statusFilter = parsed.searchParams.get("status");
      const items = statusFilter
        ? state.workItems.filter((w) => w.status === statusFilter)
        : state.workItems;
      writeJson(res, 200, { items });
    } else if (req.url === "/api/v1/agents") {
      writeJson(res, 200, { items: state.agents });
    } else if (req.url === "/api/v1/events") {
      handleSse(req, res);
    } else {
      writeJson(res, 404, { error: { code: "not_found", message: "Unknown endpoint." } });
    }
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
    if (req.method === "GET") {
      handleGet(req, res);
      return;
    }
    let body = "";
    req.on("data", (chunk) => {
      body += chunk;
    });
    req.on("end", () => handlePost(req, res, body));
  });

  function closeAll() {
    for (const client of sseClients) {
      client.end();
    }
    sseClients.clear();
    return new Promise((resolve) => server.close(resolve));
  }

  return { server, state, closeAll };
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
      this.pageErrors.push(msg.params?.exceptionDetails?.text ?? "Unhandled exception");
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

  async waitForGone(needle, timeoutMs = 10_000) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const text = await this.evalJson("document.body?.innerText ?? ''");
      if (typeof text === "string" && !text.includes(needle)) {
        return;
      }
      await new Promise((r) => setTimeout(r, 100));
    }
    throw new Error(`Timed out waiting for '${needle}' to disappear.`);
  }

  close() {
    this.ws.close();
  }
}

async function fillControl(cdp, elementId, value) {
  await cdp.evalJson(`(() => {
    const el = document.getElementById(${JSON.stringify(elementId)});
    if (!(el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement)) {
      throw new Error("Missing input: " + ${JSON.stringify(elementId)});
    }
    const proto = el instanceof HTMLTextAreaElement
      ? HTMLTextAreaElement.prototype
      : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, "value")?.set?.call(el, ${JSON.stringify(value)});
    el.dispatchEvent(new Event("input", { bubbles: true }));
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

function stopChild(proc) {
  return new Promise((resolve) => {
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

test("live browser supervision, ApprovalFolio CAS, Work Board, SSE log, and a11y", async () => {
  const distIndex = path.join(CLIENT_ROOT, "dist", "index.html");
  assert.equal(fs.existsSync(distIndex), true, "Run `npm run build` before browser verification.");

  const chromeBin = resolveChromeBinary();
  const apiPort = await findFreePort();
  const previewPort = await findFreePort();
  const cdpPort = await findFreePort();
  const userDataDir = fs.mkdtempSync(path.join(os.tmpdir(), "sd-client-chrome-"));

  const { server: apiServer, state, closeAll } = createControlPlaneStub();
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
    await fillControl(cdp, "sd-host-token", "wrong-token");
    await clickButton(cdp, "Connect to Briefing");
    await cdp.waitForText("Invalid host Bearer token.");

    await fillControl(cdp, "sd-host-token", VALID_TOKEN);
    await clickButton(cdp, "Connect to Briefing");
    const briefingText = await cdp.waitForText("Acme Autonomous");
    assert.match(briefingText, /Waiting on you/);
    assert.match(briefingText, /Company-wide/);
    assert.match(briefingText, /\$250\.00/);
    await cdp.waitForText("work.queued");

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
    assert.equal(state.resolvedBodies[1]?.expected_payload_sha256, PROPOSAL_SHA);

    const reconcileText = await cdp.waitForText("Reconcile as failed");
    assert.doesNotMatch(reconcileText, /Steer with note/);
    await clickButton(cdp, "Reconcile as failed");
    await cdp.waitForText("Recorded reconciled on revision");

    await clickButton(cdp, "Direct work");
    await cdp.waitForText("Direct new work");
    await fillControl(cdp, "sd-work-title", "Audit quarterly close");
    await fillControl(cdp, "sd-work-agent", "analyst");
    await fillControl(cdp, "sd-work-instructions", "Verify signed ledger.");
    await clickButton(cdp, "Create work");
    await cdp.waitForText("Audit quarterly close");

    await clickButton(cdp, "Steer");
    await cdp.waitForText("Steering note");
    await fillControl(cdp, "sd-steer-note", "Prioritize variance summary.");
    await clickButton(cdp, "Send steering note");
    await cdp.waitForGone("Steering note");
    assert.equal(state.steeredNotes[0], "Prioritize variance summary.");

    await clickButton(cdp, "Cancel");
    await cdp.waitForText("Active (0)");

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
    await Promise.all([stopChild(chromeProc), stopChild(previewProc)]);
    await closeAll();
    fs.rmSync(userDataDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
  }
});
