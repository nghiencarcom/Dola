// Keep background refreshes from invalidating a slow request. Explicit
// refreshes and filter changes can still supersede an older response.
export function createHistoryRequestCoordinator() {
  let sequence = 0;
  let active = 0;
  return {
    begin(quiet) {
      if (quiet && active > 0) return null;
      active += 1;
      return ++sequence;
    },
    isCurrent(id) { return id === sequence; },
    finish() { active = Math.max(0, active - 1); },
  };
}
