import { browserStore } from '../browserSession.ts';
import { useCallback, useEffect, useRef, useState } from 'react';
import { message, request } from '../api/client';
import type { Material, Snapshot } from '../api/client';
import { QuizPractice } from '../study/QuizPractice';
import type { StudySelection } from '../study/LearningPaths';
import { rememberPaper, useActivityView } from '../study/activitySession';

type Due = { objective_id: string; due_local: string; attempt_ids: string[] };
export function Practice({
  projectId,
  endpoint,
  materials,
  selection,
  onStudy,
}: {
  projectId: string;
  endpoint: string;
  materials: Material[];
  selection: StudySelection | null;
  onStudy: (s: StudySelection) => void;
}) {
  const address = window.location.hash;
  const view = useActivityView(address);
  const reviewNumber = useRef(0);
  const [queue, setQueue] = useState<Due[]>([]),
    [goals, setGoals] = useState<{ id: string; goal: string }[]>([]),
    [path, setPath] = useState('');
  const [look, setLook] = useState<Snapshot['turns']>([]),
    [show, setShow] = useState(false);
  const [error, setError] = useState('');
  const load = useCallback(async () => {
    const [p, g] = await Promise.all([
      request<{ active_path_id: string | null }>(endpoint + '/paths'),
      request<{ id: string; goal: string }[]>(endpoint + '/objectives'),
    ]);
    setGoals(g);
    setPath(p.active_path_id || '');
    const q = p.active_path_id
      ? await request<{ reviews: Due[] }>(endpoint + '/paths/' + p.active_path_id + '/queue')
      : null;
    setQueue(q?.reviews || []);
  }, [endpoint]);
  useEffect(() => {
    void load().catch((e) => setError(message(e)));
  }, [load]);
  async function review(item: Due, recall: boolean) {
    const signal = view.current;
    const ticket = ++reviewNumber.current;
    const current = () => !signal.aborted && window.location.hash === address && ticket === reviewNumber.current;
    const target = item.objective_id;
    if (recall) {
      const s = await request<Snapshot>(endpoint + '?objective_id=' + encodeURIComponent(target));
      if (!current()) return;
      setLook(s.turns.filter((t) => item.attempt_ids.includes(t.id)));
      setShow(false);
      return;
    }
    // The learner can select a different paper or question while the review list loads.
    const paperKey = 'studyroute.quiz.open.' + endpoint;
    const questionKey = 'studyroute.quiz.question.' + endpoint;
    const selected = browserStore.tab.getItem(paperKey);
    const focused = browserStore.tab.getItem(questionKey);
    const sets = await request<{ id: string; objective_id: string }[]>(endpoint + '/quizzes');
    if (!current() || selected !== browserStore.tab.getItem(paperKey) ||
        focused !== browserStore.tab.getItem(questionKey)) return;
    const paper = sets.find((p) => p.objective_id === target);
    if (paper) rememberPaper(projectId, paper.id);
    else browserStore.tab.removeItem(paperKey);
    onStudy({
      pathId: path,
      objectiveId: target,
      goal: goals.find((g) => g.id === target)?.goal || target,
    });
    setVersion((v) => v + 1);
  }
  const [version, setVersion] = useState(0);
  return (
    <section aria-label="复习练习" className="practice-desk">
      <header className="path-heading">
        <h2>今日复习</h2>
      </header>
      {error && <p role="alert">{error}</p>}
      {queue.length ? (
        <ul>
          {queue.map((r) => (
            <li key={r.objective_id}>
              <b>{goals.find((g) => g.id === r.objective_id)?.goal}</b> · 复习时间 {r.due_local}
              <button onClick={() => void review(r, true).catch((e) => setError(message(e)))}>
                回忆上次问题
              </button>
              <button onClick={() => void review(r, false).catch((e) => setError(message(e)))}>
                进入复习作答
              </button>
            </li>
          ))}
        </ul>
      ) : (
        <p>当前路径暂无已安排的复习。</p>
      )}
      {look.length > 0 && (
        <section>
          <h3>上次作答</h3>
          {look.map((t) => (
            <div key={t.id}>
              <p>{t.prompt}</p>
              {show && <p>{t.answer}</p>}
            </div>
          ))}
          <button onClick={() => setShow(!show)}>{show ? '收起原答' : '回忆后查看原回答'}</button>
        </section>
      )}
      <QuizPractice
        key={version}
        endpoint={endpoint}
        materials={materials}
        selection={selection}
        onAttempt={() => void load().catch((e) => setError(message(e)))}
      />
    </section>
  );
}
