import { expect, test, type Page } from '@playwright/test';
import type { components } from '../../src/api/generated';
import type { RunPage } from '../../src/study/runProgress';
import { progressPage } from './runPage';

type Status = components['schemas']['ChatRuntimeStatus'];
type Command = components['schemas']['ToolResponse'];
const chat = '/#/projects/p/chat?session=s';
const runPath = '/api/projects/p/runs/activity/run';
const savedFile = {area:'file', operation:'create', file_id:'result', version:3, effect_id:'written'};
const question: Status = {
  phase:'waiting_input', allowed_actions:['tool-response', 'cancel'],
  plan:{revision:1, steps:[
    {text:'查阅教材', status:'completed'}, {text:'选择课程', status:'running'}, {text:'整理差异', status:'pending'},
  ]},
  pending:{kind:'answer', wait_id:'course', expected_revision:127, questions:[
    {question_id:'book', text:'要对照哪些教材？', multiple:true, allow_text:true, options:[
      {option_id:'a', label:'甲版', recommendation:'包含新章节'}, {option_id:'b', label:'乙版'},
    ]},
    {question_id:'unit', text:'从哪一章开始？', multiple:false, allow_text:false, options:[
      {option_id:'u1', label:'第一章'}, {option_id:'u2', label:'第二章'},
    ]},
  ]},
};
const confirm: Status = {
  ...question, plan:{revision:2, reason:'找到同名文件', steps:[{text:'保存对照表', status:'running'}]},
  pending:{kind:'decision', wait_id:'file', expected_revision:131, preview:{
    effect_id:'f', kind:'confirm', area:'file', operation:'overwrite', target:'笔记/连接管理.md',
    expected_version:'result:2', content:'新正文', digest:'hash', diff:'-旧正文\n+新正文', save_as:'笔记/连接管理-2.md',
  }},
};
const complete: Status = {
  phase:'completed', allowed_actions:[], plan:{revision:2, steps:[{text:'整理差异', status:'completed'}]},
};
const stateByPhase = {waiting_input:'waiting', reconciliation_required:'interrupted'} as const;
const button = (page: Page, name: string) => page.getByRole('button', {name, exact:true});

async function scenario(page: Page, initial: Status, history: Record<string,unknown> = {}) {
  const project = {id:'p', title:'数据库原理', goal:'比较连接管理'};
  const api = {
    runtime:initial, history, commands:[] as Command[], cursors:[] as number[], cancels:0,
    tail:Promise.resolve(), events:1, response:() => 200,
  };
  await page.route('/api/**', async route => {
    const req = route.request();
    const url = new URL(req.url());
    const path = url.pathname;
    const json = (value: unknown) => route.fulfill({json:value});
    if (path === '/api/status') return json({model_configured:true});
    if (path === '/api/projects') return json([project]);
    if (path === '/api/projects/p') return json({project, objective:{id:'goal'}, turns:[]});
    if (path.endsWith('/materials')) return json([]);
    if (path.endsWith('/capabilities')) return json([{name:'chat', enabled:true, tools:['materials']}]);
    if (path.endsWith('/library-access')) return json({libraries:[], default_library_ids:[]});
    if (path.endsWith('/chat-library-selection/s')) return json({mode:'none', library_ids:[]});
    if (path.endsWith('/chats')) return json({sessions:[{session_id:'s', title:'连接管理'}], before:null});
    if (path === runPath + '/tool-response') {
      api.commands.push(req.postDataJSON());
      const status = api.response();
      if (status === 409) return route.fulfill({status, json:{detail:'等待位置已改变'}});
      return json(progressPage('activity','run',['queued']));
    }
    if (path === runPath + '/cancel') {
      api.cancels++;
      api.events++;
      api.runtime = {phase:'canceled', allowed_actions:[], effects:api.runtime.effects};
      return json(progressPage('activity','run',['canceled']));
    }
    const {phase} = api.runtime;
    const state = phase === 'waiting_input' || phase === 'reconciliation_required' ? stateByPhase[phase] : phase;
    const saved = {id:'run', request_id:'req', state, prompt:'对照教材和官网，保存连接管理笔记。', engine:2,
      text:null, sources:[], web_sources:[], editions:{}, clarifications:[], notice:'', can_link:true,
      chat_runtime:api.runtime, ...api.history};
    if (path.endsWith('/chats/s')) return json({messages:[saved], before:null, modern:true, can_send:true});
    const job = {...saved, activity:'chat', state:state === 'waiting' ? 'awaiting_answer' : state,
      workflow_state:state, attachment_ids:[], tools:['materials'], material_ids:[], output:{}};
    if (path.endsWith('/activities')) return json([job]);
    if (path.endsWith('/activities/run')) return json(job);
    if (path === runPath) {
      const after = Number(url.searchParams.get('after'));
      api.cursors.push(after);
      if (after === 100) await api.tail;
      const states = Array<RunPage['state']>(api.events).fill('running');
      states[states.length - 1] = state;
      const result = progressPage('activity', 'run', states, after);
      const cursor = Math.min(after + 100, states.length);
      return json({...result, events:result.events.slice(0,100), cursor, has_more:cursor < states.length,
        reason:state === 'waiting' ? 'tool_input_required' : result.reason, chat_runtime:api.runtime});
    }
    return route.fulfill({status:404});
  });
  return api;
}

test('读完两页事件才允许回答，重载后按卡片修订提交多题，双击不会重发', async ({page}) => {
  const api = await scenario(page, question);
  api.events = 101;
  let release!: () => void;
  api.tail = new Promise<void>(resolve => { release = resolve; });
  await page.goto(chat);
  await expect(page.getByText(/已读事件 100\/101/)).toBeVisible();
  await expect(button(page,'提交回答').and(page.locator(':enabled'))).toHaveCount(0);
  release();
  await expect(page.getByText('包含新章节')).toBeVisible();
  await page.reload();
  await expect(page.getByText('包含新章节')).toBeVisible();
  await expect(page.getByText('进行中', {exact:true})).toBeVisible();
  await expect(page.getByText('待处理', {exact:true})).toBeVisible();
  await page.getByRole('checkbox', {name:/甲版/}).check();
  await page.getByRole('checkbox', {name:/乙版/}).check();
  await page.getByLabel('补充回答').fill('  仅核对连接池  ');
  await expect(button(page,'提交回答')).toBeDisabled();
  await page.getByRole('radio', {name:'第二章'}).check();
  api.response = () => { api.events++; api.runtime = confirm; return 200; };
  await button(page,'提交回答').dblclick();
  await expect(page.getByText(/找到同名文件/)).toBeVisible();
  expect(api.commands).toEqual([{command_id:expect.any(String), kind:'answer', wait_id:'course', expected_revision:127,
    answers:[{question_id:'book', option_ids:['a','b'], text:'仅核对连接池'}, {question_id:'unit', option_ids:['u2'], text:''}]}]);
  expect(api.cursors).toContain(101);
  await expect(page.getByText('选择课程')).toHaveCount(0);
  await page.reload();
  await expect(page.getByText(/-旧正文/)).toBeVisible();
  await button(page,'收起差异').click();
  await expect(page.getByText(/-旧正文/)).toBeHidden();
  await button(page,'查看差异').click();
  await expect(page.getByText(/-旧正文/)).toBeVisible();
  await expect(page.getByText(/笔记\/连接管理-2.md/)).toBeVisible();
  const stored = await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]));
  expect(stored).not.toMatch(/旧正文|连接管理|仅核对连接池|甲版/);
  api.response = () => {
    api.events++;
    api.runtime = {...complete, effects:[{...savedFile, target:'笔记/连接管理-2.md'}]};
    return 200;
  };
  await button(page,'另存一份').click();
  await expect(page.getByRole('link',{name:'下载'})).toHaveAttribute('href','/api/projects/p/workspace-files/result/versions/3?download=true');
  expect(api.commands[1]).toEqual({command_id:expect.any(String), kind:'decision', wait_id:'file', expected_revision:131, choice:'save_as'});
  expect(api.commands[0].command_id).not.toBe(api.commands[1].command_id);
});

test('过期决定不会在新目标上重放，拒绝保存保留已核对的答复', async ({page}) => {
  const api = await scenario(page, confirm);
  await page.goto(chat);
  await expect(button(page,'确认覆盖这一版')).toBeVisible();
  await expect(button(page,'确认覆盖这一版')).not.toBeFocused();
  await page.keyboard.press('Enter');
  expect(api.commands).toHaveLength(0);
  api.response = () => {
    api.events++;
    api.runtime = {...confirm, pending:{kind:'decision', wait_id:'replacement', expected_revision:140,
      preview:{...confirm.pending!.preview!, target:'校订.md', save_as:null}}};
    return 409;
  };
  await button(page,'确认覆盖这一版').click();
  await expect(page.getByText(/校订.md/)).toBeVisible();
  await expect(page.getByRole('alert')).toContainText(/已变|已过期/);
  await expect(button(page,'另存一份')).toHaveCount(0);
  expect(api.commands.map(c => [c.wait_id,c.choice])).toEqual([['file','approve']]);
  api.response = () => {
    api.events++;
    api.runtime = complete;
    api.history = {text:'已核对，两个版本的建议一致。'};
    return 200;
  };
  await button(page,'取消保存').click();
  await expect(page.getByText(/两个版本的建议一致/)).toBeVisible();
  expect(api.commands.map(c => [c.wait_id,c.choice])).toEqual([['file','approve'],['replacement','reject']]);
  await expect(button(page,'确认覆盖这一版')).toHaveCount(0);
});

test('撤权无新事件时清空旧内容，等待中仍能停止并从历史打开已提交文件', async ({page}) => {
  const api = await scenario(page, {...confirm, effects:[{...savedFile, target:'旧文件.md'}]}, {
    clarifications:[{question:'内部课程', answer:'私有教材'}],
  });
  await page.goto(chat);
  await expect(button(page,'收起差异')).toBeVisible();
  api.runtime = {phase:'waiting_input', allowed_actions:['cancel'], effects:[savedFile]};
  api.history = {notice:'资料权限已变更'};
  await expect(button(page,'收起差异')).toHaveCount(0);
  await expect(page.getByText(/-旧正文/)).toHaveCount(0);
  await expect(page.getByText(/私有教材|旧文件.md/)).toHaveCount(0);
  await expect(page.getByLabel('补充说明')).toHaveCount(0);
  await button(page,'停止本轮').click();
  await expect(page.getByText('已取消', {exact:true})).toBeVisible();
  expect(api.cancels).toBe(1);
  expect(api.commands).toEqual([]);
  await page.reload();
  await expect(page.getByRole('link',{name:'打开'})).toHaveAttribute('href','/api/projects/p/workspace-files/result/versions/3');
  await expect(page.getByRole('region',{name:'任务进度与操作'}).getByText(/工作区文件/)).toBeVisible();
});

test('结果未知的步骤不显示为成功，不能恢复或重复保存', async ({page}) => {
  const api = await scenario(page, {phase:'reconciliation_required', allowed_actions:['cancel'],
    plan:{revision:3, steps:[{text:'保存文件',status:'unknown'}, {text:'汇总',status:'pending'}]}});
  await page.goto(chat);
  await expect(page.getByText('结果待核对',{exact:true})).toBeVisible();
  await expect(page.getByText('未完成',{exact:true})).toBeVisible();
  await expect(page.getByText(/保存成功|已保存文件/)).toHaveCount(0);
  await expect(button(page,'从已存步骤恢复')).toHaveCount(0);
  await expect(page.getByRole('link',{name:'下载'})).toHaveCount(0);
  expect(api.commands).toHaveLength(0);
});

test('小屏历史展示混合来源编号与快照等级，教材、文件均打开对应版本', async ({page}) => {
  await page.setViewportSize({width:375, height:812});
  const api = await scenario(page, complete, {
    text:'连接池的建议一致。',
    sources:[{citation_index:1, passage_id:'passage', material_id:'book', name:'教材', page:42, version:'v7', quote:'复用连接'}],
    web_sources:[
      {citation_index:0, web_id:'web-1', title:'官方文档', url:'https://docs.example.org/pool', kind:'page',
        provider:'web', date:'2026-12-12', truncated:true, version:'a'.repeat(64), quote:'连接池'},
      {citation_index:3, title:'旧搜索', provider:'web', url:'https://example.org', version:'b', quote:'搜索摘要'},
    ],
    file_sources:[{citation_index:2, file_id:'notes', path:'课程/笔记.md', version:8, offset:27, quote:'旧笔记'}],
  });
  await page.goto(chat);
  await expect(page.getByText('整理差异')).toBeVisible();
  await page.locator('summary').filter({hasText:'本轮计划'}).click();
  await expect(page.getByText('整理差异')).toBeHidden();
  const sources = page.getByRole('listitem');
  const official = sources.filter({hasText:'官方文档'});
  await expect(official).toContainText(/\[1\].*已读正文.*截断/);
  await expect(official.getByText(/已读正文.*2026-12-12/)).toBeVisible();
  const version = official.getByText('a'.repeat(64), {exact:true});
  await expect(version).toBeHidden();
  await official.getByText('快照详情', {exact:true}).click();
  await expect(version).toBeVisible();
  await expect(sources.filter({hasText:'教材'})).toContainText('[2]');
  await expect(sources.filter({hasText:'旧笔记'})).toContainText('[3]');
  await expect(sources.filter({hasText:'旧搜索'})).toContainText(/\[4\].*仅摘要/);
  await expect(page.getByRole('link',{name:/教材 · 第 42 页/})).toHaveAttribute('href',
    '/api/projects/p/materials/book/versions/v7/units/42/view?passage_id=passage&turn_id=run#p-passage');
  await expect(page.getByRole('link',{name:/课程\/笔记/})).toHaveAttribute('href','/api/projects/p/workspace-files/notes/versions/8');
  await expect(page.getByRole('link',{name:'官方文档'})).toHaveAttribute('href','https://docs.example.org/pool');
  const source = page.getByRole('link',{name:/教材 · 第 42 页/});
  await source.click();
  const preview = page.getByRole('dialog', {name:'原文预览'});
  await expect(preview.locator('iframe')).toBeVisible();
  await expect(preview.getByRole('button', {name:'返回对话', exact:true})).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(preview).toHaveCount(0);
  await expect(source).toBeFocused();
  await source.click();
  await preview.getByRole('button', {name:'返回对话', exact:true}).click();
  await expect(preview).toHaveCount(0);
  await expect(source).toBeFocused();
  expect(api.cursors).toEqual([]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(375);
});

test('新增记忆才能按原回执撤销，重复记忆和已删除文件没有可执行入口', async ({page}) => {
  const memory = {area:'personal_memory', operation:'create', memory_id:'m-1', version:1, effect_id:'origin', duplicate:false};
  await scenario(page, {...complete, effects:[
    memory, {...memory, area:'workspace_memory', effect_id:'duplicate', duplicate:true},
    {...savedFile, operation:'delete', target:'移除.md'},
  ]});
  const deletions: string[] = [];
  await page.route('**/organizer/memories/**', route => {
    deletions.push(route.request().method() + ' ' + route.request().url().split('/api/')[1]);
    return route.fulfill({status:204});
  });
  await page.goto(chat);
  await expect(page.getByText(/已记住，无需重复保存/)).toBeVisible();
  await expect(page.getByRole('link',{name:'下载'})).toHaveCount(0);
  await button(page,'撤销').click();
  await expect(page.getByText(/已撤销/)).toBeVisible();
  expect(deletions).toEqual(['DELETE projects/p/organizer/memories/m-1?version=1&effect_id=origin']);
  await expect(button(page,'撤销')).toHaveCount(0);
});

test('活动入口复用记忆预览，确认只传服务端卡片标识', async ({page}) => {
  const api = await scenario(page, {...confirm, pending:{kind:'decision', wait_id:'mem', expected_revision:18,
    preview:{kind:'preview', area:'workspace_memory', operation:'create', target:'偏好', effect_id:'memory',
      content:'先给直观例子', digest:'hash', diff:null, expected_version:null, save_as:null}}});
  await page.goto('/#/projects/p/activities?run=run');
  await expect(page.getByText(/工作区记忆/)).toBeVisible();
  await expect(page.getByText(/先给直观例子/)).toBeVisible();
  await expect(page.getByLabel('补充说明')).toHaveCount(0);
  api.response = () => { api.events++; api.runtime = complete; return 200; };
  await button(page,'确认保存').click();
  await expect(button(page,'确认保存')).toHaveCount(0);
  expect(api.commands).toEqual([{command_id:expect.any(String), kind:'decision', wait_id:'mem', expected_revision:18, choice:'approve'}]);
});

test('历史先撤权时不显示在途的旧计划和差异，仍保留停止操作', async ({page}) => {
  const safe: Status = {phase:'waiting_input', allowed_actions:['cancel']};
  await scenario(page, confirm, {chat_runtime:safe, notice:'本轮资料权限已变更'});
  await page.goto(chat);
  await expect(button(page,'停止本轮')).toBeVisible();
  await expect(page.getByText(/笔记\/连接管理|保存对照表|旧正文/)).toHaveCount(0);
  await expect(button(page,'确认覆盖这一版')).toHaveCount(0);
});

test('删除卡不接管焦点与回车，用量详情默认收起，用户仍可明确拒绝', async ({page}) => {
  const api = await scenario(page, {...confirm, pending:{...confirm.pending!, preview:{
    ...confirm.pending!.preview!, operation:'delete', content:'', diff:'-旧正文', save_as:null,
  }}});
  await page.goto(chat);
  await expect(button(page,'确认删除')).toBeVisible();
  await expect(button(page,'确认删除')).not.toBeFocused();
  await page.keyboard.press('Enter');
  await expect(page.getByText(/已读事件/)).toBeHidden();
  await page.locator('summary').filter({hasText:'最近状态变化'}).click();
  await expect(page.getByText(/已读事件 1\/1/)).toBeVisible();
  api.response = () => { api.events++; api.runtime = complete; return 200; };
  await button(page,'取消删除').click();
  await expect(button(page,'确认删除')).toHaveCount(0);
  expect(api.commands.map(c => c.choice)).toEqual(['reject']);
});

test('旧版聊天不补造来源编号，摘要与旧补充入口仍可读', async ({page}) => {
  const api = await scenario(page, {phase:'waiting_input', allowed_actions:['answer','cancel']}, {
    chat_runtime:undefined, text:'请说明当前课程',
    web_sources:[{title:'历史网页', url:'https://example.org/old', version:'v1', provider:'web', quote:'旧摘录'}],
    sources:[{material_id:'a', passage_id:'p', name:'原教材', page:3, version:'v4', quote:'教材摘录'}],
  });
  await page.route('**/runs/activity/run?*', route => route.fulfill({json:{
    ...progressPage('activity','run',['waiting'],Number(new URL(route.request().url()).searchParams.get('after'))),
    reason:'clarification_required', chat_runtime:api.runtime,
  }}));
  await page.goto(chat);
  await page.getByLabel('补充说明').fill('第一章');
  await expect(button(page,'继续本次问答')).toBeEnabled();
  await expect(page.getByText(/仅摘要/)).toBeVisible();
  await expect(page.locator('.sources')).toHaveCount(2);
  await expect(page.locator('.sources').filter({hasText:/\[\d+\]/})).toHaveCount(0);
  await expect(page.getByText(/本轮计划/)).toHaveCount(0);
});

test('记忆预览中相同目标与正文只展示一次，旧撤销不能删除后来改过的版本', async ({page}) => {
  const text = '先举例再解释';
  const pending: Status = {phase:'waiting_input', allowed_actions:['cancel','tool-response'], pending:{
    kind:'decision', wait_id:'suggestion', expected_revision:9, preview:{
      area:'personal_memory', kind:'preview', operation:'create', content:text, target:text,
      expected_version:null, diff:null, save_as:null, digest:'hash', effect_id:'effect',
    },
  }};
  const api = await scenario(page, pending);
  await page.route('**/organizer/memories/**', route => route.fulfill({status:409}));
  await page.goto(chat);
  await expect(page.getByText(text, {exact:true})).toHaveCount(1);
  api.response = () => {
    api.events++;
    api.runtime = {...complete, effects:[
      {area:'personal_memory', operation:'create', memory_id:'m', version:1, duplicate:false, effect_id:'effect'},
    ]};
    return 200;
  };
  await button(page,'确认保存').click();
  await button(page,'撤销').click();
  await expect(page.getByText(/无法撤销/)).toBeVisible();
  await expect(button(page,'撤销')).toHaveCount(0);
  await expect(page.getByText(/已撤销/)).toHaveCount(0);
});

for (const next of ['新问题', '最终答复']) {
  test(next + '首次读取历史失败后能重读，不重交决定', async ({page}) => {
    const api = await scenario(page, confirm);
    const initial = page.waitForResponse(response => response.url().endsWith('/chats/s?through=run'));
    await page.goto(chat);
    await initial;
    await page.route('**/chats/s?through=run', route => route.fulfill({
      status:503, json:{detail:'本轮历史读取中断'},
    }), {times:1});
    api.response = () => {
      api.events++;
      api.runtime = next === '新问题' ? question : complete;
      if (next === '最终答复') api.history = {text:'已核对两份教材。'};
      return 200;
    };
    await button(page, '取消保存').click();
    await expect(page.getByRole('alert')).toContainText('本轮历史读取中断');
    await expect(button(page, '确认覆盖这一版')).toHaveCount(0);
    await expect(button(page, '提交回答')).toHaveCount(0);
    await expect(button(page, '重试读取本轮')).toBeVisible();
    await button(page, '重试读取本轮').click();
    if (next === '新问题') {
      await expect(page.getByRole('checkbox', {name:/甲版/})).toBeEnabled();
    } else {
      await expect(page.getByText('已核对两份教材。')).toBeVisible();
      await expect(page.getByText('整理差异')).toBeVisible();
    }
    await expect(page.getByText('本轮历史读取中断')).toHaveCount(0);
    expect(api.commands.map(c => [c.wait_id, c.choice])).toEqual([['file', 'reject']]);
  });
}

for (const clickCount of [2, 1]) {
  test('同一位置的连续点击不能顺带确认下一份文件，键盘仍可明确批准 · ' + clickCount, async ({page}) => {
    const api = await scenario(page, confirm);
    api.response = () => {
      api.events++;
      api.runtime = api.commands.length === 1
        ? {...confirm, pending:{...confirm.pending!, wait_id:'other', expected_revision:134,
          preview:{...confirm.pending!.preview!, effect_id:'second', target:'笔记/课程安排.md'}}}
        : complete;
      return 200;
    };
    await page.goto(chat);
    await page.clock.setFixedTime(new Date('2026-12-12T12:00:00Z'));
    const agree = button(page, '确认覆盖这一版');
    await agree.click();
    await expect(page.getByText('笔记/课程安排.md')).toBeVisible();
    await expect(agree).toBeEnabled();
    // A fast reply can replace the DOM node before click 2 at the same coordinates.
    await page.mouse.down({clickCount});
    await page.mouse.up({clickCount});
    await expect(agree).toBeEnabled({timeout:1500});
    await agree.focus();
    await page.keyboard.press('Enter');
    await expect(agree).toHaveCount(0);
    expect(api.commands.map(command => [command.wait_id, command.choice])).toEqual([
      ['file', 'approve'], ['other', 'approve'],
    ]);
  });
}

test('重新打开历史时不再提供失效版本的撤销按钮', async ({page}) => {
  await scenario(page, {...complete, effects:[{area:'personal_memory', operation:'create',
    memory_id:'old', version:1, effect_id:'prior', duplicate:false, can_undo:false}]});
  await page.goto(chat);
  await expect(page.getByText(/个人记忆/)).toBeVisible();
  await expect(button(page, '撤销')).toHaveCount(0);
});

test('同一消息修订后旧学习链接仍发送原回执，不能跳去新题', async ({page}) => {
  const card = {mode:'resume', goal:'继续原题', path_name:'代数', path_id:'same', receipt:'a'.repeat(64)};
  await scenario(page, complete, {learning_handoff:card});
  const seen: string[] = [];
  await page.route('**/learning-handoffs/run?*', route => {
    const params = new URL(route.request().url()).searchParams;
    seen.push(params.get('receipt') ?? '');
    return route.fulfill({status:409, json:{detail:'学习目标已变化，请重新选择。'}});
  });
  await page.goto(chat);
  const link = page.getByRole('link', {name:'查看学习建议'});
  await link.click();
  await expect(page.getByRole('alert')).toContainText('学习目标已变化');
  expect(seen[0]).toEqual('a'.repeat(64));
  const old = page.url();
  card.receipt = 'b'.repeat(64);
  await page.goto(chat);
  await link.click();
  await expect(page.getByRole('alert')).toContainText('学习目标已变化');
  expect(page.url()).not.toBe(old);
  await page.goto(old);
  await expect.poll(() => seen.at(-1)).toEqual('a'.repeat(64));
  expect(seen).toContain('b'.repeat(64));
});

test('窄屏长预览先给出目标和原文，滚动后三项决定可达且仍须明确确认', async ({page},info) => {
  await page.setViewportSize({width:390,height:750});
  const api = await scenario(page,{...confirm,pending:{...confirm.pending!,preview:{
    ...confirm.pending!.preview!,content:('覆盖后的正文。\n').repeat(120),diff:null}}});
  await page.goto(chat);
  const card = page.getByRole('group',{name:'请确认变更'});
  const review = card.locator('details').filter({hasText:'待保存内容'});
  await expect(card.getByText('笔记/连接管理.md',{exact:true})).toBeVisible();
  await expect(review.locator('pre')).toBeVisible();
  await card.locator('legend').scrollIntoViewIfNeeded();
  await review.locator('pre').evaluate(el => { el.scrollTop = el.scrollHeight; });
  await expect(review.locator('pre')).toContainText('覆盖后的正文。\n'.repeat(120), {useInnerText:false});
  for (const label of ['确认覆盖这一版','另存一份','取消保存']) {
    const b = card.getByRole('button',{name:label,exact:true});
    await b.scrollIntoViewIfNeeded();
    await expect(b).toBeInViewport();
    expect(await b.evaluate(el => Boolean(el.compareDocumentPosition(el.closest('fieldset')!.querySelector('details')!) & Node.DOCUMENT_POSITION_PRECEDING))).toBeTruthy();
    await b.click({trial:true});
  }
  await page.screenshot({path:info.outputPath('confirm-mobile.png')});
  await review.locator('summary').click();
  await expect(review.locator('pre')).toBeHidden();
  await review.locator('summary').click();
  await expect(review.locator('pre')).toContainText('覆盖后的正文');
  expect(api.commands).toEqual([]);
});
