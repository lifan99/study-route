// Move only keys owned by this application. A receipt keeps the original request ID.
const oldPrefix = 'zhibu.';
const owned = /^(activity|chapter|chat|command|draft|quiz|revision|run|selection|session|study)\./;

export function migrateStorage(storage: Storage) {
  const keys = Array.from({length: storage.length}, (_, i) => storage.key(i));
  for (const key of keys) {
    if (!key?.startsWith(oldPrefix)) continue;
    const suffix = key.slice(oldPrefix.length);
    if (!owned.test(suffix)) continue;
    const value = storage.getItem(key);
    if (value === null) continue;
    const target = 'studyroute.' + suffix;
    const current = storage.getItem(target);
    // Keep a conflicting old draft out of the active namespace, even after the new one is cleared.
    const dest = current !== null && current !== value ? 'studyroute.recovery.' + suffix : target;
    if (storage.getItem(dest) === null) storage.setItem(dest, value);
    if (storage.getItem(dest) === value && storage.getItem(key) === value) storage.removeItem(key);
  }
}
