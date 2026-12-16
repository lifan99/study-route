import { expect, test } from '@playwright/test';
import { progressPage } from './runPage';

const archive = {
  id: 'saved', activity: 'chat', state: 'completed', prompt: '旧问题', session_id: 's',
  material_ids: [], editions: {}, attachment_ids: [], tools: ['materials', 'web'],
  output: { kind: 'answer', text: '历史回答', sources: [], external_sources: [
    { title: '站点记录', quote: '当日已归档。', url: 'https://source.example/archive', version: '5170072db42b5841d6a2f1bc2e960dca84592cb4bab27e6caebb4839b32a6935', provider: 'searxng' },
    { title: '无法打开的旧址', quote: '仍可读取摘录。', url: 'file:///tmp/archive', version: 'v1', provider: 'archive' },
  ] },
};
test('问答逐轮选择网页；送达不明的同一请求重用编号，成功后清除选择', async ({page}) => {
  const sent: {tools: string[]; memory?: boolean; web_requested: boolean; request_id: string; parent_run_id?: string}[] = [];
  const webOnly = {...archive, id:'webOnly', prompt:'历史纯网页回合', tools:['web']};
  const projects = ['p', 'q'].map(id => ({id, title: id, goal: '核对来源'}));
  await page.route('/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    const json = (value: unknown) => route.fulfill({json: value});
    if (path === '/api/status') return json({model_configured: true, model: 'fixed'});
    if (path === '/api/projects') return json(projects);
    if (/^\/api\/projects\/(p|q)$/.test(path))
      return json({project: projects.find(p => path.endsWith(p.id)), objective: {id:'goal'}, turns: []});
    if (path.endsWith('/capabilities')) return json([{name:'chat', enabled:true, tools:['materials','web']}]);
    if (path.endsWith('/materials')) return json([]);
    if (path.endsWith('/activities')) return json([archive, webOnly]);
    if (path.endsWith('/activities/saved')) return json(archive);
    if (path.endsWith('/activities/webOnly')) return json(webOnly);
    if (path.endsWith('/runs/activity/webOnly')) return json(progressPage('activity','webOnly',['completed'],1));
    if (path.endsWith('/runs/activity')) {
      sent.push(route.request().postDataJSON());
      if (sent.length === 1) return route.abort('connectionreset');
      return json(progressPage('activity', 'saved', ['completed']));
    }
    if (path.endsWith('/runs/activity/saved')) return json(progressPage('activity', 'saved', ['completed'], 1));
    return route.fulfill({status: 404});
  });
  await page.goto('/#/projects/p/activities');
  const create = page.getByRole('checkbox', {name:'本轮允许网页检索'});
  await expect(create).not.toBeChecked();
  const memory = page.getByRole('checkbox', {name:'本轮允许使用记忆'});
  await expect(memory).toBeChecked();
  await memory.uncheck();
  await create.check();
  await page.getByLabel('学习任务').fill('公开问题');
  const send = page.getByRole('button', {name:'创建活动', exact:true});
  await send.click();
  await expect(page.getByRole('alert').filter({hasText:'连接中断'})).toBeVisible();
  const recovery = page.getByRole('group', {name:'上一条聊天发送'});
  await recovery.getByRole('button', {name:'查找上一条'}).click();
  const resend = recovery.getByRole('button', {name:'按原编号补交'});
  await expect(resend).toBeEnabled();
  expect(sent).toHaveLength(1);
  await resend.click();
  const follow = page.getByRole('checkbox', {name:'本次追问允许网页检索'});
  await expect(follow).not.toBeChecked();
  await expect(create).not.toBeChecked();
  expect(sent[1].tools).toEqual(['materials','web']);
  expect(sent[1].web_requested).toBe(true);
  expect(sent[1].memory).toBe(false);
  expect(sent[0].memory).toBe(false);
  await expect(memory).toBeChecked();
  expect(sent[1].request_id).toBe(sent[0].request_id);
  await page.getByLabel('继续追问').fill('本地问题');
  await page.getByRole('button', {name:'提交追问'}).click();
  await expect.poll(() => sent.length).toBe(3);
  expect(sent[2].tools).toEqual(['materials']);
  expect(sent[2].web_requested).toBe(false);
  expect(sent[2].parent_run_id).toBe('saved');
  expect(sent[2].memory).toBeUndefined();
  await page.getByRole('checkbox', {name:'本次追问允许使用记忆'}).uncheck();
  await follow.check();
  await page.getByLabel('继续追问').fill('新的公开问题');
  await page.getByRole('button', {name:'提交追问'}).click();
  await expect.poll(() => sent.length).toBe(4);
  expect(sent[3].tools).toEqual(['materials','web']);
  expect(sent[3].memory).toBe(false);
  await expect(follow).not.toBeChecked();
  await page.getByRole('checkbox', {name:'重新生成时允许使用记忆'}).uncheck();
  await page.getByRole('button', {name:'重新生成一份'}).click();
  await expect.poll(() => sent.length).toBe(5);
  expect(sent[4].memory).toBe(false);
  expect(sent[4].tools).toEqual(['materials']);
  await page.getByLabel('已保存活动').selectOption('webOnly');
  await page.getByLabel('继续追问').fill('保留原范围');
  await page.getByRole('button', {name:'提交追问'}).click();
  await expect.poll(() => sent.length).toBe(6);
  expect(sent[5].tools).toEqual([]);
  await create.check();
  await page.evaluate(() => { location.hash = '/projects/q/activities'; });
  await expect(create).not.toBeChecked();
});

test('重开旧问答显示原网页摘录，缺少当前配置时仍可复核', async ({page}) => {
  await page.setViewportSize({width:390, height:844});
  const project = {id:'p', title:'材料', goal:'核对'};
  const local = {...archive, id:'local', output:{kind:'answer', text:'依据已选材料作答。', sources:[],
    web_notice:'网页检索暂时不可用。', external_sources:[]}};
  await page.route('/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    const json = (value: unknown) => route.fulfill({json:value});
    if (path === '/api/status') return json({model_configured:true, model:'fixed'});
    if (path === '/api/projects') return json([project]);
    if (path === '/api/projects/p') return json({project, objective:{id:'g'}, turns:[]});
    if (path.endsWith('/capabilities')) return json([{name:'chat', enabled:true, tools:['materials']}]);
    if (path.endsWith('/activities')) return json([archive, local]);
    if (path.endsWith('/activities/saved')) return json(archive);
    if (path.endsWith('/activities/local')) return json(local);
    if (path.endsWith('/runs/activity/local')) return json(progressPage('activity','local',['completed'],1));
    if (path.endsWith('/materials')) return json([]);
    if (path.endsWith('/runs/activity/saved')) return json(progressPage('activity','saved',['completed'],1));
    return route.fulfill({status:404});
  });
  await page.goto('/#/projects/p/activities');
  await expect(page.getByText(/未配置网页检索/).first()).toBeVisible();
  await expect(page.getByRole('checkbox', {name:'本轮允许网页检索'})).toHaveCount(0);
  await page.getByLabel('已保存活动').selectOption('saved');
  const sources = page.getByRole('region', {name:'本轮网页来源快照'});
  await expect(sources.getByRole('link', {name:'站点记录'})).toHaveAttribute('href', 'https://source.example/archive');
  await expect(sources).toContainText('当日已归档。');
  await expect(sources).toContainText('searxng');
  await expect(sources).toContainText(archive.output.external_sources[0].version);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);
  await expect(sources).toContainText('仍可读取摘录。');
  await expect(sources.getByRole('link')).toHaveCount(1);
  await page.getByLabel('已保存活动').selectOption('local');
  await expect(page.getByText(local.output.text, {exact:true})).toBeVisible();
  await expect(page.getByText(local.output.web_notice, {exact:true})).toBeVisible();
  await expect(sources).toHaveCount(0);
});
