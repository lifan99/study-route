import { expect, test } from '@playwright/test';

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
