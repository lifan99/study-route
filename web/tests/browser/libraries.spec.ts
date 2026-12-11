import { expect, test } from '@playwright/test';
import { progressPage } from './runPage';

test('空会话在服务端保存选库，切换时晚到的回复不能串到新会话', async ({page}) => {
  const choices = new Map<string, {mode: string; library_ids: string[]}>();
  const releases: (() => void)[] = [];
  let delayOld = false;
  await page.route('/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    const json = (value: unknown) => route.fulfill({json: value});
    if (path === '/api/status') return json({model_configured: false});
    if (path === '/api/projects') return json([{id: 'p', title: '课程', goal: '离线验收'}]);
    if (path.endsWith('/capabilities') || path.endsWith('/materials')) return json([]);
    if (path.endsWith('/libraries')) return json({libraries: [{id:'a', name:'讲义'}, {id:'b', name:'笔记'}], default_library_ids:['a']});
    if (path.endsWith('/chats')) return json({sessions: ['old','new'].map(id => ({session_id:id, title:id})), before:null});
    if (path.includes('/chats/')) return json({messages:[], before:null, modern:true, can_send:false, send_blocker:'项目未获准使用模型。'});
    if (path.includes('/chat-library-selection/')) {
      const id = path.split('/').at(-1)!;
      if (route.request().method() === 'PUT') choices.set(id, route.request().postDataJSON());
      if (id === 'old' && delayOld) await new Promise<void>(resolve => releases.push(resolve));
      return json(choices.get(id) || {mode:'inherit', library_ids:[]});
    }
    return route.fulfill({status:404});
  });
  await page.goto('/#/projects/p/chat?session=old');
  const mode = page.getByLabel('选库方式');
  await expect(mode).toHaveValue('inherit');
  await expect(page.getByText('当前默认：讲义')).toBeVisible();
  await expect(page.getByText('项目未获准使用模型。')).toBeVisible();
  await mode.selectOption('selected');
  await page.getByLabel('讲义', {exact:true}).check();
  await page.getByLabel('笔记', {exact:true}).check();
  await page.getByRole('button', {name:'保存会话选库'}).click();
  await expect.poll(() => choices.get('old')).toEqual({mode:'selected', library_ids:['a','b']});
  await page.reload();
  await expect(page.getByLabel('笔记', {exact:true})).toBeChecked();
  await mode.selectOption('none');
  await page.getByRole('button', {name:'保存会话选库'}).click();
  await expect.poll(() => choices.get('old')).toEqual({mode:'none', library_ids:[]});
  await page.reload();
  await expect(mode).toHaveValue('none');
  delayOld = true;
  await page.reload();
  await expect.poll(() => releases.length).toBe(1);
  await page.getByLabel('聊天会话').selectOption('chat:new');
  await expect(mode).toHaveValue('inherit');
  releases[0]();
  await expect(page.getByLabel('聊天会话')).toHaveValue('chat:new');
  await expect(mode).toHaveValue('inherit');
});

test('活动追问和重新生成只重发明确选材的原版次，整库由服务端重新解析', async ({page}) => {
  const editions = Object.fromEntries(Array.from({length:33}, (_, i) => ['file-' + i, 'version-' + i]));
  const project = {id:'p', title:'项目', goal:'复核选材'};
  const library = {id:'library', session_id:'s', prompt:'第 33 份资料', activity:'chat', tools:['materials'],
    state:'completed', editions, material_ids:[], attachment_ids:[], output:{kind:'answer', text:'库内已找到', sources:[]}};
  const single = {...library, id:'single', material_ids:['file-32'], editions:{'file-32':'version-32'}};
  const sent: {editions:Record<string,string>; material_ids:string[]; parent_run_id?:string}[] = [];
  await page.route('/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    const json = (value:unknown) => route.fulfill({json:value});
    if (path === '/api/status') return json({model_configured:true});
    if (path === '/api/projects') return json([project]);
    if (path === '/api/projects/p') return json({project,objective:{id:'goal'},turns:[]});
    if (path.endsWith('/capabilities')) return json([{name:'chat',enabled:true,tools:['materials']}]);
    if (path.endsWith('/materials')) return json([{id:'file-32',name:'讲义',version:'different-current-version'}]);
    if (path.endsWith('/activities')) return json([library, single]);
    if (path.endsWith('/activities/library')) return json(library);
    if (path.endsWith('/activities/single')) return json(single);
    if (path.endsWith('/runs/activity') && route.request().method() === 'POST') {
      sent.push(route.request().postDataJSON());
      return json(progressPage('activity','library',['completed']));
    }
    if (path.includes('/runs/activity/')) return json(progressPage('activity',path.split('/').at(-1)!,['completed'],1));
    return route.fulfill({status:404});
  });
  await page.goto('/#/projects/p/activities?run=library');
  await page.getByLabel('继续追问').fill('再解释一下');
  await page.getByRole('button',{name:'提交追问'}).click();
  await expect.poll(() => sent.length).toBe(1);
  expect(sent[0]).toMatchObject({parent_run_id:'library', material_ids:[], editions:{}});
  expect(Object.keys(sent[0].editions)).toHaveLength(0);
  await page.getByRole('button',{name:'重新生成一份'}).click();
  await expect.poll(() => sent.length).toBe(2);
  expect(sent[1].editions).toEqual({});
  await page.getByLabel('已保存活动').selectOption('single');
  await page.getByLabel('继续追问').fill('回到原版');
  await page.getByRole('button',{name:'提交追问'}).click();
  await expect.poll(() => sent.length).toBe(3);
  expect(sent[2]).toMatchObject({parent_run_id:'single', material_ids:['file-32'], editions:{'file-32':'version-32'}});
});
