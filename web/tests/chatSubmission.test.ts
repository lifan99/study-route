import assert from 'node:assert/strict';
import test from 'node:test';
import {
  acceptChatReceipt, clearChatSubmission, listChatSubmissions, startChatSubmission,
} from '../src/study/chatSubmission.ts';

function storage(): Storage {
  const records = new Map<string, string>();
  return {
    get length() { return records.size; },
    clear: () => records.clear(),
    getItem: key => records.get(key) ?? null,
    key: index => [...records.keys()][index] ?? null,
    removeItem: key => { records.delete(key); },
    setItem: (key, value) => { records.set(key, value); },
  };
}

const body = {activity: 'chat', session_id: 'lesson', prompt: '查月标规程', tools: ['materials']};

test('丢了回执也保留发送编号和原参数，直到关联到已保存活动', () => {
  const saved = storage();
  const input = {...body, tools: [...body.tools]};
  const sent = startChatSubmission(saved, 'project', input);
  input.tools.push('web');
  assert.deepEqual(listChatSubmissions(saved, 'project'), [{...sent, body}]);
  const next = startChatSubmission(saved, 'project', {...body, prompt: '别的问题'});
  assert.notEqual(next.id, sent.id);
  assert.deepEqual(listChatSubmissions(saved, 'project')[0].body, body);
  const linked = acceptChatReceipt(saved, 'project', sent, 'server-run');
  assert.equal(linked?.runId, 'server-run');
  assert.equal(listChatSubmissions(saved, 'project')[0].runId, 'server-run');
  assert.equal(acceptChatReceipt(saved, 'project', sent, 'different-run'), null);
  clearChatSubmission(saved, 'project', sent);
  assert.deepEqual(listChatSubmissions(saved, 'project'), [next]);
  clearChatSubmission(saved, 'project', next);
  assert.deepEqual(listChatSubmissions(saved, 'project'), []);
});

test('旧回执不能覆盖新的发送，且不同项目和会话的发送不串', () => {
  const saved = storage();
  const old = startChatSubmission(saved, 'one', body);
  const otherProject = startChatSubmission(saved, 'two', body);
  const otherSession = startChatSubmission(saved, 'one', {...body, session_id: 'different'});
  clearChatSubmission(saved, 'one', old);
  const fresh = startChatSubmission(saved, 'one', body);
  assert.notEqual(fresh.id, old.id);
  assert.equal(acceptChatReceipt(saved, 'one', old, 'late-run'), null);
  clearChatSubmission(saved, 'one', old);
  assert.deepEqual(listChatSubmissions(saved, 'one').map(record => record.id), [otherSession.id, fresh.id]);
  assert.deepEqual(listChatSubmissions(saved, 'two').map(record => record.id), [otherProject.id]);
  saved.setItem('zhibu.chat.submission:one:malformed', '{');
  assert.equal(listChatSubmissions(saved, 'one').length, 2);
});

test('旧活动没有会话编号时，恢复仍保留它原来的请求格式', () => {
  const saved = storage();
  const request = {...body, session_id: null};
  const sent = startChatSubmission(saved, 'project', request, 'tab-session');
  assert.equal(sent.sessionId, 'tab-session');
  assert.equal(sent.body.session_id, null);
  assert.deepEqual(listChatSubmissions(saved, 'project'), [sent]);
});
