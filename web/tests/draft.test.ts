import assert from 'node:assert/strict';
import { test } from 'node:test';
import { prepareSubmission } from '../src/study/draft.ts';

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
