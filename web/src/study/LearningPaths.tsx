import { browserStore } from '../browserSession.ts';
import { useCallback, useEffect, useRef, useState } from 'react';
import { editionUrl, message, post, request, unitViewUrl } from '../api/client';
import type { Citation, Material } from '../api/client';
import { rememberPaper, rememberSelection, useActivityView } from './activitySession';
import { DeliveryMark, Sources } from './Feedback';
import { useVisibleReceipt } from './useVisibleReceipt';

export type StudySelection = {
  pathId: string;
  objectiveId: string;
  sessionId?: string;
  goal: string;
};
type Kind = 'memory' | 'concept' | 'procedure' | 'design';
type Goal = {
  objective_id: string;
  kind: Kind;
  prerequisites: string[];
  required_visual_tasks: string[];
};
type Mod = { name: string; objectives: Goal[] };
type GoalProgress = {
  last_lesson_id: string | null;
  assessed_mastered: boolean;
  self_reported: boolean;
  deferred: boolean;
  score: number;
  evidence_ids: string[];
};
type Path = {
  revision:number;
  basis?: Record<string,{material_id:string;version:string;unit:number;passage_id:string;parser?:string}>;
  id: string;
  name: string;
  strategy: 'teach_first' | 'probe_first';
  timezone: string;
  desired_retention: number;
  modules: Mod[];
  progress: Record<string, GoalProgress>;
};
type Next = { objective_id: string; reason: string; question_id?: string; session_id?: string };
type Queue = { next: Next | null; reviews: { objective_id: string; due_local: string }[] };
type Lesson = {
  id: string;
  session_id: string;
  text: string;
  coverage: 'full' | 'partial' | 'missing';
  gap: string;
  sources: Citation[];
};
const kindNames: Record<Kind, string> = {
  memory: '记忆',
  concept: '概念',
  procedure: '程序',
  design: '设计',
};
const reasons: Record<string, string> = {
  answer_pending: '继续待答题',
  review: '到期复习',
  teach: '先听讲',
  probe: '先测',
  practice: '继续练习',
  assess: '解释并检验',
};

function LessonView({
  lesson,
  endpoint,
  projectId,
}: {
  lesson: Lesson;
  endpoint: string;
  projectId: string;
}) {
  const ref = useRef<HTMLElement>(null);
  const sent = useCallback(async () => {
    await post(endpoint + '/lessons/' + lesson.id + '/display', { delivery: 'delivered' });
  }, [endpoint, lesson.id]);
  const receipt = useVisibleReceipt(ref, true, sent);
  const [speaking, setSpeaking] = useState(false),
    [speechError, setSpeechError] = useState('');
  const utterance = useRef<SpeechSynthesisUtterance | null>(null);
  useEffect(
    () => () => {
      if (utterance.current) window.speechSynthesis?.cancel();
    },
    [],
  );
  function listen() {
    if (speaking) {
      window.speechSynthesis.cancel();
      utterance.current = null;
      setSpeaking(false);
      return;
    }
    const engine = window.speechSynthesis;
    const lang = /[\u3400-\u9fff]/.test(lesson.text) ? 'zh' : 'en';
    const voice = engine
      ?.getVoices()
      .find((v) => v.localService && v.lang.toLowerCase().startsWith(lang));
    if (!voice) {
      setSpeechError('本机浏览器没有可用的相应语言朗读声音。');
      return;
    }
    const line = new SpeechSynthesisUtterance(
      [lesson.text, lesson.gap, ...lesson.sources.map((s) => s.quote)].filter(Boolean).join('。'),
    );
    line.voice = voice;
    line.lang = voice.lang;
    utterance.current = line;
    line.onend = () => {
      setSpeaking(false);
      utterance.current = null;
      void sent().catch(() => setSpeechError('听讲回执未同步。'));
    };
    line.onerror = () => {
      setSpeaking(false);
      utterance.current = null;
    };
    setSpeechError('');
    setSpeaking(true);
    engine.speak(line);
  }
  return (
    <article ref={ref} className="card">
      <h3>目标讲解</h3>
      <button onClick={listen}>{speaking ? '停止朗读' : '本机朗读'}</button>
      {speechError && <p role="status">{speechError}</p>}
      <p>
        <DeliveryMark />
        {lesson.text}
        <DeliveryMark />
      </p>
      <p>材料覆盖{{ full: '完整', partial: '部分', missing: '不足' }[lesson.coverage]}</p>
      {lesson.gap && <p>尚待说明 {lesson.gap}</p>}
      <Sources projectId={projectId} sources={lesson.sources} />
      {receipt.error && <button onClick={receipt.retry}>重试展示回执</button>}
    </article>
  );
}

export function LearningPaths({
  newPath,
  projectId,
  endpoint,
  materials,
  selected,
  onStudy,
}: {
  projectId: string;
  endpoint: string;
  materials: Material[];
  selected: string[];
  newPath?: boolean;
  onStudy: (s: StudySelection, v?: 'study' | 'practice') => void;
}) {
  const address = window.location.hash;
  const view = useActivityView(address);
  const stillHere = (signal: AbortSignal) => !signal.aborted && window.location.hash === address;
  const [paths, setPaths] = useState<{ id: string; name: string }[]>([]);
  const [path, setPath] = useState<Path | null>(null);
  const [queue, setQueue] = useState<Queue | null>(null);
  const [goals, setGoals] = useState<{ id: string; goal: string }[]>([]);
  const [name, setName] = useState('');
  const [newGoal, setNewGoal] = useState('');
  const [chosen, setChosen] = useState('');
  const [kind, setKind] = useState<Kind>('concept');
  const [moduleName, setModuleName] = useState('学习模块');
  const [readCell, setReadCell] = useState(false);
  const [prerequisite, setPrerequisite] = useState('');
  const [modules, setModules] = useState<Mod[]>([]);
  const [strategy, setStrategy] = useState<Path['strategy']>('teach_first');
  const [lesson, setLesson] = useState<{ objective: string; data: Lesson } | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [editing, setEditing] = useState(!!newPath);
  const reload = useCallback(async () => {
    const [all, objectives] = await Promise.all([
      request<{ active_path_id: string | null; paths: { id: string; name: string }[] }>(
        endpoint + '/paths',
      ),
      request<{ id: string; goal: string }[]>(endpoint + '/objectives'),
    ]);
    setPaths(all.paths);
    setGoals(objectives);
    setChosen((x) => x || objectives[0]?.id || '');
    if (all.active_path_id) {
      const base = endpoint + '/paths/' + all.active_path_id;
      const [p, q] = await Promise.all([request<Path>(base), request<Queue>(base + '/queue')]);
      setPath(p);
      setQueue(q);
    }
  }, [endpoint]);
  useEffect(() => {
    void reload().catch((e) => setError(message(e)));
  }, [reload]);
  const run = async (fn: () => Promise<void>) => {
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
  };
  const title = (id: string) => goals.find((o) => o.id === id)?.goal || id;
  function edit(existing: Path | null) {
    setEditBase(existing);
    setPreview(null);
    setEditing(true);
    setName(existing?.name || '');
    setModules(existing?.modules || []);
    setStrategy(existing?.strategy || 'teach_first');
  }
  function add(id: string) {
    const goal: Goal = {
      objective_id: id,
      kind,
      prerequisites: prerequisite ? [prerequisite] : [],
      required_visual_tasks: readCell ? ['read_cell'] : [],
    };
    setModules((old) => {
      const remaining = old.map((m) => ({
        ...m,
        objectives: m.objectives.filter((g) => g.objective_id !== id),
      }));
      const target = remaining.find((m) => m.name === moduleName);
      if (target) target.objectives = [...target.objectives, goal];
      else remaining.push({ name: moduleName, objectives: [goal] });
      return remaining.filter((m) => m.objectives.length);
    });
  }
  function moveGoal(moduleIndex: number, index: number, direction: -1 | 1) {
    setModules(current => current.map((module, position) => {
      if (position !== moduleIndex) return module;
      const objectives = [...module.objectives];
      const next = index + direction;
      [objectives[index], objectives[next]] = [objectives[next], objectives[index]];
      return {...module, objectives};
    }));
  }
  const [editBase, setEditBase] = useState<Path | null>(null);
  const [preview,setPreview]=useState<{spec:{name:string;modules:Mod[]};revision:number;token:string}|null>(null);
  const [previewInput,setPreviewInput]=useState('');
  const draftSpec = {
    name,
    modules,
    strategy,
    timezone: editBase?.timezone ?? 'Asia/Shanghai',
    desired_retention: editBase?.desired_retention ?? 0.9,
  };
  const currentPreview = previewInput === JSON.stringify(draftSpec) ? preview : null;
  async function save() {
    if (editBase) {
      const url = endpoint + '/paths/' + editBase.id;
      if (!currentPreview) {
        setPreview(await post(url + '/preview?expected_revision=' + editBase.revision, draftSpec));
        setPreviewInput(JSON.stringify(draftSpec));
        return;
      }
      await post(url + '/apply', currentPreview);
    } else {
      const saved = await post<Path>(endpoint + '/paths', draftSpec);
      await post(endpoint + '/paths/' + saved.id + '/activate', {});
    }
    setLesson(null);
    setEditing(false);
    await reload();
  }
  function showLesson(id: string, data: Lesson, signal: AbortSignal) {
    if (!stillHere(signal)) return;
    if (path)
      rememberSelection(projectId, {
        pathId: path.id,
        objectiveId: id,
        goal: title(id),
        sessionId: data.session_id,
      });
    setLesson({ objective: id, data });
  }
  async function teach(id: string) {
    const signal = view.current;
    const data = await post<Lesson>(endpoint + '/lessons', {
      path_id: path?.id,
      objective_id: id,
      material_ids: selected,
    });
    if (!stillHere(signal)) return;
    await post(endpoint + '/lessons/' + data.id + '/display', { delivery: 'uncertain' });
    showLesson(id, data, signal);
  }
  function study(id: string) {
    if (path)
      onStudy({
        pathId: path.id,
        objectiveId: id,
        goal: title(id),
        sessionId: lesson?.objective === id ? lesson.data.session_id : undefined,
      });
  }
  async function nextItem(item: Next) {
    if (!path) return;
    const id = item.objective_id;
    if (item.reason === 'teach') return teach(id);
    const link = {
      pathId: path.id,
      objectiveId: id,
      goal: title(id),
      sessionId: item.session_id || (lesson?.objective === id ? lesson.data.session_id : undefined),
    };
    if (item.question_id || item.reason === 'review') {
      const signal = view.current;
      const papers = await request<
        { id: string; objective_id: string; questions: { question_id: string }[] }[]
      >(endpoint + '/quizzes');
      if (!stillHere(signal)) return;
      const paper = papers.find(
        (p) =>
          p.objective_id === id &&
          (!item.question_id || p.questions.some((q) => q.question_id === item.question_id)),
      );
      if (paper) {
        rememberPaper(projectId, paper.id, item.question_id);
        onStudy(link, 'practice');
        return;
      }
      if (item.reason === 'review') {
        browserStore.tab.removeItem('studyroute.quiz.open.' + endpoint);
        onStudy(link, 'practice');
        return;
      }
    }
    onStudy(link, 'study');
  }
  return (
    <section className="learning-paths">
      <h2>路径与复习</h2>
      {error && <p role="alert">{error}</p>}
      <fieldset className="path-tools" disabled={busy}>
        <label>
          当前路径
          <select
            value={path?.id || ''}
            onChange={(e) =>
              void run(async () => {
                await post(endpoint + '/paths/' + e.target.value + '/activate', {});
                setLesson(null);
                setEditing(false);
                await reload();
              })
            }
          >
            {!path && <option value="">请选择路径</option>}
            {paths.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
        </label>
        <button
          onClick={() => {
            edit(null);
          }}
        >
          新建路径
        </button>
        <button disabled={busy || !selected.length} onClick={()=>void run(async()=>{
          const course=await post<Path>(endpoint+'/courses',{name:'材料课程',material_ids:selected,strategy});
          await post(endpoint+'/paths/'+course.id+'/activate',{});
          await reload();
        })}>从所选材料生成课程</button>
        {path && (
          <button
            onClick={() => {
              edit(path);
            }}
          >
            调整路径
          </button>
        )}
      </fieldset>
      {editing && (
        <fieldset disabled={busy}>
          <legend>编辑路径</legend>
          <label>
            路径名称
            <input value={name} onChange={(e) => setName(e.target.value)} />
          </label>
          <label>
            学习顺序
            <select
              value={strategy}
              onChange={(e) => setStrategy(e.target.value as Path['strategy'])}
            >
              <option value="teach_first">先讲后练</option>
              <option value="probe_first">先测后学</option>
            </select>
          </label>
          {modules.map((m, moduleIndex) => (
            <div key={moduleIndex}>
              <b>{m.name}</b>
              {m.objectives.map((o, i) => (
                <p key={o.objective_id}>
                  {title(o.objective_id)} · {kindNames[o.kind]}{' '}
                  <button aria-label={'上移' + title(o.objective_id)} disabled={i === 0}
                    onClick={() => moveGoal(moduleIndex, i, -1)}>上移</button>
                  <button aria-label={'下移' + title(o.objective_id)} disabled={i === m.objectives.length - 1}
                    onClick={() => moveGoal(moduleIndex, i, 1)}>下移</button>
                  <button
                    onClick={() =>
                      setModules((old) =>
                        old
                          .map((x) => ({
                            ...x,
                            objectives: x.objectives.filter(
                              (g) => g.objective_id !== o.objective_id,
                            ),
                          }))
                          .filter((x) => x.objectives.length),
                      )
                    }
                  >
                    移出路径
                  </button>
                </p>
              ))}
            </div>
          ))}
          <label>
            模块名称
            <input value={moduleName} onChange={(e) => setModuleName(e.target.value)} />
          </label>
          <label>
            知识点
            <select value={chosen} onChange={(e) => setChosen(e.target.value)}>
              {goals.map((o) => (
                <option key={o.id} value={o.id}>
                  {o.goal}
                </option>
              ))}
            </select>
          </label>
          <label>
            新增知识点
            <input value={newGoal} onChange={(e) => setNewGoal(e.target.value)} />
          </label>
          <button
            disabled={!newGoal.trim()}
            onClick={() =>
              void run(async () => {
                const o = await post<{ id: string; goal: string }>(endpoint + '/objectives', {
                  goal: newGoal,
                });
                await reload();
                setChosen(o.id);
                setNewGoal('');
              })
            }
          >
            创建知识点
          </button>
          <label>
            知识类型
            <select value={kind} onChange={(e) => setKind(e.target.value as Kind)}>
              {Object.entries(kindNames).map(([k, v]) => (
                <option key={k} value={k}>
                  {v}
                </option>
              ))}
            </select>
          </label>
          <label>
            先修知识点
            <select value={prerequisite} onChange={(e) => setPrerequisite(e.target.value)}>
              <option value="">无</option>
              {modules
                .flatMap((m) => m.objectives)
                .filter((g) => g.objective_id !== chosen)
                .map((g) => (
                  <option key={g.objective_id} value={g.objective_id}>
                    {title(g.objective_id)}
                  </option>
                ))}
            </select>
          </label>
          <label>
            <input
              type="checkbox"
              checked={readCell}
              onChange={(e) => setReadCell(e.target.checked)}
            />
            要求独立定位表格单元格
          </label>
          <button disabled={!chosen || !moduleName.trim()} onClick={() => add(chosen)}>
            加入模块末尾
          </button>
          <button disabled={!name.trim() || !modules.length} onClick={() => void run(save)}>
            {editBase ? (currentPreview ? '核对并提交改纲' : '预览改纲') : '保存路径'}
          </button>
          {currentPreview && (
            <section aria-label="改纲预览">
              <h3>第 {currentPreview.revision} 版改纲预览 · {currentPreview.spec.name}</h3>
              <p>{strategy === 'probe_first' ? '先测后学' : '先讲后练'}</p>
              {currentPreview.spec.modules.map((module, moduleIndex) => (
                <div key={moduleIndex}>
                  <h4>{module.name}</h4>
                  <ol>{module.objectives.map(goal => (
                    <li key={goal.objective_id}>
                      {title(goal.objective_id)} · {kindNames[goal.kind]}
                      {goal.prerequisites.length > 0 && ' · 先修：' + goal.prerequisites.map(title).join('、')}
                      {goal.required_visual_tasks.includes('read_cell') && ' · 要求独立定位表格单元格'}
                    </li>
                  ))}</ol>
                </div>
              ))}
            </section>
          )}
          <button onClick={() => setEditing(false)}>取消编辑</button>
        </fieldset>
      )}
      {path && (
        <>
          <h3>{path.name}</h3>
          {queue?.next && (
            <p>
              下一项{' '}
              <button disabled={busy} onClick={() => void run(() => nextItem(queue.next!))}>
                {reasons[queue.next.reason]} · {title(queue.next.objective_id)}
              </button>
            </p>
          )}
          {path.modules.map((m, moduleIndex) => (
            <section key={moduleIndex} className="card path-module">
              <h3>{m.name}</h3>
              {m.objectives.map((g) => {
                const id = g.objective_id,
                  p = path.progress[id],
                  due = queue?.reviews.find((r) => r.objective_id === id);
                return (
                  <div className="path-objective" key={id}>
                    <div className="path-info">
                      <h4>{title(id)}</h4>
                      {path.basis?.[id] && <a href={unitViewUrl(editionUrl(projectId,path.basis[id]),path.basis[id].unit,path.basis[id].parser,path.basis[id].passage_id)} target="_blank" rel="noreferrer">查看课程依据</a>}
                      {g.prerequisites.length > 0 && <p>先修：{g.prerequisites.map(title).join('、')}</p>}
                      <p>
                        {kindNames[g.kind]} ·{' '}
                        {p.assessed_mastered
                          ? '已通过'
                          : p.self_reported
                            ? '学习者自报掌握'
                            : p.deferred
                              ? '已暂缓'
                              : '学习中'}{' '}
                        · {p.evidence_ids.length} 条判定依据
                      </p>
                      {due && <p>复习时间 {due.due_local}</p>}
                      <div className="path-actions">
                        <button disabled={busy} onClick={() => void run(() => teach(id))}>
                          看讲解
                        </button>
                        {p.last_lesson_id && (
                          <button
                            disabled={busy}
                            onClick={() =>
                              void run(async () => {
                                const signal = view.current;
                                const data = await post<Lesson>(
                                  endpoint + '/lessons/' + p.last_lesson_id + '/reopen',
                                  {},
                                );
                                showLesson(id, data, signal);
                              })
                            }
                          >
                            重开上次讲解
                          </button>
                        )}
                        <button className="quiet" onClick={() => study(id)}>进入作答</button>
                        <details className="path-preferences">
                          <summary>更多</summary>
                          <div>
                            {(['self_reported', 'deferred', 'continue'] as const).map((state, i) => (
                              <button
                                key={state}
                                disabled={busy}
                                onClick={() =>
                                  void run(async () => {
                                    await post(
                                      endpoint + '/paths/' + path.id + '/objectives/' + id + '/preference',
                                      { state },
                                    );
                                    await reload();
                                  })
                                }
                              >
                                {['自报掌握', '暂缓', '继续'][i]}
                              </button>
                            ))}
                          </div>
                        </details>
                      </div>
                    </div>
                  </div>
                );
              })}
            </section>
          ))}
        </>
      )}
      {lesson && (
        <LessonView
          key={lesson.data.id}
          lesson={lesson.data}
          endpoint={endpoint}
          projectId={projectId}
        />
      )}
      {path && (
        <p>
          讲解选材{' '}
          {materials
            .filter((m) => selected.includes(m.id))
            .map((m) => m.name)
            .join('、') || '未选择'}
        </p>
      )}
    </section>
  );
}
