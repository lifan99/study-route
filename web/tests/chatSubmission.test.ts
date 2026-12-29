import assert from 'node:assert/strict';
import test from 'node:test';
import { migrateStorage } from '../src/migrateStorage.ts';
import {
  acceptChatReceipt, chatDrafts, clearChatSubmission, listChatSubmissions, startChatSubmission,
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

test('退回的查证消息保留原限定，新草稿的选择不会被覆盖', () => {
  const saved = storage();
  const drafts = chatDrafts(saved, 'project', 'lesson');
  const strict = {...body, materials_only:true, memory:false, web_requested:false};
  const sent = startChatSubmission(saved, 'project', strict, 'thread');
  drafts.replace({prompt:'', materialsOnly:true});
  const other = startChatSubmission(saved, 'project', {...body, prompt:'普通讲解'}, 'thread');
  const state = drafts.restore(other);
  assert.equal(state.current.materialsOnly, true);
  assert.equal(state.saved[0].prompt, '普通讲解');
  assert.ok(!state.saved[0].materialsOnly);
  drafts.replace({prompt:'下一条'});
  drafts.restore(sent);
  assert.equal(drafts.load().current.prompt, '下一条');
  const restored = chatDrafts(saved, 'project', 'lesson').edit(1).current;
  assert.equal(restored.prompt, body.prompt);
  assert.equal(restored.materialsOnly, true);
  assert.equal(restored.memory, false);
  assert.deepEqual(listChatSubmissions(saved, 'project')[0].body, strict);
  assert.deepEqual(chatDrafts(saved, 'project', 'other').load().current, {prompt:''});
});

test('丢了回执也保留发送编号和原参数，直到关联到已保存活动', () => {
  const saved = storage();
  const input = {...body, tools: [...body.tools]};
  const sent = startChatSubmission(saved, 'project', input, 'thread');
  input.tools.push('web');
  assert.deepEqual(listChatSubmissions(saved, 'project'), [{...sent, body}]);
  const next = startChatSubmission(saved, 'project', {...body, prompt: '别的问题'}, 'thread');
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
  const old = startChatSubmission(saved, 'one', body, 'thread');
  const otherProject = startChatSubmission(saved, 'two', body, 'thread');
  const otherSession = startChatSubmission(saved, 'one', {...body, session_id: 'different'}, 'thread');
  clearChatSubmission(saved, 'one', old);
  const fresh = startChatSubmission(saved, 'one', body, 'thread');
  assert.notEqual(fresh.id, old.id);
  assert.equal(acceptChatReceipt(saved, 'one', old, 'late-run'), null);
  clearChatSubmission(saved, 'one', old);
  assert.deepEqual(listChatSubmissions(saved, 'one').map(record => record.id), [otherSession.id, fresh.id]);
  assert.deepEqual(listChatSubmissions(saved, 'two').map(record => record.id), [otherProject.id]);
  saved.setItem('studyroute.chat.submission:one:malformed', '{');
  assert.equal(listChatSubmissions(saved, 'one').length, 2);
});

test('相同正文只由各自的入口恢复，升级前的回执仍可找回', () => {
  const saved = storage();
  const old = {id:'old', sessionId:'lesson', body};
  saved.setItem('studyroute.chat.submission:one:lesson', JSON.stringify(old));
  const chat = startChatSubmission(saved, 'one', body, 'thread');
  const activity = startChatSubmission(saved, 'one', body, 'activity');
  const accepted = acceptChatReceipt(saved, 'one', activity, 'run');
  assert.deepEqual(listChatSubmissions(saved, 'one', 'thread'), [old, chat]);
  assert.deepEqual(listChatSubmissions(saved, 'one', 'activity'), [old, accepted]);
  assert.deepEqual(listChatSubmissions(saved, 'one'), [old, chat, accepted]);
  assert.deepEqual(chat.body, body);
  assert.deepEqual(activity.body, body);
});

test('旧活动没有会话编号时，恢复仍保留它原来的请求格式', () => {
  const saved = storage();
  const request = {...body, session_id: null};
  const sent = startChatSubmission(saved, 'project', request, 'activity', 'tab-session');
  assert.equal(sent.sessionId, 'tab-session');
  assert.equal(sent.body.session_id, null);
  assert.deepEqual(listChatSubmissions(saved, 'project'), [sent]);
});

// An in-flight request must still point at its original receipt after an upgrade.
test('迁移草稿和聊天回执时保留请求编号，不覆盖新草稿', () => {
  const saved = storage();
  const old = 'zhibu.';
  const original = {id: 'sent', sessionId: 'lesson', body};
  saved.setItem(old + 'chat.submission:one:lesson', JSON.stringify(original));
  saved.setItem(old + 'draft.one', '旧草稿');
  saved.setItem('studyroute.draft.one', '新草稿');
  saved.setItem(old + 'other.app', '无关');
  saved.setItem('unrelated', 'unchanged');
  migrateStorage(saved);
  assert.deepEqual(listChatSubmissions(saved, 'one'), [original]);
  assert.equal(saved.getItem('studyroute.draft.one'), '新草稿');
  assert.equal(saved.getItem('studyroute.recovery.draft.one'), '旧草稿');
  assert.equal(saved.getItem(old + 'other.app'), '无关');
  assert.equal(saved.getItem('unrelated'), 'unchanged');
  saved.removeItem('studyroute.draft.one');
  migrateStorage(saved);
  assert.equal(saved.getItem('studyroute.draft.one'), null);
  assert.equal(saved.getItem(old + 'chat.submission:one:lesson'), null);
});

test('浏览器存储空间不足时不删除原草稿', () => {
  const saved = storage();
  const key = 'zhibu.draft.one';
  saved.setItem(key, '草稿');
  saved.setItem = () => { throw new Error('quota'); };
  assert.throws(() => migrateStorage(saved), /quota/);
  assert.equal(saved.getItem(key), '草稿');
});
