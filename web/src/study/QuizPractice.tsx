import { browserStore } from '../browserSession.ts';
import { useCallback, useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { checkedResponse, message, post, request } from '../api/client';
import type { Material, Turn } from '../api/client';
import type { components } from '../api/generated';
import type { StudySelection } from './LearningPaths';
import {currentStudy, StudyReceipt} from './StudyReceipt';
import { Icon } from '../ui/Icon';
import { MarkdownBody } from '../ui/MarkdownBody';
import { QuestionHint } from './QuestionHint';
import { sessionFor } from './activitySession';
import { formatQuizAnswer } from './quizAnswer';
import { emptyDraft, questionDraft, loadDraft, prepareSubmission, saveDraft } from './draft';

type Schemas = components['schemas'];
type Paper = Schemas['QuizSet'];
type Card = Paper['questions'][number];
type Kind = Card['question_type'];
const labels: Record<Kind, string> = {
  choice: '选择',
  concept: '判断',
  fill_in_blank: '填空',
  short_answer: '短答',
  written: '书面作答',
  coding: '编程',
};
const kinds = Object.keys(labels) as Kind[];

export function AnswerCard({
  endpoint,
  paper,
  card,
  onSettled,
  selection,
  confirmed,
  alreadyIssued,
}: {
  confirmed?: Material[];
  alreadyIssued?: boolean;
  endpoint: string;
  paper: Paper;
  card: Card;
  onSettled: () => void;
  selection: StudySelection | null;
}) {
  const projectId = decodeURIComponent(endpoint.split('/').at(-1)!);
  const session = sessionFor(projectId, selection);
  const linkPath = selection?.objectiveId === card.objective_id ? selection.pathId : undefined;
  const legacyKey = 'quiz.' + (selection?.pathId || '') + '.' + paper.id + '.' + card.question_id;
  const readAnswer = useCallback(() => linkPath
    ? questionDraft(projectId, {pathId: linkPath, objectiveId: card.objective_id, sessionId: session}, card.question_id, legacyKey)
    : {key: legacyKey, draft: loadDraft(legacyKey)},
    [projectId, linkPath, card.objective_id, card.question_id, session, legacyKey]);
  const {key: storageKey, draft: savedDraft} = readAnswer();
  const size = card.question_type === 'fill_in_blank' ? card.prompt.split('____').length - 1 : 1;
  const [fields, setFields] = useState<string[]>(() => {
    const saved = savedDraft.answer;
    if (size === 1) return [saved];
    try {
      const parts: unknown = JSON.parse(saved);
      if (
        Array.isArray(parts) &&
        parts.length === size &&
        parts.every((x) => typeof x === 'string')
      )
        return parts;
    } catch {
      /* A blank multi-part answer has no saved fields yet. */
    }
    return Array<string>(size).fill('');
  });
  const [turn, setTurn] = useState<Turn | null>(null);
  const [runId, setRunId] = useState<string | null>(null);
  const [fresh, setFresh] = useState(false);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [ready, setReady] = useState(false);
  const [generation, retry] = useState(0);
  const opened = storageKey + '.issue.' + session;
  useEffect(() => {
    let live = true;
    const prepare = async () => {
      setError('');
      setReady(false);
      const stored = readAnswer().draft;
      if (!fresh || stored.pending) {
        const original = await currentStudy(endpoint, {objective_id: card.objective_id,
          question_id: card.question_id, path_id: linkPath, session_id: session,
          in_reply_to: null, submission_id: stored.pending?.submission_id});
        if (!live) return;
        if (original) { setRunId(original.run_id); return; }
      }
      const history = await request<{ turns: Turn[] }>(
        endpoint + '?objective_id=' + encodeURIComponent(card.objective_id),
      );
      const previous = history.turns
        .filter(
          (t) =>
            t.question_id === card.question_id &&
            t.state === 'completed' &&
            t.purpose === 'practice' && (!confirmed || (t.learning_path_id === linkPath && t.session_id === session)),
        )
        .at(-1);
      let id = browserStore.tab.getItem(opened);
      if (previous && ((!alreadyIssued && !id) || previous.submission_id === stored.pending?.submission_id)) {
        if (live) {
          setTurn(previous);
          browserStore.tab.removeItem(opened);
          saveDraft(storageKey, emptyDraft);
          setReady(true);
        }
        return;
      }
      if (alreadyIssued && !id) {
        if (live) setReady(true);
        return;
      }
      if (!live) return;
      id = id || crypto.randomUUID();
      browserStore.tab.setItem(opened, id);
      await post(endpoint + '/questions', {
        objective_id: card.objective_id,
        question_id: card.question_id,
        request_id: id,
        session_id: session,
        path_id: linkPath,
        in_reply_to: null,
      });
      if (live) setReady(true);
    };
    prepare().catch((e) => {
      if (live) setError(message(e));
    });
    return () => {
      live = false;
    };
  }, [
    endpoint,
    card.objective_id,
    card.question_id,
    linkPath,
    opened,
    session,
    storageKey, readAnswer,
    generation, fresh,
    confirmed,
    alreadyIssued,
  ]);
  function edit(index: number, value: string) {
    const next = fields.map((old, i) => (i === index ? value : old));
    setFields(next);
    saveDraft(storageKey, {
      ...readAnswer().draft,
      answer: size === 1 ? value : JSON.stringify(next),
    });
  }
  async function submit(event: FormEvent) {
    event.preventDefault();
    const answer = formatQuizAnswer(card.question_type, fields);
    if (!answer || busy || !ready) return;
    setBusy(true);
    setError('');
    const draft = readAnswer().draft;
    const link = { path_id: linkPath, session_id: session };
    const previous = draft.pending?.session_id === session ? draft.pending : null;
    const editions = confirmed && Object.fromEntries(confirmed.map(m => [m.id, m.version]));
    const prepared = prepareSubmission(answer, confirmed?.map(m => m.id) ?? paper.material_ids, previous, null, editions);
    const pending = {
      ...link, ...prepared,
      objective_id: card.objective_id,
      question_id: card.question_id,
    };
    saveDraft(storageKey, { ...draft, answer, pending });
    try {
      const response = await checkedResponse(endpoint + '/turns', {method: 'POST',
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify(pending)});
      const result: Turn = await response.json();
      if (response.status === 202) {
        if (response.headers.get('Location') !== endpoint + '/runs/study/' + encodeURIComponent(result.id)) {
          throw new Error('教学回执与查询地址不一致。');
        }
        setRunId(result.id);
        return;
      }
      if (result.state !== 'completed') {
        const original = await currentStudy(endpoint, {objective_id: card.objective_id,
          question_id: card.question_id, path_id: linkPath, session_id: session, in_reply_to: null,
          submission_id: pending.submission_id});
        if (original) { setRunId(original.run_id); return; }
        throw new Error(result.error || '请重试原答。');
      }
      browserStore.tab.removeItem(opened);
      saveDraft(storageKey, emptyDraft);
      setTurn(result);
      onSettled();
    } catch (e) {
      const original = await currentStudy(endpoint, {objective_id: card.objective_id,
        question_id: card.question_id, path_id: linkPath, session_id: session,
        submission_id: pending.submission_id}).catch(() => null);
      if (original) setRunId(original.run_id);
      else setError(message(e));
    } finally {
      setBusy(false);
    }
  }
  if (runId) return <StudyReceipt endpoint={endpoint} id={runId} onAgain={() => {
    saveDraft(storageKey, emptyDraft); browserStore.tab.setItem(opened, crypto.randomUUID());
    setFields(Array<string>(size).fill('')); setFresh(true); setRunId(null); setTurn(null);
    retry(g => g + 1);
  }} />;
  const options =
    card.question_type === 'choice'
      ? Object.entries(card.options)
      : card.question_type === 'concept'
        ? [
            ['true', '正确'],
            ['false', '错误'],
          ]
        : null;
  return (
    <section className="card">
      <h3>{card.prompt}</h3>
      {ready && !turn && confirmed && selection && <QuestionHint project={projectId}
        objective={card.objective_id} question={card.question_id} session={session}
        path={selection.pathId} materials={confirmed} />}
      {turn ? (
        <>
          <div role="status"><MarkdownBody text={turn.text} /></div>
          <p>我的作答 {turn.answer}</p>
          <button
            onClick={() => {
              setFields(Array<string>(size).fill(''));
              browserStore.tab.setItem(opened, crypto.randomUUID());
              setReady(false);
              setTurn(null);
              setFresh(true);
              retry((g) => g + 1);
            }}
          >
            再答一次
          </button>
        </>
      ) : (
        <form onSubmit={submit}>
          <fieldset disabled={busy || !ready}>
            <legend>{labels[card.question_type]}</legend>
            {options
              ? options.map(([key, value]) => (
                  <label key={key}>
                    <input
                      type="radio"
                      name={card.question_id}
                      checked={fields[0] === key}
                      onChange={() => edit(0, key)}
                    />
                    {value}
                  </label>
                ))
              : fields.map((value, i) => (
                  <label key={i}>
                    {size > 1 ? '第 ' + (i + 1) + ' 空' : '我的作答'}
                    <textarea
                      rows={card.question_type === 'coding' ? 8 : 2}
                      value={value}
                      maxLength={4096}
                      onChange={(e) => edit(i, e.target.value)}
                    />
                  </label>
                ))}
            <button disabled={!formatQuizAnswer(card.question_type, fields)}>
              {busy ? '提交中…' : '提交作答'}
            </button>
          </fieldset>
        </form>
      )}
      {error && (
        <p role="alert">
          {error} {!ready && <button onClick={() => retry((g) => g + 1)}>重试签领</button>}
        </p>
      )}
    </section>
  );
}

export function QuizPractice({
  endpoint,
  materials,
  selection,
  onAttempt,
}: {
  endpoint: string;
  materials: Material[];
  selection: StudySelection | null;
  onAttempt: () => void;
}) {
  const [objectives, setObjectives] = useState<Schemas['Objective'][]>([]);
  const [objective, setObjective] = useState('');
  const [sources, setSources] = useState<string[]>([]);
  const [types, setTypes] = useState<Kind[]>(['short_answer']);
  const [count, setCount] = useState(1);
  const [difficulty, setDifficulty] = useState<Schemas['QuizRequest']['difficulty']>('medium');
  const [template, setTemplate] = useState('');
  type Staged={cards:{prompt:string;question_type:string}[];token:string};
  const [staged,setStaged]=useState<{goal:string;batch:Staged;name:string}|null>(null);
  const [recall,setRecall]=useState<{question_id:string;due:number}[]|null>(null);
  const [papers, setPapers] = useState<Paper[]>([]);
  const key = 'studyroute.quiz.open.' + endpoint;
  const [active, setActive] = useState(() => browserStore.tab.getItem(key) || '');
  const [focused, setFocused] = useState(
    () => browserStore.tab.getItem('studyroute.quiz.question.' + endpoint) || '',
  );
  function selectPaper(id: string, questionId = '') {
    browserStore.tab.setItem(key, id);
    const questionKey = 'studyroute.quiz.question.' + endpoint;
    if (questionId) browserStore.tab.setItem(questionKey, questionId);
    else browserStore.tab.removeItem(questionKey);
    setFocused(questionId);
    setActive(id);
  }
  const [mistakes, setMistakes] = useState<Record<string, string>[]>([]);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    let current = true;
    Promise.all([
      request<Schemas['Objective'][]>(endpoint + '/objectives'),
      request<Paper[]>(endpoint + '/quizzes'),
      request<Record<string, string>[]>(endpoint + '/practice/mistakes'),
    ])
      .then(([goals, sets, errors]) => {
        if (current) {
          setObjectives(goals);
          setObjective((id) => id || selection?.objectiveId || goals[0]?.id || '');
          setPapers(sets);
          setMistakes(errors);
        }
      })
      .catch((e) => {
        if (current) setError(message(e));
      });
    return () => {
      current = false;
    };
  }, [endpoint, revision, selection]);
  const paper = papers.find((p) => p.id === active);
  async function generate(event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setError('');
    const body = {
      objective_id: objective,
      material_ids: sources,
      question_types: types,
      count,
      difficulty,
      template_material_id: template || null,
    };
    const key = 'studyroute.quiz.request.' + endpoint;
    const encoded = JSON.stringify(body);
    let id = crypto.randomUUID() as string;
    try {
      const old = JSON.parse(browserStore.tab.getItem(key) || 'null');
      if (old?.encoded === encoded && typeof old.id === 'string') id = old.id;
      browserStore.tab.setItem(key, JSON.stringify({ encoded, id }));
      const result = await post<Paper>(endpoint + '/quizzes', { ...body, request_id: id });
      browserStore.tab.removeItem(key);
      setPapers((prev) => [result, ...prev.filter((p) => p.id !== result.id)]);
      selectPaper(result.id);
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  }
  const bankUrl = endpoint + '/bank/' + objective;
  async function bankAction(action: () => Promise<void>) {
    setBusy(true);
    setError('');
    try {
      await action();
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  }
  async function previewFile(file?: File) {
    if (!file) return;
    const data = new FormData();
    data.append('file', file);
    setStaged(null);
    await bankAction(async () => {
      const batch = await request<Staged>(bankUrl + '/preview', {method: 'POST', body: data});
      setStaged({goal: objective, batch, name:file.name});
    });
  }
  async function confirmFile(batch: Staged) {
    await bankAction(async () => {
      const result = await post<{quiz_id: string}>(bankUrl + '/confirm', batch);
      selectPaper(result.quiz_id);
      setRevision(v => v + 1);
      setStaged(null);
    });
  }
  const builder = (
    <div className="quiz-builder" key="builder">
      <form className="quiz-options" onSubmit={generate}>
        <fieldset disabled={busy}>
          <legend>组卷</legend>
          <label>
            知识点
            <select value={objective} onChange={(e) => {setObjective(e.target.value);setRecall(null);setStaged(null);}}>
              {objectives.map((o) => (
                <option key={o.id} value={o.id}>
                  {o.goal}
                </option>
              ))}
            </select>
          </label>
          <fieldset>
            <legend>出题材料</legend>
            {materials.map((m) => (
              <label key={m.id}>
                <input
                  type="checkbox"
                  checked={sources.includes(m.id)}
                  onChange={(e) =>
                    setSources(
                      e.target.checked ? [...sources, m.id] : sources.filter((id) => id !== m.id),
                    )
                  }
                />
                {m.name}
              </label>
            ))}
          </fieldset>
          <fieldset>
            <legend>题型</legend>
            {kinds.map((k) => (
              <label key={k}>
                <input
                  type="checkbox"
                  checked={types.includes(k)}
                  onChange={(e) =>
                    setTypes(e.target.checked ? [...types, k] : types.filter((kind) => kind !== k))
                  }
                />
                {labels[k]}
              </label>
            ))}
          </fieldset>
          <label className="quiz-size">
            题量
            <input
              type="number"
              value={count}
              min={1}
              max={24}
              onChange={(e) => setCount(Number(e.target.value))}
            />
          </label>
          <label className="quiz-difficulty">
            难度
            <select
              value={difficulty}
              onChange={(e) => setDifficulty(e.target.value as typeof difficulty)}
            >
              <option value="easy">基础</option>
              <option value="medium">适中</option>
              <option value="hard">进阶</option>
            </select>
          </label>
          <label>
            仿题模板
            <select value={template} onChange={(e) => setTemplate(e.target.value)}>
              <option value="">普通组卷</option>
              {materials.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.name}
                </option>
              ))}
            </select>
          </label>
          <button className="primary" disabled={!objective || !sources.length || !types.length || count < 1}>
            {busy ? '正在组卷…' : '生成并保存题组'}
          </button>
        </fieldset>
      </form>
      <fieldset disabled={busy || !objective}>
        <legend>导入所选知识点</legend>
        <label className="upload-control">
          <Icon name="upload" size={16} />选择题表
          <input type="file" aria-label="选择题表（CSV、TSV、制表文本、XLSX）" accept=".csv,.tsv,.txt,.xlsx"
            onChange={e => void previewFile(e.target.files?.[0])}/>
        </label>
        <p>支持 CSV、TSV、制表文本和 XLSX。</p>
        <p>必填列 prompt、question_type。选项、答案和标签分别填在 options、answers、tags 列，多项用 | 分隔。</p>
        {staged?.goal === objective && <>
          <strong className="quiz-file-name">{staged.name}</strong>
          <ol>{staged.batch.cards.map((card,i) =>
            <li key={i}>{card.prompt} · {card.question_type}</li>)}</ol>
          <button onClick={() => void confirmFile(staged.batch)}>确认导入</button>
        </>}
        <button onClick={() => void bankAction(async () => {
          setRecall(await request(bankUrl + '/recall'));
        })}>查看逐题复习日期</button>
        {recall?.length === 0 && <p>暂无已评分的作答</p>}
        {recall?.map(r => {
          const paper = papers.find(p => p.questions.some(c => c.question_id === r.question_id));
          const card = paper?.questions.find(c => c.question_id === r.question_id);
          return paper && card && <button key={r.question_id} onClick={() => selectPaper(paper.id, r.question_id)}>
            {new Date(r.due * 1000).toLocaleDateString()} · {card.prompt}
          </button>;
        })}
      </fieldset>
    </div>
  );
  return (
    <section aria-label="题库与组卷" className="quiz-desk">
      <h2>题库与组卷</h2>
      {!papers.length && builder}
      {error && <p role="alert">{error}</p>}
      <label>
        已保存题组
        <select value={active} onChange={(e) => selectPaper(e.target.value)}>
          <option value="">选择题组</option>
          {papers.map((p) => (
            <option key={p.id} value={p.id}>
              {objectives.find((o) => o.id === p.objective_id)?.goal} · {p.questions.length} 题 ·{' '}
              {p.questions[0]?.prompt.slice(0, 26)}
            </option>
          ))}
        </select>
      </label>
      {paper && (
        <label>
          题卡
          <select
            value={focused || paper.questions[0]?.question_id || ''}
            onChange={(e) => {
              setFocused(e.target.value);
              browserStore.tab.setItem('studyroute.quiz.question.' + endpoint, e.target.value);
            }}
          >
            {paper.questions.map((q, i) => (
              <option key={q.question_id} value={q.question_id}>
                第 {i + 1} 题 · {labels[q.question_type]}
              </option>
            ))}
          </select>
        </label>
      )}
      {paper?.questions
        .filter((c) => c.question_id === (focused || paper.questions[0]?.question_id))
        .map((card) => (
          <AnswerCard
            key={card.question_id}
            endpoint={endpoint}
            paper={paper}
            card={card}
            selection={selection}
            onSettled={() => {
              setRevision((r) => r + 1);
              onAttempt();
            }}
          />
        ))}
      {papers.length > 0 && builder}
      <h3>错题</h3>
      {mistakes.length === 0 ? (
        <p>暂时没有已判错的作答。</p>
      ) : (
        mistakes.map((m) => (
          <p key={m.attempt_id}>
            <button onClick={() => selectPaper(m.quiz_id, m.question_id)}>{m.prompt}</button> 原答 {m.answer}
          </p>
        ))
      )}
    </section>
  );
}
