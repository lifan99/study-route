import { expect, test, type Page } from '@playwright/test';

const chat = '#/projects/p/chat?session=kept-session&message=reply-1';
const settings = (returnTo: string) => '#/settings?' + new URLSearchParams({ return: returnTo });

async function fixture(page: Page, {
  baseAvailable = true,
  chatConfigured = false,
  teachingConfigured = true,
  modern = true,
  canSend = true,
  oldWeb = true,
  projectReadFails = false,
} = {}) {
  const calls: { method: string; path: string; search: string }[] = [];
  await page.route('/api/**', async route => {
    const { pathname: path, search } = new URL(route.request().url());
    const method = route.request().method();
    calls.push({ method, path, search });
    const json = (value: unknown) => route.fulfill({ json: value });
    if (method !== 'GET') return route.fulfill({ status: 405 });
    if (path === '/api/status') return baseAvailable
      ? json({ model_configured: teachingConfigured, chat_model_configured: chatConfigured, model: 'base-demo', message: '不显示服务端状态原文' })
      : route.fulfill({ status: 503 });
    if (path === '/api/projects') return json([{ id: 'p', title: '我的项目', goal: '验证设置' }]);
    if (path === '/api/projects/p/capabilities') return projectReadFails
      ? route.fulfill({ status: 403 })
      : json([{ name: 'chat', enabled: true, tools: oldWeb ? ['materials', 'web'] : ['materials'] }]);
    if (path === '/api/projects/p/learning-home') return json({ paths: [], next: null, last: null });
    if (path === '/api/projects/p/materials') return json([]);
    if (path === '/api/projects/p/chats') return json({
      sessions: [{ session_id: 'kept-session', legacy_id: null, title: '要保留的会话' }], before: null,
    });
    if (path === '/api/projects/p/chats/kept-session') {
      if (projectReadFails) return route.fulfill({ status: 403 });
      return json({
        modern, can_send: canSend, before: null,
        messages: search === '?before=1' ? [] : [{
          id: 'reply-1', request_id: 'request-1', prompt: '原来的问题', text: '保留这段聊天',
          state: 'completed', reason: '', retrieval: {status: 'not_used'}, sources: [],
          web_sources: [], clarifications: [], editions: {}, engine: 2, can_link: false,
        }],
      });
    }
    return route.fulfill({ status: 404 });
  });
  return calls;
}

test('从引导学习打开设置并刷新，返回后仍能回到原聊天消息', async ({ page }) => {
  const calls = await fixture(page);
  await page.goto('/' + chat);
  await expect(page.getByText('保留这段聊天')).toBeVisible();
  await page.getByRole('navigation', { name: '学习导航' }).getByRole('link', { name: '引导学习' }).click();
  const backToChat = page.getByRole('link', { name: '回到对话' });
  await expect(backToChat).toHaveAttribute('href', chat);

  const learning = '#/projects/p/learn?' + new URLSearchParams({
    fromProject: 'p', fromSession: 'kept-session', fromMessage: 'reply-1',
  });
  calls.length = 0;
  await page.locator('.rail-footer').getByRole('link', { name: '设置' }).click();
  await expect(page.getByRole('heading', { name: '设置', exact: true })).toBeVisible();
  await page.reload();
  await page.getByRole('link', { name: '返回原项目' }).click();
  await expect(page).toHaveURL(url => url.hash === learning);
  await expect(backToChat).toHaveAttribute('href', chat);
  const chatReads = calls.filter(call => call.path.includes('/chats'));
  expect(chatReads.length).toBeGreaterThan(0);
  expect(chatReads.every(call => call.method === 'GET' && call.path === '/api/projects/p/chats')).toBe(true);
  await backToChat.click();
  await expect(page).toHaveURL(url => url.hash === chat);
  await expect(page.locator('#chat-message-reply-1')).toBeFocused();
  expect(calls.every(call => call.method === 'GET')).toBe(true);
});

for (const completed of [false, true]) {
  test(`从新建路径经设置返回，再从${completed ? '记录' : '学习'}快捷入口回到旧聊天`, async ({ page }) => {
    await fixture(page);
    const project = {id: 'p', title: '我的项目', goal: '验证设置'};
    await page.route('**/api/projects/p', route => route.fulfill({json: {
      project, objective: {id: 'g', goal: '复习'}, turns: [], study_state: completed ? 'completed' : 'awaiting_answer', prompt: '原题',
    }}));
    await page.goto('/' + chat);
    await page.getByRole('link', {name: '从这条消息去学习'}).click();
    await page.getByRole('link', {name: '新建学习', exact: true}).click();
    const editor = page.getByRole('group', {name: '编辑路径'});
    await expect(editor).toBeVisible();
    await page.locator('.rail-settings').click();
    await page.getByRole('link', {name: '返回原项目'}).click();
    await expect(editor).toBeVisible();
    await page.getByRole('link', {name: completed ? '回看学习记录' : '开始学习'}).click();
    await page.getByRole('link', {name: '回到对话'}).click();
    await expect(page.locator('#chat-message-reply-1')).toBeFocused();
  });
}

test('从已有试卷进入复习作答，再返回原聊天消息', async ({ page }) => {
  await fixture(page);
  const project = {id: 'p', title: '我的项目', goal: '验证设置'};
  const objective = {id: 'g', goal: '复习'};
  await page.route('**/api/projects/p{,?*}', route => route.fulfill({json: {project, objective, turns: [], prompt: '原题'}}));
  await page.route('**/paths', route => route.fulfill({json: {active_path_id: 'a', paths: []}}));
  await page.route('**/objectives', route => route.fulfill({json: [objective]}));
  await page.route('**/queue', route => route.fulfill({json: {reviews: [{objective_id: 'g', attempt_ids: []}]}}));
  await page.route('**/quizzes', route => route.fulfill({json: [{id:'paper', objective_id:'g', material_ids: [], questions: [{question_id:'card', objective_id:'g', question_type:'short_answer', prompt:'复习题'}]}]}));
  await page.route('**/questions', route => route.fulfill({json: {}}));
  await page.route('**/practice/mistakes', route => route.fulfill({json: []}));
  await page.goto('/#/projects/p/practice?fromProject=p&fromSession=kept-session&fromMessage=reply-1');
  await page.getByRole('button', {name: '进入复习作答'}).click();
  await expect(page.getByLabel('已保存题组')).toHaveValue('paper');
  await page.getByRole('link', {name: '回到对话'}).click();
  await expect(page.locator('#chat-message-reply-1')).toBeFocused();
});

test('设置仅保留同项目的学习来源，并过滤无关参数', async ({ page }) => {
  await fixture(page);
  const topic = '方向?大小 & 速度';
  const learn = '#/projects/p/learn';
  const origin = { fromProject: 'p', fromSession: 'kept-session', fromMessage: 'reply-1', topic };
  const safe = learn + '?' + new URLSearchParams(origin);
  const back = page.getByRole('link', { name: '返回原项目' });
  await page.goto('/' + settings(safe + '&unknown=1'));
  await expect(back).toHaveAttribute('href', safe);
  await page.goto('/' + settings(learn + '?' + new URLSearchParams({ ...origin, fromProject: 'elsewhere' })));
  await expect(back).toHaveAttribute('href', learn);
});

test('设置在侧栏模型状态旁，从聊天打开、刷新、返回均不更换会话或发起写请求', async ({ page }) => {
  const calls = await fixture(page);
  await page.goto('/' + chat);
  await expect(page.getByText('保留这段聊天')).toBeVisible();
  const footer = page.locator('.rail-footer');
  await expect(footer.getByText('教学模型已配置')).toBeVisible();
  await expect(footer.getByText('聊天模型待配置')).toBeVisible();
  const storage = () => page.evaluate(() => [JSON.stringify(localStorage), JSON.stringify(sessionStorage)]);
  const before = await storage();
  calls.length = 0;
  await footer.getByRole('link', { name: '设置' }).click();
  await expect(page).toHaveURL(url => url.hash === settings(chat));
  await expect(page.getByRole('heading', { name: '设置', exact: true })).toBeFocused();
  await expect(footer.getByRole('link', { name: '设置' })).toHaveAttribute('aria-current', 'page');
  const connection = page.getByRole('region', { name: '连接状态' });
  await expect(connection.getByText('教学模型', { exact: true })).toBeVisible();
  await expect(connection.getByText('base-demo')).toBeVisible();
  await expect(connection.locator('.settings-row').filter({has:page.getByText('聊天模型',{exact:true})})).toContainText('待配置');
  await expect(connection.getByText('新聊天 · 服务器标记可发送')).toBeVisible();
  await expect(page.getByText('不显示服务端状态原文')).toHaveCount(0);
  await expect(page.locator('main').getByRole('button')).toHaveCount(0);
  await expect(page.locator('main').locator('input, select, [role="switch"]')).toHaveCount(0);
  await page.getByRole('link', {name:'联网与看图', exact:true}).click();
  const tools = page.getByRole('region', { name: '联网与看图' });
  await expect(tools.getByText('新聊天尚未接入网页搜索')).toBeVisible();
  await expect(tools.getByText('活动页聊天的网页检索已启用')).toBeVisible();
  await page.getByRole('link', {name:'连接与授权', exact:true}).click();
  expect(calls).toEqual(expect.arrayContaining([
    { method: 'GET', path: '/api/projects/p/capabilities', search: '' },
    { method: 'GET', path: '/api/projects/p/chats/kept-session', search: '?before=1' },
  ]));
  expect(calls.every(call => call.method === 'GET')).toBe(true);
  expect(calls.filter(call => call.path.endsWith('/chats')).map(call => call.search)).toEqual(['']);
  expect(calls.filter(call => call.path.includes('/chats') && call.search === '?before=1')).toHaveLength(1);
  expect(await storage()).toEqual(before);
  await page.reload();
  await expect(connection.getByText('新聊天 · 服务器标记可发送')).toBeVisible();
  await page.getByRole('link', { name: '返回原项目' }).click();
  await expect(page).toHaveURL(url => url.hash === chat);
  await expect(page.getByText('保留这段聊天')).toBeVisible();
  expect(calls.every(call => call.method === 'GET')).toBe(true);
});

test('无有效项目时仅显示全局信息，拒绝外部或不存在的返回地址', async ({ page }) => {
  const calls = await fixture(page);
  await page.goto('/' + settings('https://example.invalid/'));
  const connection = page.getByRole('region', { name: '连接状态' });
  await expect(connection.getByText('已配置',{exact:true})).toBeVisible();
  await expect(connection.getByText('未选择项目')).toBeVisible();
  await page.getByRole('link', {name:'联网与看图', exact:true}).click();
  const tools = page.getByRole('region', { name: '联网与看图' });
  await expect(tools.getByText('新聊天尚未接入网页搜索')).toBeVisible();
  await expect(page.getByRole('link', { name: '返回原项目' })).toHaveCount(0);
  await expect(page.getByRole('link', { name: '返回全部学习' })).toHaveAttribute('href', '#/');
  await page.goto('/' + settings('#/projects/missing/chat?session=unknown'));
  await expect(connection.getByText('未选择项目')).toBeVisible();
  await expect(page.getByRole('link', { name: '返回原项目' })).toHaveCount(0);
  expect(calls.every(call => ['/api/status', '/api/projects', '/api/chat-settings', '/api/settings/vision'].includes(call.path))).toBe(true);
});

test('真实可读字段区分未确认、旧聊天和不可发送；移动端可访问且无横向溢出', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  const calls = await fixture(page, { modern: false, canSend: false, oldWeb: false });
  await page.goto('/#/');
  const menu = page.getByRole('button', { name: '打开导航' });
  await menu.click();
  await page.getByRole('link', { name: '设置' }).click();
  await expect(menu).toHaveAttribute('aria-expanded', 'false');
  await expect(page.getByRole('heading', { name: '设置', exact: true })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.goto('/' + settings('#/projects/p/activities?run=preserved-run'));
  const connection = page.getByRole('region', { name: '连接状态' });
  await expect(connection.getByText('未确认该项目的聊天状态')).toBeVisible();
  await expect(page.getByRole('link', { name: '返回原项目' })).toHaveAttribute('href', '#/projects/p/activities?run=preserved-run');
  await page.getByRole('link', { name: '联网与看图', exact: true }).click();
  await expect(page.getByText('活动页聊天的网页检索未启用')).toBeVisible();
  expect(calls.some(call => call.path.includes('/chats/') || call.search === '?before=1')).toBe(false);
  await page.goto('/' + settings(chat));
  await expect(connection.getByText('旧聊天 · 服务器标记暂不可发送')).toBeVisible();
  await page.getByRole('link', { name: '联网与看图', exact: true }).click();
  await expect(page.getByText('新聊天尚未接入网页搜索')).toBeVisible();
  expect(calls.every(call => call.method === 'GET')).toBe(true);
});

test('聊天单独配置时，教学状态与项目许可独立显示', async ({page}) => {
  await fixture(page,{chatConfigured:true,teachingConfigured:false,canSend:false});
  await page.goto('/' + settings(chat));
  const footer=page.locator('.rail-footer');
  await expect(footer.getByText('聊天模型已配置')).toBeVisible();
  await expect(footer.getByText('教学模型待配置')).toBeVisible();
  const connection=page.getByRole('region',{name:'连接状态'});
  await expect(connection.locator('.settings-row').filter({has:page.getByText('教学模型',{exact:true})})).toContainText('待配置');
  await expect(connection.locator('.settings-row').filter({has:page.getByText('聊天模型',{exact:true})})).toContainText('已配置');
  await expect(connection.getByText('新聊天 · 服务器标记暂不可发送')).toBeVisible();
});

test('读取失败不冒充已连接或未配置，设置页仍可返回', async ({ page }) => {
  const calls = await fixture(page, { baseAvailable: false, projectReadFails: true });
  await page.goto('/' + settings(chat));
  const connection = page.getByRole('region', { name: '连接状态' });
  await expect(connection.getByText('无法读取模型状态',{exact:true})).toHaveCount(2);
  await expect(connection.getByText('无法读取该项目的聊天状态')).toBeVisible();
  await page.getByRole('link', { name: '联网与看图', exact: true }).click();
  await expect(page.getByRole('region', { name: '联网与看图' }).getByText('无法读取活动页聊天的网页检索状态')).toBeVisible();
  await expect(page.getByText('新聊天尚未接入网页搜索')).toBeVisible();
  await expect(page.getByRole('link', { name: '返回原项目' })).toHaveAttribute('href', chat);
  expect(calls.every(call => call.method === 'GET')).toBe(true);
});


test('T01 根地址打开默认工作区，显式 #/ 进入全部工作区', async ({page}) => {
  await fixture(page);
  await page.route('/api/workspace-default', route => route.fulfill({json:{project_id:'p'}}));
  await page.goto('/');
  await expect(page).toHaveURL(/#\/projects\/p\/chat\?session=kept-session/);
  await page.goto('/#/');
  await expect(page.getByRole('heading', {name:'全部工作区', exact:true})).toBeVisible();
  await expect(page).toHaveURL(/#\/$/);
});

test('T16 导航对话框可用 Escape 关闭并归还焦点', async ({page}) => {
  await page.setViewportSize({width:390, height:844});
  await fixture(page);
  await page.goto('/#/');
  // With the modal rail open the main plane is inert, so target the toggle by its stable control class.
  const menu = page.locator('.workspace-menu-toggle');
  await menu.click();
  await expect(menu).toHaveAttribute('aria-expanded', 'true');
  await expect(page.locator('#workspace-rail')).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(menu).toHaveAttribute('aria-expanded', 'false');
  await expect(menu).toBeFocused();
  await expect(page.locator('#workspace-rail')).toBeHidden();
});

test('T01 未知工作区显示重试和全部工作区入口', async ({page}) => {
  await fixture(page);
  await page.goto('/#/projects/missing/chat');
  await expect(page.getByRole('heading', {name:'找不到这个工作区', exact:true})).toBeVisible();
  await expect(page.getByRole('button', {name:'重新读取'})).toBeVisible();
  await expect(page.getByRole('link', {name:'全部工作区'}).first()).toBeVisible();
});


test('F08 权限状态未知时教学偏好不可写，重新核对后可恢复', async ({page}) => {
  let healthy = false;
  const writes: {method:string; path:string; body:unknown}[] = [];
  const project = {id:'p', title:'甲区', goal:'阅读'};
  await page.route('/api/**', async route => {
    const req = route.request(), url = new URL(req.url()), path = url.pathname, method = req.method();
    const json = (value:unknown) => route.fulfill({json:value});
    if (method !== 'GET') writes.push({method, path, body:req.postDataJSON()});
    if (path === '/api/status') return healthy
      ? json({model_configured:true, chat_model_configured:false, model:'base-demo'})
      : route.fulfill({status:503, json:{detail:'状态暂不可用'}});
    if (path === '/api/projects') return json([project]);
    if (path === '/api/projects/p') return json({project, objective:{id:'g'}, turns:[]});
    if (path === '/api/projects/p/chats') return json({sessions:[{session_id:'s', title:'阅读笔记'}], before:null});
    if (path === '/api/projects/p/chats/s') return json({modern:true, can_send:true, messages:[], before:null});
    if (path.endsWith('/capabilities')) return json([{name:'chat', enabled:true, tools:['materials']}]);
    if (path.endsWith('/chat-recipient')) return json({enabled:false, recipient:null, revision:'r'});
    if (path === '/api/projects/p/organizer') return json({entries:[], references:[], imports:[], memories:[],
      settings:{style:'standard', week_start:1}});
    if (path === '/api/projects/p/organizer/settings' && method === 'PUT') return json(req.postDataJSON());
    return route.fulfill({status:404});
  });
  const returnTo = '#/projects/p/chat?session=s';
  await page.goto('/#/settings?' + new URLSearchParams({return:returnTo, tab:'habit'}));
  await expect(page.getByText(/无法确认.*权限|状态暂不可用|教学偏好.*暂停/).first()).toBeVisible();
  await expect(page.locator('main select')).toHaveCount(0);
  await expect(page.getByRole('button', {name:'保存', exact:true})).toHaveCount(0);
  expect(writes).toEqual([]);
  healthy = true;
  await page.getByRole('button', {name:'重新读取状态', exact:true}).click();
  const style = page.getByRole('combobox', {name:'教学风格', exact:true});
  await expect(style).toBeEnabled();
  await style.selectOption('questions');
  await page.getByRole('button', {name:'保存', exact:true}).click();
  await expect.poll(() => writes.length).toBe(1);
  expect(writes).toEqual([{method:'PUT', path:'/api/projects/p/organizer/settings', body:{style:'questions', week_start:1, previous:{style:'standard',week_start:1}}}]);
});


test('F08 实例状态未知时只允许安全撤回，恢复后可正常授权', async ({page}) => {
  let healthy = false;
  let recipientEnabled = false;
  let webMode: 'off' | 'summary' | 'public' = 'off';
  let visionEnabled = false;
  let recipientRevision = 1, webRevision = 1, visionRevision = 1;
  const writes: {method:string; path:string; body:unknown}[] = [];
  const project = {id:'p', title:'甲区', goal:'阅读'};
  const limits = {max_model_calls:8,max_searches:2,max_external:4,max_actions:12,stage_output_tokens:8000,turn_output_tokens:48000};
  const recipient = () => ({enabled:recipientEnabled, recipient:'固定模型', revision:'r'+recipientRevision, task_limits:limits, cost_limit_available:false});
  const web = () => ({web_mode:webMode, web_search_enabled:webMode !== 'off', web_search_configured:true,
    web_search_available:true, web_fetch_available:true, revision:webRevision});
  const vision = () => ({revision:'v'+visionRevision, main_can_see:false, configured:true, enabled:visionEnabled, recipient:'固定视觉模型'});
  await page.route('/api/**', async route => {
    const req = route.request(), url = new URL(req.url()), path = url.pathname, method = req.method();
    const json = (value:unknown) => route.fulfill({json:value});
    if (method !== 'GET') writes.push({method, path, body:req.postDataJSON()});
    if (path === '/api/status') return healthy
      ? json({model_configured:true, chat_model_configured:true, model:'fixed'})
      : route.fulfill({status:503, json:{detail:'状态暂不可用'}});
    if (path === '/api/projects') return json([project]);
    if (path === '/api/projects/p') return json({project, objective:{id:'g'}, turns:[]});
    if (path === '/api/projects/p/chats') return json({sessions:[{session_id:'s', title:'阅读笔记'}], before:null});
    if (path === '/api/projects/p/chats/s') return json({modern:true, can_send:true, messages:[], before:null});
    if (path.endsWith('/capabilities')) return json([{name:'chat', enabled:true, tools:['materials']}]);
    if (path.endsWith('/chat-recipient')) {
      if (method === 'PUT') { recipientEnabled = !!req.postDataJSON().enabled; recipientRevision++; }
      return json(recipient());
    }
    if (path === '/api/chat-settings') {
      if (method === 'PUT') {
        const body = req.postDataJSON();
        webMode = body.web_mode ?? (body.web_search_enabled ? 'summary' : 'off');
        webRevision++;
      }
      return json(web());
    }
    if (path === '/api/settings/vision') {
      if (method === 'PUT') { visionEnabled = !!req.postDataJSON().enabled; visionRevision++; }
      return json(vision());
    }
    if (path === '/api/projects/p/organizer') return json({entries:[], references:[], imports:[], memories:[],
      settings:{style:'standard', week_start:1}});
    if (path === '/api/projects/p/organizer/settings' && method === 'PUT') return json(req.postDataJSON());
    return route.fulfill({status:404});
  });
  const settings = (tab?: string) => '/#/settings?' + new URLSearchParams({return:'#/projects/p/chat?session=s', ...(tab ? {tab} : {})});

  await page.goto(settings());
  await expect(page.getByText('状态暂不可用')).toBeVisible();
  const allow = page.getByRole('button', {name:'确认接收方并允许发送', exact:true});
  await expect(allow).toBeDisabled();
  await expect(page.getByRole('button', {name:'停止发送私有内容', exact:true})).toHaveCount(0);
  expect(writes).toEqual([]);

  await page.getByRole('link', {name:'联网与看图', exact:true}).click();
  for (const name of ['允许搜索并阅读公开网页', '仅搜索摘要', '允许使用独立视觉模型']) {
    await expect(page.getByRole('checkbox', {name, exact:true})).toBeDisabled();
  }
  await page.getByRole('button', {name:'保存', exact:true}).waitFor().catch(() => undefined);
  await expect(page.getByRole('button', {name:'保存', exact:true})).toBeDisabled();
  expect(writes).toEqual([]);

  await page.getByRole('link', {name:'教学偏好', exact:true}).click();
  await expect(page.locator('main select')).toHaveCount(0);
  await expect(page.getByRole('button', {name:'重新读取状态', exact:true})).toBeEnabled();
  expect(writes).toEqual([]);

  healthy = true;
  await page.getByRole('button', {name:'重新读取状态', exact:true}).click();
  await expect(page.getByRole('combobox', {name:'教学风格', exact:true})).toBeEnabled();
  await page.getByRole('link', {name:'连接与授权', exact:true}).click();
  await expect(page.getByRole('button', {name:'确认接收方并允许发送', exact:true})).toBeEnabled();

  recipientEnabled = true; webMode = 'public'; visionEnabled = true; healthy = false;
  await page.goto(settings());
  await page.reload();
  const stop = page.getByRole('button', {name:'停止发送私有内容', exact:true});
  await expect(stop).toBeEnabled();
  await stop.click();
  await expect.poll(() => recipientEnabled).toBe(false);
  expect(writes.at(-1)).toEqual({method:'PUT', path:'/api/projects/p/chat-recipient', body:{enabled:false, revision:'r1'}});
  await expect(stop).toHaveCount(0);

  await page.getByRole('link', {name:'联网与看图', exact:true}).click();
  const publicMode = page.getByRole('checkbox', {name:'允许搜索并阅读公开网页', exact:true});
  await expect(publicMode).toBeChecked();
  await expect(publicMode).toBeEnabled();
  await publicMode.uncheck();
  await page.getByRole('button', {name:'保存', exact:true}).click();
  await expect.poll(() => webMode).toBe('off');
  expect(writes.at(-1)).toEqual({method:'PUT', path:'/api/chat-settings', body:{web_mode:'off', revision:1}});
  const visionBox = page.getByRole('checkbox', {name:'允许使用独立视觉模型', exact:true});
  await expect(visionBox).toBeChecked();
  await expect(visionBox).toBeEnabled();
  await visionBox.click();
  await expect.poll(() => visionEnabled).toBe(false);
  expect(writes.at(-1)).toEqual({method:'PUT', path:'/api/settings/vision', body:{enabled:false, revision:'v1'}});
  expect(writes.filter(write => write.method === 'PUT').map(write => write.path)).toEqual([
    '/api/projects/p/chat-recipient', '/api/chat-settings', '/api/settings/vision',
  ]);

  healthy = true;
  await page.getByRole('button', {name:'重新读取状态', exact:true}).click();
  await expect(publicMode).toBeEnabled();
  await publicMode.check();
  await page.getByRole('button', {name:'保存', exact:true}).click();
  await expect.poll(() => webMode).toBe('public');
});
