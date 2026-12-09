import { expect, test } from '@playwright/test';
import { progressPage } from './runPage';

test('会话记住模型支持的档位，重载后发给普通问答而不混入其他项目', async ({page}) => {
  const sent: Record<string, unknown>[] = [];
  const job = {
    id: 'saved', activity: 'chat', state: 'completed', prompt: '此前的问答',
    session_id: 'older-session', material_ids: [], editions: {}, attachment_ids: [],
    tools: ['materials'], output: { kind: 'answer', text: '合成结果', sources: [] },
  };
  const oldWeb = { ...job, id: 'oldWeb', tools: ['materials', 'web'] };
  const projects = ['p', 'q'].map(id => ({id, title: id, goal: '核对思考选项'}));
  await page.route('/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    const json = (value: unknown) => route.fulfill({json: value});
    if (path === '/api/status') return json({model_configured: true, model: 'fixed'});
    if (path === '/api/projects') return json(projects);
    if (/^\/api\/projects\/(p|q)$/.test(path))
      return json({project: projects.find(p => path.endsWith(p.id)), objective: {id:'goal'}, turns: []});
    if (path.endsWith('/capabilities')) return json([{
      name: 'chat', enabled: true, tools: ['materials', 'web'],
      ...(path.includes('/p/') ? {reasoning_efforts: ['off', 'high']} : {}),
    }]);
    if (path.endsWith('/materials')) return json([]);
    if (path.endsWith('/activities')) return json([job, oldWeb]);
    if (path.endsWith('/runs/activity') && route.request().method() === 'POST') {
      sent.push(route.request().postDataJSON());
      return json(progressPage('activity','saved',['completed']));
    }
    if (path.endsWith('/runs/activity/saved')) return json(progressPage('activity','saved',['completed'],1));
    if (path.endsWith('/activities/saved')) return json(job);
    if (path.endsWith('/activities/oldWeb')) return json(oldWeb);
    if (path.endsWith('/runs/activity/oldWeb')) return json(progressPage('activity','oldWeb',['completed'],1));
    return route.fulfill({status:404});
  });
  await page.goto('/#/projects/p/activities');
  const effort = page.getByRole('combobox', {name:'思考档位', exact:true});
  await expect(effort.locator('option')).toHaveText(['自动（模型默认）', '关闭', '高']);
  await effort.selectOption('high');
  await page.reload();
  await expect(effort).toHaveValue('high');
  await page.getByLabel('学习任务').fill('合成资料问答');
  await page.getByRole('button', {name:'创建活动', exact:true}).click();
  await expect.poll(() => sent.length).toBe(1);
  expect(sent[0].reasoning_effort).toBe('high');
  const follow = page.getByRole('combobox', {name:'追问思考档位', exact:true});
  await expect(follow).toHaveValue('auto');
  await follow.selectOption('off');
  await page.getByLabel('继续追问').fill('换个问法');
  await page.getByRole('button', {name:'提交追问'}).click();
  await expect.poll(() => sent.length).toBe(2);
  expect(sent[1].reasoning_effort).toBe('off');
  expect(sent[1].session_id).toBe('older-session');
  const web = page.getByRole('checkbox', {name:'本轮允许网页检索'});
  await web.check();
  await expect(effort).toHaveCount(0);
  await page.getByLabel('学习任务').fill('走旧网页问答');
  await page.getByRole('button', {name:'创建活动', exact:true}).click();
  await expect.poll(() => sent.length).toBe(3);
  expect(sent[2]).not.toHaveProperty('reasoning_effort');
  await page.getByLabel('已保存活动').selectOption('oldWeb');
  await expect(page.getByLabel('继续追问')).toBeVisible();
  await expect(follow).toHaveCount(0);
  await page.getByLabel('继续追问').fill('在旧网页会话中继续');
  await page.getByRole('button', {name:'提交追问'}).click();
  await expect.poll(() => sent.length).toBe(4);
  expect(sent[3]).not.toHaveProperty('reasoning_effort');
  await page.goto('/#/projects/q/activities');
  await expect(effort).toHaveCount(0);
});
