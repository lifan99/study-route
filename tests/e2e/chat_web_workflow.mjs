// Real FastAPI, temporary SQLite, production UI, fixed model and loopback SearXNG HTTP.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { once } from 'node:events';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';

const repo = fileURLToPath(new URL('../../', import.meta.url));
const { chromium, expect } = createRequire(join(repo, 'web/package.json'))('@playwright/test');
const artifacts = process.argv[2] ? resolve(process.argv[2]) : await mkdtemp(join(tmpdir(), 'chat-web-evidence-'));
await mkdir(artifacts, {recursive: true});
const data = await mkdtemp(join(tmpdir(), 'zhibu-chat-web-data-'));
const quote = '回环观测站今天开馆时间为九点。';
const title = '回环观测站公告';
const query = '观测站今天几点开放？';
const searches = [];
const visits = [];
const scenarios = [];
const layouts = [];
let mode = 'normal';
const engine = createServer((req, res) => {
  const url = new URL(req.url, 'http://localhost');
  if (url.pathname === '/notice') {
    visits.push(url.pathname);
    res.writeHead(200, {'content-type': 'text/plain; charset=utf-8'});
    res.end(quote);
    return;
  }
  if (url.pathname !== '/search' || url.searchParams.get('format') !== 'json') {
    res.writeHead(404).end();
    return;
  }
  searches.push({query: url.searchParams.get('q'), mode});
  if (mode === 'unavailable') {
    res.writeHead(503).end();
    return;
  }
  const rows = mode === 'empty' ? [] : [{title, url: engineUrl + '/notice', content: quote}];
  res.writeHead(200, {'content-type': 'application/json'});
  res.end(JSON.stringify({results: rows}));
});
engine.listen(0, '127.0.0.1');
await once(engine, 'listening');
const engineUrl = 'http://127.0.0.1:' + engine.address().port;
const api = spawn(process.env.ZHIBU_PYTHON || join(repo, '.venv/bin/python'), [
  '-B', join(repo, 'tests/e2e/chat_web_fixture.py'), data, engineUrl,
], {cwd: repo, env: {PATH: '/usr/bin:/bin', LANG: 'C.UTF-8', HOME: data,
  PYTHONPATH: join(repo, 'src'), ZHIBU_WEB_DIR: process.env.ZHIBU_WEB_DIR || join(repo, 'web/dist')},
  stdio: ['ignore', 'pipe', 'inherit']});
const closed = once(api, 'exit');
let browser;
let activePage;
try {
  const {value: base} = await createInterface({input: api.stdout})[Symbol.asyncIterator]().next();
  assert.match(base || '', /^http:\/\/127\.0\.0\.1:\d+$/);
  browser = await chromium.launch({
    headless: true, chromiumSandbox: true,
    ...(process.env.ZHIBU_CHROME ? {executablePath: process.env.ZHIBU_CHROME} : {}),
  });
  for (const [label, viewport] of [['desktop', {width: 1280, height: 800}], ['narrow', {width: 390, height: 844}]]) {
    mode = 'normal';
    const context = await browser.newContext({viewport});
    await context.route(url => ![base, engineUrl].includes(url.origin),
      route => route.abort('blockedbyclient'));
    const page = await context.newPage();
    activePage = page;
    await page.goto(base);
    await page.getByRole('navigation', {name: '当前位置'}).getByRole('link', {name: '新建学习活动'}).click();
    const projectTitle = '合成观测站 ' + label;
    await page.getByLabel('项目名称').fill(projectTitle);
    await page.getByLabel('学习目标').fill('核对公告');
    const created = page.waitForResponse(r => new URL(r.url()).pathname === '/api/projects'
      && r.request().method() === 'POST');
    await page.getByRole('button', {name: '创建项目'}).click();
    const response = await created;
    assert.equal(response.status(), 201);
    const id = (await response.json()).id;
    const root = '/api/projects/' + id;
    await expect(page.getByRole('heading', {name: projectTitle})).toBeVisible();
    const activities = page.getByRole('navigation', {name: '聊天导航', exact: true})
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
      const runId = (await response.json()).run_id;
      let run;
      await expect.poll(async () => {
        const details = await page.request.get(base + root + '/activities/' + runId);
        assert.equal(details.status(), 200);
        run = await details.json();
        return run.state;
      }, {timeout: 12000}).toBe('completed');
      await expect(page.getByLabel('已保存活动')).toHaveValue(runId);
      scenarios.push({label, runId, tools: request.tools, kind: run.output.kind,
        external_sources: run.output.external_sources ?? [], searches: searches.length - firstCount});
      return run;
    }
    const newTurn = async (text, allow) => {
      await prompt.fill(text);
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
    assert.equal(citation.url, engineUrl + '/notice');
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
