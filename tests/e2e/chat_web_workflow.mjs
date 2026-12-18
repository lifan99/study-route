// Real FastAPI, temporary SQLite, production UI, fixed model and loopback SearXNG HTTP.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { once } from 'node:events';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import { delimiter, join, resolve } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';
import { confirmChatRecipient, openNewProject, openRail } from "./ui-fixture.mjs";

const repo = fileURLToPath(new URL('../../', import.meta.url));
const { chromium, expect } = createRequire(join(repo, 'web/package.json'))('@playwright/test');
const artifacts = process.argv[2] ? resolve(process.argv[2]) : await mkdtemp(join(tmpdir(), 'chat-web-evidence-'));
await mkdir(artifacts, {recursive: true});
const data = await mkdtemp(join(tmpdir(), 'study-route-chat-web-data-'));
const quote = '回环观测站今天开馆时间为九点。';
const title = '回环观测站公告';
const query = '观测站今天几点开放';
const noticeUrl = 'https://example.org/public/notice';
const searches = [];
const visits = [];
const scenarios = [];
const layouts = [];
let mode = 'normal';
const engine = createServer(async (req, res) => {
  const url = new URL(req.url, 'http://localhost');
  if (url.pathname === '/notice') {
    visits.push(url.pathname);
    res.writeHead(200, {'content-type': 'text/plain; charset=utf-8'});
    res.end(quote);
    return;
  }
  const chunks = [];
  for await (const part of req) chunks.push(part);
  const form = new URLSearchParams(Buffer.concat(chunks).toString());
  if (url.pathname !== '/search' || req.method !== 'POST' || url.search || form.get('format') !== 'json') {
    res.writeHead(404).end();
    return;
  }
  searches.push({query: form.get('q'), mode});
  if (mode === 'unavailable') {
    res.writeHead(503).end();
    return;
  }
  const rows = mode === 'empty' ? [] : [{title, url: noticeUrl, content: quote}];
  res.writeHead(200, {'content-type': 'application/json'});
  res.end(JSON.stringify({results: rows}));
});
engine.listen(0, '127.0.0.1');
await once(engine, 'listening');
const engineUrl = 'http://127.0.0.1:' + engine.address().port;
const api = spawn(process.env.STUDYROUTE_PYTHON || join(repo, '.venv/bin/python'), [
  '-B', join(repo, 'tests/e2e/chat_web_fixture.py'), data, engineUrl,
], {cwd: repo, env: {PATH: '/usr/bin:/bin', LANG: 'C.UTF-8', HOME: data, TMPDIR: data,
  PYTHONPATH: [join(repo, 'src'), join(repo, 'tests')].join(delimiter), STUDYROUTE_WEB_DIR: process.env.STUDYROUTE_WEB_DIR || join(repo, 'web/dist')},
  stdio: ['ignore', 'pipe', 'inherit']});
const closed = once(api, 'exit');
let browser;
let activePage;
try {
  const {value: base} = await createInterface({input: api.stdout})[Symbol.asyncIterator]().next();
  assert.match(base || '', /^http:\/\/127\.0\.0\.1:\d+$/);
  browser = await chromium.launch({
    headless: true, chromiumSandbox: true,
    ...(process.env.STUDYROUTE_CHROME ? {executablePath: process.env.STUDYROUTE_CHROME} : {}),
  });
  for (const [label, viewport] of [['desktop', {width: 1280, height: 800}], ['narrow', {width: 390, height: 844}]]) {
    mode = 'normal';
    const context = await browser.newContext({viewport});
    await context.route(url => ![base, engineUrl].includes(url.origin),
      route => route.abort('blockedbyclient'));
    // The runtime accepts only public source URLs. Fulfil this one from our loopback fixture.
    await context.route(noticeUrl, async route => route.fulfill({response: await context.request.get(engineUrl + '/notice')}));
    const page = await context.newPage();
    activePage = page;
    const settings = await (await page.request.get(base + '/api/chat-settings')).json();
    if (!settings.web_search_enabled) {
      const saved = await page.request.put(base + '/api/chat-settings',
        {data:{web_search_enabled:true,revision:settings.revision}});
      assert.ok(saved.ok());
    }
    await page.goto(base);
    await openNewProject(page, expect);
    const projectTitle = '合成观测站 ' + label;
    await page.getByLabel('工作区名称').fill(projectTitle);
    await page.getByLabel('学习目标').fill('核对公告');
    const created = page.waitForResponse(r => new URL(r.url()).pathname === '/api/projects'
      && r.request().method() === 'POST');
    await page.getByRole('button', {name: '创建项目'}).click();
    const response = await created;
    assert.equal(response.status(), 201);
    const id = (await response.json()).id;
    const root = '/api/projects/' + id;
    await expect(page.getByRole('region', {name: projectTitle + ' 对话'})).toBeVisible();
    await confirmChatRecipient(page, expect);
    if (label === 'narrow') await openRail(page);
    const activities = page.getByRole('navigation', {name: '学习导航', exact: true})
      .getByRole('link', {name: '学习活动与作品', exact: true});
    await expect(activities).toBeVisible();
    await page.screenshot({path: join(artifacts, label + '-project-entry.png'), fullPage: true});
    await activities.click();
    await expect(page.getByRole('heading', {name: '学习活动与作品'})).toBeVisible();
    const createForm = page.getByRole('group', {name: '创建活动'});
    const history = page.getByRole('group', {name: '继续任务或打开作品'});
    const prompt = createForm.getByLabel('学习任务');
    const optIn = createForm.getByRole('checkbox', {name: '本轮允许网页检索'});
    const followupOptIn = history.getByRole('checkbox', {name: '本次追问允许网页检索'});
    const openAnswer = history.getByRole('button', {name: '打开资料问答内容'});
    const snapshot = history.getByRole('region', {name: '本轮网页来源快照'});
    await expect(createForm.getByRole('combobox')).toHaveValue('chat');
    await expect(optIn).toBeVisible();
    await expect(optIn).not.toBeChecked();
    const firstCount = searches.length;
    async function send(button, expectedWeb) {
      const result = page.waitForResponse(r => new URL(r.url()).pathname === root + '/runs/activity'
        && r.request().method() === 'POST');
      await button.click();
      const response = await result;
      assert.equal(response.status(), 202);
      const request = response.request().postDataJSON();
      assert.equal(request.activity, 'chat');
      assert.equal(request.tools.includes('web'), expectedWeb);
      const receipt = await response.json();
      const runId = receipt.run_id;
      assert.ok(receipt.task_id);
      const lookup = await page.request.get(base + root + '/runs/activity/receipts/' + request.request_id);
      assert.equal(lookup.status(), 200);
      assert.equal((await lookup.json()).task_id, receipt.task_id);
      let run;
      await expect.poll(async () => {
        const details = await page.request.get(base + root + '/activities/' + runId);
        assert.equal(details.status(), 200);
        run = await details.json();
        if (run.state === 'failed') throw Error('Fixed chat failed: ' + JSON.stringify(run).slice(0,550));
        return run.state;
      }, {timeout: 12000}).toBe('completed');
      await expect(page.getByLabel('已保存活动')).toHaveValue(runId);
      scenarios.push({label, runId, tools: request.tools, kind: run.output.kind,
        external_sources: run.output.external_sources ?? [], searches: searches.length - firstCount});
      return run;
    }
    const newTurn = async (text, allow) => {
      await prompt.fill(text + '？');
      await optIn.setChecked(allow);
      return send(createForm.getByRole('button', {name: '创建活动', exact: true}), allow);
    };
    const offline = await newTurn(query, false);
    assert.equal(searches.length, firstCount);
    assert.deepEqual(offline.output.external_sources ?? [], []);
    const online = await newTurn(query, true);
    assert.deepEqual(searches.slice(firstCount), [{query, mode: 'normal'}]);
    assert.equal(online.output.text, quote);
    assert.equal(online.output.external_sources.length, 1);
    const citation = online.output.external_sources[0];
    assert.equal(citation.title, title);
    assert.equal(citation.url, noticeUrl);
    assert.equal(citation.quote, quote);
    assert.equal(citation.version, createHash('sha256').update(quote).digest('hex'));
    assert.equal(citation.provider, 'web');
    await openAnswer.click();
    await expect(snapshot).toContainText(quote);
    const sourceLink = snapshot.getByRole('link', {name: title});
    await expect(sourceLink).toHaveAttribute('href', citation.url);
    await page.screenshot({path: join(artifacts, label + '-source.png'), fullPage: true});
    const dimensions = await page.evaluate(() => ({
      viewport: window.innerWidth, document: document.documentElement.scrollWidth,
    }));
    layouts.push({label, ...dimensions});
    assert.ok(dimensions.document <= dimensions.viewport,
      `Web citation exceeds viewport: ${JSON.stringify(dimensions)}`);
    const visitCount = visits.length;
    const popup = context.waitForEvent('page', {timeout: 5000});
    await sourceLink.click();
    const sourcePage = await popup;
    await expect(sourcePage.locator('body')).toHaveText(quote);
    assert.equal(visits.length, visitCount + 1);
    await sourcePage.close();
    await page.reload();
    await openAnswer.click();
    await expect(snapshot.getByRole('link', {name: title})).toHaveAttribute('href', citation.url);
    await expect(followupOptIn).not.toBeChecked();
    await history.getByRole('textbox', {name: '继续追问'}).fill('请仅使用本轮资料。');
    const followup = await send(history.getByRole('button', {name: '提交追问'}), false);
    assert.deepEqual(followup.output.external_sources ?? [], []);
    assert.equal(searches.length, firstCount + 1);
    await expect(snapshot).toHaveCount(0);
    await page.getByLabel('已保存活动').selectOption(online.id);
    await openAnswer.click();
    await expect(snapshot).toContainText(quote);
    await expect(followupOptIn).not.toBeChecked();
    await history.getByRole('textbox', {name: '继续追问'}).fill('这条公告几点开放？');
    await followupOptIn.check();
    const renewed = await send(history.getByRole('button', {name: '提交追问'}), true);
    assert.equal(searches.length, firstCount + 2);
    assert.equal(renewed.output.external_sources[0].quote, quote);
    await expect(followupOptIn).not.toBeChecked();
    for (const failure of ['empty', 'unavailable']) {
      mode = failure;
      const before = searches.length;
      const failed = await newTurn('检查网页状态 ' + failure, true);
      assert.equal(searches.length, before + 1);
      assert.deepEqual(failed.output.external_sources ?? [], []);
      assert.equal(failed.output.kind, 'insufficient_evidence');
      assert.match(failed.output.text, failure === 'empty' ? /网页.*(没有|不足)/ : /网页.*(不可用|失败|超时)/);
      await expect(history.getByText(failed.output.text, {exact: true})).toBeVisible();
      await expect(snapshot).toHaveCount(0);
    }
    await page.screenshot({path: join(artifacts, label + '-failure.png'), fullPage: true});
    await context.close();
    activePage = undefined;
  }
  console.log(JSON.stringify({result: 'passed', artifacts, scenarios: scenarios.length, searches, visits, layouts}));
} catch (error) {
  if (activePage) await activePage.screenshot({path: join(artifacts, 'failure.png')}).catch(() => {});
  console.error('Browser evidence:', artifacts);
  throw error;
} finally {
  await writeFile(join(artifacts, 'trace.json'), JSON.stringify({scenarios, searches, visits, layouts}, null, 2));
  await browser?.close();
  api.kill('SIGTERM');
  await closed;
  await new Promise(resolveClose => engine.close(resolveClose));
  await rm(data, {recursive: true, force: true});
}
