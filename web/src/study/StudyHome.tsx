import {currentStudy, StudyReceipt} from './StudyReceipt';
import { useEffect, useState } from 'react';
import { ApiError, message, projectUrl, request } from '../api/client';
import type { Material, ModelStatus, Project, Snapshot } from '../api/client';
import type { components } from '../api/generated';
import { studyLink, type ChatOrigin } from '../learning/navigation';
import { SectionTabs } from '../shell/SectionTabs';
import { MarkdownBody } from '../ui/MarkdownBody';
import { AnswerCard } from './QuizPractice';
import { guidedDraftKey, questionDraft, loadDraft, saveDraft, emptyDraft } from './draft';
import { SelectedWorkspace, type BoundQuestion } from './Workspace';
import type { StudySelection } from './LearningPaths';

type Paper = components['schemas']['QuizSet'];
type Card = Paper['questions'][number];
type Next = {parent_id: string | null; objective_id: string; goal: string; reason: string; card: Card | null; paper_id: string | null; session_id: string | null};
type Home = {paths: {id: string; name: string}[]; path_id: string | null; next: Next | null;
  last: {id: string; prompt: string; answer: string; status: string | null; score: string | null;
    options?: Record<string, string>; feedback: string | null; feedback_protected: boolean} | null};
type Activity = {selection: StudySelection; bound: BoundQuestion; card: Card; paper: Paper | null};

const reasons: Record<string, string> = {new_round: '开始新一轮', answer_pending: '续做待答原题', review: '复习当前知识点',
  teach: '查看讲解并练习', practice: '继续练习', assess: '解释并检验', probe: '尝试原题'};
const results: Record<string, string> = {independent: '独立', assisted: '受助', unconfirmed: '待确认',
  correct: '答对', incorrect: '答错'};

function homeDraft(project: string, home: Home | null) {
  const next = home?.next;
  if (!home?.path_id || !next?.card) return;
  const selection = {pathId: home.path_id, objectiveId: next.objective_id,
    sessionId: next.session_id ?? 'unissued:' + (next.parent_id ?? '')};
  const question = next.card.question_id;
  const legacy = next.paper_id ? ['quiz', home.path_id, next.paper_id, question].join('.') :
    [project, home.path_id, next.objective_id].join('.');
  return questionDraft(project, selection, question, legacy);
}

function savedStudyEditions(projectId: string, home: Home | null): Record<string, string> {
  const next = home?.next;
  const draft = homeDraft(projectId, home)?.draft;
  if (!draft || !next?.card) return {};
  if (draft.editions) return draft.editions;
  const {pending} = draft;
  if (!pending || pending.path_id !== home?.path_id || pending.objective_id !== next.objective_id ||
      pending.session_id !== next.session_id || pending.question_id !== next.card.question_id ||
      (pending.in_reply_to ?? null) !== next.parent_id) return {};
  const editions = pending.editions;
  if (!editions || Object.keys(editions).length !== pending.material_ids.length ||
      !pending.material_ids.every(id => typeof editions[id] === 'string')) return {};
  return editions;
}

export function StudyHome({project, modelStatus, origin, path, handoff}: {project: Project; modelStatus: ModelStatus; origin?: ChatOrigin; handoff?: boolean; path: string | null}) {
  const base = projectUrl(project.id);
  const [home, setHome] = useState<Home | null>(null);
  const [materials, setMaterials] = useState<Material[]>([]);
  const [receipt, setReceipt] = useState<string | null>(null);
  const [activity, setActivity] = useState<Activity | null>(null);
  const [error, setError] = useState('');
  const [generation, setGeneration] = useState(0);
  const [busy, setBusy] = useState(false);
  const here = window.location.hash;
  const learningNav = <SectionTabs label="引导学习分区" current={here} items={[
    {label:'继续学习', href:here},
    {label:'路径与复习', href:studyLink(project.id,'path',origin)},
    {label:'练习题库', href:studyLink(project.id,'practice',origin)},
    {label:'学习记录', href:studyLink(project.id,'records',origin)},
  ]} />;
  const selectedEditions = savedStudyEditions(project.id, home);
  const currentSelection = materials.filter(m => selectedEditions[m.id] === m.version);
  const unavailable = currentSelection.length !== Object.keys(selectedEditions).length;
  const search = path ? '?path_id=' + encodeURIComponent(path) : '';
  const url = handoff
    ? (origin?.message && path ? base + '/learning-handoffs/' + encodeURIComponent(origin.message) + search +
      '&session_id=' + encodeURIComponent(origin.session) +
      (origin.receipt === undefined ? '' : '&receipt=' + encodeURIComponent(origin.receipt)) : '')
    : base + '/learning-home' + search;
  useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    if (!url) { setError('学习目标已变化，请重新选择。'); return; }
    Promise.all([request<Home>(url, {signal}), request<Material[]>(base + '/materials', {signal})])
      .then(([data, docs]) => {
        if (signal.aborted) return;
        if (path && data.path_id !== path) throw new Error('找不到所选学习路径。');
        setError(''); setHome(data); setMaterials(docs);
      }).catch(e => { if (!signal.aborted) { setHome(null); setError(message(e)); } });
    return () => controller.abort();
  }, [base, generation, url, path]);

  function chooseMaterials(editions: Record<string, string>) {
    const target = homeDraft(project.id, home);
    if (!home || !target) return;
    saveDraft(target.key, {...target.draft, editions});
    setHome({...home});
  }

  async function resume() {
    if (!home?.next?.card || busy) return;
    const address = window.location.hash;
    const shown = home.next;
    setBusy(true);
    setError('');
    try {
      const [fresh, docs] = await Promise.all([request<Home>(url), request<Material[]>(base + '/materials')]);
      const next = fresh.next;
      if (!next?.card || !fresh.path_id || fresh.path_id !== home.path_id ||
        next.objective_id !== shown.objective_id || next.card.question_id !== shown.card?.question_id || next.session_id !== shown.session_id ||
        next.reason !== shown.reason || next.parent_id !== shown.parent_id || next.paper_id !== shown.paper_id) {
        setHome(handoff ? null : fresh);
        throw new Error('路径或原题已变化，请重新选择。');
      }
      if (next.session_id) {
        const original = await currentStudy(base, {objective_id: next.objective_id,
          question_id: next.card.question_id, path_id: fresh.path_id, session_id: next.session_id,
          in_reply_to: next.parent_id, submission_id: homeDraft(project.id, fresh)?.draft.pending?.submission_id});
        if (window.location.hash !== address) return;
        if (original) { setReceipt(original.run_id); return; }
      }
      const confirmed = docs.filter(m => selectedEditions[m.id] === m.version);
      if (confirmed.length !== Object.keys(selectedEditions).length) {
        setMaterials(docs);
        throw new Error('所选材料已变化，请重新确认版本。');
      }
      let paper: Paper | null = null;
      let parent: string | null = null;
      if (next.paper_id) {
        paper = await request<Paper>(base + '/quizzes/' + encodeURIComponent(next.paper_id));
        if (!paper.questions.some(q => q.question_id === next.card!.question_id && q.objective_id === next.objective_id)) throw new Error('找不到原题');
      } else {
        const snap = await request<Snapshot>(base + '?objective_id=' + encodeURIComponent(next.objective_id));
        if (snap.question?.question_id !== next.card.question_id || snap.in_reply_to !== next.parent_id) throw new Error('原题已更新，请重新选择。');
        parent = snap.in_reply_to;
      }
      if (window.location.hash !== address) return;
      const selection = {pathId: fresh.path_id, objectiveId: next.objective_id,
        goal: next.goal, sessionId: next.session_id || crypto.randomUUID()};
      const key = guidedDraftKey(project.id, selection, next.card.question_id);
      const prior = homeDraft(project.id, fresh);
      saveDraft(key, {...(prior?.key === key ? prior.draft : loadDraft(key)), editions: selectedEditions});
      if (prior && prior.key !== key) saveDraft(prior.key, emptyDraft);
      setActivity({paper, card: next.card, selection,
        bound: {id: next.card.question_id, parent, materials: confirmed,
          handoff: handoff && next.reason === 'new_round' && origin?.message ? {chat: origin.session, message: origin.message} : undefined,
          issued: next.reason === 'answer_pending' && !!next.session_id}});
    } catch (e) {
      if (handoff && e instanceof ApiError && e.status === 409) setHome(null);
      setError(message(e));
    }
    finally { setBusy(false); }
  }
  function homeAgain() {
    setReceipt(null); setActivity(null); setHome(null); setGeneration(n => n + 1);
  }
  if (receipt) return <section className="guided-page">
    <header className="learning-heading"><h1>引导学习</h1></header>
    {learningNav}
    <button className="quiet learning-back" onClick={homeAgain}>回学习首页</button>
    <StudyReceipt endpoint={base} id={receipt} />
  </section>;
  if (activity) return <section className="guided-page">
    <header className="learning-heading"><h1>引导学习</h1></header>
    {learningNav}
    <button className="quiet learning-back" onClick={homeAgain}>回学习首页</button>
    {activity.paper ? <AnswerCard endpoint={base} paper={activity.paper} card={activity.card}
      selection={activity.selection} confirmed={activity.bound.materials} alreadyIssued={activity.bound.issued}
      onSettled={() => setGeneration(n => n + 1)} />
      : <SelectedWorkspace project={project} modelStatus={modelStatus} view="study"
        selection={activity.selection} bound={activity.bound} origin={origin} onStudy={homeAgain} />}
  </section>;
  return <section className="guided-page">
    <header className="learning-heading">
      <h1>引导学习</h1>
      {origin?.topic && <p className="learning-origin">来自聊天的主题 · {origin.topic}</p>}
    </header>
    {learningNav}
    {error && <p role="alert">{error} <button onClick={() => setGeneration(n => n + 1)}>刷新</button></p>}
    {!home ? error ? ((path || handoff) && <a href={studyLink(project.id, 'learn', origin)}>返回默认路径重新选择</a>) : <p role="status">正在读取路径…</p> : <>
      <div className="learning-resume">
        <article className="card learning-home-card">
          <h2>{home.next?.goal || '暂无待学知识点'}</h2>
          {home.next && <p>下一步 · {reasons[home.next.reason] || '查看学习路径'}</p>}
          {home.next?.card && <p className="learning-prompt">{home.next.card.prompt}</p>}
          {home.next?.card && materials.length > 0 && <fieldset disabled={busy}><legend>这次学习使用的材料</legend>
            {materials.map(m => <div key={m.id} className="learning-material">
              <label className="learning-material-choice">
                <input type="checkbox" checked={selectedEditions[m.id] === m.version}
                  onChange={e => { const next = {...selectedEditions}; if (e.target.checked) next[m.id] = m.version;
                    else delete next[m.id]; chooseMaterials(next); }} />
                <span className="learning-material-text">{m.name}</span>
              </label>
              <details key={m.version}>
                <summary>版本 {m.version.slice(0, 8)}{m.version.length > 8 && '…'}</summary>
                <code className="learning-material-version">{m.version}</code>
              </details>
            </div>)}
          </fieldset>}
          {unavailable && <p className="model-note">原选材有更新或已不可用。请勾选要使用的版本，或
            <button type="button" className="inline-button" disabled={busy}
              onClick={() => chooseMaterials(Object.fromEntries(currentSelection.map(m => [m.id, m.version])))}>
              清除不可用的原选材
            </button>
          </p>}
          <div className="learning-actions">
            {home.next?.card && <button className="primary" disabled={busy} onClick={() => void resume()}>{handoff ? home.next.reason === 'new_round' ? '开始这一轮' : '继续原待答题' : '继续上次'}</button>}
            {handoff ? <a href={studyLink(project.id, 'learn', origin)}>重新选择学习目标</a> : <a href={studyLink(project.id, 'path', origin, {create: true})}>新建学习</a>}
          </div>
        </article>
        <div className="learning-history">
          <section className="card">
            {handoff ? <p>学习路径 · {home.paths[0]?.name}</p> : home.paths.length > 0 ? <label>学习路径<select value={home.path_id || ''} disabled={busy}
              onChange={e => { window.location.hash = studyLink(project.id, 'learn', origin, {pathId: e.target.value}); }}>
              {home.paths.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}
            </select></label> : <p>这个项目还没有学习路径。</p>}
          </section>
          {!handoff && <section className="card">
            <h3>上次结果</h3>
            <p>{home.last ? [home.last.prompt, results[home.last.score || ''], results[home.last.status || '']]
              .filter(Boolean).join(' · ') : '还没有正式作答'}</p>
            {home.last && <details key={home.last.id}>
              <summary>回看上次作答</summary>
              <section aria-label="原作答和反馈" className="record-detail">
                <h3>当时的问题</h3>
                <p>{home.last.prompt}</p>
                {Object.entries(home.last.options ?? {}).map(([key, value]) => <p key={key}>{key} · {value}</p>)}
                <h3>我的原话</h3>
                <p className="verbatim">{home.last.answer}</p>
                {home.last.feedback && <>
                  <h3>作答后的回复</h3>
                  <MarkdownBody text={home.last.feedback} />
                </>}
                {home.last.feedback_protected && <p className="model-note">这条回复可能含关键提示，请在答题页按需查看。</p>}
              </section>
            </details>}
          </section>}
        </div>
      </div>
    </>}
  </section>;
}
