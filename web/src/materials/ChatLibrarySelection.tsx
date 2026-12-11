import { useEffect, useState } from 'react';
import { message, projectUrl, request } from '../api/client';
import { librariesUrl, putJson, type LibraryList, type LibrarySelection } from './libraries';

export function ChatLibrarySelection({project, session, locked, onReady}: {
  project: string; session: string; locked: boolean; onReady: (ready: boolean) => void;
}) {
  const endpoint = projectUrl(project) + '/chat-library-selection/' + encodeURIComponent(session);
  const [list, setList] = useState<LibraryList | null>(null);
  const [saved, setSaved] = useState<LibrarySelection | null>(null);
  const [draft, setDraft] = useState<LibrarySelection | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [generation, setGeneration] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    onReady(false);
    Promise.all([request<LibraryList>(librariesUrl(project), {signal}), request<LibrarySelection>(endpoint, {signal})])
      .then(([available, selection]) => {
        if (signal.aborted) return;
        setList(available);
        setSaved(selection);
        setDraft(selection);
        setError('');
        onReady(true);
      }).catch(err => { if (!signal.aborted) setError(message(err)); });
    return () => controller.abort();
  }, [project, endpoint, generation, onReady]);

  const matchesSaved = (value: LibrarySelection) => value.mode === saved?.mode &&
    value.library_ids.length === saved.library_ids.length && value.library_ids.every(id => saved.library_ids.includes(id));
  function edit(value: LibrarySelection) {
    setDraft(value);
    onReady(matchesSaved(value));
    setError('');
  }
  async function save() {
    if (!draft || saving) return;
    setSaving(true);
    setError('');
    try {
      const selection = await putJson<LibrarySelection>(endpoint, draft);
      setSaved(selection);
      setDraft(selection);
      onReady(true);
    } catch (err) { setError(message(err)); }
    finally { setSaving(false); }
  }

  const inherited = list?.libraries.filter(l => list.default_library_ids.includes(l.id)).map(l => l.name);
  return <fieldset className="chat-library-selection" disabled={locked || saving}>
    <legend>会话资料库</legend>
    {list && draft ? <>
      <label>选库方式<select value={draft.mode} onChange={e => edit({
        mode: e.target.value as LibrarySelection['mode'], library_ids: [],
      })}>
        <option value="inherit">沿用工作区默认</option>
        <option value="selected">指定资料库</option>
        <option value="none">不用资料库</option>
      </select></label>
      {draft.mode === 'inherit' && <p className="muted small">当前默认：{inherited?.join('、') || '无'}</p>}
      {draft.mode === 'selected' && <>
        {list.libraries.map(l => <label key={l.id} className="material-choice">
          <input type="checkbox" checked={draft.library_ids.includes(l.id)} onChange={e => edit({
            mode: !e.target.checked && draft.library_ids.length === 1 ? 'none' : 'selected', library_ids: e.target.checked ? [...draft.library_ids, l.id]
              : draft.library_ids.filter(id => id !== l.id),
          })} />{l.name}</label>)}
        {!list.libraries.length && <p>此工作区还没有可选的资料库。</p>}
        {draft.library_ids.some(id => !list.libraries.some(l => l.id === id)) && <p>
          部分已选资料库现已不可用。
          <button type="button" onClick={() => edit({mode: 'selected',
            library_ids: draft.library_ids.filter(id => list.libraries.some(l => l.id === id))})}>移除不可用的选择</button>
        </p>}
      </>}
      {draft.mode !== 'none' && <p className="muted small">使用资料库会按需向已配置的模型发送文件名、相关片段或指定的单页图像。</p>}
      {!matchesSaved(draft) && <button type="button" disabled={draft.mode === 'selected' && !draft.library_ids.length}
        onClick={() => void save()}>保存会话选库</button>}
    </> : !error && <p role="status">正在读取会话选库…</p>}
    {error && <p className="error" role="alert">{error} <button type="button"
      onClick={() => setGeneration(n => n + 1)}>重新读取选库</button></p>}
  </fieldset>;
}
