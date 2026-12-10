import assert from 'node:assert/strict';
import { test } from 'node:test';
import { emptyDraft, prepareSubmission, questionDraft, saveDraft } from '../src/study/draft.ts';

test('旧草稿只在原提交的题目、路径、会话和答案均可核实时认领', (t) => {
  const values = new Map<string, string>();
  const storage = {getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => values.set(key, value)};
  for (const name of ['sessionStorage', 'localStorage']) {
    Object.defineProperty(globalThis, name, {value: storage, configurable: true});
    t.after(() => Reflect.deleteProperty(globalThis, name));
  }
  const selection = {pathId: 'path', objectiveId: 'goal', sessionId: 'session'};
  const read = (question: string, session = 'session') =>
    questionDraft('project', {...selection, sessionId: session}, question, 'older').draft;
  saveDraft('older', {...emptyDraft, answer: '手写内容'});
  assert.equal(read('card').answer, '');
  const pending = {...prepareSubmission('手写内容', [], null), path_id: 'path',
    objective_id: 'goal', session_id: 'session', question_id: 'card'};
  saveDraft('older', {...emptyDraft, answer: pending.answer, pending});
  assert.equal(read('card').pending?.submission_id, pending.submission_id);
  assert.equal(read('another').answer, '');
  assert.equal(read('card', 'another').answer, '');
});

test('恢复后用同一编号发送原始作答和选定材料', () => {
  const first = prepareSubmission('我的第一版', ['book-a'], null);
  const stored = JSON.parse(JSON.stringify(first));
  const retry = prepareSubmission('我的第一版', ['book-a'], stored);
  assert.deepEqual(retry, first);
});

test('新作答或新范围获得不同的提交编号', () => {
  const first = prepareSubmission('原话', ['a'], null);
  assert.notEqual(prepareSubmission('新解释', ['a'], first).submission_id, first.submission_id);
  assert.notEqual(prepareSubmission('原话', [], first).submission_id, first.submission_id);
});

test('重试保留作答时看到的提问编号', () => {
  const first = prepareSubmission('新情境原话', ['a'], null, 'previous-turn');
  const restored = prepareSubmission(first.answer, first.material_ids, first, 'later-turn');
  assert.equal(restored.in_reply_to, 'previous-turn');
  assert.equal(restored.submission_id, first.submission_id);
});

test('材料编号不变但版本已换时，显式重选必须用新提交编号', () => {
  const first = prepareSubmission('原话', ['book-a'], null, null, { 'book-a': 'v1' });
  const restored = JSON.parse(JSON.stringify(first));
  assert.deepEqual(prepareSubmission('原话', ['book-a'], restored, null, { 'book-a': 'v1' }), first);
  const changed = prepareSubmission('原话', ['book-a'], restored, null, { 'book-a': 'v2' });
  assert.notEqual(changed.submission_id, first.submission_id);
  assert.deepEqual(changed.editions, { 'book-a': 'v2' });
});
