import { useCallback, useEffect, useRef, useState } from 'react';
import { editionUrl, message, post, projectUrl, request, unitViewUrl } from '../api/client';
import type { Material, Snapshot } from '../api/client';
import type { components } from '../api/generated';
import type { StudySelection } from './LearningPaths';
import { DeliveryMark } from './Feedback';
import { useVisibleReceipt } from './useVisibleReceipt';
import { projectLink, projectRoute, sectionLink } from '../learning/navigation';
import { SectionTabs } from '../shell/SectionTabs';
import { NotebookPane, type Page, type Pointer } from './NotebookPane';
import { chapterQuiz, repeatablePost, sessionFor, useActivityView } from './activitySession';
import { rememberActivity } from './activitySelection';
import './reading-notebook.css';

type Unit = components['schemas']['MaterialUnit'];
type Margin = { id: string; text: string; source: Pointer };
const blank = (): Page => ({ title: '', blocks: [{ text: '' }] });
function original(project: string, p: Pointer) {
  return unitViewUrl(editionUrl(project, p), p.unit, p.parser, p.passage_id);
}
function jsonPut<T>(url: string, body: unknown, signal?: AbortSignal) {
  return request<T>(url, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal,
  });
}

function ShownPassage({
  endpoint,
  id,
  text,
  delivered = false,
  onDelivered,
}: {
  endpoint: string;
  id: string | null;
  text: string;
  delivered?: boolean;
  onDelivered?: () => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const deliveredRef = useRef(onDelivered);
  deliveredRef.current = onDelivered;
  const receipt = useCallback(async () => {
    if (id) {
      await post(endpoint + '/lessons/' + id + '/display', { delivery: 'delivered' });
      deliveredRef.current?.();
    }
  }, [endpoint, id]);
  const status = useVisibleReceipt(ref, !!id && !delivered, receipt);
  return (
    <div ref={ref}>
      <p className="verbatim">
        <DeliveryMark />
        {text}
        <DeliveryMark />
      </p>
      {status.error && <button onClick={status.retry}>重试展示回执</button>}
    </div>
  );
}
export function ReadingDesk({
  projectId,
  materials,
  snapshot,
  selection,
  readOnly = false,
  tab,
}: {
  projectId: string;
  materials: Material[];
  snapshot: Snapshot;
  selection: StudySelection | null;
  readOnly?: boolean;
  tab?: string | null;
}) {
  const endpoint = projectUrl(projectId),
    objective = snapshot.objective.id,
    session = sessionFor(projectId, selection);
  const view = useActivityView();
  const [place, setPlace] = useState<Pointer | null>(null),
    [page, setPage] = useState<Unit | null>(null),
    [shown, setShown] = useState<{ id: string | null; block: Unit['blocks'][number] } | null>(null);
  const [notes, setNotes] = useState<Page[]>([]),
    [selectedNote, setSelectedNote] = useState<Page>(blank),
    [editedNote, setNote] = useState<Page>();
  const note = editedNote ?? selectedNote;
  const [extensions,setExtensions]=useState<{id:string;path:string}[]>([]);
  const [relocation,setRelocation]=useState('');
  const [question, setQuestion] = useState('');
  const [annotations, setAnnotations] = useState<Margin[]>([]),
    [margin, setMargin] = useState(''),
    [instruction, setInstruction] = useState('');
  const [error, setError] = useState(''),
    [busy, setBusy] = useState(false);
  const [deferredPlace, setDeferredPlace] = useState<{ pointer: Pointer; persist: boolean } | null>(null);
  const [pendingSource, setPendingSource] = useState<Pointer | null>(null);
  const tabRef = useRef(tab);
  tabRef.current = tab;
  const pendingSourceRef = useRef<Pointer | null>(null);
  pendingSourceRef.current = pendingSource;
  const openTicket = useRef(0);
  const interaction = useRef(0);
  const loaded = useRef(false);
  const noteWrites = useRef(0);
  const annotationWrites = useRef(0);
  const deliveredShown = useRef(new Set<string>());
  async function act(fn: () => Promise<unknown>) {
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      await fn();
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  }
  const open = useCallback(
    async (p: Pointer, persist = true) => {
      const signal = view.current;
      const ticket = ++openTicket.current;
      let selected = p;
      let needsSave = persist && !readOnly;
      const current = () => !signal.aborted && ticket === openTicket.current && tabRef.current !== 'notebook';
      const interrupted = () => !signal.aborted && ticket === openTicket.current && tabRef.current === 'notebook';
      // A PUT may already be stored server-side while its response is still in
      // flight. Remember the pointer so returning to this tab can load exactly
      // that selection again; a newer open or a pending notebook source wins.
      const keepForReturn = () => {
        if (interrupted() && !pendingSourceRef.current) setDeferredPlace({pointer: selected, persist: needsSave});
      };
      try {
        const edition = editionUrl(projectId, p);
        const params = new URLSearchParams();
        if (p.parser) params.set('parser', p.parser);
        if (p.passage_id) params.set('passage_id', p.passage_id);
        const suffix = params.size ? '?' + params.toString() : '';
        const result = await request<Unit>(edition + '/units/' + p.unit + suffix, {signal});
        if (!current()) { keepForReturn(); return false; }
        const block = p.passage_id ? result.blocks.find((b) => b.id === p.passage_id) : result.blocks[0];
        if (p.passage_id && !block) throw new Error('原选段已失效。');
        selected = block ? { ...p, passage_id: block.id } : p;
        const display = block && !readOnly
          ? await request<{ id: string | null }>(endpoint + '/reading/display', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                source: selected,
                session_id: session,
                objective_id: objective,
                open_id: crypto.randomUUID(),
              }),
              signal,
            })
          : null;
        if (!current()) { keepForReturn(); return false; }
        // Displaying an existing position still needs a fresh display receipt.
        // Only a user action can move the persisted position.
        if (needsSave) {
          await jsonPut(endpoint + '/reading', selected, signal);
          needsSave = false;
        }
        if (!current()) { keepForReturn(); return false; }
        setPlace(selected);
        setPage(result);
        setShown(block ? { block, id: display?.id || null } : null);
        return true;
      } catch (err) {
        if (signal.aborted || ticket !== openTicket.current) return false;
        if (interrupted()) { keepForReturn(); return false; }
        throw err;
      }
    },
    [endpoint, objective, projectId, readOnly, session, view],
  );
  useEffect(() => {
    let live = true;
    // This GET started before any selection can run. A user choice made while
    // it is in flight advances interaction/openTicket and owns the page; the
    // late auto-restore must not start a newer open() and write its old place.
    const launchedInteraction = interaction.current;
    let recoveryTicket = openTicket.current;
    const stillOwnsRecovery = () =>
      live && interaction.current === launchedInteraction && openTicket.current === recoveryTicket;
    // Refresh the notebook independently of the reading position. A late
    // list from before a successful save must never downgrade that revision.
    const writes = noteWrites.current;
    const annotationVersion = annotationWrites.current;
    void request<Page[]>(endpoint + '/notes').then(rows => {
      if (live && writes === noteWrites.current) setNotes(rows);
    }).catch(e => { if (live) setError(message(e)); });
    void Promise.all([
      request<Margin[]>(endpoint + '/annotations'),
      request<{id:string;path:string}[]>(endpoint+'/reading/extensions'),
    ]).then(([a, available]) => {
      if (!live) return;
      setExtensions(available);
      if (annotationVersion === annotationWrites.current) setAnnotations(a);
    }).catch(e => { if (live) setError(message(e)); });
    void request<Pointer | null>(endpoint + '/reading').then(async p => {
      if (!stillOwnsRecovery() || loaded.current) return;
      loaded.current = true;
      if (!p) return;
      if (tabRef.current === 'notebook') setDeferredPlace({pointer: p, persist: false});
      else {
        // open() claims a new ticket before its first await. Its own failure
        // belongs to this recovery until another open supersedes it.
        const opening = open(p, false);
        recoveryTicket = openTicket.current;
        await opening;
      }
    }).catch(e => {
      if (!stillOwnsRecovery()) return;
      setPlace(null);
      setPage(null);
      setShown(null);
      setDeferredPlace(null);
      setError(message(e));
    });
    return () => {
      live = false;
    };
  }, [endpoint, open, snapshot]);
  const latest = notes.find((n) => n.id === note.id);
  const canEditNote = !readOnly && !(note.id && latest && latest.revision !== note.revision);
  // Compare against the version the student opened, even if a later list
  // refresh makes this editor read-only.
  const dirty = !!editedNote && JSON.stringify(editedNote) !== JSON.stringify(selectedNote);
  function selectNote(page: Page) {
    setSelectedNote(page);
    setNote(undefined);
  }
  function canSwitchNote() {
    return !dirty || window.confirm('当前笔记有未保存的修改，确定放弃修改并切换吗？');
  }
  useEffect(() => {
    if (!dirty || readOnly) return;
    let accepted = window.location.href;
    function allow(url: string) {
      if (url === accepted) return true;
      const next = projectRoute(new URL(url).hash);
      const stays = next?.id === projectId && next.view === 'library';
      if (!stays && !window.confirm('笔记有未保存的修改，确定放弃修改并离开吗？')) return false;
      accepted = url;
      return true;
    }
    // Cancel the navigation itself when possible, keeping Back/Forward intact.
    const navigation = 'navigation' in window && window.navigation instanceof EventTarget
      ? window.navigation : null;
    function navigate(event: Event) {
      const {destination} = event as Event & {destination:{sameDocument:boolean; url:string}};
      if (event.cancelable && destination.sameDocument && !allow(destination.url)) event.preventDefault();
    }
    navigation?.addEventListener('navigate', navigate);
    return () => {
      navigation?.removeEventListener('navigate', navigate);
    };
  }, [dirty, projectId, readOnly]);

  function savePage(saved: Page, excerpt = false) {
    noteWrites.current++;
    if (excerpt && dirty) setRelocation('摘录已另存为新笔记。原稿仍保留在笔记本中。');
    else selectNote(saved);
    setNotes((old) => [saved, ...old.filter((n) => n.id !== saved.id)]);
  }
  useEffect(() => {
    if (tab === 'notebook' || !deferredPlace || pendingSource) return;
    let live = true;
    void open(deferredPlace.pointer, deferredPlace.persist).then(opened => {
      if (live && opened) { setDeferredPlace(null); setPendingSource(null); }
    }).catch(e => {
      if (live && !view.current.aborted) setError(message(e));
    });
    return () => { live = false; };
  }, [deferredPlace, pendingSource, open, tab, view]);
  useEffect(() => {
    if (tab === 'notebook' || !pendingSource) return;
    let live = true;
    void open(pendingSource).then(opened => {
      if (live && opened) { setPendingSource(null); setDeferredPlace(null); }
    }).catch(e => {
      if (live && !view.current.aborted) setError(message(e));
    });
    return () => { live = false; };
  }, [pendingSource, open, tab, view]);
  const here = window.location.hash;
  const actionView = useActivityView(here);
  function submitPassageTask(receipt: string, submit: (signal: AbortSignal) => Promise<void>) {
    return act(async () => {
      const signal = actionView.current;
      setRelocation('');
      await submit(signal);
      // A student can cancel leaving the draft after the server accepted the task.
      if (!signal.aborted && window.location.hash === here) setRelocation(receipt);
    });
  }
  const notebook = tab === 'notebook';
  const readingHref = sectionLink(here, '');
  const notebookHref = sectionLink(here, 'notebook');
  function choose(pointer: Pointer) {
    interaction.current += 1;
    setDeferredPlace(null);
    setPendingSource(null);
    return act(() => open(pointer));
  }
  const openSource = (source: Pointer) => {
    interaction.current += 1;
    const target = sectionLink(window.location.hash, '');
    setDeferredPlace(null);
    setPendingSource(source);
    window.location.hash = target;
  };
  const notebookActions = <>
    {!readOnly && note.id && <button onClick={()=>void act(async()=>{
      const p=await post<{id:string}>(endpoint+'/courses',{name:note.title,note_id:note.id,note_revision:note.revision});
      await post(endpoint+'/paths/'+p.id+'/activate',{});
      setRelocation('笔记课程已加入学习路径');
    })}>从此版笔记生成课程</button>}
    <label>
      笔记页
      <select value={note.id || ''}
        onChange={(e) => {
          const id = e.target.value;
          if (id === (note.id || '') || !canSwitchNote()) return;
          selectNote(notes.find(n => n.id === id) || blank());
        }}>
        <option value="">{readOnly ? '选择笔记页' : '新建笔记页'}</option>
        {notes.map((n) => <option key={n.id} value={n.id}>{n.title}</option>)}
      </select>
    </label>
    {note.id && latest?.revision && (
      <label>
        修订版本
        <select value={note.revision} onChange={(e) => {
          const rev = e.target.value;
          if (rev === String(note.revision) || !canSwitchNote()) return;
          void act(async () => selectNote(await request<Page>(endpoint + '/notes/' + note.id + '?revision=' + rev)));
        }}>
          {Array.from({ length: latest.revision }, (_, i) => (
            <option key={i} value={i + 1}>{i + 1}</option>
          ))}
        </select>
      </label>
    )}
    {canEditNote && note.blocks.map((_, i) => (
      <div className="notebook-block-actions" key={i}>
        <span className="notebook-block-label">第 {i + 1} 块</span>
        {place && (
          <button onClick={() => setNote({...note, blocks:note.blocks.map((x, j) => i === j ? {...x, source:place} : x)})}>
            关联当前选段
          </button>
        )}
        <button onClick={() => setNote({...note, blocks:note.blocks.filter((_, j) => j !== i)})}>移除这块</button>
        {note.id && instruction.trim() && (
          <button disabled={dirty}
            onClick={() => void act(async () => savePage(await post<Page>(endpoint + '/notes/' + note.id + '/rewrite', {
              revision: note.revision, block: i, instruction,
            })))}>
            辅助改写这一块
          </button>
        )}
      </div>
    ))}
    {canEditNote && <>
      <button onClick={() => setNote({...note, blocks:[...note.blocks, {text:''}]})}>添加笔记块</button>
      <button className="primary" disabled={!note.title.trim()}
        onClick={() => void act(async () => savePage(note.id
          ? await jsonPut<Page>(endpoint + '/notes/' + note.id, note)
          : await post<Page>(endpoint + '/notes', note)))}>
        保存笔记
      </button>
      {note.id && <label>已保存笔记的改写要求
        <input value={instruction} onChange={(e) => setInstruction(e.target.value)} />
      </label>}
    </>}
  </>;
  return (
    <section className="reading-desk">
      <h1>阅读与笔记</h1>
      <SectionTabs label="阅读与笔记分区" current={notebook ? notebookHref : readingHref} items={[
        {label:'阅读材料', href:readingHref},
        {label:'笔记本', href:notebookHref},
      ]} />
      {error && <p role="alert">{error}</p>}
      {!notebook && (
      <fieldset className="reading-layout" disabled={busy} aria-label="原文与批注">
        <section className="reading-paper">
          <div className="reading-picker" role="group" aria-label="阅读位置">
            <label>
              阅读材料
              <select
                value={place ? place.material_id + '.' + place.version : ''}
                onChange={(e) => {
                  const m = materials.find((x) => x.id + '.' + x.version === e.target.value);
                  if (m) void choose({ material_id: m.id, version: m.version, unit: 1 });
                }}
              >
                <option value="">选择材料</option>
                {materials.map((m) => (
                  <option key={m.id} value={m.id + '.' + m.version}>
                    {m.name}
                  </option>
                ))}
                {place &&
                  !materials.some((m) => m.id === place.material_id && m.version === place.version) && (
                    <option value={place.material_id + '.' + place.version}>已保存的历史版本</option>
                  )}
              </select>
            </label>
            {place && <>
              <label>
                页 / 单元
                <input
                  aria-label="页或结构单元"
                  type="number"
                  key={place.material_id + place.unit}
                  defaultValue={place.unit}
                  min={1}
                  onBlur={(e) => {
                    const unit = Number(e.target.value);
                    if (unit >= 1 && unit !== place.unit)
                      void choose({ ...place, unit, passage_id: undefined });
                  }}
                />
              </label>
              <label>
                选段
                <select
                  value={place.passage_id || ''}
                  onChange={(e) => void choose({ ...place, passage_id: e.target.value })}
                >
                  {page?.blocks.map((b, i) => (
                    <option key={b.id} value={b.id}>
                      {b.locator?.label || '第 ' + (i + 1) + ' 段'}
                    </option>
                  ))}
                </select>
              </label>
            </>}
          </div>
          {place && shown && (
            <ShownPassage
              key={shown.id || shown.block.id}
              endpoint={endpoint}
              id={shown.id}
              text={shown.block.text}
              delivered={!!shown.id && deliveredShown.current.has(shown.id)}
              onDelivered={() => { if (shown.id) deliveredShown.current.add(shown.id); }}
            />
          )}
          {place && <div className="reading-actions">
            <a href={original(projectId, place)} target="_blank" rel="noreferrer">
              打开此版原文
            </a>
            <a href={editionUrl(projectId,place)+'/annotations.md'} download>导出 Markdown 批注</a>
            {materials.find(m=>m.id===place.material_id)?.format==='pdf' && <a href={editionUrl(projectId,place)+'/annotations.pdf'} download>导出 PDF 批注</a>}
            {!readOnly && shown && extensions.some(e=>e.id==='note') && <button onClick={()=>void act(async()=>{
              savePage(await post<Page>(endpoint+'/reading/extensions/note',{source:place,text:shown.block.text.slice(0,80)}), true);
            })}>摘录选段到笔记</button>}
            {!readOnly && extensions.some(e=>e.id==='quiz') && shown?.block.evidence_use === 'eligible' && (
              <button
                onClick={() =>
                  void submitPassageTask('选段练习已创建，可在练习题库查看。', signal =>
                    chapterQuiz(
                      signal,
                      projectId,
                      endpoint + '/reading/quizzes',
                      objective,
                      [place.material_id],
                      place,
                    ),
                  )
                }
              >
                按选段练习
              </button>
            )}
          </div>}
        </section>
        {((!readOnly && place) || relocation || annotations.length > 0) && <aside className="reading-notes" aria-label="批注与选段提问">
          {!readOnly && place && <>
            {place.passage_id && (
              <>
                <label>
                  就此选段提问
                  <input value={question} onChange={(e) => setQuestion(e.target.value)} />
                </label>
                <button className="primary"
                  disabled={!question.trim()}
                  onClick={() => void submitPassageTask('选段问答已创建，可在学习活动与作品查看。', async signal => {
                    const job = await repeatablePost<{ run_id: string }>(endpoint + '/runs/activity', {
                      activity: 'chat',
                      prompt: question,
                      objective_id: objective,
                      session_id: session,
                      material_ids: [place.material_id],
                      editions: { [place.material_id]: place.version },
                      source: place,
                    });
                    if (window.location.hash === here && rememberActivity(projectId, { id: job.run_id }, signal))
                      window.location.hash = projectLink(projectId, 'activities');
                  })}
                >
                  创建选段问答
                </button>
              </>
          )}
            <label>
              批注
              <textarea value={margin} onChange={(e) => setMargin(e.target.value)} />
            </label>
            <button
              disabled={!margin.trim()}
              onClick={() =>
                void act(async () => {
                  const a = await post<Margin>(endpoint + '/annotations', {
                    source: place,
                    text: margin,
                  });
                  annotationWrites.current++;
                  setAnnotations(old => [...old, a]);
                  setMargin('');
                })
              }
            >
              保存批注
            </button>
          </>}
          {relocation && <p role="status">{relocation}</p>}
          {annotations.map((a) => (
            <p key={a.id}>
              <button onClick={() => void choose(a.source)}>回到批注位置</button> {a.text}
              {!readOnly && <button onClick={()=>void act(async()=>{
                const result=await post<{source:Pointer;status:'located'|'ambiguous'|'missing'}>(endpoint+'/annotations/'+a.id+'/relocate',{});
                annotationWrites.current++;
                setAnnotations(old => old.map(item=>item.id===a.id?{...item,source:result.source}:item));
                setRelocation({located:'已定位到当前版',ambiguous:'多处匹配，保留原版',missing:'未找到引句，保留原版'}[result.status]);
              })}>核对新版位置</button>}
            </p>
          ))}
        </aside>}
      </fieldset>
      )}
      {notebook && <NotebookPane page={note} busy={busy} readOnly={!canEditNote} onChange={setNote} onOpen={openSource}>
        {notebookActions}
      </NotebookPane>}
    </section>
  );
}
