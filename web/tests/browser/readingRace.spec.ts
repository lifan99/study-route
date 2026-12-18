import { expect, test } from '@playwright/test';

test('F02 笔记回源不会改动另一工作区的页面，直接开笔记本也不登记隐藏阅读器', async ({ page }) => {
  const alpha = { id: 'p', title: '甲区', goal: '核对原文' };
  const beta = { id: 'q', title: '乙区', goal: '查看日历' };
  const pointer = { material_id: 'm', version: 'v1', unit: 1, passage_id: 'passage' };
  const material = { id: 'm', version: 'v1', name: '观测.txt', format: 'txt', pages: 1 };
  const note = { id: 'n1', revision: 2, title: '合成记录', blocks: [{ text: '观测的条件', source: pointer }] };
  const writes: { method: string; path: string }[] = [];
  let unitHits = 0, holdUnit = false, releaseUnit!: () => void, unitSeen!: () => void;
  const unitGate = new Promise<void>(resolve => { releaseUnit = resolve; });
  const unitStarted = new Promise<void>(resolve => { unitSeen = resolve; });
  const snapshot = (project: typeof alpha) => ({
    project, objective: { id: 'goal', goal: project.goal }, study_state: 'awaiting_answer',
    stage: 'initial', prompt: project.goal, turns: [], in_reply_to: null,
  });
  await page.route(/^http:\/\/127\.0\.0\.1:4183\/api\//, async route => {
    const req = route.request(), url = new URL(req.url()), path = url.pathname, method = req.method();
    const json = (value: unknown) => route.fulfill({ json: value });
    const write = () => { if (method !== 'GET') writes.push({ method, path }); };
    if (path === '/api/status') return json({ model_configured: true, chat_model_configured: false });
    if (path === '/api/projects') return json([alpha, beta]);
    if (path === '/api/projects/p') return json(snapshot(alpha));
    if (path === '/api/projects/q') return json(snapshot(beta));
    if (path === '/api/projects/p/materials') return json([material]);
    if (path === '/api/projects/q/materials') return json([]);
    if (path.endsWith('/chats')) return json({ sessions: [], before: null });
    if (path === '/api/projects/p/reading' && method === 'GET') return json(pointer);
    if (path === '/api/projects/p/reading' && method === 'PUT') { write(); return json(pointer); }
    if (path === '/api/projects/p/reading/display') { write(); return json({ id: 'display-' + writes.length }); }
    if (path === '/api/projects/p/reading/extensions') return json([]);
    if (path === '/api/projects/p/annotations') return json([]);
    if (path === '/api/projects/p/notes') return json([note]);
    if (path === '/api/projects/p/materials/m/versions/v1/units/1') {
      unitHits++;
      if (holdUnit) {
        unitSeen();
        await unitGate;
      }
      return route.fulfill({ json: { id: 'unit', blocks: [{ id: 'passage', text: '观测正文：纸轮登记为青六。' }] } }).catch(() => undefined);
    }
    if (path === '/api/projects/q/organizer') return json({
      entries: [], references: [], imports: [], memories: [], settings: { style: 'standard', week_start: 1 },
    });
    if (path === '/api/projects/q/operations') return json({ usage: {}, turns: {}, modules: [], version: { source_sha256: '', web_sha256: null } });
    if (path === '/api/projects/q/activities') return json([]);
    return route.fulfill({ status: 404 });
  });

  await page.goto('/#/projects/p/library');
  await expect(page.getByRole('combobox', { name: '阅读材料', exact: true })).toHaveValue('m.v1');
  await expect.poll(() => writes.filter(w => w.method !== 'GET').length).toBeGreaterThanOrEqual(2);
  expect(unitHits).toBe(1);
  await page.getByRole('link', { name: '笔记本', exact: true }).click();
  await page.getByLabel('笔记页').selectOption('n1');
  const source = page.locator('.notebook-source').first();
  await expect(source).toBeVisible();
  holdUnit = true;
  await source.click();
  await unitStarted;
  await page.goto(new URL('/#/projects/q/organizer?tab=calendar', page.url()).href);
  await expect(page.locator('.organizer-calendar')).toBeVisible();
  const target = page.url(), afterSide = writes.length;
  releaseUnit();
  holdUnit = false;
  await page.waitForTimeout(750);
  expect(page.url()).toBe(target);
  await expect(page.locator('.organizer-calendar')).toBeVisible();
  expect(writes.slice(afterSide).filter(w => w.path.startsWith('/api/projects/p/'))).toEqual([]);
  expect(unitHits).toBe(2);

  const beforeHidden = writes.length;
  await page.goto(new URL('/#/projects/p/library?tab=notebook', page.url()).href);
  await expect(page.locator('.notebook-pane')).toBeVisible();
  await page.waitForTimeout(750);
  expect(writes.slice(beforeHidden)).toEqual([]);
  expect(unitHits).toBe(2);

  const beforeRestore = writes.filter(w => w.path === '/api/projects/p/reading' && w.method === 'PUT').length;
  await page.getByRole('link', { name: '阅读材料', exact: true }).click();
  await expect(page.getByRole('combobox', { name: '阅读材料', exact: true })).toHaveValue('m.v1');
  await expect.poll(() => writes.filter(w => w.path === '/api/projects/p/reading' && w.method === 'PUT').length).toBeGreaterThan(beforeRestore);
  expect(unitHits).toBe(3);
  await expect(page.getByText('观测正文：纸轮登记为青六。', { exact: true })).toBeVisible();
});
