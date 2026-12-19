import { request } from '../api/client';
import { putJson, type LibrarySelection } from './libraries';

type SelectionStatus = 'pending' | 'confirmed' | 'failed' | 'reverted';
type SelectionOperation = { id: string; order: number; status: SelectionStatus; selection: LibrarySelection };
type PendingOperation = { order: number; selection: LibrarySelection };

export type ChatLibraryLedger = {
  version: 1;
  nextOrder: number;
  latest: SelectionOperation | null;
  confirmed: SelectionOperation | null;
  pending: Record<string, PendingOperation>;
  uncertain?: boolean;
};
export type ChatLibraryTicket = { id: string; order: number; selection: LibrarySelection };
export type ChatLibrarySettlement = {
  outcome: 'confirmed' | 'failed' | 'stale' | 'conflict';
  selection: LibrarySelection | null;
  conflict: boolean;
};
export type ChatLibraryLease = { release: () => Promise<void> };

export const selectionChangedKey = 'studyroute.chat-library.changed';
export const ledgerChangedEvent = 'studyroute:chat-library-ledger';
const ledgerPrefix = 'studyroute.chat-library.ledger.v1:';
const ledgerLockPrefix = 'studyroute-chat-library-ledger:';
const leasePrefix = 'studyroute-chat-library-pending:';
const memoryLedgers = new Map<string, ChatLibraryLedger>();

const copy = (selection: LibrarySelection): LibrarySelection => ({
  mode: selection.mode,
  library_ids: [...selection.library_ids],
});
export const selectionLedgerKey = (endpoint: string) => ledgerPrefix + endpoint;
const lockName = (endpoint: string) => ledgerLockPrefix + endpoint;
const leaseName = (endpoint: string, id: string) => leasePrefix + endpoint + ':' + id;

export function sameLibrarySelection(
  left: LibrarySelection | null | undefined,
  right: LibrarySelection | null | undefined,
) {
  if (!left || !right) return !left && !right;
  if (left.mode !== right.mode || left.library_ids.length !== right.library_ids.length) return false;
  const ids = new Set(left.library_ids);
  return right.library_ids.every(id => ids.has(id));
}

function parseSelection(value: unknown): LibrarySelection | null {
  if (!value || typeof value !== 'object') return null;
  const item = value as { mode?: unknown; library_ids?: unknown };
  if (!['inherit', 'selected', 'none'].includes(String(item.mode)) || !Array.isArray(item.library_ids)
    || !item.library_ids.every(id => typeof id === 'string')) return null;
  return { mode: item.mode as LibrarySelection['mode'], library_ids: [...item.library_ids] };
}

function parseOperation(value: unknown): SelectionOperation | null {
  if (!value || typeof value !== 'object') return null;
  const item = value as Record<string, unknown>;
  const selection = parseSelection(item.selection);
  if (typeof item.id !== 'string' || typeof item.order !== 'number' || !Number.isFinite(item.order)
    || !['pending', 'confirmed', 'failed', 'reverted'].includes(String(item.status)) || !selection) return null;
  return { id: item.id, order: item.order, status: item.status as SelectionStatus, selection };
}

function parsePending(value: unknown): Record<string, PendingOperation> {
  const parsed: Record<string, PendingOperation> = {};
  if (!value || typeof value !== 'object') return parsed;
  for (const [id, entry] of Object.entries(value as Record<string, unknown>)) {
    const raw = entry as { order?: unknown; selection?: unknown } | null;
    const selection = parseSelection(raw?.selection);
    if (typeof raw?.order === 'number' && Number.isFinite(raw.order) && selection) {
      parsed[id] = { order: raw.order, selection };
    }
  }
  return parsed;
}

function emptyLedger(): ChatLibraryLedger {
  return { version: 1, nextOrder: 0, latest: null, confirmed: null, pending: {} };
}

export function readSelectionLedger(endpoint: string): ChatLibraryLedger {
  try {
    const raw = typeof localStorage === 'undefined' ? null : localStorage.getItem(selectionLedgerKey(endpoint));
    if (raw) {
      const parsed = JSON.parse(raw) as Partial<ChatLibraryLedger> | null;
      if (parsed?.version === 1) {
        return {
          version: 1,
          nextOrder: typeof parsed.nextOrder === 'number' && Number.isFinite(parsed.nextOrder) ? parsed.nextOrder : 0,
          latest: parseOperation(parsed.latest),
          confirmed: parseOperation(parsed.confirmed),
          pending: parsePending(parsed.pending),
          ...(parsed.uncertain ? { uncertain: true } : {}),
        };
      }
    }
  } catch { /* A damaged or unavailable ledger is treated as empty; server GET is still authoritative. */ }
  return memoryLedgers.get(endpoint) ?? emptyLedger();
}

function writeSelectionLedger(endpoint: string, ledger: ChatLibraryLedger) {
  memoryLedgers.set(endpoint, ledger);
  try {
    if (typeof localStorage !== 'undefined') localStorage.setItem(selectionLedgerKey(endpoint), JSON.stringify(ledger));
  } catch { /* The in-memory ledger still coordinates components in this tab. */ }
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent(ledgerChangedEvent, { detail: { endpoint } }));
  }
}

type BrowserLocks = {
  request: <T>(name: string, callback: () => Promise<T> | T) => Promise<T>;
  query: () => Promise<{ held?: { name?: string | null }[] }>;
};

function browserLocks(): BrowserLocks | undefined {
  try {
    return (navigator as unknown as { locks?: BrowserLocks }).locks;
  } catch {
    return undefined;
  }
}

function withLedgerLock<T>(endpoint: string, body: () => Promise<T> | T): Promise<T> {
  const locks = browserLocks();
  return locks ? locks.request(lockName(endpoint), body) : Promise.resolve().then(body);
}

export async function acquireSelectionLease(endpoint: string, id: string): Promise<ChatLibraryLease> {
  const locks = browserLocks();
  if (!locks) return { release: async () => undefined };
  let acquired!: () => void, release!: () => void;
  const weHold = new Promise<void>(resolve => { acquired = resolve; });
  const held = new Promise<void>(resolve => { release = resolve; });
  const requestPromise = locks.request(leaseName(endpoint, id), () => {
    acquired();
    return held;
  }).catch(() => { acquired(); });
  await weHold;
  return {
    release: async () => {
      release();
      await requestPromise;
    },
  };
}

function selectionBlocks(ledger: ChatLibraryLedger): boolean {
  if (ledger.uncertain) return true;
  const target = ledger.confirmed?.selection ?? null;
  const pending = Object.values(ledger.pending);
  if (!target) return pending.length > 0 || ledger.latest?.status === 'pending';
  // "none" is already the narrowest scope and every new task pins it explicitly.
  // Allowing that save while an older request settles cannot widen a read.
  if (target.mode === 'none') return false;
  return pending.some(item => !sameLibrarySelection(item.selection, target));
}

export function selectionBlocksSending(ledger: ChatLibraryLedger): boolean {
  return selectionBlocks(ledger);
}

export async function recoverOrphanedSelectionOps(endpoint: string): Promise<ChatLibraryLedger> {
  const initial = readSelectionLedger(endpoint);
  const ids = Object.keys(initial.pending);
  if (!ids.length) return initial;
  const locks = browserLocks();
  if (!locks) return initial;
  let held: Set<string>;
  try {
    const state = await locks.query();
    held = new Set((state.held ?? []).map(item => item.name).filter((name): name is string => !!name));
  } catch {
    return initial;
  }
  const orphans = ids.filter(id => !held.has(leaseName(endpoint, id)));
  if (!orphans.length) return initial;
  return withLedgerLock(endpoint, () => {
    const ledger = readSelectionLedger(endpoint);
    let changed = false;
    for (const id of orphans) {
      if (!ledger.pending[id]) continue;
      delete ledger.pending[id];
      changed = true;
      if (ledger.latest?.id === id) ledger.latest = { ...ledger.latest, status: 'failed' };
    }
    if (changed) writeSelectionLedger(endpoint, ledger);
    return ledger;
  });
}

export async function observeSelectionLedger(endpoint: string, observed: LibrarySelection): Promise<ChatLibraryLedger> {
  return withLedgerLock(endpoint, () => {
    const ledger = readSelectionLedger(endpoint);
    if (!ledger.confirmed) {
      const baseline = { id: 'observed', order: 0, status: 'confirmed' as const, selection: copy(observed) };
      const next: ChatLibraryLedger = { ...ledger, confirmed: baseline, latest: ledger.latest ?? baseline };
      writeSelectionLedger(endpoint, next);
      return next;
    }
    if (Object.keys(ledger.pending).length === 0) {
      const same = sameLibrarySelection(ledger.confirmed.selection, observed);
      if (!same || ledger.uncertain) {
        const order = Math.max(Date.now(), ledger.nextOrder + 1);
        const operation = { id: 'observed-' + crypto.randomUUID(), order, status: 'confirmed' as const, selection: copy(observed) };
        const next: ChatLibraryLedger = { ...ledger, nextOrder: order, latest: operation, confirmed: operation, uncertain: false };
        writeSelectionLedger(endpoint, next);
        return next;
      }
      return ledger;
    }
    // A GET can observe a newer pending save already committed server-side
    // (its response is still in flight). Reflect that observation as confirmed
    // without pretending the request settled; an older concurrency winner must
    // not replace this newer intent.
    const confirmedOrder = ledger.confirmed.order;
    const matching = Object.entries(ledger.pending)
      .filter(([, item]) => item.order > confirmedOrder && sameLibrarySelection(item.selection, observed))
      .sort((left, right) => right[1].order - left[1].order);
    if (matching.length) {
      const [id, item] = matching[0];
      const next: ChatLibraryLedger = {
        ...ledger,
        confirmed: { id, order: item.order, status: 'confirmed', selection: copy(observed) },
      };
      writeSelectionLedger(endpoint, next);
      return next;
    }
    return ledger;
  });
}

export async function beginSelectionWrite(
  endpoint: string, selection: LibrarySelection, id = crypto.randomUUID(),
): Promise<ChatLibraryTicket> {
  return withLedgerLock(endpoint, () => {
    const ledger = readSelectionLedger(endpoint);
    const order = Math.max(Date.now(), ledger.nextOrder + 1);
    const operation: SelectionOperation = { id, order, status: 'pending', selection: copy(selection) };
    const next: ChatLibraryLedger = {
      ...ledger,
      nextOrder: order,
      latest: operation,
      pending: { ...ledger.pending, [id]: { order, selection: copy(selection) } },
      uncertain: false,
    };
    writeSelectionLedger(endpoint, next);
    return { id, order, selection: copy(selection) };
  });
}

export async function revertSelectionWrite(endpoint: string, selection: LibrarySelection): Promise<ChatLibraryLedger> {
  return withLedgerLock(endpoint, () => {
    const ledger = readSelectionLedger(endpoint);
    const order = Math.max(Date.now(), ledger.nextOrder + 1);
    const operation = { id: crypto.randomUUID(), order, status: 'reverted' as const, selection: copy(selection) };
    const next: ChatLibraryLedger = {
      ...ledger,
      nextOrder: order,
      latest: operation,
      confirmed: { ...operation, status: 'confirmed' },
      uncertain: false,
    };
    writeSelectionLedger(endpoint, next);
    return next;
  });
}

async function reconcileSelection(endpoint: string, target: LibrarySelection, targetOrder: number): Promise<boolean> {
  let desired = copy(target);
  let order = targetOrder;
  for (let attempt = 0; attempt < 4; attempt++) {
    let current: LibrarySelection;
    try {
      current = await request<LibrarySelection>(endpoint, { cache: 'no-store' });
    } catch {
      return false;
    }
    let ledger = readSelectionLedger(endpoint);
    if (ledger.confirmed && ledger.confirmed.order > order
      && !sameLibrarySelection(ledger.confirmed.selection, desired)) {
      desired = copy(ledger.confirmed.selection);
      order = ledger.confirmed.order;
      continue;
    }
    if (!sameLibrarySelection(current, desired)) {
      try {
        const saved = await putJson<LibrarySelection>(endpoint, desired);
        if (!sameLibrarySelection(saved, desired)) return false;
      } catch {
        return false;
      }
    }
    ledger = readSelectionLedger(endpoint);
    if (ledger.confirmed && ledger.confirmed.order > order
      && !sameLibrarySelection(ledger.confirmed.selection, desired)) {
      desired = copy(ledger.confirmed.selection);
      order = ledger.confirmed.order;
      continue;
    }
    return true;
  }
  return false;
}

export async function reconcileSelectionLedger(endpoint: string): Promise<boolean> {
  const confirmed = readSelectionLedger(endpoint).confirmed;
  if (!confirmed) return false;
  return reconcileSelection(endpoint, confirmed.selection, confirmed.order);
}

export async function finishSelectionWrite(
  endpoint: string, ticket: ChatLibraryTicket, succeeded: boolean, response?: LibrarySelection,
): Promise<ChatLibrarySettlement> {
  const before = readSelectionLedger(endpoint);
  const pending = before.pending[ticket.id];
  const order = pending?.order ?? ticket.order;
  const selection = pending?.selection ?? ticket.selection;
  const latestMineBefore = before.latest?.id === ticket.id;
  const acceptedProvisional = succeeded && (!before.confirmed || order > before.confirmed.order
    || (order === before.confirmed.order && before.confirmed.id === ticket.id));
  const provisionalTarget = acceptedProvisional ? (response ?? selection) : before.confirmed?.selection ?? null;
  const provisionalOrder = acceptedProvisional ? order : before.confirmed?.order ?? -1;
  const trustResponse = succeeded && acceptedProvisional && latestMineBefore;
  let reconcileOk: boolean;
  if (trustResponse) reconcileOk = true;
  else if (provisionalTarget) reconcileOk = await reconcileSelection(endpoint, provisionalTarget, provisionalOrder);
  else reconcileOk = false;

  const final = await withLedgerLock(endpoint, () => {
    const ledger = readSelectionLedger(endpoint);
    const freshPending = ledger.pending[ticket.id];
    const freshOrder = freshPending?.order ?? order;
    const freshSelection = freshPending?.selection ?? selection;
    let accepted = false;
    if (succeeded && (!ledger.confirmed || freshOrder > ledger.confirmed.order
      || (freshOrder === ledger.confirmed.order && ledger.confirmed.id === ticket.id))) {
      ledger.confirmed = {
        id: ticket.id, order: freshOrder, status: 'confirmed', selection: copy(response ?? freshSelection),
      };
      accepted = true;
    }
    delete ledger.pending[ticket.id];
    const latestMine = ledger.latest?.id === ticket.id;
    if (latestMine) {
      ledger.latest = {
        ...ledger.latest!, status: succeeded && accepted ? 'confirmed' : 'failed',
        selection: succeeded && accepted ? copy(response ?? freshSelection) : copy(freshSelection),
      };
    }
    if (!reconcileOk) ledger.uncertain = true;
    else ledger.uncertain = false;
    writeSelectionLedger(endpoint, ledger);
    return { ledger, accepted, latestMine };
  });

  const blocked = selectionBlocks(final.ledger);
  const authoritative = final.ledger.confirmed?.selection ?? null;
  if (!reconcileOk) return { outcome: 'conflict', selection: null, conflict: true };
  if (blocked) return { outcome: 'conflict', selection: authoritative, conflict: true };
  if (!succeeded) return { outcome: final.latestMine ? 'failed' : 'stale', selection: authoritative, conflict: false };
  if (trustResponse && final.accepted && final.latestMine) {
    return { outcome: 'confirmed', selection: authoritative, conflict: false };
  }
  return { outcome: 'stale', selection: authoritative, conflict: false };
}
