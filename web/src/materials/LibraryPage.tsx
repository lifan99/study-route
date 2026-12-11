import { useCallback, useEffect, useRef, useState } from 'react';
import { editionUrl, message, post, projectUrl, request, unitViewUrl, type Material } from '../api/client';
import { MaterialUpload, useMaterialFormats } from './MaterialUpload';
import { librariesUrl, putJson, type Library, type LibraryList } from './libraries';

type Member = Pick<Material, 'id' | 'name' | 'version'> & {ready: boolean};

function LibraryFiles({project, library}: {project: string; library: Library}) {
  const endpoint = librariesUrl(project) + '/' + encodeURIComponent(library.id) + '/files';
  const [files, setFiles] = useState<Member[] | null>(null);
  const [materials, setMaterials] = useState<Material[]>([]);
  const [selected, setSelected] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const policy = useMaterialFormats();
  const loadNumber = useRef(0);

  const load = useCallback(async (signal?: AbortSignal) => {
    const number = ++loadNumber.current;
    const [members, available] = await Promise.all([
      request<Member[]>(endpoint, {signal}), request<Material[]>(projectUrl(project) + '/materials', {signal}),
    ]);
    if (signal?.aborted || number !== loadNumber.current) return;
    setFiles(members);
    setMaterials(available);
    setSelected('');
    setError('');
  }, [endpoint, project]);
  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal).catch(err => { if (!controller.signal.aborted) setError(message(err)); });
    return () => controller.abort();
  }, [load]);

  async function membership(id: string, method: 'PUT' | 'DELETE') {
    await request(endpoint + '/' + encodeURIComponent(id), {method});
    await load();
  }
  async function act(action: () => Promise<void>) {
    setBusy(true);
    try { await action(); }
    catch (err) { setError(message(err)); }
    finally { setBusy(false); }
  }
  const available = materials.filter(m => !files?.some(file => file.id === m.id));
  return <section className="card library-files" aria-label={library.name + '的文件'}>
    <h2>{library.name}</h2>
    {error && <p role="alert">{error} <button onClick={() => void act(load)}>刷新文件</button></p>}
    {files === null ? !error && <p role="status">正在读取文件…</p> : <>
      {files.length === 0 ? <p>资料库中还没有文件。</p> :
        <ul className="material-list">{files.map(file => <li key={file.id}>
          <strong>{file.name}</strong>
          {file.ready ? <a className="material-open" href={unitViewUrl(editionUrl(project,
            {material_id: file.id, version: file.version}), 1)} target="_blank" rel="noreferrer">查看原文</a> : <>
            <p>暂无可检索正文。请核对原件，如需检索可替换为含可解析文字的版本。</p>
            <a className="material-open" href={editionUrl(project, {material_id: file.id, version: file.version}) + '/original'}
              target="_blank" rel="noreferrer">打开原件</a>
          </>}
          <button type="button" className="inline-button" aria-label={'移出 ' + file.name} disabled={busy}
            onClick={() => void act(() => membership(file.id, 'DELETE'))}>移出资料库</button>
        </li>)}</ul>}
      <fieldset disabled={busy}><legend>加入项目已有文件</legend>
        <label>已有文件<select aria-label="已有文件" value={selected} onChange={e => setSelected(e.target.value)}>
          <option value="">选择文件</option>
          {available.map(m => <option key={m.id} value={m.id}>{m.name}</option>)}
        </select></label>
        <button disabled={!selected} onClick={() => void act(() => membership(selected, 'PUT'))}>加入资料库</button>
      </fieldset>
      <MaterialUpload project={project} library={library.id} policy={policy} locked={busy}
        uploaded={() => load()} onExisting={m => membership(m.id, 'PUT')} />
    </>}
  </section>;
}

export function LibraryPage({project}: {project: string}) {
  const endpoint = librariesUrl(project);
  const [list, setList] = useState<LibraryList | null>(null);
  const [current, setCurrent] = useState('');
  const [name, setName] = useState('');
  const [defaults, setDefaults] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [generation, setGeneration] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    request<LibraryList>(endpoint, {signal: controller.signal}).then(result => {
      if (controller.signal.aborted) return;
      setList(result);
      setDefaults(result.default_library_ids);
      setError('');
    }).catch(err => { if (!controller.signal.aborted) setError(message(err)); });
    return () => controller.abort();
  }, [endpoint, generation]);

  async function act(action: () => Promise<void>) {
    setBusy(true);
    setError('');
    try { await action(); }
    catch (err) { setError(message(err)); }
    finally { setBusy(false); }
  }
  const active = list?.libraries.find(l => l.id === current) || list?.libraries[0];
  const changed = list && (defaults.length !== list.default_library_ids.length ||
    defaults.some(id => !list.default_library_ids.includes(id)));
  return <section className="library-page"><h1>资料库</h1>
    {error && <p role="alert" className="error">{error} <button disabled={busy}
      onClick={() => setGeneration(n => n + 1)}>刷新资料库</button></p>}
    {list ? <>
      <form className="card" onSubmit={e => {
        e.preventDefault();
        if (!name.trim() || busy) return;
        void act(async () => {
          const created = await post<Library>(endpoint, {name: name.trim()});
          setList({...list, libraries: [...list.libraries, created]});
          setCurrent(created.id);
          setName('');
        });
      }}>
        <label>资料库名称<input value={name} maxLength={120} required onChange={e => setName(e.target.value)} /></label>
        <button disabled={busy || !name.trim()}>创建资料库</button>
      </form>
      {active && <>
        <fieldset className="card" disabled={busy}><legend>项目默认资料库</legend>
          {list.libraries.map(l => <label key={l.id} className="material-choice">
            <input type="checkbox" checked={defaults.includes(l.id)} onChange={e => setDefaults(
              e.target.checked ? [...defaults, l.id] : defaults.filter(id => id !== l.id))} />{l.name}</label>)}
          <button disabled={!changed} onClick={() => void act(async () => {
            await putJson(endpoint + '/default', {library_ids: defaults});
            setList({...list, default_library_ids: defaults});
          })}>保存项目默认</button>
        </fieldset>
        <label>管理资料库<select aria-label="管理资料库" value={active.id} onChange={e => setCurrent(e.target.value)}>
          {list.libraries.map(l => <option key={l.id} value={l.id}>{l.name}</option>)}
        </select></label>
        <LibraryFiles key={active.id} project={project} library={active} />
      </>}
    </> : !error && <p role="status">正在读取资料库…</p>}
  </section>;
}
