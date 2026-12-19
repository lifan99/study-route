import { expect, test, type Page } from '@playwright/test';
import type { ActivityDraft, ChatSettingsUpdate as SettingChange } from '../../src/api/client';
import type { components } from '../../src/api/generated';
import { progressPage } from './runPage';

type Schemas = components['schemas'];
type Setting = Schemas['ChatWebSettings'];
const legacy: SettingChange = {web_search_enabled:true, revision:7};
const modern: SettingChange = {web_mode:'public', revision:7};
// @ts-expect-error No setting without an explicit permission level.
const missing: SettingChange = {revision:7};
// @ts-expect-error A null legacy setting is not an authorization.
const invalid: SettingChange = {revision:7, web_search_enabled:null};
// @ts-expect-error Conflicting grants cannot be submitted together.
const ambiguous: SettingChange = {revision:7, web_mode:'public', web_search_enabled:false};
const nonChat: Schemas['Request'] = {activity:'diagram', prompt:'画图', request_id:'d'};
const chatOff: ActivityDraft = {activity:'chat', prompt:'概括', memory:false};
// @ts-expect-error Only ordinary chat accepts a memory field.
const invalidActivity: ActivityDraft = {activity:'diagram', prompt:'画图', memory:false};
void [legacy, modern, missing, invalid, ambiguous, nonChat, chatOff, invalidActivity];

const chat = '/#/projects/p/chat?session=s';
async function openComposerOptions(page:Page) {
  const options = page.getByRole('button', {name:'本轮选项', exact:true});
  if (await options.getAttribute('aria-expanded') !== 'true') await options.click();
}
const settings = '/#/settings?' + new URLSearchParams({return:chat.slice(1)});
const organizer = '/#/projects/p/organizer';
const button = (page:Page, name:string) => page.getByRole('button', {name, exact:true});
const files = (page:Page) => page.locator('summary').filter({hasText:'工作区文件'});
const fileOne = {file_id:'one', version:6, path:'课堂/甲区独有.md'};
const fileTwo = {file_id:'two', version:1, path:'乙区文件.md'};
const access = {enabled:true, available:true, revision:4, notice:''};
const record: Schemas['Record'] = {
  id:'m', scope:'workspace', source:'本人', text:'先举例子', enabled:true, state:'enabled', version:2,
};

async function fixture(page:Page, demo=false) {
  const projects = [{id:'p', title:'甲区', goal:'阅读'}, {id:'q', title:'乙区', goal:'写作'}];
  const api = {
    grant:{web_mode:'summary', web_search_enabled:true, web_search_available:true,
      web_search_configured:true, web_fetch_available:true, revision:7} as Setting,
    recipient:{enabled:false, recipient:'https://old.example/v1 / small', revision:'old'},
    memories:[record], writes:[] as {path:string; method:string; body:unknown}[],
  };
  await page.route('/api/**', async route => {
    const req = route.request(), url = new URL(req.url()), path = url.pathname, method = req.method();
    const json = (value:unknown) => route.fulfill({json:value});
    const data = method === 'PUT' || method === 'PATCH' || method === 'POST' ? req.postDataJSON() : null;
    if (method !== 'GET') api.writes.push({path:path + url.search, method, body:data});
    if (path === '/api/status') return json({model_configured:!demo, chat_model_configured:!demo,
      model:'demo', local_folders_enabled:false, shared_demo:demo, message:''});
    if (path === '/api/projects') return json(projects);
    if (path === '/api/settings/vision') return json({enabled:false, configured:false, main_can_see:false,
      recipient:null, revision:'none'});
    const project = projects.find(p => path === '/api/projects/' + p.id);
    if (project) return json({project, objective:{id:'g'}, turns:[]});
    if (path.endsWith('/materials') || path.endsWith('/activities')) return json([]);
    if (path.endsWith('/capabilities')) return json([{name:'chat', enabled:true, tools:['materials','web']}]);
    if (path.endsWith('/library-access')) return json({libraries:[], default_library_ids:[]});
    if (path.endsWith('/chat-library-selection/s')) return json({mode:'none', library_ids:[]});
    if (path.endsWith('/chats')) return json({sessions:[{session_id:'s', title:'阅读笔记'}], before:null});
    if (path.endsWith('/chats/s')) return json({messages:[], before:null, modern:true, can_send:!demo});
    if (path.endsWith('/operations')) return json({usage:{}, turns:{}, modules:[], version:{}});
    if (path.endsWith('/organizer')) return json({entries:[], references:[], imports:[], memories:api.memories,
      settings:{style:'standard', week_start:1}});
    if (path.endsWith('/organizer/memories') && method === 'POST') {
      const created = {...data, state:'disabled', version:1, id:'personal'};
      api.memories = [created];
      return json(created);
    }
    if (path.endsWith('/organizer/memories/m')) {
      api.memories = method === 'DELETE' ? [] : [{...api.memories[0], ...data, version:data.version+1}];
      return method === 'DELETE' ? route.fulfill({status:204}) : json(api.memories[0]);
    }
    if (path === '/api/chat-settings') {
      if (method === 'PUT') api.grant = {...api.grant, web_mode:data.web_mode,
        web_search_enabled:data.web_mode !== 'off', revision:api.grant.revision+1};
      return json(api.grant);
    }
    if (path.endsWith('/chat-recipient')) {
      if (method === 'PUT') {
        if (api.recipient.revision !== data.revision) return route.fulfill({status:409});
        api.recipient = {...api.recipient, enabled:data.enabled, revision:'saved'};
      }
      return json(api.recipient);
    }
    if (path.endsWith('/workspace-files')) return json({...access, next_cursor:null,
      files:[path.includes('/p/') ? fileOne : fileTwo]});
    return route.fulfill({status:404});
  });
  return api;
}

test('旧摘要许可保持原范围，主动开启网页阅读后可关闭，且旧说明不再限制选库', async ({page}) => {
  const api = await fixture(page);
  await page.goto(settings);
  await page.getByRole('link', {name:'联网与看图', exact:true}).click();
  const browse = page.getByRole('checkbox', {name:'允许搜索并阅读公开网页'});
  await expect(browse).not.toBeChecked();
  await expect(page.getByText(/当前.*仅搜索摘要/)).toBeVisible();
  await expect(page.getByText(/目标网站.*访问请求/)).toBeVisible();
  await expect(page.getByText(/选了资料时不会搜索网页/)).toHaveCount(0);
  await browse.check();
  expect(api.writes).toEqual([]);
  await button(page, '保存').click();
  await expect(page.getByText('已保存', {exact:true})).toBeVisible();
  await page.reload();
  await expect(browse).toBeChecked();
  await browse.uncheck();
  await button(page, '保存').click();
  await expect(page.getByText(/当前.*已关闭联网/)).toBeVisible();
  expect(api.writes.map(w => w.body)).toEqual([{web_mode:'public', revision:7}, {web_mode:'off', revision:8}]);
  await page.getByRole('checkbox', {name:/仅搜索摘要/}).check();
  await button(page, '保存').click();
  await expect(page.getByText(/当前.*仅搜索摘要/)).toBeVisible();
  expect(api.writes.at(-1)?.body).toEqual({web_mode:'summary', revision:9});
});

test('没有搜索服务时仍能单独授权直读公开链接', async ({page}) => {
  const api = await fixture(page);
  Object.assign(api.grant, {web_search_available:false, web_search_configured:false, web_search_enabled:false, web_mode:'off'});
  await page.goto(settings);
  await page.getByRole('link', {name:'联网与看图', exact:true}).click();
  await expect(page.getByText(/只能.*公开链接/)).toBeVisible();
  await page.getByRole('checkbox', {name:'允许搜索并阅读公开网页'}).check();
  await button(page,'保存').click();
  await expect(page.getByText('已保存', {exact:true})).toBeVisible();
  expect(api.writes.map(w => w.body)).toEqual([{web_mode:'public', revision:7}]);
});

test('聊天接收方变化后先重读，绝不把旧授权静默转给新模型', async ({page}) => {
  const api = await fixture(page);
  await page.goto(settings);
  await expect(page.getByText(/old.example/)).toBeVisible();
  await expect(page.getByText(/工作区文件.*记忆/).first()).toBeVisible();
  api.recipient = {enabled:false, recipient:'https://new.example/v1 / large', revision:'new'};
  await button(page,'确认接收方并允许发送').click();
  await expect(page.getByText(/new.example/)).toBeVisible();
  await expect(page.getByText(/重新核对接收方/)).toBeVisible();
  expect(api.writes.map(w => w.body)).toEqual([{enabled:true, revision:'old'}]);
  await button(page,'确认接收方并允许发送').click();
  await button(page,'停止发送私有内容').click();
  await expect(button(page,'确认接收方并允许发送')).toBeEnabled();
  expect(api.writes.map(w => w.body)).toEqual([
    {enabled:true, revision:'old'}, {enabled:true, revision:'new'}, {enabled:false, revision:'saved'},
  ]);
});

test('T06 目录只读展开', async ({page}) => {
  const api = await fixture(page);
  await page.goto(chat);
  await files(page).click();
  await page.getByRole('button', {name:'展开文件管理', exact:true}).click();
  await expect(page).toHaveURL(/tab=workfiles/);
  await expect(page.getByRole('heading', {name:'工作区文件', exact:true})).toBeVisible();
  await expect(page.getByRole('region', {name:'管理工作区文件'})).toHaveCount(1);
  await expect(page.locator('.file-manager')).toHaveCount(1);
  await expect(page.getByText('课堂/甲区独有.md', {exact:true})).toBeVisible();
  await expect(page.getByRole('button', {name:'查看任务等待卡', exact:true})).toHaveCount(0);
  expect(api.writes).toHaveLength(0);
  await page.reload();
  await expect(page).toHaveURL(/tab=workfiles/);
  await expect(page.getByRole('region', {name:'管理工作区文件'})).toHaveCount(1);
  await expect(page.getByText('课堂/甲区独有.md', {exact:true})).toBeVisible();
  expect(api.writes).toHaveLength(0);
  await page.getByRole('button', {name:'返回对话', exact:true}).click();
  await expect(page).not.toHaveURL(/tab=workfiles/);
  await expect(page.locator('.file-manager')).toHaveCount(0);
  await expect(page.getByRole('textbox', {name:'消息', exact:true})).toBeVisible();
});

test('切换到乙区撤销甲区迟到的目录和文件预览', async ({page}) => {
  await fixture(page);
  for (const preview of [false, true]) {
    const path = preview ? '/api/projects/p/workspace-files/one/versions/6' : '/api/projects/p/workspace-files';
    let release!: () => void;
    const pause = new Promise<void>(resolve => { release = resolve; });
    await page.route(path, async route => {
      await pause;
      await route.fulfill(preview ? {body:'甲区独有正文'} : {json:{...access, files:[fileOne], next_cursor:null}});
    }, {times:1});
    const requested = page.waitForRequest(r => r.url().endsWith(path));
    const canceled = page.waitForEvent('requestfailed', {predicate:r => r.url().endsWith(path)});
    await page.goto(chat);
    await files(page).click();
    if (preview) await button(page,'打开').click();
    await requested;
    await page.evaluate(() => { location.hash = '/projects/q/chat?session=s'; });
    await expect(page.getByRole('button', {name:'乙区', exact:true})).toBeVisible();
    await files(page).click();
    await expect(page.getByText('乙区文件.md')).toBeVisible();
    release();
    await canceled;
    await expect(page.getByText(/甲区独有/)).toHaveCount(0);
  }
});

test('共享样例从服务端状态标明只读，不提供文件、记忆或联网写入', async ({page}) => {
  const api = await fixture(page, true);
  await page.goto(chat);
  await expect(page.getByText(/共享样例.*只读/).first()).toBeVisible();
  await expect(button(page,'新对话')).toBeDisabled();
  await expect(files(page)).toHaveCount(0);
  await page.goto('/#/');
  await expect(page.getByText(/共享样例.*只读/).first()).toBeVisible();
  await expect(page.locator('a[href="#/new"]')).toHaveCount(0);
  await page.locator('.workspace-switch').click();
  await expect(page.getByRole('menuitem', {name:'新建工作区', exact:true})).toHaveCount(0);
  await page.keyboard.press('Escape');
  await page.goto('/#/new');
  await expect(page.getByLabel('工作区名称')).toHaveCount(0);
  await expect(page.getByText(/共享样例.*只读/).first()).toBeVisible();
  expect(api.writes).toEqual([]);
  await page.goto(chat);
  await page.goto(settings);
  await page.getByRole('link', {name:'联网与看图', exact:true}).click();
  await expect(page).toHaveURL(/tab=net/);
  await expect(page.getByText(/共享样例.*只读/).first()).toBeVisible();
  await expect(button(page,'保存')).toHaveCount(0);
  expect(api.writes).toEqual([]);
  await page.goto(organizer);
  await page.getByRole('link', {name:'记忆', exact:true}).click();
  await expect(button(page,'清除这条记忆').and(page.locator(':enabled'))).toHaveCount(0);
  expect(api.writes).toEqual([]);
});

test('本轮关闭记忆在刷新补交后保持不变，下一轮恢复默认', async ({page}) => {
  await fixture(page);
  const sent: SchemaRequest[] = [];
  type SchemaRequest = Schemas['Request'];
  await page.route('**/runs/activity', route => {
    sent.push(route.request().postDataJSON());
    if (sent.length === 1) return route.abort('connectionreset');
    return route.fulfill({json:progressPage('activity','run',['completed'])});
  });
  await page.goto(chat);
  await openComposerOptions(page);
  const memory = page.getByRole('checkbox', {name:'本轮允许使用记忆'});
  await expect(memory).toBeChecked();
  await memory.uncheck();
  await page.getByLabel('消息', {exact:true}).fill('概括一下');
  await button(page,'发送').click();
  await expect(button(page,'按原编号补交')).toBeVisible();
  await page.reload();
  await openComposerOptions(page);
  await expect(memory).not.toBeChecked();
  await button(page,'按原编号补交').click();
  await expect(memory).toBeChecked();
  expect(sent[0]).toMatchObject({activity:'chat', memory:false});
  expect(sent[1]).toEqual(sent[0]);
  await page.getByLabel('消息', {exact:true}).fill('下一轮');
  await button(page,'发送').click();
  await expect.poll(() => sent.length).toBe(3);
  expect(sent[2].memory).toBeUndefined();
});

test('停用模型访问后仍可按目录翻页、看预览和下载，删除需确认同一版本', async ({page}) => {
  await page.setViewportSize({width:375, height:812});
  await fixture(page);
  const token = 'a'.repeat(64), approval = 'b'.repeat(32);
  let enabled = true;
  const writes:unknown[] = [];
  const folder = '/api/projects/p/workspace-files';
  await page.route(/\/workspace-files(?:[/?]|$)/, async route => {
    const req = route.request(), url = new URL(req.url());
    const path = url.pathname.slice(folder.length);
    const json = (value:unknown) => route.fulfill({json:value});
    if (req.method() === 'GET' && !path) {
      const next = url.searchParams.get('cursor') === token;
      const filtered = url.searchParams.get('folder') === '课堂';
      return json({...access, enabled, files:!enabled && writes.length === 3 ? [] : [next ? fileOne : fileTwo],
        next_cursor:filtered && !next ? token : null});
    }
    if (req.method() === 'GET' && path === '/one/versions/6') return route.fulfill({body:'课堂第六版正文'});
    if (req.method() === 'PUT' && path === '/access') {
      writes.push(req.postDataJSON());
      enabled = false;
      return json({...access, enabled, revision:5});
    }
    if (req.method() === 'POST' && path === '/one/delete-preview') {
      writes.push(req.postDataJSON());
      return json({target:fileOne.path, area:'file', operation:'delete', kind:'confirm', digest:'abc',
        expected_version:'one:6', effect_id:approval, content:'', diff:null, save_as:null});
    }
    if (req.method() === 'DELETE') {
      writes.push(path + url.search);
      return json({...fileOne, effect_id:approval, operation:'delete', status:'applied', sources:[]});
    }
    return route.fulfill({status:404});
  });
  await page.goto(chat);
  await files(page).click();
  await page.getByRole('button', {name:'展开文件管理', exact:true}).click();
  await expect(page).toHaveURL(/tab=workfiles/);
  await expect(page.getByRole('region', {name:'管理工作区文件'})).toHaveCount(1);
  await expect(page.getByText(/old.example/)).toBeVisible();
  const control = page.getByRole('checkbox', {name:'允许 Agent 使用本区文件'});
  await control.click();
  await expect(control).not.toBeChecked();
  await expect(page.getByText(/已停用.*仍可/)).toBeVisible();
  await page.getByLabel('筛选目录').fill('课堂');
  await button(page,'查看目录').click();
  await button(page,'下一页').click();
  await expect(page.getByText(fileOne.path)).toBeVisible();
  await button(page,'打开').click();
  await expect(page.getByText('课堂第六版正文')).toBeVisible();
  await expect(page.getByRole('link', {name:'下载'})).toHaveAttribute('href', folder + '/one/versions/6?download=true');
  await button(page,'删除').click();
  await expect(page.getByText(/确认删除.*甲区独有.*版本 6/)).toBeVisible();
  expect(writes).toEqual([{enabled:false, revision:4}, {version:6}]);
  await expect(page.getByText('课堂第六版正文')).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(375);
  await button(page,'确认删除').click();
  await expect(page.getByText(/已删除.*甲区独有.*版本 6/)).toBeVisible();
  expect(writes[2]).toBe('/one?version=6&approval=' + approval);
  await expect(page.getByRole('link', {name:'下载'})).toHaveCount(0);
});

test('手动上传仅新建，遇重名可保留原文件并改名后再次提交', async ({page}) => {
  await fixture(page);
  const posts:string[] = [];
  await page.route('**/workspace-files', async route => {
    if (route.request().method() === 'GET') return route.fallback();
    posts.push(route.request().postDataBuffer()!.toString('utf8'));
    if (posts.length === 1) return route.fulfill({status:409, json:{detail:'同名文件已存在，请改名'}});
    return route.fulfill({json:{...fileTwo, path:'笔记/新名.md', effect_id:'up', operation:'create',
      status:'applied', sources:[]}});
  });
  await page.goto(chat);
  await files(page).click();
  await page.getByLabel('选择文本文件').setInputFiles({name:'课堂.md', mimeType:'text/markdown', buffer:Buffer.from('正文')});
  await button(page,'上传').click();
  await expect(page.getByText(/同名文件已存在/)).toBeVisible();
  await page.getByLabel('保存路径').fill('笔记/新名.md');
  await button(page,'上传').click();
  await expect(page.getByText(/已上传.*新名.*版本 1/)).toBeVisible();
  expect(posts).toHaveLength(2);
  expect(posts[1]).toContain('filename="课堂.md"');
  expect(posts[1]).toContain('正文');
  expect(posts[1]).toContain('笔记/新名.md');
});

test('F07 记忆与导入对话的草稿彼此隔离，切换不写入', async ({page}) => {
  const api = await fixture(page);
  await page.goto(organizer);
  await page.getByRole('link', {name:'导入对话', exact:true}).click();
  const imports = page.locator('.organizer-imports');
  await imports.getByLabel('来源', {exact:true}).fill('课堂临时对话');
  await imports.getByRole('textbox', {name:'内容', exact:true}).fill('只打算导入这段对话，尚未保存。');
  await expect(imports.getByRole('button', {name:'导入对话', exact:true})).toBeEnabled();
  await page.getByRole('link', {name:'记忆', exact:true}).click();
  const memory = page.locator('.memory-manager');
  await expect(memory.getByLabel('来源', {exact:true})).toBeHidden();
  await memory.getByText('添加记忆', {exact:true}).press('Enter');
  await expect(memory.getByLabel('来源', {exact:true})).toHaveValue('');
  await expect(memory.getByRole('textbox', {name:'内容', exact:true})).toHaveValue('');
  await expect(memory.getByRole('button', {name:'保存为待启用记忆', exact:true})).toBeDisabled();
  await memory.getByLabel('来源', {exact:true}).fill('我自己的记忆');
  await memory.getByRole('textbox', {name:'内容', exact:true}).fill('只打算添加到记忆');
  await page.getByRole('link', {name:'导入对话', exact:true}).click();
  await expect(imports.getByLabel('来源', {exact:true})).toHaveValue('课堂临时对话');
  await expect(imports.getByRole('textbox', {name:'内容', exact:true})).toHaveValue('只打算导入这段对话，尚未保存。');
  await page.getByRole('link', {name:'记忆', exact:true}).click();
  await expect(memory.getByLabel('来源', {exact:true})).toHaveValue('我自己的记忆');
  await expect(memory.getByRole('textbox', {name:'内容', exact:true})).toHaveValue('只打算添加到记忆');
  expect(api.writes).toEqual([]);
});

test('旧记忆管理入口提交实际观察到的版本，个人共享前能核对范围和正文', async ({page}) => {
  const api = await fixture(page);
  await page.goto(organizer);
  await page.getByRole('link', {name:'记忆', exact:true}).click();
  await expect(page.getByText(/本工作区/).first()).toBeVisible();
  await page.getByRole('checkbox', {name:/先举例子/}).click();
  await expect(page.getByRole('checkbox', {name:/先举例子/})).not.toBeChecked();
  await button(page,'编辑记忆').click();
  await page.getByLabel('编辑记忆内容').fill('先给结论');
  await page.getByLabel('调整记忆范围').selectOption('personal');
  await expect(page.getByText(/所有工作区.*共享/).first()).toBeVisible();
  await button(page,'保存更改').click();
  await expect(page.getByRole('checkbox', {name:/先给结论/})).not.toBeChecked();
  await button(page,'清除这条记忆').click();
  await expect(page.getByText(/确认删除.*个人记忆/)).toBeVisible();
  expect(api.writes.map(w => w.body)).toEqual([{enabled:false, version:2}, {version:3, text:'先给结论', scope:'personal'}]);
  await button(page,'确认删除').click();
  await expect(page.getByText(/先给结论/)).toHaveCount(0);
  expect(api.writes.at(-1)).toMatchObject({method:'DELETE', path:'/api/projects/p/organizer/memories/m?version=4'});
});

test('记忆版本冲突先读新记录，不能拿过期的删除意图自动重试', async ({page}) => {
  const api = await fixture(page);
  await page.goto(organizer);
  await page.getByRole('link', {name:'记忆', exact:true}).click();
  await button(page, '清除这条记忆').click();
  api.memories = [{...record, version:3, text:'改用图示'}];
  let deletes = 0;
  await page.route('**/organizer/memories/m*', route => {
    deletes++;
    return route.fulfill({status:409, json:{detail:'记忆版本已改变'}});
  });
  await button(page, '确认删除').click();
  await expect(page.getByText(/记忆版本已改变/)).toBeVisible();
  await expect(page.getByRole('checkbox', {name:/改用图示/})).toBeChecked();
  await expect(button(page, '确认删除')).toHaveCount(0);
  expect(deletes).toBe(1);
});

test('手工记录默认仅本区，选择个人范围后来源不能带出项目或导入信息', async ({page}) => {
  const api = await fixture(page);
  await page.goto(organizer);
  await page.getByRole('link', {name:'记忆', exact:true}).click();
  await page.getByText('添加记忆', {exact:true}).click();
  const owner = page.getByLabel('新增记忆范围');
  await expect(owner).toHaveValue('workspace');
  await page.getByLabel('来源', {exact:true}).fill('课程里的私有对话');
  await page.getByLabel('内容', {exact:true}).fill('使用中文');
  await owner.selectOption('personal');
  await button(page,'保存为待启用记忆').click();
  await expect(page.getByRole('checkbox', {name:/使用中文/})).not.toBeChecked();
  expect(api.writes.map(w => w.body)).toEqual([{
    source:'本人', scope:'personal', text:'使用中文', enabled:false, request_id:expect.any(String),
  }]);
});

test('切换到图示活动时省略聊天专属的记忆字段', async ({page}) => {
  await fixture(page);
  await page.route('**/capabilities', route => route.fulfill({json:[
    {name:'chat', enabled:true, tools:['materials']}, {name:'diagram', enabled:true, tools:['materials']},
  ]}));
  await page.goto('/#/projects/p/activities');
  await page.getByRole('checkbox', {name:'本轮允许使用记忆'}).uncheck();
  await page.getByRole('combobox', {name:'活动', exact:true}).selectOption('diagram');
  await expect(page.getByRole('checkbox', {name:'本轮允许使用记忆'})).toHaveCount(0);
  await page.getByLabel('学习任务').fill('图示');
  const sent = page.waitForRequest(req => req.url().endsWith('/runs/activity'));
  await button(page,'创建活动').click();
  const body = (await sent).postDataJSON();
  expect(body.activity).toBe('diagram');
  expect(body.memory).toBeUndefined();
});

test('查回丢失的回执后，关闭记忆只影响原回合', async ({page}) => {
  await fixture(page);
  let key = '';
  await page.route('**/runs/activity', route => {
    key = route.request().postDataJSON().request_id;
    return route.abort('connectionreset');
  });
  await page.route('**/runs/activity/receipts/*', route => route.fulfill({json:{run_id:'received'}}));
  await page.route('**/chats/s?through=received', route => route.fulfill({json:{
    before:null, modern:true, can_send:true, messages:[{id:'received', request_id:key}],
  }}));
  await page.goto(chat);
  await openComposerOptions(page);
  const memory = page.getByRole('checkbox', {name:'本轮允许使用记忆'});
  await memory.uncheck();
  await page.getByLabel('消息', {exact:true}).fill('仅这次');
  await button(page,'发送').click();
  await button(page,'按原编号查询').click();
  await expect(memory).toBeEnabled();
  await expect(memory).toBeChecked();
});

test('平台失去文件读取能力时仍能撤回旧权限', async ({page}) => {
  await fixture(page);
  await page.route('**/workspace-files', route => route.fulfill({json:{...access, available:false,
    notice:'暂不支持安全访问文件', files:[], next_cursor:null}}));
  await page.route('**/workspace-files/access', route => route.fulfill({json:{...access, available:false,
    notice:'暂不支持安全访问文件', enabled:false, revision:5}}));
  await page.goto(chat);
  await files(page).click();
  const control = page.getByRole('checkbox', {name:'允许 Agent 使用本区文件'});
  await expect(control).toBeEnabled();
  await control.click();
  await expect(control).not.toBeChecked();
  await expect(control).toBeDisabled();
});

test('文件版本冲突清除旧批准，保留新版本且不自动重删', async ({page}) => {
  await fixture(page);
  let changed = false;
  let deletions = 0;
  await page.route('**/workspace-files', route => route.fulfill({json:{...access,
    files:[{...fileOne, version:changed ? 7 : 6}], next_cursor:null}}));
  await page.route('**/workspace-files/one/delete-preview', route => route.fulfill({json:{
    target:fileOne.path, area:'file', operation:'delete', kind:'confirm', digest:'digest',
    expected_version:'one:6', effect_id:'a'.repeat(32), content:'', diff:null, save_as:null,
  }}));
  await page.route('**/workspace-files/one?*', route => {
    changed = true;
    deletions++;
    return route.fulfill({status:409, json:{detail:'文件版本已改变'}});
  });
  await page.goto(chat);
  await files(page).click();
  await button(page,'删除').click();
  await button(page,'确认删除').click();
  await expect(page.getByText('版本 7')).toBeVisible();
  await expect(button(page,'确认删除')).toHaveCount(0);
  await expect(page.getByText(/文件版本已改变/)).toBeVisible();
  expect(deletions).toBe(1);
});

for (const failRead of [false, true]) {
  const outcome = failRead ? '核对失败显示未知，手动刷新仅重读' : '以重新读取的授权为准';

  test('联网开启后丢失响应，' + outcome, async ({page}) => {
    const api = await fixture(page);
    const puts:SettingChange[] = [];
    let checks = 0;
    await page.route('/api/chat-settings', route => {
      if (route.request().method() === 'PUT') {
        puts.push(route.request().postDataJSON());
        return route.abort('connectionreset');
      }
      if (puts.length && ++checks === 1 && failRead) return route.fulfill({status:503});
      return route.fulfill({json:{...api.grant, revision:puts.length ? 8 : 7,
        web_mode:puts.length ? 'public' : 'off', web_search_enabled:!!puts.length}});
    });
    await page.goto(settings);
    await page.getByRole('link', {name:'联网与看图', exact:true}).click();
    const browse = page.getByRole('checkbox', {name:'允许搜索并阅读公开网页'});
    await expect(page.getByText('当前已关闭联网')).toBeVisible();
    await browse.check();
    await button(page,'保存').click();
    if (failRead) {
      await expect(page.getByRole('alert').filter({hasText:'联网权限状态未知'})).toBeVisible();
      await expect(page.getByText('当前已关闭联网')).toHaveCount(0);
      await expect(browse).toHaveCount(0);
      await button(page,'重新读取联网设置').click();
    }
    await expect(page.getByText('当前允许搜索并阅读公开网页')).toBeVisible();
    await expect(browse).toBeChecked();
    await expect(button(page,'保存')).toBeDisabled();
    expect(checks).toBe(failRead ? 2 : 1);
    expect(puts).toEqual([{web_mode:'public', revision:7}]);
  });

  test('文件访问开启后丢失响应，' + outcome, async ({page}) => {
    await fixture(page);
    const puts:Schemas['AccessChoice'][] = [];
    let checks = 0;
    await page.route('**/workspace-files/access', route => {
      puts.push(route.request().postDataJSON());
      return route.abort('connectionreset');
    });
    await page.route('**/workspace-files', route => {
      if (puts.length && ++checks === 1 && failRead) return route.fulfill({status:503});
      return route.fulfill({json:{...access, enabled:!!puts.length, revision:puts.length ? 5 : 4,
        files:[fileOne], next_cursor:null}});
    });
    await page.goto(chat);
    await files(page).click();
    const control = page.getByRole('checkbox', {name:'允许 Agent 使用本区文件'});
    await expect(page.getByText(/已停用 Agent 文件访问/)).toBeVisible();
    await page.getByLabel('选择文本文件').setInputFiles({
      name:'尚未上传.md', mimeType:'text/markdown', buffer:Buffer.from('尚未授权发送的内容'),
    });
    await expect(button(page,'上传')).toBeEnabled();
    await control.click();
    if (failRead) {
      await expect(page.getByRole('alert').filter({hasText:'文件访问状态未知'})).toBeVisible();
      await expect(page.getByText(/已停用 Agent 文件访问/)).toHaveCount(0);
      await expect(control).toHaveCount(0);
      await expect(button(page,'上传')).toBeDisabled();
      await button(page,'刷新目录').click();
    }
    await expect(control).toBeChecked();
    await expect(page.getByText(/已停用 Agent 文件访问/)).toHaveCount(0);
    await expect(button(page,'上传')).toBeEnabled();
    expect(checks).toBe(failRead ? 2 : 1);
    expect(puts).toEqual([{enabled:true, revision:4}]);
  });
}

test('丢失响应后核对权限的旧请求不能覆盖乙区目录或访问状态', async ({page}) => {
  await fixture(page);
  const path = '/api/projects/p/workspace-files';
  let changed = false;
  let release!: () => void;
  const pause = new Promise<void>(resolve => { release = resolve; });
  await page.route(path + '/access', route => {
    changed = true;
    return route.abort('connectionreset');
  });
  await page.route(path, async route => {
    if (changed) await pause;
    await route.fulfill({json:{...access, enabled:!changed, revision:changed ? 5 : 4,
      files:[fileOne], next_cursor:null}});
  });
  await page.goto(chat);
  await files(page).click();
  const control = page.getByRole('checkbox', {name:'允许 Agent 使用本区文件'});
  await expect(control).toBeChecked();
  const canceled = page.waitForEvent('requestfailed', {predicate:r => r.url().endsWith(path)});
  const checking = page.waitForRequest(r => r.url().endsWith(path));
  await control.click();
  await checking;
  await expect(button(page,'上传')).toBeDisabled();
  await page.evaluate(() => { location.hash = '/projects/q/chat?session=s'; });
  await expect(page.getByRole('button', {name:'乙区', exact:true})).toBeVisible();
  await files(page).click();
  await expect(page.getByText('乙区文件.md')).toBeVisible();
  release();
  await canceled;
  await expect(control).toBeChecked();
  await expect(page.getByText(/甲区独有/)).toHaveCount(0);
});


test('T03 聊天联网徽标只读并链接到实例设置', async ({page}) => {
  const api = await fixture(page);
  await page.goto(chat);
  const badge = page.getByRole('link', {name:'联网', exact:true});
  await expect(badge).toContainText('摘要');
  await expect(badge).toHaveAttribute('href', /#\/settings\?return=.*&tab=net$/);
  expect(api.writes).toEqual([]);
  await badge.click();
  await expect(page).toHaveURL(/#\/settings\?return=.*&tab=net$/);
  await expect(page.getByRole('heading', {name:'设置', exact:true})).toBeVisible();
  expect(api.writes).toEqual([]);
});

test('已授权的工作区文件页把文件和撤权放在首屏，完整说明与上传可用键盘展开', async ({page}) => {
  await page.setViewportSize({width:390, height:844});
  const api = await fixture(page);
  api.recipient.enabled = true;
  await page.goto(chat + '&tab=workfiles');
  const manager = page.getByRole('region',{name:'管理工作区文件'});
  const revoke = button(page,'停止发送私有内容');
  const scope = manager.getByText(/授权后，本区聊天/);
  await expect(manager.getByText(/old.example/)).toBeInViewport();
  await expect(revoke).toBeInViewport();
  await expect(manager.getByText(fileOne.path)).toBeInViewport({ratio:1});
  await expect(scope).toBeHidden();
  await manager.getByText(/查看授权范围与额度/).press('Enter');
  await expect(scope).toBeVisible();
  await expect(manager.getByText(/这里的文件与资料库原件/)).toBeVisible();
  await manager.getByText('上传文件',{exact:true}).press('Enter');
  await expect(manager.getByLabel('保存路径')).toBeVisible();
  expect(api.writes).toEqual([]);
  await revoke.click();
  await expect(button(page,'确认接收方并允许发送')).toBeVisible();
  await expect(scope).toBeVisible();
  expect(api.writes.map(w=>w.body)).toEqual([{enabled:false, revision:'old'}]);
});
