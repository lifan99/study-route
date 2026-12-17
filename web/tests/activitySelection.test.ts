import assert from 'node:assert/strict';
import { beforeEach, test } from 'node:test';
import { rememberActivity, selectedActivity } from '../src/study/activitySelection.ts';
import { repeatableRequest } from '../src/study/activityRequest.ts';

beforeEach(() => {
  const items = new Map<string, string>();
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: {
    getItem: (key: string) => items.get(key) ?? null,
    setItem: (key: string, value: string) => items.set(key, String(value)),
    removeItem: (key: string) => items.delete(key),
  } });
});

test('a prior admission ACK preserves the lost request ID for a newer activity at the same endpoint', async () => {
  const key = 'studyroute.command./api/projects/p/runs/activity';
  let deliver!: () => void;
  const older = repeatableRequest(key, { prompt: 'A' }, () => new Promise<void>(resolve => { deliver = resolve; }));
  let lostId = '';
  await assert.rejects(repeatableRequest(key, { prompt: 'B' }, async id => {
    lostId = id;
    throw new Error('lost response');
  }), /lost response/);
  deliver();
  await older;
  const retriedId = await repeatableRequest(key, { prompt: 'B' }, async id => id);
  assert.equal(retriedId, lostId);
});

test('a legacy project bookmark keeps the pinned revision across reloads', () => {
  sessionStorage.setItem('studyroute.activity.current.p', 'book');
  sessionStorage.setItem('studyroute.activity.revision.p', '2');
  assert.deepEqual(selectedActivity('p'), { id: 'book', revision: 2 });
  assert.deepEqual(selectedActivity('p'), { id: 'book', revision: 2 });
  assert.equal(selectedActivity('other'), null);
});

test('a saved chapter request from the previous client retains its id', async () => {
  const key = 'studyroute.chapter.quiz./old';
  const input = [{ chapter: 1 }, { page: 2 }];
  sessionStorage.setItem(key, JSON.stringify({encoded: JSON.stringify(input), id: 'original'}));
  assert.equal(await repeatableRequest(key, input, async id => id, 'encoded'), 'original');
});

test('switching to a new activity drops the old revision only in its project', () => {
  rememberActivity('p', { id: 'book', revision: 2 });
  rememberActivity('other', { id: 'report', revision: 3 });
  rememberActivity('p', { id: 'chat' });
  assert.deepEqual(selectedActivity('p'), { id: 'chat' });
  assert.deepEqual(selectedActivity('other'), { id: 'report', revision: 3 });
});

test('a response delivered after the originating view closed cannot replace the new selection', async () => {
  const view = new AbortController();
  let release!: () => void;
  const late = new Promise<void>(resolve => { release = resolve; })
    .then(() => rememberActivity('p', { id: 'previous' }, view.signal));
  view.abort();
  rememberActivity('p', { id: 'current', revision: 1 });
  release();
  assert.equal(await late, false);
  assert.deepEqual(selectedActivity('p'), { id: 'current', revision: 1 });
});
