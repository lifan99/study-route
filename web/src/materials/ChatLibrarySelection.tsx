import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { ApiError, message, projectUrl, request } from '../api/client';
import { Icon } from '../ui/Icon';
import { useViewportPopover } from '../ui/useViewportPopover';
import {
  librariesUrl, readChatSelection, saveChatSelection, selectionChanged, selectionPending,
  type LibraryList, type LibrarySelection,
} from './libraries';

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

type SaveCheck = {
  intended: LibrarySelection;
  explicitClose: boolean;
  written?: string | null;
};

export function ChatLibrarySelection({project, session, locked, onChange, materialsOnly, onMaterialsOnly}: {
  project: string; session: string; locked: boolean; onChange: (scope: ChatLibraryScope) => void;
  materialsOnly: boolean; onMaterialsOnly: (enabled: boolean) => void;
}) {
  const endpoint = projectUrl(project) + '/chat-library-selection/' + encodeURIComponent(session);
  const [list, setList] = useState<LibraryList | null>(null);
  const [saved, setSaved] = useState<LibrarySelection | null>(null);
  const [draft, setDraft] = useState<LibrarySelection | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const tag = useRef<string | null>(null);
  const pendingCheck = useRef<SaveCheck | null>(null);
  const onChangeRef = useRef(onChange);
  onChangeRef.current = onChange;
  const [open, setOpen] = useState(false);
  const wrap = useRef<HTMLDivElement>(null);
  const reading = useRef<AbortController | null>(null);
  const writing = useRef(false);
  const editing = useRef(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  const panelId = useId();
  const placement = useViewportPopover(open, panel, 'left');
  const publish = useCallback((base: LibrarySelection | null, available: LibraryList | null) => {
    const effective = base && available ? effectiveSelection(base, available) : null;
    onChangeRef.current({ ready: !!effective, selection: base, effective });
  }, []);

  // Read after saving as well: the server may already be newer than a delayed 200.
  const refresh = useCallback(async (result: SaveCheck | null = pendingCheck.current) => {
    pendingCheck.current = result;
    reading.current?.abort();
    const controller = new AbortController();
    reading.current = controller;
    const {signal} = controller;
    // A visibility event must not interrupt the post-write scope check.
    editing.current = !!result;
    setSaving(true);
    setError('');
    setNotice('');
    publish(null, null);
    try {
      const [available, {choice, tag: current}] = await Promise.all([
        request<LibraryList>(librariesUrl(project), {signal, cache:'no-store'}),
        readChatSelection(endpoint, signal),
      ]);
      if (signal.aborted) return;
      tag.current = current;
      setList(available);
      setSaved(choice);
      // Compare effective IDs, including the defaults seen at the time of the click.
      // A delayed 200 can be superseded just like a rejected conditional write.
      const intended = result?.intended;
      const resolved = effectiveSelection(choice, available);
      const wider = intended && (result?.explicitClose ? choice.mode !== 'none'
        : resolved?.library_ids.some(id => !intended.library_ids.includes(id)));
      editing.current = !!wider;
      if (wider) {
        setDraft(intended);
        setError(result?.explicitClose
          ? '其他页面已更改选库。请确认是否仍要关闭资料库。'
          : '其他页面已更改选库。已保留你的选择，请重新保存，或撤回更改以采用最新选库。');
      } else {
        pendingCheck.current = null;
        setDraft(choice);
        if (result) setNotice(result.written && result.written === current ? '已保存' : '已核对最新选库');
        publish(choice, available);
      }
    } catch (err) {
      if (signal.aborted) return;
      tag.current = null;
      setList(null);
      setSaved(null);
      setDraft(null);
      setError(message(err));
    } finally {
      if (!signal.aborted) setSaving(false);
    }
  }, [endpoint, project, publish]);

  useEffect(() => {
    void refresh(null);
    const sync = () => {
      if (!writing.current && !editing.current) void refresh();
    };
    const onStorage = (event: StorageEvent) => {
      if (event.key !== selectionChanged || !event.newValue) return;
      try {
        if (JSON.parse(event.newValue)?.endpoint === endpoint) sync();
      } catch { /* Ignore a malformed cross-tab notification. */ }
    };
    const onLocal = (event: Event) => {
      if ((event as CustomEvent<string>).detail === endpoint) sync();
    };
    const onVisible = () => { if (document.visibilityState === 'visible') sync(); };
    window.addEventListener('storage', onStorage);
    window.addEventListener(selectionChanged, onLocal);
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      reading.current?.abort();
      writing.current = false;
      window.removeEventListener('storage', onStorage);
      window.removeEventListener(selectionChanged, onLocal);
      document.removeEventListener('visibilitychange', onVisible);
      publish(null, null);
    };
  }, [endpoint, refresh, publish]);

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
  // Use the same effective selection as the sender. The checkboxes can be ahead
  // of the server until the read following a save has completed.
  const effective = saved && list ? effectiveSelection(saved, list) : null;
  const savedValid = !!effective;
  const status = error ? '待核对' : !saved ? '读取中' : saving ? '核对中' : dirty ? '未保存'
    : !effective ? '已失效' : saved.mode === 'none' ? '不用'
      : effective.mode === 'none' ? '默认未选' : '';
  const names = status || !effective || !list ? []
    : effective.library_ids.map(id => list.libraries.find(lib => lib.id === id)?.name);
  const active = names.length > 0;
  const modeLabel = saved?.mode === 'inherit' ? '默认' : '指定';
  const summary = status || modeLabel + ' · ' + names.join('、');
  const inherited = list?.libraries.filter(library => list.default_library_ids.includes(library.id)).map(library => library.name);
  const emptySelected = draft?.mode === 'selected' && draft.library_ids.length === 0;
  const canSave = dirty && (emptySelected || validSelection(draft!, list)) && !saving;

  function edit(value: LibrarySelection) {
    if (locked || saving) return;
    pendingCheck.current = null;
    editing.current = true;
    setDraft(value);
    setError('');
    setNotice('');
    publish(null, null);
    if (matchesSaved(value)) void refresh();
  }

  async function commit(payload: LibrarySelection) {
    const signal = reading.current?.signal;
    if (locked || saving || writing.current || !signal || signal.aborted) return;
    const intended = list && effectiveSelection(payload, list);
    if (!intended) return;
    const check = {intended, explicitClose:payload.mode === 'none'};
    writing.current = true;
    setSaving(true);
    setError('');
    setNotice('');
    publish(null, null);
    try {
      const written = await saveChatSelection(endpoint, payload, tag.current);
      if (!signal.aborted) void refresh({...check, written});
    } catch (err) {
      if (signal.aborted) return;
      if (err instanceof ApiError && err.status === 412) {
        void refresh(check);
      } else {
        setError(message(err));
        setSaving(false);
      }
    } finally {
      writing.current = false;
    }
  }
  function save() {
    if (!draft || !canSave) return;
    void commit(emptySelected ? {mode:'none', library_ids:[]} : draft);
  }
  function revert() {
    // An unsaved edit is purely local. Only a failed save with an older
    // in-flight grant from this same document needs to reaffirm a prior close.
    if (error && saved?.mode === 'none' && selectionPending(endpoint)) void commit(saved);
    else void refresh(null);
  }
  function close() {
    setOpen(false);
    trigger.current?.focus();
  }

  return <div className="chat-library-wrap" ref={wrap}>
    <button ref={trigger} type="button" className={'chat-tool chat-library-trigger' +
      (active ? ' is-active' : '') + (error || dirty || (saved && !savedValid) ? ' has-warning' : '')}
      aria-label="会话资料库" aria-expanded={open} aria-controls={panelId} title={summary}
      aria-describedby={panelId + '-current'}
      onClick={() => {
        const next = !open;
        setOpen(next);
        if (next) window.dispatchEvent(new CustomEvent('studyroute:popover', {detail:'library'}));
      }}>
      <Icon name="library" size={16} /><span>{materialsOnly ? '仅资料' : '资料库'}</span>
      {active ? <>
        <span className="chat-library-name">{names[0]}</span>
        {names.length > 1 && <span>另 {names.length - 1} 个</span>}
        <span className="chat-tool-suffix">{modeLabel}</span>
      </> : <span>{status}</span>}
    </button>
    <span className="chat-visually-hidden" id={panelId + '-current'}>{materialsOnly && '本轮仅依据资料，'}{summary}</span>
    {open && <div ref={panel} style={placement.style} id={panelId} className="chat-popover chat-library-panel" role="dialog" aria-label="会话资料库">
      <div className="chat-popover-head">
        <strong>会话资料库</strong>
        <button ref={closeButton} type="button" className="chat-popover-close" aria-label="关闭会话资料库"
          onClick={close}><Icon name="close" size={16} /></button>
      </div>
      {error && <p className="error" role="alert">{error} <button type="button"
        disabled={saving} onClick={() => void refresh()}>重新读取选库</button></p>}
      {list && draft ? <>
        <p className="chat-library-hint">选库只限定可用范围，实际引用请看回答下方的来源。</p>
        <div className="chat-library-constraint">
          <label className="settings-checkbox">
            <input type="checkbox" checked={materialsOnly} disabled={locked || saving}
              onChange={event => onMaterialsOnly(event.target.checked)}
              aria-describedby={panelId + '-scope'} />本轮仅依据资料
          </label>
          <p id={panelId + '-scope'} className="muted small">
            只按所选资料核对事实。资料不足时会说明，下一条新消息恢复自动。
          </p>
        </div>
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
          <button type="button" className="primary" disabled={locked || saving || !canSave} onClick={save}>保存会话选库</button>
        </div>}
      </> : !error && <p role="status">正在读取会话选库…</p>}
      {saved && list && !savedValid && !dirty && <p className="chat-library-warning">
        已保存的部分资料库现已不可用，请重新选择后保存。
      </p>}
    </div>}
  </div>;
}
