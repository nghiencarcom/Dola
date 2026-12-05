const fs = require("node:fs");
const path = require("node:path");
const { spawn } = require("node:child_process");

const STOP_GRACE_MS = 10000;
const EXIT_CONFIRMATION_LOG_MS = 30000;
const childCloseStates = new WeakMap();

function trackChildClose(child) {
  if (!child) return null;
  const existing = childCloseStates.get(child);
  if (existing) return existing;

  const state = { closed: false, waiters: new Set() };
  child.once("close", () => {
    state.closed = true;
    for (const resolve of state.waiters) resolve(true);
    state.waiters.clear();
  });
  childCloseStates.set(child, state);
  return state;
}

function waitForChildClose(child, timeoutMs) {
  const state = trackChildClose(child);
  if (!state || state.closed) return Promise.resolve(true);
  return new Promise(resolve => {
    let settled = false;
    let timer;
    const finish = closed => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      state.waiters.delete(finish);
      resolve(closed);
    };
    state.waiters.add(finish);
    timer = setTimeout(() => finish(state.closed), timeoutMs);
    if (state.closed) finish(true);
  });
}

function isProcessGroupAlive(pgid) {
  if (!Number.isInteger(pgid) || pgid <= 1) return false;
  try {
    process.kill(-pgid, 0);
    return true;
  } catch (error) {
    return error?.code !== "ESRCH";
  }
}

async function waitForProcessGroupExit(pgid, timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  while (isProcessGroupAlive(pgid)) {
    const remaining = deadline - Date.now();
    if (remaining <= 0) return false;
    await new Promise(resolve => setTimeout(resolve, Math.min(150, remaining)));
  }
  return true;
}

async function waitForChildTreeClose(child, processGroup, timeoutMs) {
  const pgid = Number(child?.pid);
  const [childClosed, groupExited] = await Promise.all([
    waitForChildClose(child, timeoutMs),
    processGroup ? waitForProcessGroupExit(pgid, timeoutMs) : Promise.resolve(true),
  ]);
  return childClosed && groupExited;
}

async function stopChild(child, {
  log = () => {},
  label = "Child process",
  graceMs = STOP_GRACE_MS,
  processGroup = false,
} = {}) {
  if (!child) return true;

  const closeState = trackChildClose(child);
  const pid = child.pid || "unknown";
  const useProcessGroup = processGroup
    && process.platform !== "win32"
    && Number.isInteger(child.pid)
    && child.pid > 1;
  if (closeState.closed && (!useProcessGroup || !isProcessGroupAlive(child.pid))) return true;
  const sendSignal = signal => {
    if (useProcessGroup) {
      try {
        process.kill(-child.pid, signal);
        return;
      } catch (groupError) {
        try {
          child.kill(signal);
          return;
        } catch {
          throw groupError;
        }
      }
    }
    child.kill(signal);
  };

  log(`${label} SIGTERM requested pid=${pid}`);
  try {
    sendSignal("SIGTERM");
  } catch (error) {
    log(`${label} SIGTERM failed pid=${pid}: ${error.message}`);
  }

  if (await waitForChildTreeClose(child, useProcessGroup, graceMs)) {
    log(`${label} exit confirmed pid=${pid} after SIGTERM${useProcessGroup ? " (process group empty)" : ""}`);
    return true;
  }

  log(`${label} did not exit after ${graceMs}ms; escalating to SIGKILL pid=${pid}`);
  try {
    sendSignal("SIGKILL");
  } catch (error) {
    log(`${label} SIGKILL failed pid=${pid}: ${error.message}`);
  }

  while (!await waitForChildTreeClose(child, useProcessGroup, EXIT_CONFIRMATION_LOG_MS)) {
    log(`${label} is still alive after SIGKILL pid=${pid}; launcher will keep waiting`);
  }
  log(`${label} exit confirmed pid=${pid} after SIGKILL${useProcessGroup ? " (process group empty)" : ""}`);
  return true;
}

function createLogger(file) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  return (message) => {
    try {
      if (fs.existsSync(file) && fs.statSync(file).size > 8 * 1024 * 1024) {
        fs.renameSync(file, file + ".1");
      }
      fs.appendFileSync(file, `[${new Date().toISOString()}] ${message}\n`, { mode: 0o600 });
    } catch (error) {
      process.stderr.write(`Cannot write Studio log: ${error.message}\n`);
    }
  };
}

function supervise({ command, args, cwd, env, log, portBusy, onFailure,
  maxRestarts = 5, baseDelay = 1000, stableMs = 60000, output = true }) {
  let child;
  let timer;
  let stopped = false;
  let restarts = 0;
  let stopPromise = null;
  let outputFailed = false;
  const outputErrorHandlers = [];

  function stopAfterOutputFailure(streamName, error) {
    if (outputFailed) return;
    outputFailed = true;
    output = false;
    const reason = error?.code || error?.message || "stream closed";
    log(`Launcher ${streamName} unavailable (${reason}); stopping Next.js`);
    try {
      onFailure(0);
    } catch (failure) {
      log(`Could not stop Next.js after ${streamName} closed: ${failure?.message || failure}`);
    }
  }

  if (output) {
    for (const [stream, name] of [[process.stdout, "stdout"], [process.stderr, "stderr"]]) {
      const onError = error => stopAfterOutputFailure(name, error);
      const onClose = () => stopAfterOutputFailure(name);
      stream.on("error", onError);
      stream.on("close", onClose);
      outputErrorHandlers.push([stream, onError, onClose]);
    }
  }

  function clearOutputErrorHandlers() {
    for (const [stream, onError, onClose] of outputErrorHandlers) {
      stream.removeListener("error", onError);
      stream.removeListener("close", onClose);
    }
    outputErrorHandlers.length = 0;
  }

  function launch() {
    if (stopped) return;
    const started = Date.now();
    const isolatedProcessGroup = process.platform !== "win32";
    child = spawn(command, args, {
      cwd,
      env,
      detached: isolatedProcessGroup,
      stdio: ["inherit", "pipe", "pipe"],
    });
    trackChildClose(child);
    log(`Next.js spawned pid=${child.pid || "unknown"}`);
    for (const [stream, sink, label] of [
      [child.stdout, process.stdout, "stdout"], [child.stderr, process.stderr, "stderr"]
    ]) {
      stream.on("data", chunk => {
        log(`${label}: ${chunk.toString().trimEnd()}`);
        if (output) sink.write(chunk);
      });
    }
    child.on("error", error => log(`spawn error: ${error.message}`));
    child.on("close", (code, signal) => {
      log(`Next.js closed pid=${child.pid || "unknown"} code=${code} signal=${signal} intentional=${stopped}`);
      if (stopped) return;
      if (Date.now() - started >= stableMs) restarts = 0;
      if (restarts >= maxRestarts) {
        log(`Stopped retrying after ${maxRestarts} consecutive restarts`);
        onFailure(1);
        return;
      }
      const delay = Math.min(30000, baseDelay * 2 ** restarts++);
      log(`Restart ${restarts}/${maxRestarts} in ${delay}ms`);
      timer = setTimeout(async () => {
        try {
          if (stopped) return;
          if (await portBusy()) {
            log("Port now belongs to another listener; old supervisor exits without replacing it");
            onFailure(0);
            return;
          }
          launch();
        } catch (error) {
          log(`Restart check failed: ${error.message}`);
          onFailure(1);
        }
      }, delay);
    });
  }

  launch();
  return {
    stop() {
      if (stopPromise) return stopPromise;
      stopped = true;
      clearTimeout(timer);
      const currentChild = child;
      stopPromise = stopChild(currentChild, {
        log,
        label: "Next.js",
        processGroup: process.platform !== "win32",
      }).finally(clearOutputErrorHandlers);
      return stopPromise;
    }
  };
}

module.exports = { createLogger, stopChild, supervise, trackChildClose };
