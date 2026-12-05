function shouldRestartGateway({
  production,
  pendingTasks,
  autoRestartStaleGateway,
  restartWithPendingTasks = false,
}) {
  const restartRequested = production || autoRestartStaleGateway === true;
  if (!restartRequested) return false;
  if (restartWithPendingTasks === true) return true;
  if (pendingTasks === null || pendingTasks === undefined || pendingTasks === "") {
    return false;
  }

  // A Gateway restart closes every headed Chromium profile. Keep the shared
  // worker alive while accepted Muse/Dola work is active; startup recovery is
  // a fallback for unexpected exits, not a reason to interrupt healthy jobs.
  const pending = Number(pendingTasks);
  return Number.isFinite(pending) && pending === 0;
}

module.exports = { shouldRestartGateway };
