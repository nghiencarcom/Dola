const { execFile, spawn } = require("node:child_process");
const crypto = require("node:crypto");
const fs = require("node:fs");
const net = require("node:net");
const os = require("node:os");
const path = require("node:path");
const { promisify } = require("node:util");
const { createLogger, stopChild, supervise, trackChildClose } = require("./studio-supervisor.cjs");
const { shouldRestartGateway } = require("./gateway-restart-policy.cjs");

const execFileAsync = promisify(execFile);

const rootDir = path.resolve(__dirname, "..");
const production = process.argv.includes("--production");
const modeLabel = production ? "start" : "dev";
const logFile = path.join(rootDir, "logs", `studio-${modeLabel}.log`);
const log = createLogger(logFile);
log(`Launcher started pid=${process.pid} mode=${modeLabel}`);
const defaultStudioPort = production ? 3007 : 3107;
const otherModeStudioPort = production ? 3107 : 3007;
const studioPort = Number(process.env.DOLA_STUDIO_PORT || defaultStudioPort);
const gatewayPort = Number(process.env.DOLA_GATEWAY_PORT || process.env.DOLA_PORT || 8200);
// Muse recovery and profile I/O can make an existing Gateway slow to answer
// during startup. Use the same bounded readiness window in production and dev
// so npm start does not treat a busy but alive Gateway as a failed service.
const gatewayHealthTimeoutMs = 60000;
// Restarting the selected Studio listener is opt-in. Dev and production
// normally share a Gateway, but production shutdown stops it for recovery.
const clearOldPorts = process.env.DOLA_CLEAR_OLD_PORTS === "1";
// Production refreshes the shared Gateway when it is idle. Dev only reloads
// an idle stale Gateway when explicitly requested.
const autoRestartStaleGateway = process.env.DOLA_RESTART_STALE_GATEWAY === "1";
// Restarting with active tasks closes their visible Chromium profiles. Keep
// this explicit override off unless an operator accepts interrupting them.
const restartStaleGatewayWithPendingTasks =
  process.env.DOLA_RESTART_STALE_GATEWAY_WITH_PENDING === "1";
const gatewayDir = path.resolve(
  process.env.DOLA_GATEWAY_DIR || path.join(rootDir, "dola-render-gateway")
);
const gatewayIdentityHash = crypto.createHash("sha256")
  .update(`${gatewayDir}:${gatewayPort}`)
  .digest("hex")
  .slice(0, 16);
const gatewayLaunchLock = path.join(
  os.tmpdir(),
  `dola-gateway-launch-${gatewayIdentityHash}.lock`
);
const gatewayOwnersFile = path.join(
  os.tmpdir(),
  `dola-gateway-owners-${gatewayIdentityHash}.json`
);
const nextBin = path.join(rootDir, "node_modules", "next", "dist", "bin", "next");
const gatewayScript = path.join(gatewayDir, "start_server.sh");
const launcherScript = path.join(rootDir, "scripts", "dev.js").toLowerCase();

if (!fs.existsSync(nextBin)) {
  console.error("Không tìm thấy Next.js. Hãy chạy npm install trong Dola.");
  process.exit(1);
}
if (!fs.existsSync(gatewayScript)) {
  console.error("Không tìm thấy Dola Gateway tại " + gatewayScript);
  console.error("Đặt DOLA_GATEWAY_DIR nếu Gateway nằm ở thư mục khác.");
  process.exit(1);
}

const children = [];
let shuttingDown = false;
let shutdownPromise = null;

function isPortOpen(port) {
  return new Promise((resolve) => {
    const socket = net.createConnection({ host: "127.0.0.1", port });
    const finish = (open) => {
      socket.destroy();
      resolve(open);
    };
    socket.once("connect", () => finish(true));
    socket.once("error", () => finish(false));
    socket.setTimeout(500, () => finish(false));
  });
}

async function isProcessAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 1) return false;
  try {
    const result = await execFileAsync("ps", ["-p", String(pid), "-o", "stat="], {
      encoding: "utf8",
    });
    const state = String(result.stdout || "").trim();
    return Boolean(state) && !state.startsWith("Z");
  } catch {
    return false;
  }
}

async function withGatewayLaunchLock(run) {
  const deadline = Date.now() + 120000;
  let descriptor = null;
  while (descriptor === null) {
    try {
      descriptor = fs.openSync(gatewayLaunchLock, "wx", 0o600);
      fs.writeFileSync(descriptor, `${process.pid}\n${Date.now()}\n`);
    } catch (error) {
      if (descriptor !== null) {
        try { fs.closeSync(descriptor); } catch { /* best effort */ }
        descriptor = null;
      }
      if (error?.code !== "EEXIST") throw error;

      let ownerPid = 0;
      let lockAgeMs = 0;
      try {
        ownerPid = Number(fs.readFileSync(gatewayLaunchLock, "utf8").split(/\s+/, 1)[0]);
        lockAgeMs = Date.now() - fs.statSync(gatewayLaunchLock).mtimeMs;
      } catch {
        // The owner may be creating or releasing the lock right now.
      }
      if (lockAgeMs >= 1000 && !(await isProcessAlive(ownerPid))) {
        try { fs.unlinkSync(gatewayLaunchLock); } catch (unlinkError) {
          if (unlinkError?.code !== "ENOENT") throw unlinkError;
        }
        continue;
      }
      if (Date.now() >= deadline) {
        throw new Error("Một launcher khác vẫn đang quản lý Gateway; không khởi động Gateway thứ hai.");
      }
      await new Promise((resolve) => setTimeout(resolve, 250));
    }
  }

  try {
    return await run();
  } finally {
    try { fs.closeSync(descriptor); } catch { /* best effort */ }
    try {
      const ownerPid = Number(fs.readFileSync(gatewayLaunchLock, "utf8").split(/\s+/, 1)[0]);
      if (ownerPid === process.pid) fs.unlinkSync(gatewayLaunchLock);
    } catch (error) {
      if (error?.code !== "ENOENT") {
        console.warn(`[Dola ${modeLabel}] Không giải phóng lock Gateway: ${error.message}`);
      }
    }
  }
}

async function portListeners(port) {
  // lsof is available on macOS/Linux and lets us terminate the old listener
  // instead of relying on a fixed PID.  An empty result means the port is free.
  try {
    const result = await execFileAsync("lsof", [
      "-nP", "-t", `-iTCP:${port}`, "-sTCP:LISTEN"
    ], { encoding: "utf8" });
    return [...new Set(String(result.stdout || "")
      .split(/\s+/)
      .map((value) => Number(value))
      .filter((pid) => Number.isInteger(pid) && pid > 1))];
  } catch (error) {
    // lsof exits with code 1 when no process owns the port.
    if (error?.code !== 1) {
      console.warn(`[Dola ${production ? "start" : "dev"}] Không đọc được tiến trình ở cổng ${port}: ${error.message}`);
    }
    return [];
  }
}

async function processInfo(pid) {
  try {
    const result = await execFileAsync("ps", ["-p", String(pid), "-o", "ppid=,command="], {
      encoding: "utf8"
    });
    const line = String(result.stdout || "").trim();
    const match = line.match(/^(\d+)\s+(.*)$/);
    return match ? { pid, ppid: Number(match[1]), command: match[2] } : null;
  } catch {
    return null;
  }
}

async function isManagedGatewayOwner(owner) {
  const pid = Number(owner?.pid);
  if (!Number.isInteger(pid) || pid <= 1) return false;
  const info = await processInfo(pid);
  if (!info) return false;
  const command = String(info.command || "").toLowerCase();
  if (!command.includes(launcherScript) && !/\bnode\s+scripts\/dev\.js(?:\s|$)/.test(command)) {
    return false;
  }
  try {
    const result = await execFileAsync("lsof", ["-a", "-p", String(pid), "-d", "cwd", "-Fn"], {
      encoding: "utf8",
    });
    const cwd = String(result.stdout || "")
      .split("\n")
      .find((line) => line.startsWith("n"))
      ?.slice(1);
    return Boolean(cwd && path.resolve(cwd) === path.resolve(String(owner.rootDir || "")));
  } catch {
    return false;
  }
}

async function isProductionGatewayOwner(owner) {
  const declaredMode = String(owner?.mode || "").trim().toLowerCase();
  if (declaredMode === "production") return true;
  if (declaredMode === "dev") return false;

  // Older owner records predate the mode field. Infer their mode from the
  // launcher process command so upgrades during an active session remain safe.
  const info = await processInfo(Number(owner?.pid));
  return /(?:^|\s)--production(?:\s|$)/.test(String(info?.command || ""));
}

async function readGatewayOwners() {
  try {
    const parsed = JSON.parse(fs.readFileSync(gatewayOwnersFile, "utf8"));
    return Array.isArray(parsed) ? parsed : [];
  } catch (error) {
    if (error?.code !== "ENOENT") {
      console.warn(`[Dola ${modeLabel}] Không đọc được danh sách launcher Gateway: ${error.message}`);
    }
    return [];
  }
}

function writeGatewayOwners(owners) {
  const temporaryFile = `${gatewayOwnersFile}.${process.pid}.tmp`;
  fs.writeFileSync(temporaryFile, `${JSON.stringify(owners)}\n`, { mode: 0o600 });
  fs.renameSync(temporaryFile, gatewayOwnersFile);
}

async function registerGatewayOwner() {
  await withGatewayLaunchLock(async () => {
    if (shuttingDown) return;
    const existing = await readGatewayOwners();
    const live = [];
    for (const owner of existing) {
      if (await isManagedGatewayOwner(owner)) live.push(owner);
    }
    if (!live.some((owner) => Number(owner.pid) === process.pid)) {
      live.push({
        pid: process.pid,
        rootDir,
        gatewayDir,
        gatewayPort,
        mode: production ? "production" : "dev",
        registeredAt: new Date().toISOString(),
      });
    }
    writeGatewayOwners(live);
    log(`Gateway owner registered pid=${process.pid}; active_launchers=${live.length}`);
  });
}

async function releaseGatewayOwner() {
  await withGatewayLaunchLock(async () => {
    const existing = await readGatewayOwners();
    const ownedByThisLauncher = existing.some((owner) => Number(owner.pid) === process.pid);
    const live = [];
    for (const owner of existing) {
      if (Number(owner.pid) !== process.pid && await isManagedGatewayOwner(owner)) live.push(owner);
    }
    writeGatewayOwners(live);
    if (!ownedByThisLauncher) return;

    if (production) {
      const activeProductionOwners = [];
      for (const owner of live) {
        if (await isProductionGatewayOwner(owner)) activeProductionOwners.push(owner);
      }
      if (activeProductionOwners.length) {
        log(`Gateway kept running; active_production_launchers=${activeProductionOwners.length}`);
        return;
      }

      const listeners = (await portListeners(gatewayPort)).map((pid) => ({ pid }));
      if (!listeners.length) {
        log(`Gateway already stopped on port ${gatewayPort}`);
        return;
      }
      await stopGateway(
        listeners,
        "npm start đã dừng; đóng Gateway để job đang xử lý được phục hồi và poll lại ở lần chạy kế tiếp.",
        60_000,
      );
      return;
    }

    if (live.length) {
      log(`Gateway kept running; active_launchers=${live.length}`);
      return;
    }

    const listeners = (await portListeners(gatewayPort)).map((pid) => ({ pid }));
    if (!listeners.length) {
      log(`Gateway already stopped on port ${gatewayPort}`);
      return;
    }
    await beginGatewayDrain(listeners);
  });
}

function isDolaProcess(port, command) {
  const text = String(command || "").toLowerCase();
  if (port === studioPort) {
    return text.includes(rootDir.toLowerCase())
      || text.includes("next-server")
      || text.includes("next dev")
      || text.includes("npm run dev")
      || text.includes("scripts/dev.js");
  }
  return text.includes(gatewayDir.toLowerCase())
    || text.includes("start_server.sh")
    || text.includes("uvicorn")
    || text.includes("server:app");
}

async function processChain(pid) {
  const chain = [];
  const seen = new Set();
  let current = pid;
  while (current > 1 && !seen.has(current)) {
    seen.add(current);
    const info = await processInfo(current);
    if (!info) break;
    chain.push(info);
    current = info.ppid;
  }
  return chain;
}

async function clearPort(port) {
  const listeners = await portListeners(port);
  if (!listeners.length) return;

  const targets = new Set();
  for (const listener of listeners) {
    const chain = await processChain(listener);
    const owned = await execFileAsync("lsof", ["-a", "-p", String(listener), "-d", "cwd", "-Fn"]);
    if (!String(owned.stdout).split("\n").includes(`n${rootDir}`)) {
      throw new Error(`Cổng ${port} thuộc tiến trình ngoài workspace; không tự dừng PID ${listener}`);
    }
    // If the listener belongs to another Dola launcher, signal the launcher
    // rather than killing next-server directly. The launcher then shuts down
    // its child in order, preventing the old launcher from reporting the
    // intentional SIGTERM as a Next.js crash (exit code 143).
    const launcher = chain.find((info) => info.pid !== process.pid
      && isDolaProcess(port, info.command)
      && (info.command.toLowerCase().includes(launcherScript)
        || /\bnode\s+scripts\/dev\.js(?:\s|$)/.test(info.command)));
    // A launcher can exit before its Next.js child, leaving an orphaned CLI
    // above the next-server listener. Stop the CLI gracefully so it can
    // release its worker instead of signaling only next-server.
    const orphanedNextCli = chain.find((info) => info.pid !== process.pid
      && /node_modules\/next\/dist\/bin\/next\s+dev\b/i.test(info.command));
    if (launcher) {
      targets.add(launcher.pid);
    } else if (port === studioPort && orphanedNextCli) {
      targets.add(orphanedNextCli.pid);
    } else if (listener !== process.pid) {
      // Standalone next start processes have no launcher to notify.
      targets.add(listener);
    }
  }

  const targetList = [...targets];
  console.log(`[Dola ${modeLabel}] Dọn tiến trình cũ ở cổng ${port}: ${targetList.join(", ")}`);
  for (const pid of targetList) {
    try {
      process.kill(pid, "SIGTERM");
    } catch (error) {
      if (error?.code !== "ESRCH") {
        console.warn(`[Dola ${modeLabel}] Không thể dừng PID ${pid}: ${error.message}`);
      }
    }
  }

  const deadline = Date.now() + 4000;
  while (Date.now() < deadline && await isPortOpen(port)) {
    await new Promise((resolve) => setTimeout(resolve, 150));
  }

  // Never force-kill a listener, which may now belong to another launcher.
  const remaining = await portListeners(port);
  if (remaining.length) {
    throw new Error(`Cổng ${port} chưa được giải phóng; không dùng SIGKILL để tránh mất dữ liệu.`);
  }

  if (await isPortOpen(port)) {
    throw new Error(`Không thể giải phóng cổng ${port}`);
  }
}

function start(command, args, options) {
  const shared = options.shared === true;
  if (!shared && options.required) {
    const childEnv = { ...process.env, ...options.env };
    const brokenPipeGuard = path.join(__dirname, "epipe-guard.cjs");
    const guardOption = `--require=${JSON.stringify(brokenPipeGuard)}`;
    const currentNodeOptions = String(childEnv.NODE_OPTIONS || "").trim();
    if (!currentNodeOptions.includes(brokenPipeGuard)) {
      childEnv.NODE_OPTIONS = [currentNodeOptions, guardOption].filter(Boolean).join(" ");
    }
    const supervisor = supervise({
      command, args, cwd: options.cwd,
      env: childEnv, log,
      portBusy: () => isPortOpen(studioPort), onFailure: shutdown,
    });
    children.push(supervisor);
    console.log(`[Dola ${modeLabel}] Log và tự khởi động lại Next.js: ${logFile}`);
    return supervisor;
  }
  const child = spawn(command, args, {
    cwd: options.cwd,
    env: process.env,
    ...(options.env ? { env: { ...process.env, ...options.env } } : {}),
    // Gateway runs independently from Studio. Dev launchers share ownership;
    // the final dev owner drains it, while production shutdown stops it so
    // durable accepted jobs can be recovered by the next `npm start`.
    ...(shared ? { detached: true, stdio: "ignore" } : { stdio: "inherit" })
  });
  if (!shared) {
    trackChildClose(child);
    children.push(child);
  }
  if (shared) child.unref();
  child.on("error", (error) => {
    console.error("[Dola " + modeLabel + "] Không thể khởi động tiến trình:", error.message);
    if (options.required && !shared && !shuttingDown) shutdown(1);
  });
  child.on("exit", (code, signal) => {
    if (shuttingDown) return;
    if (shared) {
      // Two launchers can observe port 8200 as free at the same time. If the
      // other launcher won the bind race, keep this Studio alive and reuse
      // that Gateway instead of shutting down the whole workspace.
      void isPortOpen(options.port).then((portOpen) => {
        if (portOpen) {
          console.warn(`[Dola ${modeLabel}] ${options.label} đã được launcher khác khởi động; tiếp tục dùng cổng ${options.port}.`);
        } else {
          const reason = signal ? "signal " + signal : "mã " + (code ?? 1);
          console.error(`[Dola ${modeLabel}] ${options.label} đã dừng (${reason}); Studio vẫn được giữ để không ảnh hưởng chế độ còn lại.`);
        }
      });
      return;
    }
    const reason = signal ? "signal " + signal : "mã " + (code ?? 1);
    // Intentional launcher shutdown is handled above by shuttingDown.
    // A child receiving SIGTERM independently is an unexpected interruption.
    console.error("[Dola " + modeLabel + "] " + options.label + " đã dừng (" + reason + ").");
    if (options.required) shutdown(code || 1);
  });
  return child;
}

function shutdown(code = 0) {
  if (shutdownPromise) return shutdownPromise;
  shuttingDown = true;
  log(`Launcher shutdown pid=${process.pid} code=${code}`);
  const childStopPromises = children.map((child) => {
    try {
      return Promise.resolve(child.stop
        ? child.stop()
        : stopChild(child, { log, label: child.spawnfile || "Workspace child" }));
    } catch (error) {
      log(`Child shutdown error: ${error.stack || error.message}`);
      return Promise.resolve(false);
    }
  });
  let childrenStopped = false;
  const exitTimer = setTimeout(() => {
    if (!childrenStopped) {
      log("Launcher shutdown timed out waiting for child exit; keeping launcher alive");
      return;
    }
    log("Launcher shutdown timed out while releasing the Gateway owner lock");
    process.exit(code || 1);
  }, 130000);
  shutdownPromise = (async () => {
    let exitCode = code;
    const childStopResults = await Promise.allSettled(childStopPromises);
    const unconfirmedChildren = childStopResults.filter((result) => (
      result.status !== "fulfilled" || result.value !== true
    ));
    if (unconfirmedChildren.length) {
      log(`Launcher will stay alive because ${unconfirmedChildren.length} child exit(s) were not confirmed`);
      console.error(`[Dola ${modeLabel}] Chưa xác nhận được tất cả tiến trình con đã dừng; launcher tiếp tục chờ.`);
      if (!exitCode) exitCode = 1;
      process.exitCode = exitCode;
      return;
    }
    childrenStopped = true;
    log("All tracked child process exits confirmed");
    try {
      await releaseGatewayOwner();
    } catch (error) {
      log(`Gateway shutdown error: ${error.stack || error.message}`);
      console.error(`[Dola ${modeLabel}] Không thể dừng Gateway an toàn: ${error.message}`);
      if (!exitCode) exitCode = 1;
    }
    clearTimeout(exitTimer);
    process.exit(exitCode);
  })();
  return shutdownPromise;
}

function gatewayStartOptions() {
  return {
    cwd: gatewayDir,
    label: "Dola Gateway",
    // Gateway 8200 is shared by dev and production and detached from either
    // child list. The final dev owner drains it; production shutdown stops it
    // so the next production start recovers durable jobs.
    shared: true,
    port: gatewayPort,
    env: {
      DOLA_PORT: String(gatewayPort),
      DOLA_GATEWAY_PORT: String(gatewayPort),
      DOLA_MUSE_INTAKE_PAUSED: process.env.DOLA_MUSE_INTAKE_PAUSED || "0",
      // The Gateway is shared with production. Allow a dev reload to keep its
      // media proxy pointed at the already-running Studio when needed.
      DOLA_STUDIO_URL: process.env.DOLA_GATEWAY_STUDIO_URL
        || `http://127.0.0.1:${studioPort}`,
    },
  };
}

async function isOwnedGatewayListener(pid) {
  const gatewayText = gatewayDir.toLowerCase();
  const chain = await processChain(pid);
  if (chain.some((info) => String(info.command || "").toLowerCase().includes(gatewayText))) {
    return true;
  }
  try {
    const result = await execFileAsync("lsof", ["-a", "-p", String(pid), "-d", "cwd", "-Fn"], {
      encoding: "utf8",
    });
    return String(result.stdout || "")
      .split("\n")
      .filter((line) => line.startsWith("n"))
      .map((line) => path.resolve(line.slice(1)))
      .some((cwd) => cwd === gatewayDir);
  } catch {
    return false;
  }
}

async function stopGateway(listeners, reason = "", timeoutMs = 10_000) {
  for (const { pid } of listeners) {
    if (!await isOwnedGatewayListener(pid)) {
      throw new Error(`Cổng Gateway ${gatewayPort} thuộc tiến trình ngoài workspace; không tự dừng PID ${pid}`);
    }
  }

  const pids = [...new Set(listeners.map(({ pid }) => pid))];
  const action = reason || `Khởi động lại Gateway PID ${pids.join(", ")} để nạp mã Python và cấu hình mới.`;
  console.log(`[Dola ${modeLabel}] ${action}`);
  for (const pid of pids) {
    try {
      process.kill(pid, "SIGTERM");
    } catch (error) {
      if (error?.code !== "ESRCH") {
        throw new Error(`Không thể dừng Gateway PID ${pid}: ${error.message}`);
      }
    }
  }

  const boundedTimeoutMs = Math.max(1_000, Math.min(120_000, Number(timeoutMs) || 10_000));
  const deadline = Date.now() + boundedTimeoutMs;
  while (Date.now() < deadline) {
    const stillAlive = [];
    for (const pid of pids) {
      if (await isProcessAlive(pid)) stillAlive.push(pid);
    }
    if (!stillAlive.length && !await isPortOpen(gatewayPort)) break;
    await new Promise((resolve) => setTimeout(resolve, 150));
  }
  const remaining = await portListeners(gatewayPort);
  const stillAlive = [];
  for (const pid of pids) {
    if (await isProcessAlive(pid)) stillAlive.push(pid);
  }
  if (remaining.length || stillAlive.length) {
    throw new Error(
      `Gateway cũ chưa dừng hoàn toàn sau ${Math.ceil(boundedTimeoutMs / 1000)}s (cổng ${gatewayPort}; PID còn chạy: ${stillAlive.join(", ") || "không rõ"}); không khởi động tiến trình thứ hai để tránh chạy trùng profile.`
    );
  }
}

async function readGatewayReady(timeoutMs = 3000) {
  const response = await fetch(`http://127.0.0.1:${gatewayPort}/health/ready`, {
    signal: AbortSignal.timeout(timeoutMs),
  });
  if (!response.ok) throw new Error(`Gateway health trả HTTP ${response.status}`);
  return response.json();
}

async function beginGatewayDrain(listeners) {
  const pids = [...new Set(listeners.map(({ pid }) => pid))];
  for (const pid of pids) {
    if (!await isOwnedGatewayListener(pid)) {
      throw new Error(`Cổng Gateway ${gatewayPort} thuộc tiến trình ngoài workspace; không gửi lệnh drain PID ${pid}`);
    }
  }
  const health = await readGatewayReady();
  if (health.drain_supported !== true) {
    throw new Error(`Gateway ${gatewayPort} chưa hỗ trợ drain; không dừng tiến trình để giữ nguyên các job đã nhận.`);
  }
  if (health.draining === true) return;
  for (const pid of pids) {
    try {
      process.kill(pid, "SIGUSR1");
    } catch (error) {
      if (error?.code !== "ESRCH") throw error;
    }
  }
  console.log(`[Dola ${modeLabel}] Gateway ${gatewayPort} chuyển sang drain: từ chối job mới và hoàn tất hàng đợi hiện tại.`);
  const deadline = Date.now() + 5000;
  while (Date.now() < deadline) {
    if (!await isPortOpen(gatewayPort)) return;
    try {
      const current = await readGatewayReady(1000);
      if (current.draining === true) return;
    } catch { /* The Gateway may have drained an empty queue and exited. */ }
    await new Promise((resolve) => setTimeout(resolve, 200));
  }
  throw new Error(`Gateway ${gatewayPort} chưa xác nhận trạng thái drain sau khi nhận SIGUSR1.`);
}

async function resumeGatewayDrainIfNeeded(health) {
  if (health?.draining !== true) return health;
  if (health.drain_supported !== true) {
    throw new Error(`Gateway ${gatewayPort} đang drain nhưng chưa hỗ trợ tiếp tục intake.`);
  }
  const pids = await portListeners(gatewayPort);
  for (const pid of pids) {
    if (!await isOwnedGatewayListener(pid)) {
      throw new Error(`Cổng Gateway ${gatewayPort} thuộc tiến trình ngoài workspace; không gửi lệnh resume PID ${pid}`);
    }
    try {
      process.kill(pid, "SIGUSR2");
    } catch (error) {
      if (error?.code !== "ESRCH") throw error;
    }
  }
  const deadline = Date.now() + 5000;
  while (Date.now() < deadline) {
    if (!await isPortOpen(gatewayPort)) return null;
    try {
      const current = await readGatewayReady(1000);
      if (current.draining !== true) return current;
    } catch { /* It may be finishing shutdown after its queue reached zero. */ }
    await new Promise((resolve) => setTimeout(resolve, 200));
  }
  if (!await isPortOpen(gatewayPort)) return null;
  throw new Error(`Gateway ${gatewayPort} vẫn đang drain sau khi launcher yêu cầu tiếp tục.`);
}

async function waitForGatewayHealthy(timeoutMs = 60000) {
  const deadline = Date.now() + timeoutMs;
  let latestHealth = null;
  while (Date.now() < deadline) {
    // Readiness must not enumerate every profile. Keep the old detailed
    // endpoint as a compatibility fallback for an already-running Gateway
    // that predates /health/ready.
    for (const path of ["/health/ready", "/health", "/health/live"]) {
      const remainingMs = deadline - Date.now();
      if (remainingMs <= 0) break;
      try {
        const response = await fetch(`http://127.0.0.1:${gatewayPort}${path}`, {
          signal: AbortSignal.timeout(Math.min(2000, remainingMs)),
        });
        const health = await response.json();
        if (response.ok && health.ok === true && (
          typeof health.pending_tasks === "number" || path === "/health/live"
        )) {
          latestHealth = health;
          break;
        }
      } catch { /* Startup may still be in progress. */ }
    }
    if (latestHealth) {
      break;
    }
    try {
      await new Promise((resolve) => setTimeout(resolve, 500));
    } catch {
      // Keep the retry loop resilient if the launcher is shutting down.
      break;
    }
  }
  if (!latestHealth) {
    throw new Error(`Gateway ${gatewayPort} không healthy. Xem ${gatewayDir}/dola-gateway.log; các tiến trình cũ được giữ nguyên.`);
  }

  if (typeof latestHealth.pending_muse_tasks === "number") {
    return { ...latestHealth, pending_count_known: true };
  }

  // Liveness is enough to keep Studio online, but never enough to restart an
  // existing Gateway: its durable queue could not be inspected safely.
  if (typeof latestHealth.pending_tasks !== "number") {
    return { ...latestHealth, pending_count_known: false };
  }

  // Older Gateways report only Seedance task counts. Read the durable Muse
  // queue directly so the first production launch after this update also
  // knows whether restarting would close active Muse profiles.
  try {
    const python = path.join(gatewayDir, ".venv", "bin", "python");
    const script = [
      "import sqlite3",
      "from pathlib import Path",
      "import config",
      "db = Path(config.DB_PATH).expanduser()",
      "db = db if db.is_absolute() else Path.cwd() / db",
      "if not db.is_file(): raise SystemExit(2)",
      "conn = sqlite3.connect(db.as_uri() + '?mode=ro', timeout=2)",
      "try:",
      "    row = conn.execute(\"SELECT COUNT(*) FROM muse_batch_tasks WHERE status IN ('queued','submitting','processing')\").fetchone()",
      "    print(int(row[0] or 0))",
      "finally:",
      "    conn.close()",
    ].join("\n");
    const result = await execFileAsync(python, ["-c", script], {
      cwd: gatewayDir,
      env: process.env,
      encoding: "utf8",
      timeout: 4000,
    });
    const pendingMuseTasks = Number(String(result.stdout || "").trim());
    if (!Number.isInteger(pendingMuseTasks) || pendingMuseTasks < 0) {
      throw new Error("Kết quả đếm job Muse không hợp lệ");
    }
    return {
      ...latestHealth,
      pending_tasks: latestHealth.pending_tasks + pendingMuseTasks,
      pending_muse_tasks: pendingMuseTasks,
      pending_count_known: true,
    };
  } catch (error) {
    console.warn(
      `[Dola ${modeLabel}] Không đọc được hàng đợi Muse để xác nhận có thể restart Gateway an toàn: ${error.message}`
    );
    return { ...latestHealth, pending_count_known: false };
  }
}

async function staleGatewayListeners() {
  const stale = [];
  for (const pid of await portListeners(gatewayPort)) {
    const result = await execFileAsync("ps", ["-p", String(pid), "-o", "lstart="], {
      env: { ...process.env, LC_ALL: "C" },
    });
    const started = Date.parse(String(result.stdout).trim());
    if (!Number.isFinite(started)) throw new Error("Không xác định được phiên bản Gateway đang chạy.");
    const sources = fs.readdirSync(gatewayDir).filter((name) =>
      name.endsWith(".py") || name === ".env" || name === ".env.local"
    );
    const changedSources = sources.filter((name) =>
      fs.statSync(path.join(gatewayDir, name)).mtimeMs > started + 1000
    );
    if (changedSources.length) stale.push({ pid, sources: changedSources });
  }
  return stale;
}

process.on("SIGINT", () => { log("Launcher received SIGINT"); shutdown(0); });
process.on("SIGTERM", () => { log("Launcher received SIGTERM"); shutdown(0); });
process.on("SIGHUP", () => { log("Launcher received SIGHUP (terminal closed)"); shutdown(0); });

async function main() {
  await registerGatewayOwner();
  if (shuttingDown) return;
  await ensureGateway();
  if (shuttingDown) return;
  // Only clear the selected Studio port when explicitly requested.
  if (clearOldPorts) {
    if (studioPort === otherModeStudioPort) {
      // A custom port must not allow one mode to clear the other mode's
      // default listener. This is the exact cross-mode failure we want to
      // prevent when a shell accidentally retains DOLA_CLEAR_OLD_PORTS=1.
      console.warn(`[Dola ${modeLabel}] Bỏ qua dọn cổng ${studioPort} vì đây là cổng mặc định của chế độ ${production ? "dev" : "production"}; giữ listener hiện tại.`);
    } else {
      await clearPort(studioPort);
    }
    // The account pool and Gateway are shared with the other mode; never
    // terminate them from this launcher.
  }
  if (shuttingDown) return;

  const studioPortBusy = await isPortOpen(studioPort);
  if (shuttingDown) return;
  if (studioPortBusy) {
    if (studioPort === otherModeStudioPort) {
      console.error(`[Dola ${modeLabel}] Cổng Studio ${studioPort} đang là cổng mặc định của chế độ ${production ? "dev" : "production"}. Không dừng hoặc chiếm listener đó; hãy dùng cổng mặc định riêng (${defaultStudioPort}).`);
      process.exitCode = 1;
      shutdown(1);
      return;
    }
    console.log("[Dola " + (production ? "start" : "dev") + `] Port ${studioPort} đã có Studio, giữ nguyên listener hiện tại.`);
  } else {
    const nextArgs = production
      ? [nextBin, "start", "-p", String(studioPort)]
      : [nextBin, "dev", "--webpack", "-p", String(studioPort)];
    console.log("[Dola " + (production ? "start" : "dev") + `] Starting Next.js on http://127.0.0.1:${studioPort}`);
    start(process.execPath, nextArgs, {
      cwd: rootDir,
      label: "Next.js",
      required: true,
      env: {
        NEXT_DIST_DIR: production ? (process.env.NEXT_DIST_DIR || ".next-production") : ".next-dev",
        DOLA_GATEWAY_URL: process.env.DOLA_GATEWAY_URL || `http://127.0.0.1:${gatewayPort}`,
      }
    });
  }

  if (!children.length) shutdown(process.exitCode || 0);
}

async function ensureGateway() {
  return withGatewayLaunchLock(() => ensureGatewayLocked());
}

async function ensureGatewayLocked() {
  const gatewayAlreadyRunning = await isPortOpen(gatewayPort);
  let health;
  if (gatewayAlreadyRunning) {
    console.log(`[Dola ${modeLabel}] Port ${gatewayPort} đã có Gateway, kiểm tra health và phiên bản trước khi quyết định restart.`);
    try {
      // Existing production Gateways may be busy with durable jobs. Keep the
      // Studio startup fast, then leave that listener untouched if it does
      // not answer promptly.
      health = await waitForGatewayHealthy(gatewayHealthTimeoutMs);
    } catch (error) {
      // Keep the Studio available when an existing Gateway is overloaded.
      // Do not replace an unresponsive listener: it may still own active
      // browser profiles and queued work that cannot be safely inspected.
      if (!production) throw error;
      const message = `[Dola start] Gateway đang có trên cổng ${gatewayPort} nhưng chưa phản hồi health check sau ${gatewayHealthTimeoutMs / 1000}s; giữ nguyên Gateway và tiếp tục khởi động Studio. Chi tiết: ${error.message}`;
      log(message);
      console.warn(message);
      return;
    }
  } else {
    console.log("[Dola " + (production ? "start" : "dev") + `] Starting Dola Gateway on http://127.0.0.1:${gatewayPort}`);
    start(gatewayScript, [], gatewayStartOptions());
    try {
      health = await waitForGatewayHealthy(gatewayHealthTimeoutMs);
    } catch (error) {
      if (!production) throw error;
      const message = `[Dola start] Gateway đã được khởi chạy nhưng health check chưa sẵn sàng sau ${gatewayHealthTimeoutMs / 1000}s; tiếp tục mở Studio. Chi tiết: ${error.message}`;
      log(message);
      console.warn(message);
      return;
    }
  }

  if (health?.draining === true) {
    const resumed = await resumeGatewayDrainIfNeeded(health);
    if (resumed) {
      health = resumed;
      console.log(`[Dola ${modeLabel}] Gateway ${gatewayPort} tiếp tục nhận job cho launcher mới.`);
    } else {
      console.log(`[Dola ${modeLabel}] Gateway drain đã kết thúc; khởi động Gateway mới cho launcher này.`);
      start(gatewayScript, [], gatewayStartOptions());
      health = await waitForGatewayHealthy(gatewayHealthTimeoutMs);
    }
  }

  // A shared Gateway may have been launched by dev with another media origin.
  // Environment changes require a restart even when Python source is unchanged.
  const expectedStudioUrl = `http://127.0.0.1:${studioPort}`;
  if (production && health.studio_url && health.studio_url !== expectedStudioUrl) {
    if (shouldRestartGateway({
      production,
      pendingTasks: health.pending_count_known === false ? undefined : health.pending_tasks,
      autoRestartStaleGateway,
      restartWithPendingTasks: restartStaleGatewayWithPendingTasks,
    })) {
      const listeners = (await portListeners(gatewayPort)).map(pid => ({pid}));
      await stopGateway(listeners);
      start(gatewayScript, [], gatewayStartOptions());
      health = await waitForGatewayHealthy();
      if (health.studio_url !== expectedStudioUrl) throw new Error('Gateway chưa nạp đúng địa chỉ Studio production');
    } else if (health.pending_count_known === false) {
      console.warn(
        `[Dola start] Gateway đang trỏ tới ${health.studio_url}; chưa đổi cấu hình vì không xác định được số job Muse đang chạy.`
      );
    } else if (Number(health.pending_tasks) > 0) {
      console.warn(
        `[Dola start] Gateway đang trỏ tới ${health.studio_url} và có ${health.pending_tasks} task hoạt động (Muse: ${health.pending_muse_tasks ?? "không rõ"}); chưa đổi cấu hình để tránh đóng profile đang chạy.`
      );
    }
  }
  // Compare source modification times with the actual listener start time,
  // including legacy Gateways that do not expose a build/version endpoint.
  let stale = await staleGatewayListeners();
  if (stale.length) {
    const changed = [...new Set(stale.flatMap(({ sources }) => sources))];
    const pending = health.pending_tasks;
    if (shouldRestartGateway({
      production,
      pendingTasks: health.pending_count_known === false ? undefined : pending,
      autoRestartStaleGateway,
      restartWithPendingTasks: restartStaleGatewayWithPendingTasks,
    })) {
      await stopGateway(stale);
      start(gatewayScript, [], gatewayStartOptions());
      health = await waitForGatewayHealthy();
      stale = await staleGatewayListeners();
      if (stale.length) {
        const stillChanged = [...new Set(stale.flatMap(({ sources }) => sources))];
        throw new Error(`Gateway mới vẫn chưa nạp mã Python (${stillChanged.join(", ")}). Xem ${gatewayDir}/dola-gateway.log.`);
      }
    } else {
      const relaunchCommand = production ? "npm start" : "npm run dev";
      const pendingMessage = health.pending_count_known === false
        ? "không xác định được số job Muse đang hoạt động"
        : `còn ${pending} task đang hoạt động`;
      console.warn(`[Dola ${modeLabel}] Gateway đang chạy mã cũ (${changed.join(", ")}) và ${pendingMessage}; giữ nguyên để không gián đoạn task. Studio vẫn được khởi động, lần ${relaunchCommand} kế tiếp sẽ tự nạp mã mới khi Gateway idle.`);
    }
  }
  const pendingLabel = health.pending_count_known === false
    ? "không đọc được số task; giữ nguyên Gateway"
    : `${health.pending_tasks} task đang hoạt động`;
  console.log(`[Dola ${modeLabel}] Gateway ${gatewayPort}: health OK (${pendingLabel}).`);
}

main().catch((error) => {
  log(`Launcher failure: ${error.stack || error.message}`);
  console.error("[Dola " + (production ? "start" : "dev") + "] Không thể khởi động workspace:", error.message);
  shutdown(1);
});
