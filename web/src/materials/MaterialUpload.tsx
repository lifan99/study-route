import { useEffect, useState } from 'react';
import { ApiError, message, projectUrl, request, type Material, type MaterialFormats } from '../api/client';
import { Icon } from '../ui/Icon';

export function useMaterialFormats() {
  const [formats, setFormats] = useState<MaterialFormats | null>(null);
  const [error, setError] = useState('');
  const [generation, setGeneration] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    request<MaterialFormats>('/api/material-formats', {signal: controller.signal}).then(result => {
      if (controller.signal.aborted) return;
      if (!result.extensions?.length || !result.previews) throw Error('可导入格式暂不可用。');
      setFormats(result);
      setError('');
    }).catch(err => { if (!controller.signal.aborted) setError(message(err)); });
    return () => controller.abort();
  }, [generation]);
  return {formats, error, retry: () => setGeneration(n => n + 1)};
}

type Conflict = {file: File; name: string; existing: Material};

export function MaterialUpload({project, library, policy, locked, uploaded, onExisting}: {
  project: string;
  library?: string;
  policy: ReturnType<typeof useMaterialFormats>;
  locked: boolean;
  uploaded: (file: Material) => Promise<void>;
  onExisting: (file: Material) => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [conflict, setConflict] = useState<Conflict | null>(null);
  const [newName, setNewName] = useState('');
  const extensions = policy.formats?.extensions ?? [];
  const materials = projectUrl(project) + '/materials';
  const endpoint = library ? projectUrl(project) + '/libraries/' + encodeURIComponent(library) + '/upload' : materials;
  const label = library ? '上传文件到资料库' : '导入学习材料';

  async function act(action: () => Promise<void>) {
    if (busy || locked) return;
    setBusy(true);
    setError('');
    try { await action(); }
    catch (err) { setError(message(err)); }
    finally { setBusy(false); }
  }

  async function upload(file: File, name: string, version?: string) {
    const data = new FormData();
    data.append('file', file, name);
    const query = new URLSearchParams();
    if (!library) query.set('protect_name', 'true');
    if (version) query.set('replace_version', version);
    let result: Material;
    try {
      result = await request<Material>(endpoint + (query.size ? '?' + query : ''), {method: 'POST', body: data});
    } catch (err) {
      if (!(err instanceof ApiError && err.status === 409)) {
        if (err instanceof ApiError && [400, 413, 422].includes(err.status))
          throw new Error('导入失败：' + message(err) + ' 请核对文件后重新上传。');
        throw err;
      }
      const existing = (await request<Material[]>(materials)).find(m => m.name === name.trim());
      if (!existing) throw err;
      setConflict({file, name, existing});
      setNewName('');
      if (version) setError('文件版本已经变化，请核对后重新选择。');
      return;
    }
    setConflict(null);
    try { await uploaded(result); }
    catch (err) { throw new Error('文件已接收，刷新列表失败：' + message(err)); }
  }

  return <>
    <label className={'upload-control' + (busy || locked || !extensions.length ? ' disabled' : '')}>
      <Icon name="upload" />{busy ? '处理中…' : label}
      <input type="file" aria-label={label} accept={extensions.join(',')}
        disabled={busy || locked || !extensions.length}
        onChange={e => {
          const file = e.target.files?.[0];
          e.target.value = '';
          if (file) void act(() => { setConflict(null); return upload(file, file.name); });
        }} />
    </label>
    {!!extensions.length && <p className="muted small formats-note">支持 {extensions.join('、')}</p>}
    {policy.error && <p role="alert">{policy.error} <button type="button" onClick={policy.retry}>重新获取格式</button></p>}
    {conflict && <fieldset disabled={busy || locked} className="upload-conflict">
      <legend>同名文件内容不同</legend>
      <p>{conflict.name} 的当前版本为 <code>{conflict.existing.version.slice(0, 12)}</code>。替换会同时更新使用这份文件的资料库。</p>
      <div className="actions">
        <button type="button" onClick={() => void act(async () => { await onExisting(conflict.existing); setConflict(null); })}>
          {library ? '加入已有文件' : '使用已有文件'}</button>
        <button type="button" onClick={() => void act(() => upload(conflict.file, conflict.name, conflict.existing.version))}>
          替换当前版本</button>
      </div>
      <label>新文件名（含扩展名）<input value={newName} onChange={e => setNewName(e.target.value)} /></label>
      <button type="button" disabled={!newName.trim() || newName.trim() === conflict.name || /[/\\]/.test(newName)}
        onClick={() => void act(() => upload(conflict.file, newName.trim()))}>换名新建</button>
      <button type="button" onClick={() => setConflict(null)}>取消上传</button>
    </fieldset>}
    {error && <p role="alert" className="error">{error}</p>}
  </>;
}
