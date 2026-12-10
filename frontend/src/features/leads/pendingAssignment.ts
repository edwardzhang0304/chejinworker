// In private browsing the storage API may throw. The open page can still verify
// its own submitted batch by the same ID.
const sessionCommands = new Map<string, string>();

export function readPendingAssignment(key: string): string | null {
  if (sessionCommands.has(key)) return sessionCommands.get(key)!;
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

export function storePendingAssignment(key: string, value: string | null) {
  if (value === null) sessionCommands.delete(key);
  else sessionCommands.set(key, value);
  try {
    if (value === null) localStorage.removeItem(key);
    else localStorage.setItem(key, value);
  } catch {
    /* The session copy remains available. */
  }
}
