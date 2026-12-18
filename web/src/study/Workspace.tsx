import {currentStudy, StudyReceipt} from './StudyReceipt';
import { useCallback, useEffect, useRef, useState } from 'react';
import type { FormEvent } from 'react';
import { ApiError, message, post, projectUrl, request } from '../api/client';
import type { Material, ModelStatus, Project, Snapshot } from '../api/client';
import { ReviewRow } from '../evidence/ReviewHistory';
import { EvidencePane } from '../evidence/EvidencePane';
import { MaterialPane } from '../materials/MaterialPane';
import { Icon } from '../ui/Icon';
import { LearningPath } from '../learning/LearningPath';
import { Practice } from '../learning/Practice';
import { studyLink, type ChatOrigin, type ProjectView } from '../learning/navigation';
import { SectionTabs } from '../shell/SectionTabs';
import { sessionFor, rememberSelection } from './activitySession';
import { Organizer } from './Organizer';
import { ReadingDesk } from './ReadingDesk';
import { useRunProgress } from './useRunProgress';
import { runUrl, type RunPage } from './runProgress';
import { RunStatus } from './RunStatus';
import { QuestionHint } from './QuestionHint';
import { ActivityDesk } from './ActivityDesk';
import type { StudySelection } from './LearningPaths';

import { ArchivedDrafts } from './ArchivedDrafts';
import { questionDraft, loadDraft, matchesSubmission, prepareSubmission, reconcileDraft, saveDraft } from './draft';
import type { Draft } from './draft';
import { DeliveryMark, Feedback } from './Feedback';

type WorkspaceProps = { project: Project; modelStatus: ModelStatus; view: ProjectView; newPath?: boolean; origin?: ChatOrigin };

export function Workspace(props: WorkspaceProps) {
  const key = 'studyroute.selection.' + props.project.id;
  const [selection, setSelection] = useState<StudySelection | null>(() => {
    try {
      return JSON.parse(sessionStorage.getItem(key) || 'null');
    } catch {
      return null;
    }
  });
  function choose(value: StudySelection) {
    rememberSelection(props.project.id, value);
    setSelection(value);
  }
  return (
    <SelectedWorkspace
      key={[props.project.id, selection?.pathId, selection?.objectiveId, selection?.sessionId].join(
        '.',
      )}
      {...props}
      selection={selection}
      onStudy={choose}
    />
  );
}

export type BoundQuestion = {handoff?: {chat: string; message: string}; id: string; parent: string | null; issued: boolean; materials: Material[]};

export function SelectedWorkspace({
  project,
  modelStatus,
  view,
  newPath,
  origin,
  selection,
  onStudy,
  bound,
}: WorkspaceProps & { bound?: BoundQuestion; selection: StudySelection | null; onStudy: (s: StudySelection) => void }) {
  const legacyKey = selection ? [project.id, selection.pathId, selection.objectiveId].join('.') : project.id;
  const studySession = sessionFor(project.id, selection);
  const [draftKey, setDraftKey] = useState(legacyKey);
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [materials, setMaterials] = useState<Material[]>([]);
  const [draft, setDraft] = useState(() => loadDraft(draftKey));

  const [error, setError] = useState('');
  const [working, setWorking] = useState(false);
  const alive = useRef(true);
  const requestNumber = useRef(0);
  const openedScope = useRef('');
  const [originalRun, setOriginalRun] = useState<string | null>(null);
  const content = useRef<HTMLElement>(null);
  const onDelivered = useCallback(
    (id: string) =>
      setSnapshot(
        (previous) =>
          previous && {
            ...previous,
            turns: previous.turns.map((t) => (t.id === id ? { ...t, delivery: 'delivered' } : t)),
          },
      ),
    [],
  );
  const endpoint = projectUrl(project.id);
  const runKey = 'studyroute.study.run.' + draftKey;
  const [chosenRun, setChosenRun] = useState<string | null>(() => sessionStorage.getItem(runKey));
  const pendingTurn = snapshot?.turns.find(t => t.submission_id === draft.pending?.submission_id);
  const runId = pendingTurn?.id ?? chosenRun;
  const {page: runPage, events, error: progressError, reconnect} =
    useRunProgress(endpoint, 'study', view === 'study' ? runId : null);
  const busyRun = runPage?.state === 'running' || runPage?.state === 'queued';
  const unresolved = runPage?.reason === 'external_result_unknown';
  const nativeRun = runPage?.engine_version === 2;
  const canCancel = nativeRun ? runPage.allowed_actions?.includes('cancel') === true : busyRun;
  const locked = working || busyRun || unresolved;
  const needsNewRun = runPage?.state === 'canceled' || runPage?.reason === 'budget_exhausted' || runPage?.reason === 'material_changed';
  const canRetry = nativeRun ? runPage.allowed_actions?.includes('retry') === true :
    ((runPage?.state === 'failed' || runPage?.state === 'interrupted') && !needsNewRun);
  const updateDraft = useCallback(
    (change: (old: Draft) => Draft) => {
      setDraft((old) => {
        const next = change(old);
        saveDraft(draftKey, next);
        return next;
      });
    },
    [draftKey],
  );
  const refresh = useCallback(async () => {
    const number = ++requestNumber.current;
    const [data, docs] = await Promise.all([
      request<Snapshot>(
        endpoint + (selection ? '?objective_id=' + encodeURIComponent(selection.objectiveId) : ''),
      ),
      request<Material[]>(endpoint + '/materials'),
    ]);
    if (!alive.current || number !== requestNumber.current) return;
    const question = bound?.id ?? data.question?.question_id;
    const exact = selection && question && view === 'study'
      ? questionDraft(project.id, {...selection, sessionId: studySession}, question, legacyKey) : null;
    const key = exact?.key ?? legacyKey;
    const scoped = exact ? {...data, turns: data.turns.filter(t => t.question_id === question &&
      t.learning_path_id === selection?.pathId && t.session_id === studySession)} : data;
    const saved = exact?.draft ?? loadDraft(key);
    const scope = JSON.stringify([endpoint, view, selection?.pathId, data.objective.id, studySession, bound?.id]);
    if (openedScope.current !== scope) {
      let recovered: string | null = null;
      if (view === 'study') {
        const pending = saved.pending;
        const matches = pending && (pending.path_id ?? null) === (selection?.pathId ?? null) &&
          (!selection?.sessionId || pending.session_id === studySession) &&
          (!pending.objective_id || pending.objective_id === data.objective.id) &&
          (!bound || pending.question_id === bound.id);
        const target = matches ? pending.question_id ?? question : question;
        if (target) {
          const original = await currentStudy(endpoint, {objective_id: data.objective.id,
            question_id: target, path_id: selection?.pathId, session_id: matches ? pending.session_id : studySession,
            in_reply_to: matches ? pending.in_reply_to : bound ? bound.parent : data.in_reply_to,
            submission_id: matches ? pending.submission_id : null});
          recovered = original?.run_id ?? null;
        }
      }
      if (!alive.current || number !== requestNumber.current) return;
      openedScope.current = scope;
      setOriginalRun(recovered);
    }
    setSnapshot(data);
    setMaterials(docs);
    const next = reconcileDraft(saved, scoped);
    if (exact && next.pending && !next.pending.question_id) {
      next.pending = {...next.pending, question_id: question, objective_id: data.objective.id,
        path_id: selection?.pathId, session_id: studySession};
    }
    setDraftKey(key);
    saveDraft(key, next);
    setDraft(next);
    setChosenRun(sessionStorage.getItem('studyroute.study.run.' + key));
  }, [endpoint, project.id, legacyKey, selection, studySession, view, bound]);
  useEffect(() => {
    alive.current = true;
    refresh().catch((e) => {
      if (alive.current) setError(message(e));
    });
    return () => {
      alive.current = false;
    };
  }, [refresh, view]);
  const showFresh = useCallback(
    (nextView: ProjectView) => {
      if (view !== nextView) {
        window.location.hash = studyLink(project.id, nextView, origin);
        return;
      }
      setSnapshot(null);
      setError('');
      refresh().catch((e) => {
        if (alive.current) setError(message(e));
      });
    },
    [refresh, view, project.id, origin],
  );
  useEffect(() => {
    function updated(event: StorageEvent) {
      if (event.key === 'studyroute.revision.' + project.id) showFresh(view);
    }
    function visible() {
      if (document.visibilityState === 'visible') { showFresh(view); reconnect(); }
    }
    window.addEventListener('storage', updated);
    document.addEventListener('visibilitychange', visible);
    return () => {
      window.removeEventListener('storage', updated);
      document.removeEventListener('visibilitychange', visible);
    };
  }, [project.id, showFresh, view, reconnect]);
  const storedEditions = selection && view === 'study' ? draft.editions : undefined;
  const selected = bound ? bound.materials.map(m => m.id) : storedEditions ?
    materials.filter(m => storedEditions[m.id] === m.version).map(m => m.id) :
    draft.selected === null
      ? materials.map((m) => m.id)
      : draft.selected.filter((id) => materials.some((m) => m.id === id));
  const editionsFor = (ids: string[]) => Object.fromEntries(materials.filter(m => ids.includes(m.id)).map(m => [m.id, m.version]));
  const editions = bound ? Object.fromEntries(bound.materials.map(m => [m.id, m.version])) : storedEditions;
  const materialMismatch = !bound && storedEditions && selected.length !== Object.keys(storedEditions).length;
  const observedRevision = runPage && !runPage.has_more
    ? [runPage.run_id, runPage.last_seq, runPage.state].join('.')
    : '';
  useEffect(() => {
    if (observedRevision && view === 'study') {
      void refresh().catch(e => { if (alive.current) setError(message(e)); });
    }
  }, [observedRevision, refresh, view]);
  const completedRevision = runPage?.state === 'completed' ? observedRevision : '';
  useEffect(() => {
    if (completedRevision) localStorage.setItem('studyroute.revision.' + project.id, completedRevision);
  }, [completedRevision, project.id]);

  async function commandRun(action: 'cancel' | 'retry') {
    if (!runPage || working || runPage.has_more || (action === 'retry' ? !canRetry : !canCancel)) return;
    setWorking(true);
    setError('');
    const base = runUrl(endpoint, 'study', runPage.run_id);
    const query = action === 'retry' ? '?after=' + runPage.last_seq : '';
    try {
      await post(base + '/' + action + query, {});
    } catch (e) {
      if (alive.current) setError(message(e));
    } finally {
      if (alive.current) {
        setWorking(false);
        reconnect();
      }
    }
  }
  async function submit(e: FormEvent) {
    e.preventDefault();
    if (locked || materialMismatch || !draft.answer.trim() || (bound && (!issued || !sameQuestion))) return;
    const prepared = prepareSubmission(
      draft.answer,
      selected,
      pendingTurn?.id === runPage?.run_id && needsNewRun ? null : draft.pending,
      snapshot?.in_reply_to ?? null,
      editions,
    );
    if (prepared === draft.pending && pendingTurn?.id === runPage?.run_id &&
        (runPage?.state === 'failed' || runPage?.state === 'interrupted')) {
      if (canRetry) await commandRun('retry');
      return;
    }
    const pending =
      prepared === draft.pending
        ? prepared
        : {
            ...prepared,
            session_id: sessionFor(project.id, selection),
            ...(selection
              ? { path_id: selection.pathId, objective_id: selection.objectiveId }
              : {}),
            ...(snapshot?.question ? { question_id: snapshot.question.question_id } : {}),
          };
    const saved = { ...draft, pending, selected };
    saveDraft(draftKey, saved);
    setDraft(saved);
    setWorking(true);
    setError('');
    try {
      const page = await post<RunPage>(endpoint + '/runs/study', pending);
      if (!alive.current) return;
      sessionStorage.setItem(runKey, page.run_id);
      localStorage.setItem('studyroute.revision.' + project.id, page.run_id);
      setChosenRun(page.run_id);
      reconnect();
      await refresh();
    } catch (e) {
      if (alive.current) setError(message(e));
      if (e instanceof ApiError && e.status === 409) await refresh().catch(() => {});
    } finally {
      if (alive.current) setWorking(false);
    }
  }
  const card = snapshot?.question,
    parent = snapshot?.in_reply_to;
  const sameQuestion = !bound || (card?.question_id === bound.id && (parent ?? null) === bound.parent);
  const [issued, setIssued] = useState(bound?.issued || false);
  const [issueAttempt, setIssueAttempt] = useState(0);
  useEffect(() => {
    if (originalRun || !selection || !card || view !== 'study' || !sameQuestion || bound?.issued) return;
    const key = [
      'studyroute.study.issue',
      selection.pathId,
      studySession,
      card.question_id,
      parent || '',
    ].join('.');
    const id = sessionStorage.getItem(key) || crypto.randomUUID();
    sessionStorage.setItem(key, id);
    let live = true;
    async function ensureIssue() {
      const existing = await currentStudy(endpoint, {objective_id: card!.objective_id, question_id: card!.question_id,
        session_id: studySession, path_id: selection!.pathId, in_reply_to: parent});
      if (!live) return;
      if (existing) {
        setChosenRun(existing.run_id);
        setIssued(true);
        return;
      }
      await post(endpoint + '/questions', {
      ...(bound?.handoff && {handoff: bound.handoff}),
      path_id: selection!.pathId,
      session_id: studySession,
      objective_id: card!.objective_id,
      question_id: card!.question_id,
      request_id: id,
      in_reply_to: parent ?? null,
      });
    }
    ensureIssue().then(() => { if (live) setIssued(true); }).catch((e) => {
      if (live) setError(message(e));
    });
    return () => {
      live = false;
    };
  }, [view, selection, card, parent, endpoint, studySession, sameQuestion, bound, issueAttempt, originalRun]);
  const latest = snapshot?.turns.find((t) => t.id === snapshot.in_reply_to);
  const priorHint = bound && snapshot?.turns.findLast(t =>
    t.purpose === 'study' && t.state === 'completed' && t.learning_path_id === selection?.pathId
    && (t.help_kind === 'key_hint' || t.help_kind === 'uncertain')
    && t.citations.every(ref => bound.materials.some(m => m.id === ref.material_id && m.version === ref.version)));
  const completed = snapshot?.study_state === 'completed';
  const waitingReceipt =
    snapshot?.stage === 'transfer' && latest && latest.delivery !== 'delivered';
  const stale =
    draft.pending && (draft.pending.in_reply_to ?? null) !== (snapshot?.in_reply_to ?? null);
  const learningView = ['path','practice','records','study'].includes(view);
  const here = window.location.hash;
  const learningNav = [
    {label:'继续学习', href: view === 'study' ? here : studyLink(project.id, 'study', origin)},
    {label:'路径与复习', href: view === 'path' ? here : studyLink(project.id, 'path', origin)},
    {label:'练习题库', href: view === 'practice' ? here : studyLink(project.id, 'practice', origin)},
    {label:'学习记录', href: view === 'records' ? here : studyLink(project.id, 'records', origin)},
  ];
  if (originalRun && view === 'study') return <StudyReceipt endpoint={endpoint} id={originalRun}
    continueLabel="继续学习" onAgain={() => {
      setOriginalRun(null); setChosenRun(null);
      sessionStorage.removeItem(runKey);
      updateDraft(old => ({...old, pending: null, answer: ''}));
    }} />;
  return (
    <div className="guided-page">
      <header className="project-heading">
        <h1>{project.title}</h1>
        <div className="goal">
          <Icon name="target" />
          <p>
            <b>学习目标</b>
            {selection?.goal || project.goal}
          </p>
        </div>
      </header>
      {!bound && (learningView ? <SectionTabs label="引导学习分区" current={here} items={learningNav} /> : <nav className="tabs" aria-label="项目视图">
        <button
          className={view === 'study' ? 'active' : ''}
          aria-pressed={view === 'study'}
          onClick={() => showFresh('study')}
        >
          <Icon name="chat" />
          学习对话
        </button>
        <button
          className={view === 'records' ? 'active' : ''}
          aria-pressed={view === 'records'}
          onClick={() => showFresh('records')}
        >
          <Icon name="notes" />
          学习记录
        </button>
        <button aria-pressed={view === 'path'} onClick={() => showFresh('path')}>
          学习路径与复习
        </button>
        <button aria-pressed={view === 'practice'} onClick={() => showFresh('practice')}>
          练习题库
        </button>
        <button aria-pressed={view === 'library'} onClick={() => showFresh('library')}>
          阅读与笔记
        </button>
        <button aria-pressed={view === 'organizer'} onClick={() => showFresh('organizer')}>学习组织</button>
        <button aria-pressed={view === 'activities'} onClick={() => showFresh('activities')}>
          学习活动与作品
        </button>
      </nav>)}
      {error && (
        <div className="error" role="alert">
          {error}{' '}
          {!snapshot && (
            <button
              onClick={() => {
                setError('');
                refresh().catch((e) => setError(message(e)));
              }}
            >
              重新加载
            </button>
          )}
        </div>
      )}
      {!snapshot ? (
        !error && <p role="status">正在读取项目…</p>
      ) : (
        <>
          {view === 'path' ? (
            <LearningPath
              newPath={newPath}
              origin={origin}
              snapshot={snapshot}
              materials={materials}
              selected={selected}
              onStudy={(s, v) => {
                onStudy(s);
                window.location.hash = studyLink(project.id, v || 'study', origin);
              }}
            />
          ) : view === 'practice' ? (
            <Practice
              projectId={project.id}
              onStudy={onStudy}
              endpoint={endpoint}
              materials={materials}
              selection={selection}
            />
          ) : view === 'library' ? (
            <ReadingDesk
              projectId={project.id}
              materials={materials}
              snapshot={snapshot}
              selection={selection}
            />
          ) : view === 'organizer' ? (
            <Organizer key={project.id} projectId={project.id} readOnly={modelStatus.shared_demo}/>
          ) : view === 'activities' ? (
            <ActivityDesk
              projectId={project.id}
              snapshot={snapshot}
              materials={materials}
              selected={selected}
              explicitSelection={draft.selected !== null}
              selection={selection}
            />
          ) : view === 'records' ? (
            <EvidencePane snapshot={snapshot} />
          ) : (
            <div className={bound ? 'focused-study' : 'study-layout'}>
              <section ref={content} className="card conversation">
                <ArchivedDrafts
                  items={draft.archived}
                  protectedAttempt={snapshot.stage === 'transfer' && !completed}
                />
                {latest && (
                  <Feedback
                    key={latest.id}
                    projectId={project.id}
                    turn={latest}
                    container={content}
                    onDelivered={onDelivered}
                  />
                )}
                <div className="question">
                  <span className="section-label">
                    {snapshot.stage === 'transfer' ? '新情境' : '当前问题'}
                  </span>
                  <h2>
                    {snapshot.stage === 'transfer' && <DeliveryMark />}
                    {!sameQuestion ? '原题已推进，请回学习首页查看最新结果。' :
                      completed ? '已完成本次学习目标' : snapshot.prompt || project.goal}
                    {snapshot.stage === 'transfer' && <DeliveryMark />}
                  </h2>
                </div>
                <RunStatus page={runPage} events={events} error={progressError}/>
                {runPage && !busyRun && <button type="button" onClick={reconnect}>刷新运行记录</button>}
                {canCancel && <button type="button" disabled={working} onClick={()=>void commandRun('cancel')}>停止本轮</button>}
                {canRetry &&
                  <button type="button" disabled={working} onClick={()=>void commandRun('retry')}>恢复原回合</button>}
                {bound && !issued && sameQuestion && <button onClick={() => setIssueAttempt(n => n + 1)}>重新签领原题</button>}
                {bound && issued && sameQuestion && selection && (priorHint && snapshot.in_reply_to
                  ? <ol className="records"><ReviewRow key={priorHint.id + snapshot.in_reply_to}
                      turn={priorHint} projectId={project.id} anchor={snapshot.in_reply_to}
                      index={snapshot.turns.indexOf(priorHint)} /></ol>
                  : <QuestionHint project={project.id} question={bound.id} objective={selection.objectiveId}
                      path={selection.pathId} session={studySession} materials={bound.materials} />)}
                {bound && !sameQuestion ? null : completed ? (
                  <button className="quiet" onClick={() => showFresh('records')}>
                    回看学习记录
                    <Icon name="arrow" size={15} />
                  </button>
                ) : (
                  <form onSubmit={submit}>
                    <label htmlFor="explanation">我的解释</label>
                    <textarea
                      id="explanation"
                      rows={5}
                      maxLength={4096}
                      disabled={locked}
                      value={draft.answer}
                      placeholder="用自己的话写一写，你是怎样想的？"
                      onChange={(e) => {
                        const answer = e.target.value;
                        updateDraft((d) => ({
                          ...d,
                          answer,
                          ...(selection && !bound && !d.editions ? {editions: editionsFor(selected)} : {}),
                          question: answer
                            ? (d.question ?? {
                                id: snapshot.in_reply_to ?? null,
                                prompt: snapshot.prompt,
                              })
                            : null,
                        }));
                      }}
                    />
                    {materialMismatch && <p className="model-note">原选材料已换版或不可用。请重新勾选，或
                      <button type="button" onClick={() => updateDraft(d => ({...d, selected, editions: editionsFor(selected)}))}>
                        清除不可用的原选材
                      </button></p>}
                    {stale && (
                      <p className="model-note">
                        问题已经更新。请核对上方提问，再决定是否沿用草稿。
                        <button
                          type="button"
                          className="inline-button"
                          onClick={() => {
                            updateDraft((d) => ({ ...d, pending: null }));
                            setError('');
                          }}
                        >
                          已核对当前问题
                        </button>
                      </p>
                    )}
                    {waitingReceipt && (
                      <p className="muted small">
                        请先查看完整回复、所引原文和新情境要求，再提交解释。
                      </p>
                    )}
                    <div className="submit-row">
                      <small>
                        {working
                          ? '助教正在读取本轮材料…'
                          : draft.answer
                            ? '草稿保存在此浏览器'
                            : '可先写下还不确定的部分。'}
                      </small>
                      <button
                        className="primary"
                        disabled={
                          locked || (runPage?.engine_version === 2 && pendingTurn?.id === runPage.run_id && runPage.state === 'failed' && !canRetry && !needsNewRun) || materialMismatch || !draft.answer.trim() || Boolean(waitingReceipt || stale) || (!!bound && !issued)
                        }
                      >
                        <Icon name="send" size={16} />
                        {working
                          ? '等待回复…'
                          : needsNewRun
                            ? '作为新回合提交'
                            : matchesSubmission(draft.answer, selected, draft.pending, editions)
                            ? (pendingTurn?.id === runPage?.run_id && (runPage?.state === 'failed' || runPage?.state === 'interrupted') ? '恢复原回合提交' : '重试提交')
                            : '提交解释'}
                      </button>
                    </div>
                  </form>
                )}
                {!modelStatus.model_configured && (
                  <p className="model-note">
                    教学模型尚未配置。可以先导入材料、保存草稿；启用辅导请按 README 设置模型连接。
                  </p>
                )}
              </section>
              {!bound && <MaterialPane
                projectId={project.id}
                materials={materials}
                selected={selected}
                locked={locked}
                change={(ids) => updateDraft((d) => ({ ...d, selected: ids, ...(selection ? {editions: editionsFor(ids)} : {}) }))}
                uploaded={async (m) => {
                  const docs = await request<Material[]>(endpoint + '/materials');
                  if (!alive.current) return;
                  setMaterials(docs);
                  updateDraft((d) => ({
                    ...d,
                    selected: d.selected === null ? null : [...new Set([...d.selected, m.id])],
                  }));
                }}
              />}
            </div>
          )}
        </>
      )}
    </div>
  );
}
