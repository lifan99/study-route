import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { message, projectUrl, request } from '../api/client';
import { Icon } from '../ui/Icon';
import { useViewportPopover } from '../ui/useViewportPopover';
import { librariesUrl, putJson, type LibraryList, type LibrarySelection } from './libraries';
import {
  acquireSelectionLease, beginSelectionWrite, finishSelectionWrite, ledgerChangedEvent,
  observeSelectionLedger, readSelectionLedger, reconcileSelectionLedger, recoverOrphanedSelectionOps,
  revertSelectionWrite, sameLibrarySelection, selectionBlocksSending, selectionChangedKey,
  selectionLedgerKey, type ChatLibraryLease, type ChatLibrarySettlement,
} from './chatLibraryLedger';

function validSelection(value: LibrarySelection, list: LibraryList | null) {
  if (value.mode !== 'selected') return true;
  return value.library_ids.length > 0 && value.library_ids.every(id => !!list?.libraries.some(library => library.id === id));
}

export type ChatLibraryScope = {
  ready: boolean;
  selection: LibrarySelection | null;
  effective: LibrarySelection | null;
};

function effectiveSelection(selection: LibrarySelection, list: LibraryList): LibrarySelection | null {
  if (!validSelection(selection, list)) return null;
  if (selection.mode === 'selected') return { mode: 'selected', library_ids: [...selection.library_ids] };
  if (selection.mode === 'none') return { mode: 'none', library_ids: [] };
  const ids = list.default_library_ids.filter(id => list.libraries.some(library => library.id === id));
  return ids.length ? { mode: 'selected', library_ids: ids } : { mode: 'none', library_ids: [] };
}

export function ChatLibrarySelection({project, session, locked, onChange}: {
  project: string; session: string; locked: boolean; onChange: (scope: ChatLibraryScope) => void;
}) {
  const endpoint = projectUrl(project) + '/chat-library-selection/' + encodeURIComponent(session);
  const [list, setList] = useState<LibraryList | null>(null);
  const [saved, setSaved] = useState<LibrarySelection | null>(null);
  const [draft, setDraft] = useState<LibrarySelection | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [generation, setGeneration] = useState(0);
  const onChangeRef = useRef(onChange);
  onChangeRef.current = onChange;
  const [open, setOpen] = useState(false);
  const wrap = useRef<HTMLDivElement>(null);
  const live = useRef(true);
  const identity = useRef('');
  identity.current = project + '\0' + session + '\0' + endpoint;
  const trigger = useRef<HTMLButtonElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  const panelId = useId();
  const placement = useViewportPopover(open, panel, 'left');
  const externalBlockedRef = useRef(false);
  const savedRef = useRef<LibrarySelection | null>(null), draftRef = useRef<LibrarySelection | null>(null);
  const listRef = useRef<LibraryList | null>(null);
  savedRef.current = saved;
  draftRef.current = draft;
  listRef.current = list;
  const publish = useCallback((base: LibrarySelection | null, available: LibraryList | null, ready: boolean) => {
    const allowed = ready && !externalBlockedRef.current;
    const effective = allowed && base && available ? effectiveSelection(base, available) : null;
    onChangeRef.current({ ready: !!effective, selection: base, effective });
  }, []);

  useEffect(() => {
    live.current = true;
    const controller = new AbortController();
    const signal = controller.signal;
    const loadedFor = identity.current;
    const current = () => live.current && !signal.aborted && identity.current === loadedFor;
    externalBlockedRef.current = false;
    setNotice('');
    publish(null, null, false);
    Promise.all([request<LibraryList>(librariesUrl(project), {signal}), request<LibrarySelection>(endpoint, {signal})])
      .then(async ([available, selection]) => {
        if (!current()) return;
        await recoverOrphanedSelectionOps(endpoint);
        if (!current()) return;
        const ledger = await observeSelectionLedger(endpoint, selection);
        if (!current()) return;
        const blocked = selectionBlocksSending(ledger);
        externalBlockedRef.current = blocked;
        const initial = blocked && ledger.confirmed ? ledger.confirmed.selection : selection;
        setList(available);
        setSaved(initial);
        setDraft(initial);
        setError('');
        publish(initial, available, !blocked && validSelection(initial, available));
      }).catch(err => {
        if (current()) {
          setError(message(err));
          publish(null, null, false);
        }
      });
    return () => {
      controller.abort();
      live.current = false;
      publish(null, null, false);
    };
  }, [project, endpoint, generation, publish]);

  useEffect(() => {
    const onPopover = (event: Event) => {
      if ((event as CustomEvent<string>).detail !== 'library') setOpen(false);
    };
    window.addEventListener('studyroute:popover', onPopover);
    return () => window.removeEventListener('studyroute:popover', onPopover);
  }, []);

  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      setOpen(false);
      trigger.current?.focus();
    };
    const onDown = (event: PointerEvent) => {
      if (!wrap.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener('keydown', onKey);
    document.addEventListener('pointerdown', onDown);
    closeButton.current?.focus();
    return () => {
      document.removeEventListener('keydown', onKey);
      document.removeEventListener('pointerdown', onDown);
    };
  }, [open]);

  function matchesSaved(value: LibrarySelection) {
    return !!saved && value.mode === saved.mode && value.library_ids.length === saved.library_ids.length &&
      value.library_ids.every(id => saved.library_ids.includes(id));
  }
  const dirty = !!draft && !!saved && !matchesSaved(draft!);
  const dirtyRef = useRef(false), savingRef = useRef(false);
  dirtyRef.current = dirty;
  savingRef.current = saving;
  useEffect(() => {
    const syncFromLedger = () => {
      if (savingRef.current) return;
      const ledger = readSelectionLedger(endpoint);
      const blocked = selectionBlocksSending(ledger);
      const target = ledger.confirmed?.selection ?? null;
      if (blocked) {
        externalBlockedRef.current = true;
        if (!dirtyRef.current && target && (!savedRef.current || !sameLibrarySelection(savedRef.current, target))) {
          setSaved(target);
          setDraft(target);
          setError('');
        }
        publish(null, null, false);
        return;
      }
      externalBlockedRef.current = false;
      if (dirtyRef.current) return;
      if (target) {
        if (!savedRef.current || !sameLibrarySelection(savedRef.current, target)) {
          setSaved(target);
          setDraft(target);
          setError('');
        }
        setNotice('');
        publish(target, listRef.current, validSelection(target, listRef.current));
        return;
      }
      setGeneration(value => value + 1);
    };
    const refresh = () => {
      if (dirtyRef.current || savingRef.current || externalBlockedRef.current) return;
      setGeneration(value => value + 1);
    };
    const onStorage = (event: StorageEvent) => {
      if (event.key === selectionLedgerKey(endpoint)) {
        syncFromLedger();
        return;
      }
      if (event.key !== selectionChangedKey || !event.newValue) return;
      try {
        if (JSON.parse(event.newValue)?.endpoint === endpoint) refresh();
      } catch { /* Ignore a malformed cross-tab notification. */ }
    };
    const onLedger = (event: Event) => {
      if ((event as CustomEvent<{endpoint?: string}>).detail?.endpoint === endpoint) syncFromLedger();
    };
    const onVisibility = () => {
      if (document.visibilityState !== 'visible' || savingRef.current) return;
      syncFromLedger();
      if (!externalBlockedRef.current && !dirtyRef.current) setGeneration(value => value + 1);
    };
    window.addEventListener('storage', onStorage);
    window.addEventListener(ledgerChangedEvent, onLedger);
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      window.removeEventListener('storage', onStorage);
      window.removeEventListener(ledgerChangedEvent, onLedger);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [endpoint, publish]);
  const savedValid = !!saved && validSelection(saved, list);
  const savedIds = saved?.mode === 'inherit'
    ? list?.default_library_ids.filter(id => list.libraries.some(library => library.id === id)) ?? []
    : saved?.mode === 'selected'
      ? saved.library_ids.filter(id => list?.libraries.some(library => library.id === id))
      : [];
  const savedLabel = !saved ? '' : saved.mode === 'none' ? '不用'
    : saved.mode === 'inherit' ? (savedIds.length ? String(savedIds.length) : '默认')
      : savedValid ? String(savedIds.length) : '需确认';
  const active = !!saved && saved.mode !== 'none' && savedValid && savedIds.length > 0;
  const inherited = list?.libraries.filter(library => list.default_library_ids.includes(library.id)).map(library => library.name);
  const emptySelected = draft?.mode === 'selected' && draft.library_ids.length === 0;
  const canSave = dirty && (emptySelected || validSelection(draft!, list)) && !saving;

  function edit(value: LibrarySelection) {
    if (locked || saving) return;
    setDraft(value);
    setError('');
    setNotice('');
    publish(saved, list, matchesSaved(value) && validSelection(value, list));
  }
  async function save() {
    if (!draft || savingRef.current || (!validSelection(draft, list) && !emptySelected)) return;
    savingRef.current = true;
    setSaving(true);
    setError('');
    setNotice('');
    const savedFor = identity.current;
    const settled = () => live.current && identity.current === savedFor;
    const payload: LibrarySelection = emptySelected ? {mode: 'none', library_ids: []} : draft;
    const operationId = crypto.randomUUID();
    let lease: ChatLibraryLease | null = null;
    let failure: unknown;
    let settlement: ChatLibrarySettlement | null = null;
    try {
      // An active lease makes orphaned pending saves recognizable after reload;
      // it does not serialize other tabs' network requests.
      lease = await acquireSelectionLease(endpoint, operationId);
      const ticket = await beginSelectionWrite(endpoint, payload, operationId);
      let response: LibrarySelection | undefined;
      try {
        response = await putJson<LibrarySelection>(endpoint, payload);
      } catch (err) {
        failure = err;
      }
      settlement = await finishSelectionWrite(endpoint, ticket, failure === undefined, response);
      await lease.release();
      lease = null;
      if (!settled()) return;
      const target = settlement.selection;
      const ledgerBlocked = selectionBlocksSending(readSelectionLedger(endpoint));
      externalBlockedRef.current = ledgerBlocked;
      if (settlement.outcome === 'confirmed' && target) {
        setSaved(target);
        setDraft(target);
        setError('');
        setNotice('已保存');
        publish(target, list, validSelection(target, list));
      } else if (settlement.outcome === 'failed') {
        if (target) setSaved(target);
        setError(message(failure ?? new Error('未能确认保存结果。')));
        publish(target ?? saved, list, false);
      } else if (target) {
        setSaved(target);
        setDraft(target);
        setError('');
        setNotice(settlement.outcome === 'conflict' ? '已核对最新选库' : '已同步最新选库');
        publish(target, list, !ledgerBlocked && validSelection(target, list));
      } else {
        publish(null, null, false);
      }
    } catch (err) {
      if (settled()) {
        setError(message(failure ?? err));
        publish(saved, list, false);
      }
    } finally {
      if (lease) await lease.release().catch(() => undefined);
      savingRef.current = false;
      if (settled()) setSaving(false);
    }
  }
  async function revert() {
    if (!saved || savingRef.current) return;
    const target = saved;
    const savedFor = identity.current;
    const settled = () => live.current && identity.current === savedFor;
    const ledger = readSelectionLedger(endpoint);
    const needsSettlement = Object.keys(ledger.pending).length > 0 || ledger.uncertain || ledger.latest?.status === 'pending';
    setDraft(target);
    setError('');
    setNotice('');
    if (!needsSettlement) {
      externalBlockedRef.current = false;
      publish(target, list, validSelection(target, list));
      return;
    }
    savingRef.current = true;
    setSaving(true);
    try {
      await revertSelectionWrite(endpoint, target);
      const confirmed = await reconcileSelectionLedger(endpoint);
      if (!settled()) return;
      const after = readSelectionLedger(endpoint);
      const blocked = selectionBlocksSending(after);
      externalBlockedRef.current = blocked;
      const authoritative = after.confirmed?.selection ?? target;
      setSaved(authoritative);
      setDraft(authoritative);
      if (!confirmed) {
        setError('未能确认撤回结果，请重新读取选库。');
        publish(null, null, false);
      } else {
        publish(authoritative, list, !blocked && validSelection(authoritative, list));
      }
    } catch (err) {
      if (settled()) {
        setError(message(err));
        publish(saved, list, false);
      }
    } finally {
      savingRef.current = false;
      if (settled()) setSaving(false);
    }
  }
  function close() {
    setOpen(false);
    trigger.current?.focus();
  }

  return <div className="chat-library-wrap" ref={wrap}>
    <button ref={trigger} type="button" className={'chat-tool chat-library-trigger' +
      (active ? ' is-active' : '') + (!savedValid ? ' has-warning' : '')}
      aria-label="会话资料库" aria-expanded={open} aria-controls={panelId}
      onClick={() => {
        const next = !open;
        setOpen(next);
        if (next) window.dispatchEvent(new CustomEvent('studyroute:popover', {detail:'library'}));
      }}>
      <Icon name="library" size={16} /><span>资料库</span>
      {savedLabel && <span className="chat-tool-suffix">· {savedLabel}</span>}
      {dirty && <span className="chat-tool-flag">未保存</span>}
      {!saved && !error && <span className="chat-tool-suffix">…</span>}
      {error && !list && <span className="chat-tool-suffix">待核对</span>}
    </button>
    {open && <div ref={panel} style={placement.style} id={panelId} className="chat-popover chat-library-panel" role="dialog" aria-label="会话资料库">
      <div className="chat-popover-head">
        <strong>会话资料库</strong>
        <button ref={closeButton} type="button" className="chat-popover-close" aria-label="关闭会话资料库"
          onClick={close}><Icon name="close" size={16} /></button>
      </div>
      {error && <p className="error" role="alert">{error} <button type="button"
        onClick={() => setGeneration(value => value + 1)}>重新读取选库</button></p>}
      {list && draft ? <>
        <label className="chat-library-mode">选库方式
          <select value={draft.mode} disabled={locked || saving} onChange={event => edit({
            mode: event.target.value as LibrarySelection['mode'], library_ids: [],
          })}>
            <option value="inherit">沿用工作区默认</option>
            <option value="selected">指定资料库</option>
            <option value="none">不用资料库</option>
          </select>
        </label>
        {draft.mode === 'inherit' && <p className="muted small">当前默认：{inherited?.join('、') || '无'}</p>}
        {draft.mode === 'selected' && <>
          <div className="chat-library-options">
            {list.libraries.map(library => <label key={library.id} className="material-choice">
              <input type="checkbox" disabled={locked || saving} checked={draft.library_ids.includes(library.id)} onChange={event => edit({
                mode: 'selected',
                library_ids: event.target.checked ? [...draft.library_ids, library.id]
                  : draft.library_ids.filter(id => id !== library.id),
              })} />{library.name}</label>)}
          </div>
          {!list.libraries.length && <p>此工作区还没有可选的资料库。</p>}
          {draft.library_ids.some(id => !list.libraries.some(library => library.id === id)) && <p className="chat-library-warning">
            部分已选资料库现已不可用。
            <button type="button" disabled={locked || saving} onClick={() => {
              const ids = draft.library_ids.filter(id => list.libraries.some(library => library.id === id));
              edit({mode: ids.length ? 'selected' : 'none', library_ids: ids});
            }}>移除不可用的选择</button>
          </p>}
        </>}
        {draft.mode !== 'none' && <p className="muted small chat-library-privacy">
          使用资料库会按需向已配置的模型发送文件名、相关片段或指定的单页图像。
        </p>}
        {dirty && <p className="chat-library-dirty" role="status">
          {emptySelected ? '还没有选择资料库；保存后将记为不用资料库。'
            : validSelection(draft, list) ? '有未保存的选择，保存后才能发送。'
              : '当前选择不可用，请移除不可用的资料库或撤回更改。'}
        </p>}
        {notice && <p className="chat-library-saved" role="status">{notice}</p>}
        {dirty && <div className="chat-library-actions">
          <button type="button" className="quiet" disabled={locked || saving} onClick={revert}>撤回更改</button>
          <button type="button" className="primary" disabled={locked || saving || !canSave} onClick={() => void save()}>保存会话选库</button>
        </div>}
      </> : !error && <p role="status">正在读取会话选库…</p>}
      {saved && list && !savedValid && !dirty && <p className="chat-library-warning">
        已保存的部分资料库现已不可用，请重新选择后保存。
      </p>}
    </div>}
  </div>;
}
