import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {mkdtemp, readFile, rm, writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {createRequire} from 'node:module';
import {join} from 'node:path';
import {createInterface} from 'node:readline';
import {fileURLToPath} from 'node:url';

const repo = fileURLToPath(new URL('../../', import.meta.url));
const {chromium, expect} = createRequire(join(repo, 'web/package.json'))('@playwright/test');
const data = await mkdtemp(join(tmpdir(), 'study-route-book-'));
const calls = () => readFile(join(data, 'chapter-calls'), 'utf8')
  .then(txt => txt.trim().split('\n'), e => e.code === 'ENOENT' ? [] : Promise.reject(e));
const server = spawn(process.env.STUDYROUTE_PYTHON || join(repo, '.venv/bin/python'),
  ['-B', join(repo, 'tests/e2e/book_fixture.py'), data], {
    cwd: repo,
    env: {...process.env, PYTHONPATH: join(repo, 'src'), STUDYROUTE_WEB_DIR: join(repo, 'web/dist')},
    stdio: ['ignore', 'pipe', 'inherit'],
  });
const closed = once(server, 'exit');
let browser;
try {
  const {value: base} = await createInterface({input: server.stdout})[Symbol.asyncIterator]().next();
  assert.match(base || '', /^http:\/\/127\.0\.0\.1:\d+$/);
  browser = await chromium.launch({headless: true, chromiumSandbox: true});
  const context = await browser.newContext();
  context.setDefaultTimeout(12000);
  await context.route(url => url.origin !== base, route => route.abort('blockedbyclient'));
  const make = await context.request.post(base + '/api/projects', {
    data: {title: '色彩', goal: '比较色彩'},
  });
  assert.equal(make.status(), 201);
  const {id: pid} = await make.json();
  const api = base + '/api/projects/' + pid;
  const upload = await context.request.post(api + '/materials', {multipart: {file: {
    name: '色彩.txt', mimeType: 'text/plain',
    buffer: Buffer.from('紫色记录：花瓣呈紫色。\n\n红色记录：果实呈红色。'),
  }}});
  assert.equal(upload.status(), 201);
  const view = base + '/#/projects/' + pid + '/activities';
  let page = await context.newPage();
  await page.goto(view);
  const button = name => page.getByRole('button', {name, exact:true});
  const group = page.getByRole('group', {name:'创建活动'});
  await group.getByRole('combobox').selectOption('book');
  await page.getByLabel('学习任务').fill('比较紫色和红色记录');
  await group.getByRole('checkbox', {name:'色彩.txt'}).check();
  const [created] = await Promise.all([
    page.waitForResponse(r => r.url() === api + '/runs/activity' && r.request().method() === 'POST'),
    button('创建活动').click(),
  ]);
  assert.equal(created.status(), 202, await created.text());
  const {run_id:id} = await created.json();
  const detail = async () => (await context.request.get(api + '/activities/' + id)).json();
  const run = async () => (await context.request.get(api + '/runs/activity/' + id)).json();
  const state = want => expect.poll(async () => (await run()).state).toBe(want);
  await button('确认提案 · 比较紫色和红色记录').click();
  await expect(button('确认目录')).toBeVisible();
  assert.deepEqual(await calls(), []);
  await page.getByText('选材探索与原文样本', {exact:true}).click();
  await expect(page.getByRole('link', {name:/色彩\.txt/}).first()).toBeVisible();
  await button('确认目录').click();
  await expect.poll(calls).toEqual(['紫色记录']);
  await page.close();
  await writeFile(join(data,'reader-closed'), '');
  await state('partial');
  const original = (await detail()).output.chapters[1];
  page = await context.newPage();
  await page.goto(view);
  await page.getByLabel('已保存活动').selectOption(id);
  await expect(page.getByText('本章生成服务暂不可用。', {exact:true})).toBeVisible();
  await expect(button('本章检查题')).toHaveCount(0);
  await page.getByLabel('当前教材章节').selectOption('1');
  await button('打开制作教材内容').click();
  await expect(page.getByText('正文：红色记录', {exact:true})).toBeVisible();
  await page.reload();
  await expect(page.getByLabel('当前教材章节')).toHaveValue('1');
  await writeFile(join(data, 'repaired'), '');
  await button('仅重试失败章节').click();
  await state('completed');
  await expect(page.getByLabel('当前教材章节')).toHaveValue('1');
  assert.deepEqual((await detail()).output.chapters[1], original);
  assert.deepEqual(await calls(), ['紫色记录', '红色记录', '紫色记录']);
  await button('打开制作教材内容').click();
  const article = page.locator('article').filter({hasText:'正文：红色记录'});
  await expect(article.getByRole('link', {name:/色彩\.txt/})).toBeVisible();
  const [quiz] = await Promise.all([
    page.waitForResponse(r => r.url().includes('/chapters/1/quizzes')),
    button('本章检查题').click(),
  ]);
  assert.equal(quiz.status(), 201, await quiz.text());
  const exportResponse = await context.request.get(api + '/activities/' + id + '/download?revision=1');
  assert.equal(exportResponse.status(), 200);
  assert.match(await exportResponse.text(), /正文：紫色记录/);
  console.log('WF-06 browser passed: confirmations, exploration, close, checkpoint, retry, source, quiz, export.');
} finally {
  await browser?.close();
  server.kill();
  await closed;
  await rm(data, {recursive:true, force:true});
}
