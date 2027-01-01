import { useState } from 'react';
import { request } from '../api/client';
import { Icon } from '../ui/Icon';
import { repeatablePost } from './activitySession';
import type { Act, Board, Memory, MemoryChange } from './Organizer';

function MemoryScope({scope, change, creating}: {
  scope: Memory['scope']; change: (value: Memory['scope']) => void; creating?: boolean;
}) {
  return <label>{creating ? '新增记忆范围' : '调整记忆范围'}
    <select value={scope} onChange={e => change(e.target.value === 'personal' ? 'personal' : 'workspace')}>
      <option value="workspace">本工作区</option>
      <option value="personal">个人记忆</option>
    </select>
    {scope === 'personal' && <small>所有工作区将共享这条偏好。请勿包含私有资料或对话。</small>}
  </label>;
}

function MemoryRow({record, base, act}: {
  record: Memory; base: string; act: Act;
}) {
  const [mode, setMode] = useState<'view'|'edit'|'delete'>('view');
  const [text, setText] = useState(record.text);
  const [scope, setScope] = useState(record.scope);
  const endpoint = base + '/memories/' + encodeURIComponent(record.id);
  const owner = record.scope === 'personal' ? '个人记忆' : '本工作区';
  const version = record.version;
  function patch(change: MemoryChange) {
    setMode('view');
    void act(() => request<Memory>(endpoint, {method:'PATCH', headers:{'Content-Type':'application/json'}, body:JSON.stringify(change)}));
  }
  return <li>
    <div className="memory-row">
      <div>
        <small>{owner} · {record.source} · 版本 {version}</small>
        <label className="settings-checkbox">
          <input type="checkbox" disabled={mode !== 'view'} checked={record.enabled}
            onChange={e => patch({version, enabled:e.target.checked})} />
          <span>{record.text}</span>
        </label>
      </div>
      {mode === 'view' && <div className="actions">
        <button className="quiet" onClick={() => {
          setText(record.text);
          setScope(record.scope);
          setMode('edit');
        }}>编辑记忆</button>
        <button className="quiet danger" onClick={() => setMode('delete')}>清除这条记忆</button>
      </div>}
    </div>
    {mode === 'edit' && <div className="memory-edit">
      <label>编辑记忆内容<textarea value={text} onChange={e => setText(e.target.value)} maxLength={4000} /></label>
      <MemoryScope scope={scope} change={setScope} />
      <div className="actions">
        <button className="quiet" onClick={() => setMode('view')}>取消</button>
        <button className="primary" disabled={!text.trim() || (text.trim() === record.text && scope === record.scope)}
          onClick={() => patch({version, text:text.trim(), scope})}>保存更改</button>
      </div>
    </div>}
    {mode === 'delete' && <div className="remove-preview" role="group" aria-label="核对要删除的记忆">
      <p>确认删除这条{owner}记录？{record.scope === 'personal' && '所有工作区都将停止使用它。'}</p>
      <div className="actions">
        <button className="quiet" onClick={() => setMode('view')}>取消</button>
        <button className="quiet danger" onClick={e => {
          if (e.detail > 1) return;
          setMode('view');
          void act(() => request(endpoint + '?version=' + version, {method:'DELETE'}));
        }}>确认删除</button>
      </div>
    </div>}
  </li>;
}

export function OrganizerSources({tab, board, base, act, readOnly = false, busy = false, continueChat}: {
  tab: 'board' | 'calendar' | 'mem' | 'imports' | 'refs'; board: Board; base: string; act: Act;
  readOnly?: boolean; busy?: boolean;
  continueChat: (id: string, prompt: string, memory: boolean) => Promise<void>;
}) {
  const [memorySource, setMemorySource] = useState('');
  const [memoryText, setMemoryText] = useState('');
  const [memoryScope, setMemoryScope] = useState<Memory['scope']>('workspace');
  const [importSource, setImportSource] = useState('');
  const [importText, setImportText] = useState('');
  const [prompt, setPrompt] = useState('');
  const [memory, setMemory] = useState(true);
  const [referenceSource, setReferenceSource] = useState('');
  // Keep unsaved imports in this workspace only, without storing their text on disk.
  if (tab === 'board' || tab === 'calendar') return null;
  async function remember() {
    const body = {
      source: memoryScope === 'personal' ? '本人' : memorySource.trim() || '本人',
      text: memoryText.trim(), enabled: false, scope: memoryScope,
    };
    await repeatablePost(base + '/memories', body);
    setMemoryScope('workspace');
    setMemoryText('');
    setMemorySource('');
  }
  async function importDialog() {
    await repeatablePost(base + '/imports', {source: importSource, text: importText});
    setImportSource('');
    setImportText('');
  }
  async function continueWith(id: string) {
    await continueChat(id, prompt, memory);
    setMemory(true);
  }
  return <fieldset className="organizer-sources" disabled={!!readOnly || !!busy}>
    <legend>{tab === 'mem' ? '个人与工作区记忆' : tab === 'imports' ? '导入对话与续聊' : '参考文献'}</legend>
    {tab === 'mem' && <section className="memory-manager" aria-label="记忆管理">
      <p>勾选后，获准的聊天模型可按需使用这条记忆。个人记忆在此实例的所有工作区共享，工作区记忆仅在本区生效。</p>
      <p>学习路径生成讲解时会沿用教学风格，不会自动附带记忆正文和来源。</p>
      <ul className="workspace-list">
        {board.memories.map(record => <MemoryRow key={record.id + ':' + record.version}
          record={record} base={base} act={act} />)}
      </ul>
      <details className="organizer-create"
        open={!board.memories.length || !!(memorySource || memoryText) || memoryScope !== 'workspace'}>
        <summary>添加记忆</summary>
        <div className="memory-create card">
          <label>来源<input value={memorySource} maxLength={160} placeholder="记忆默认为本人"
            onChange={e => setMemorySource(e.target.value)} /></label>
          <label>内容<textarea value={memoryText} maxLength={4000} onChange={e => setMemoryText(e.target.value)} /></label>
          <MemoryScope scope={memoryScope} change={setMemoryScope} creating />
          <div className="actions">
            <button className="primary" disabled={!memoryText.trim()} onClick={() => void act(remember)}>保存为待启用记忆</button>
          </div>
        </div>
      </details>
    </section>}
    {tab === 'imports' && <section className="organizer-imports" aria-label="导入对话与续聊">
      <div className="card">
        <h3>导入对话</h3>
        <p className="muted small">先保存一段对话，再选择是否带着本轮记忆继续提问。原文只在展开时显示。</p>
        <label>来源<input value={importSource} maxLength={160} placeholder="导入对话时必填"
          onChange={e => setImportSource(e.target.value)} /></label>
        <label>内容<textarea value={importText} maxLength={4000} onChange={e => setImportText(e.target.value)} /></label>
        <div className="actions">
          <button className="primary" disabled={!importText.trim() || !importSource.trim()}
            onClick={() => void act(importDialog)}>导入对话</button>
        </div>
      </div>
      <div className="card">
        <h3>选择对话继续聊</h3>
        <label>续聊问题<input value={prompt} onChange={e => setPrompt(e.target.value)} /></label>
        {!!board.imports.length && <label className="settings-checkbox">
          <input type="checkbox" checked={memory} onChange={e => setMemory(e.target.checked)} />续聊时允许使用记忆
        </label>}
        {board.imports.map(i => <details key={i.id}><summary>{i.source}</summary><p>{i.text}</p>
          <button disabled={!prompt.trim()} onClick={() => void act(() => continueWith(i.id))}>用这份对话续聊</button>
        </details>)}
        {!board.imports.length && <p className="muted small">还没有可续聊的对话。</p>}
      </div>
    </section>}
    {tab === 'refs' && <section className="organizer-refs" aria-label="参考文献">
      <div className="card">
        <h3>导入文献</h3>
        <p className="muted small">只接受来源库名称和不超过 512 KiB 的 CSL-JSON 文件。</p>
        <label>来源库名称<input value={referenceSource} onChange={e => setReferenceSource(e.target.value)} maxLength={160} /></label>
        <label className="upload-control">
          <Icon name="upload" size={16} />导入 CSL-JSON 文件
          <input type="file" accept=".json,application/json" disabled={!referenceSource.trim()} onChange={e => {
            const file = e.target.files?.[0];
            e.target.value = '';
            if (file) void act(async () => {
              if (file.size > 512 * 1024) throw new Error('文件超过 512 KiB');
              const form = new FormData();
              form.append('file', file);
              await request(base + '/references?source=' + encodeURIComponent(referenceSource), {method:'POST', body:form});
            });
          }}/>
        </label>
      </div>
      <div className="card">
        <h3>已导入文献</h3>
        {!board.references.length && <p className="muted small">还没有导入文献。</p>}
        {board.references.map(r => <details key={r.id}>
          <summary><span>{r.item.title}</span><small>来源库 {r.source}</small></summary>
          <pre>{r.original_json}</pre>
        </details>)}
      </div>
    </section>}
  </fieldset>;
}
