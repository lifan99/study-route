// Built UI, real local API, saved SQLite, and in-memory model responses only.
import assert from 'node:assert/strict';
import {verifyHandoff} from './learning-handoff.mjs';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, rm } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';

const repo = resolve(dirname(fileURLToPath(import.meta.url)), '../..');
const {chromium, expect} = createRequire(join(repo, 'web/package.json'))('@playwright/test');
const data = await mkdtemp(join(tmpdir(), 'zhibu-chat-process-'));
const note = '月标规程记载：纸轮的部件号是青七。';
const question = '根据规程补查：纸轮编号和工时是什么？';
const hash = (pid, session) => '/#/projects/' + pid + '/chat?session=' + session;
let browser;
let active;

async function open(revoked = false) {
  const server = spawn(process.env.ZHIBU_PYTHON || join(repo, '.venv/bin/python'),
    [join(repo, 'tests/e2e/chat_process_server.py'), data, ...(revoked ? ['--revoked'] : [])],
    {cwd: repo, env: {...process.env, ZHIBU_WEB_DIR: join(repo, 'web/dist'),
      PYTHONPATH: [join(repo, 'src'), repo, join(repo, 'packages/rag-tool/src')].join(':')},
    stdio: ['pipe', 'pipe', 'inherit']});
  const closed = once(server, 'exit');
  active = async () => { server.stdin.end('\n'); await closed; };
  const out = createInterface({input: server.stdout})[Symbol.asyncIterator]();
  const ready = await out.next();
  assert.ok(ready.value, 'fixture server did not start');
  return JSON.parse(ready.value);
}

try {
  const {url, pid, doc} = await open();
  browser = await chromium.launch({headless: true, chromiumSandbox: true});
  const tab = await browser.newPage();
  await tab.context().route('**/*', route => new URL(route.request().url()).hostname === '127.0.0.1'
    ? route.continue() : route.abort('blockedbyclient'));
  const button = name => tab.getByRole('button', {name, exact: true});
  const article = prompt => tab.locator('article[id^="chat-message-"]').filter({has: tab.getByRole('heading', {name: prompt, exact: true})});
  const process = async prompt => {
    const details = article(prompt).locator('details.chat-retrieval');
    if (!await details.evaluate(node => node.open)) await details.locator('summary').click();
    return details;
  };
  const send = async prompt => {
    await tab.getByRole('textbox', {name: '消息', exact: true}).fill(prompt);
    await button('发送').click();
    await expect(article(prompt)).toBeVisible();
  };
  let submitted;
  tab.on('request', req => {
    if (req.method() === 'POST' && req.url() === url + '/api/projects/' + pid + '/runs/activity') {
      const input = req.postDataJSON();
      if (input.prompt === question) submitted = input;
    }
  });
  const path = hash(pid, 'proof');
  await tab.goto(url + path);
  // The server accepts the POST, but the browser loses its receipt before refresh.
  const sendUrl = url + '/api/projects/' + pid + '/runs/activity';
  const directPrompt = '合成常识';
  let acceptedId;
  let browserPosts = 0;
  const isDirectSend = req => req.url() === sendUrl && req.method() === 'POST'
    && req.postDataJSON().prompt === directPrompt;
  tab.on('request', req => { if (isDirectSend(req)) browserPosts += 1; });
  const brokenReceipt = tab.waitForEvent('requestfailed', isDirectSend);
  const loseReceipt = async route => {
    if (!isDirectSend(route.request())) return route.fallback();
    const received = await route.fetch();
    assert.equal(received.status(), 202);
    acceptedId = (await received.json()).run_id;
    await route.abort('failed');
  };
  await tab.route(sendUrl, loseReceipt);
  await tab.getByRole('textbox', {name: '消息', exact: true}).fill(directPrompt);
  await button('发送').click();
  await brokenReceipt;
  assert.ok(acceptedId);
  await tab.unroute(sendUrl, loseReceipt);
  await tab.reload();
  await expect(article(directPrompt)).toContainText('离线固定回答');
  await expect(article(directPrompt)).toHaveAttribute('id', 'chat-message-' + acceptedId);
  await expect(await process(directPrompt)).toContainText('本轮没有检索资料');
  assert.equal(browserPosts, 1);
  const initialCalls = await (await tab.request.get(
    url + '/api/v2/projects/' + pid + '/turns/' + acceptedId + '/calls')).json();
  assert.deepEqual(initialCalls.calls.map(c => [c.step, c.attempts]), [['plan.0', 1], ['answer', 1]]);
  console.log('Verified: lost browser receipt recovers the same reply after reload, with no second POST.');

  await expect(article(directPrompt).getByRole('link', {name:'查看学习建议'})).toHaveCount(0);
  await verifyHandoff({tab, url, pid, send, article, expect});
  await tab.goto(url + path);
  await tab.getByRole('checkbox', {name: '规程.txt', exact: true}).check();
  await send('零命中');
  await expect(await process('零命中')).toContainText('首查 · 没有找到资料');

  await send(question);
  await expect(article(question)).toContainText('请指明要核对的合成项目？');
  const details = await process(question);
  await expect(details).toContainText('首查 · 找到资料');
  await tab.reload();
  await expect(article(question)).toContainText('请指明要核对的合成项目？');
  await expect(await process(question)).toContainText('首查 · 找到资料');
  await article(question).getByRole('textbox', {name: '补充说明'}).fill('沿用原问题，只问纸轮。');
  await article(question).getByRole('button', {name: '继续本次问答'}).click();
  await expect(await process(question)).toContainText('补查 · 没有找到资料');
  await expect(article(question).getByText(note, {exact: true}).first()).toBeVisible();
  await expect(article(question)).not.toContainText('赤九');
  const link = (await process(question)).getByRole('link', {name: /规程.txt/}).first();
  const href = await link.getAttribute('href');
  assert.ok(href.includes('/versions/' + doc.version) && href.includes('#p-'));
  await link.click();
  await expect(tab.getByRole('dialog', {name: '原文预览'})).toBeVisible();
  await expect(tab.frameLocator('dialog iframe').locator(href.slice(href.indexOf('#')))).toContainText(note);
  await button('关闭原文预览').click();
  await tab.reload();
  await expect(await process(question)).toContainText('补查 · 没有找到资料');
  const history = await (await tab.request.get(url + '/api/projects/' + pid + '/chats/proof')).json();
  const saved = history.messages.find(entry => entry.prompt === question);
  assert.deepEqual(saved.retrieval.steps.map(step => [step.status, step.attempts]), [['found', 1], ['empty', 1]]);
  assert.equal(saved.clarifications.length, 1);
  assert.equal(saved.sources[0].quote, note);

  await tab.getByRole('checkbox', {name: '规程.txt', exact: true}).check();
  await send('沿用刚才核对过的出处');
  const reused = await process('沿用刚才核对过的出处');
  await expect(reused).toContainText('复用已有出处 · 未重新检索');

  await tab.goto(url + hash(pid, 'legacy-proof'));
  await expect(await process('旧版会话')).toContainText('无过程记录');
  console.log('Verified: no search, zero hits, wait/reload/resume, empty follow-up retains exact citation, zero-attempt reuse, and legacy history.');

  await active(); active = undefined;
  const restricted = await open(true);
  await tab.goto(restricted.url + path);
  await expect(await process(question)).toContainText('原出处当前不可查看');
  await expect(article(question)).not.toContainText(note);
  for (const suffix of ['/api/projects/' + pid + '/activities/' + saved.id,
    '/api/v2/projects/' + pid + '/turns/' + saved.id,
    '/api/v2/projects/' + pid + '/turns/' + saved.id + '/calls']) {
    const response = await tab.request.get(restricted.url + suffix);
    assert.equal(response.ok(), true);
    assert.ok(!(await response.text()).includes(note));
  }
  assert.ok(submitted);
  const {activity, request_id, tools, ...input} = submitted;
  assert.deepEqual(tools, ['materials']);
  const replay = await tab.request.post(restricted.url + '/api/v2/projects/' + pid + '/turns', {
    data: {...input, capability: activity, submission_id: request_id},
  });
  assert.equal(replay.status(), 202);
  const receipt = await replay.json();
  assert.equal(receipt.turn_id, saved.id);
  assert.equal(receipt.text, null);
  assert.deepEqual(receipt.sources, []);
  await expect(article('合成常识')).toContainText('离线固定回答');
  await active(); active = undefined;
  const restored = await open();
  const replacement = await tab.request.post(restored.url + '/api/projects/' + pid + '/materials', {
    multipart: {file: {name: '规程.txt', mimeType: 'text/plain', buffer: Buffer.from('新版本不再给出编号。')}},
  });
  assert.ok(replacement.ok());
  const newDoc = await replacement.json();
  assert.equal(newDoc.id, doc.id); assert.notEqual(newDoc.version, doc.version);
  await tab.goto(restored.url + path);
  const changed = await process(question);
  await expect(changed).toContainText('原版本已更换，不用新版代替');
  await expect(changed).toContainText(doc.version);
  await expect(article(question)).not.toContainText(note);
  await expect(changed.getByRole('link')).toHaveCount(0);
  console.log('Verified: revocation hides saved quotes in the UI and alternate reads; version change preserves only the old version marker.');
} finally {
  try { await browser?.close(); }
  finally {
    await active?.();
    await rm(data, {recursive: true, force: true});
  }
}
