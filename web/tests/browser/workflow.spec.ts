import { expect, test } from '@playwright/test';
import { progressPage } from './runPage';

test('进度断线与刷新只续读，点击停止才结束原回合', async ({ page }) => {
  const project = { id: 'p', title: '地层观测', goal: '解释沉积顺序' };
  const answer = '底层先沉积。';
  const path = '/api/projects/p/runs/study';
  let submission = '';
  let starts = 0;
  let stops = 0;
  let dropped = false;
  let reloading = false;
  const reopenedCursors: number[] = [];

  await page.route('/api/**', async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const json = (data: unknown) => route.fulfill({ json: data });
    if (url.pathname === '/api/status') return json({ model_configured: true, model: 'test' });
    if (url.pathname === '/api/projects') return json([project]);
    if (url.pathname === '/api/projects/p/materials') return json([]);
    if (url.pathname === '/api/projects/p') {
      const turn = {
        id: 't1', submission_id: submission, state: stops ? 'failed' : 'running',
        answer, text: '', status: null, citations: [], stage: 'initial', prompt: '说明顺序。',
        material_ids: [], in_reply_to: null, error_code: stops ? 'canceled' : null,
      };
      return json({ project, objective: {id: 'goal', goal: project.goal}, study_state: 'awaiting_answer', stage: 'initial',
        prompt: turn.prompt, turns: starts ? [turn] : [], in_reply_to: null });
    }
    if (url.pathname === path && req.method() === 'POST') {
      starts++;
      submission = req.postDataJSON().submission_id;
      return route.fulfill({ status: 202, json: progressPage('study', 't1', ['running']) });
    }
    if (url.pathname === path + '/t1/cancel' && req.method() === 'POST') {
      stops++;
      return json(progressPage('study', 't1', ['running', 'canceled']));
    }
    if (url.pathname === path + '/t1' && req.method() === 'GET') {
      const after = Number(url.searchParams.get('after'));
      if (reloading) reopenedCursors.push(after);
      if (after === 1 && !dropped) {
        dropped = true;
        return route.abort('connectionreset');
      }
      return json(progressPage('study', 't1', stops ? ['running', 'canceled'] : ['running'], after));
    }
    return route.fulfill({ status: 404 });
  });

  await page.goto('/#/projects/p/study');
  await page.getByLabel('我的解释').fill(answer);
  await page.getByRole('button', { name: '提交解释' }).click();
  await expect(page.getByRole('status').filter({ hasText: '正在执行' })).toContainText('1/1');
  await expect(page.getByRole('alert').filter({ hasText: '重连' })).toBeVisible();
  reloading = true;
  await page.reload();
  await expect(page.getByRole('status').filter({ hasText: '正在执行' })).toContainText('1/1');
  expect(reopenedCursors[0]).toBe(1);
  expect(stops).toBe(0);
  await page.getByRole('button', { name: '停止本轮' }).click();
  await expect(page.getByRole('status').filter({ hasText: '已取消' })).toContainText('2/2');
  expect(starts).toBe(1);
  expect(stops).toBe(1);
});

test('后台问答完成后先隐藏帮助，登记打开成功后才显示', async ({ page }) => {
  const project = { id: 'p', title: '地层', goal: '解释沉积顺序' };
  const answer = '先检查每层边界，再比较记录。';
  let ready = false;
  const deliveries: string[] = [];
  let acknowledgeOpen!: () => void;
  const opening = new Promise<void>(resolve => { acknowledgeOpen = resolve; });
  const job = () => ({
    id: 'chat1', activity: 'chat', prompt: '帮我读地层', state: ready ? 'completed' : 'queued',
    output: ready ? { kind: 'answer', text: answer, sources: [] } : {},
    material_ids: [], editions: {}, parent_run_id: null, source: null,
    question_id: null, objective_id: 'goal', session_id: 'session', attachment_ids: [], tools: ['materials'],
  });
  await page.route('/api/**', async route => {
    const url = new URL(route.request().url());
    const json = (data: unknown) => route.fulfill({ json: data });
    if (url.pathname === '/api/status') return json({ model_configured: true, model: 'test' });
    if (url.pathname === '/api/projects') return json([project]);
    if (url.pathname === '/api/projects/p')
      return json({ project, objective: { id: 'goal' }, study_state: 'awaiting_answer',
        stage: 'initial', prompt: '说明顺序。', turns: [], in_reply_to: null });
    if (url.pathname.endsWith('/materials')) return json([]);
    if (url.pathname.endsWith('/capabilities')) return json([{name:'chat',enabled:true,tools:['materials']}]);
    if (url.pathname.endsWith('/activities')) return json([job()]);
    if (url.pathname.endsWith('/activities/chat1')) return json(job());
    if (url.pathname.endsWith('/runs/activity/chat1')) {
      const after = Number(url.searchParams.get('after'));
      return json(progressPage('activity', 'chat1', ready ? ['queued', 'running', 'completed'] : ['queued'], after));
    }
    if (url.pathname.endsWith('/activities/chat1/display')) {
      const delivery = route.request().postDataJSON().delivery;
      deliveries.push(delivery);
      if (delivery === 'uncertain') await opening;
      return json({ id: 'lesson', delivery });
    }
    return route.fulfill({ status: 404 });
  });

  await page.goto('/#/projects/p/activities');
  await page.getByRole('link', { name: '我的作品', exact: true }).click();
  await expect(page).toHaveURL(/tab=works/);
  await page.getByLabel('已保存活动').selectOption('chat1');
  await expect(page.getByRole('status').filter({ hasText: '已排队' })).toBeVisible();
  ready = true;
  const open = page.getByRole('button', { name: '打开资料问答内容' });
  const text = page.getByText(answer, { exact: true });
  await expect(open).toBeVisible();
  await expect(text).toHaveCount(0);
  expect(deliveries).toEqual([]);
  try {
    await open.click();
    await expect.poll(() => deliveries).toEqual(['uncertain']);
    await expect(text).toHaveCount(0);
  } finally {
    acknowledgeOpen();
  }
  await expect(text).toBeVisible();
  await text.scrollIntoViewIfNeeded();
  await expect.poll(() => deliveries).toEqual(['uncertain', 'delivered']);
});

test('旧版交接标记在刷新后保留，选另一活动后读取其当前版', async ({ page }) => {
  const project = { id: 'p', title: '地层', goal: '核对观测条件' };
  const product = (id: string, revision: number) => ({
    id, revision, activity: 'research', prompt: id, state: 'completed', workflow_state: 'completed',
    output: { text: id + ' 的第 ' + revision + ' 版', sources: [] }, material_ids: [],
    editions: {}, parent_run_id: null, source: null, question_id: null, objective_id: 'goal',
    session_id: 'session', attachment_ids: [], tools: ['materials'],
  });
  await page.addInitScript(() => {
    if (!sessionStorage.getItem('legacy-seeded')) {
      sessionStorage.setItem('studyroute.activity.current.p', '旧报告');
      sessionStorage.setItem('studyroute.activity.revision.p', '2');
      sessionStorage.setItem('legacy-seeded', '1');
    }
  });
  await page.route('/api/**', async route => {
    const url = new URL(route.request().url());
    const path = decodeURIComponent(url.pathname);
    const json = (data: unknown) => route.fulfill({json: data});
    if (path === '/api/status') return json({ model_configured: true, model: 'test' });
    if (path === '/api/projects') return json([project]);
    if (path === '/api/projects/p') return json({project, objective: {id:'goal'}, turns: []});
    if (path.endsWith('/materials') || path.endsWith('/capabilities')) return json([]);
    if (path.endsWith('/activities')) return json([product('旧报告', 4), product('新报告', 3)]);
    const id = path.split('/').at(-1)!;
    if (path.includes('/runs/activity/')) {
      const after = Number(url.searchParams.get('after'));
      return json(progressPage('activity', id, ['queued', 'running', 'completed'], after));
    }
    if (path.includes('/activities/')) {
      const revision = Number(url.searchParams.get('revision')) || (id === '旧报告' ? 4 : 3);
      return json(product(id, revision));
    }
    return route.fulfill({status: 404});
  });
  await page.goto('/#/projects/p/activities');
  const pinned = page.getByText('旧报告 的第 2 版', {exact: true});
  await expect(pinned).toBeVisible();
  await page.reload();
  await expect(pinned).toBeVisible();
  await page.getByLabel('已保存活动').selectOption('新报告');
  const newest = page.getByText('新报告 的第 3 版', {exact: true});
  await expect(newest).toBeVisible();
  await page.reload();
  await expect(newest).toBeVisible();
});
