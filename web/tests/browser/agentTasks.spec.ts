import { expect, test, type Page } from '@playwright/test';
import type { components } from '../../src/api/generated';
import { progressPage } from './runPage';

type Task = components['schemas']['TaskView'];
type Command = components['schemas']['TaskCommand'];
const button = (page: Page, name: string) => page.getByRole('button', {name, exact:true});
const chat = '/#/projects/p/chat?session=s';
const paused: Partial<Task> = {active:false, pause_reason:'user', pending:null, allowed:['amend','explain','resume','cancel']};
const limits = {max_model_calls:8, max_searches:2, max_external:4, max_actions:12, stage_output_tokens:8000, turn_output_tokens:48000};
const proposal: Task = {
  task_id:'a', revision:5, goal_revision:1, original_turn_id:'first', current_turn_id:'first',
  goal:'更新本周进度，再整理计划', state:'waiting_input', active:true, reason:null, pause_reason:null, position:null,
  plan:[{text:'保存复习清单', status:'running'}], progress:[{turn_id:'first', step:'decide', state:'completed'}],
  results:[], missing:[], scope_diff:[], scope_digest:'d'.repeat(64), recipient_revision:'r1',
  budget:{limits, remaining:{...limits, max_model_calls:6}, charged_microunits:null,
    reserved_microunits:9, billing_pending:true},
  allowed:['pause','amend','explain','clarify','cancel','tool-response'],
  pending:{kind:'decision', wait_id:'old-card', expected_revision:37, preview:{
    effect_id:'e', kind:'confirm', area:'file', operation:'overwrite', target:'复习清单.md',
    expected_version:'notes:2', content:'复习链表', digest:'hash', diff:'-数组\n+链表', save_as:null,
  }},
};

function saved(id: string) {
  return {id, request_id:'request-' + id, state:'completed', prompt:'消息 ' + id, engine:2, text:'答复 ' + id,
    sources:[], web_sources:[], editions:{}, clarifications:[], notice:'', can_link:true};
}

async function scenario(page: Page, tasks: Task[] = [proposal], session = 's') {
  const project = {id:'p', title:'数据结构', goal:'复习本周进度'};
  const api = {
    tasks, commands:[] as Command[], writes:[] as unknown[], native:true,
    history:[saved('first'), ...Array.from({length:30}, (_,i) => saved('m'+i))] as (ReturnType<typeof saved> & Record<string,unknown>)[],
    posts:[] as Record<string,string>[], receipts:new Map<string,string>(), cursors:[] as [string,number][],
    reply:(() => 200) as (cmd:Command) => number,
    recipient:{enabled:true, recipient:'本地测试模型', revision:'r1', task_limits:limits, cost_limit_available:false},
  };
  const root = '/api/projects/p';
  await page.route('/api/**', async route => {
    const req = route.request();
    const url = new URL(req.url());
    const path = url.pathname;
    const json = (value: unknown) => route.fulfill({json:value});
    if (path === '/api/status') return json({model_configured:true,chat_model_configured:true});
    if (path === '/api/projects') return json([project]);
    if (path === root) return json({project, objective:{id:'goal'}, turns:[]});
    if (path.endsWith('/materials')) return json([]);
    if (path.endsWith('/capabilities')) return json([{name:'chat', enabled:true, tools:['materials'], native_tools:api.native}]);
    if (path.endsWith('/library-access')) return json({libraries:[], default_library_ids:[]});
    if (path.includes('/chat-library-selection/')) return json({mode:'none', library_ids:[]});
    if (path.endsWith('/chat-recipient')) return json(api.recipient);
    if (path.endsWith('/chats')) return json({sessions:[{session_id:session, title:'本周进度'}], before:null});
    const id = url.searchParams.get('session_id');
    const slash = session.includes('/');
    if (slash && id !== session) return route.fulfill({status:404});
    const taskPath = root + (slash ? '/chat-tasks' : '/chats/s/tasks');
    if (path === taskPath) return json({tasks:api.tasks});
    if (path === taskPath + '/a/commands') {
      const cmd: Command = req.postDataJSON();
      api.commands.push(cmd);
      const status = api.reply(cmd);
      if (!status) return route.abort();
      if (status !== 200) return route.fulfill({status, json:{detail:'任务已改变'}});
      return json({...api.tasks[0], progress:[], plan:[], results:[], pending:null,
        explanation:cmd.kind==='explain' ? '正在核对你的选择。' : null});
    }
    if (path === root + '/runs/activity') {
      api.posts.push(req.postDataJSON());
      return route.abort();
    }
    if (path.includes('/runs/activity/receipts/')) {
      const run = api.receipts.get(path.split('/').at(-1)!);
      return run ? json({run_id:run}) : route.fulfill({status:404});
    }
    if (path === root + (slash ? '/chat-history' : '/chats/s')) {
      const q = url.searchParams;
      const end = q.has('through') ? api.history.findIndex(m => m.id === q.get('through')) + 1 :
        q.has('before') ? Number(q.get('before')) : api.history.length;
      return json({messages:api.history.slice(Math.max(0, end-30), end), before:end>30 ? end-30 : null, modern:true, can_send:true});
    }
    if (path.endsWith('/tool-response')) {
      api.writes.push(req.postDataJSON());
      return route.fulfill({status:409, json:{detail:'等待位置已改变'}});
    }
    const task = api.tasks.find(t => path === root + '/runs/activity/' + t.current_turn_id);
    if (task) {
      const after = Number(url.searchParams.get('after'));
      api.cursors.push([task.current_turn_id, after]);
      const waiting = task.state === 'waiting_input';
      return json({...progressPage('activity',task.current_turn_id,[waiting ? 'waiting' : 'running'], after),
        task_id:task.task_id, current_turn_id:task.current_turn_id, chat_runtime:{phase:task.state,
          pending:task.pending, allowed_actions:waiting ? ['tool-response'] : []}});
    }
    return route.fulfill({status:404});
  });
  return api;
}

test('queue survives reload · 31 条消息时从会话队列恢复等待卡，仍可输入', async ({page}) => {
  await scenario(page);
  await page.goto(chat);
  await expect(page.getByText('消息 m29')).toBeVisible();
  await page.reload();
  await expect(page.getByText('消息 first')).toHaveCount(0);
  await expect(page.getByText('等待确认', {exact:true})).toBeVisible();
  await expect(button(page,'确认覆盖这一版')).toBeEnabled();
  await expect(page.getByRole('textbox', {name:'消息',exact:true})).toBeEnabled();
});

test('另一标签页取消，重连时移除历史卡和不可打开的文件', async ({page}) => {
  const api = await scenario(page);
  api.history = [{...saved('first'), state:'waiting', task_id:'a',
    chat_runtime:{phase:'waiting_input', allowed_actions:['tool-response'], pending:proposal.pending}}];
  await page.goto(chat);
  await expect(button(page,'确认覆盖这一版')).toBeEnabled();
  const hidden = {area:'file', operation:'overwrite', version:2, applied:true, can_open:false, target:'受限.md'};
  api.tasks = [{...proposal, active:false, revision:6, state:'canceled', allowed:['explain'], pending:null,
    results:[{...hidden, effect_id:'a', file_id:'private'}, {...hidden, effect_id:'b'}]}];
  await page.evaluate(() => window.dispatchEvent(new Event('online')));
  await expect(page.getByText('已取消', {exact:true})).toBeVisible();
  await expect(button(page,'确认覆盖这一版')).toHaveCount(0);
  await expect(page.getByText(/受限.md|复习清单.md/)).toHaveCount(0);
  await expect(page.getByText(/文件操作已生效/)).toHaveCount(2);
  await expect(page.locator('a[href*="/workspace-files/"]')).toHaveCount(0);
  expect(api.writes).toHaveLength(0);
});

test('失效等待卡只提交原修订，409 后不代签替换卡', async ({page}) => {
  const api = await scenario(page);
  await page.goto(chat);
  await expect(button(page,'确认覆盖这一版')).toBeEnabled();
  await page.route('**/tool-response', async route => {
    api.tasks = [{...proposal, revision:6, pending:{...proposal.pending!, expected_revision:40, wait_id:'new-card',
      preview:{...proposal.pending!.preview!, target:'第二份.md'}}}];
    await route.fallback();
  });
  await button(page,'确认覆盖这一版').click();
  await expect(page.getByText('第二份.md')).toBeVisible();
  await expect(page.getByText(/已过期/)).toBeVisible();
  expect(api.writes).toEqual([{command_id:expect.any(String),kind:'decision', choice:'approve', wait_id:'old-card', expected_revision:37}]);
});

test('解释、补充和改目标用任务修订，冲突保留两处草稿', async ({page}) => {
  const api = await scenario(page);
  await page.goto(chat);
  await button(page,'解释这一步').click();
  await expect(page.getByText('正在核对你的选择。')).toBeVisible();
  await page.getByRole('textbox', {name:'消息',exact:true}).fill('另外的问题');
  await button(page,'补充要求').click();
  const input = page.getByLabel('补充内容');
  await input.fill('标出重点');
  api.reply = () => { api.tasks = [{...proposal, revision:6, ...paused}]; return 409; };
  await button(page,'提交补充').click();
  await expect(page.getByText(/已改变/)).toBeVisible();
  await expect(input).toHaveValue('标出重点');
  await expect(page.getByRole('textbox', {name:'消息',exact:true})).toHaveValue('另外的问题');
  await expect(button(page,'确认覆盖这一版')).toHaveCount(0);
  expect(api.commands).toEqual([
    {command_id:expect.any(String), task_id:'a', expected_revision:5, kind:'explain'},
    {command_id:expect.any(String), task_id:'a', expected_revision:5, kind:'amend', text:'更新本周进度，再整理计划\n标出重点'},
  ]);
  await button(page,'修改目标').click();
  await page.getByLabel('完整目标').fill('只列出清单');
  api.reply = () => { api.tasks = [{...proposal,...paused, revision:7, goal_revision:2, goal:'只列出清单'}]; return 200; };
  await button(page,'提交新目标').click();
  await expect(page.getByRole('heading',{name:'只列出清单',exact:true})).toBeVisible();
  await expect(page.getByRole('textbox',{name:'完整目标'})).toHaveCount(0);
  expect(api.commands[2]).toMatchObject({task_id:'a', expected_revision:6, kind:'amend', text:'只列出清单'});
  expect(api.writes).toEqual([]);
  expect(api.posts).toEqual([]);
});

test('插队只发给当前主任务，暂停命令断线后按原编号显式重试', async ({page}) => {
  const queued: Task = {...proposal, task_id:'b', current_turn_id:'second', original_turn_id:'second', goal:'整理错题',
    position:1, state:'queued', pending:null, active:false, allowed:['pause','cancel']};
  const api = await scenario(page, [{...proposal, allowed:[...proposal.allowed,'prioritize']}, queued]);
  await page.goto(chat);
  await button(page,'先做这项').click();
  await expect.poll(() => api.commands.length).toBe(1);
  expect(api.commands[0]).toMatchObject({kind:'prioritize', task_id:'a', other_task_id:'b', expected_revision:5});
  api.reply = () => 0;
  await button(page,'暂停').first().click();
  await expect(button(page,'重试原命令')).toBeVisible();
  await page.reload();
  await expect(button(page,'重试原命令')).toBeVisible();
  expect(api.commands).toHaveLength(2);
  api.reply = () => { api.tasks = [{...proposal,...paused,revision:6}]; return 200; };
  await button(page,'重试原命令').click();
  await expect(page.getByText('已暂停',{exact:true})).toBeVisible();
  expect(api.commands[1]).toEqual(api.commands[2]);
  expect(api.commands[1].command_id).not.toBe(api.commands[0].command_id);
  await button(page,'继续任务').click();
  await expect.poll(() => api.commands.length).toBe(4);
  expect(api.commands[3]).toEqual({kind:'resume',command_id:expect.any(String),task_id:'a',expected_revision:6});
});

test('接收方和资料库已变时先核对，选择和额度只给本任务', async ({page}, info) => {
  await page.setViewportSize({width:375, height:812});
  const api = await scenario(page, [{...proposal, ...paused, goal:null, pause_reason:'authorization',
    scope_diff:['recipient','selection'], recipient_revision:'r2'}]);
  api.history = [];
  api.recipient = {...api.recipient, revision:'r2', recipient:'新接收方'};
  await page.goto(chat);
  await expect(page.getByText(/接收方、资料库/)).toBeVisible();
  await expect(button(page,'继续任务')).toHaveCount(0);
  await expect(page.getByText('进行中',{exact:true})).toHaveCount(0);
  await button(page,'核对本任务授权').click();
  await expect(page.getByText(/新接收方/).first()).toBeVisible();
  await expect(button(page,'确认授权并继续')).toBeDisabled();
  await page.getByLabel('本任务资料库').selectOption('none');
  await page.getByLabel('模型调用上限').first().fill('12');
  await page.screenshot({path:info.outputPath('task-mobile.png'), fullPage:true});
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(375);
  expect(api.commands).toHaveLength(0);
  expect(api.posts).toHaveLength(0);
  await button(page,'确认授权并继续').click();
  await expect.poll(() => api.commands.length).toBe(1);
  expect(api.commands[0]).toEqual({command_id:expect.any(String), task_id:'a', expected_revision:5, kind:'resume',
    limits:{max_model_calls:12}, recipient_revision:'r2',
    selection:{mode:'none', library_ids:[], memory:false, web_requested:false, digest:'d'.repeat(64)}});
});

test('同一会话两条发送丢回执，刷新后逐一对账，不自动补交', async ({page}) => {
  const api = await scenario(page);
  await page.goto(chat);
  const input = page.getByRole('textbox', {name:'消息',exact:true});
  for (const [n,text] of ['明天的安排呢','再问一件事'].entries()) {
    await input.fill(text);
    await button(page,'发送新任务').click();
    await expect(button(page,'按原编号补交')).toHaveCount(n+1);
  }
  const [one,two] = api.posts;
  expect(one.request_id).not.toBe(two.request_id);
  expect(api.writes).toHaveLength(0);
  api.history[0] = {...saved('first'),request_id:one.request_id};
  api.receipts.set(one.request_id,'first');
  await input.fill('未提交的新草稿');
  await page.reload();
  await expect(button(page,'按原编号补交')).toHaveCount(1);
  await expect(input).toHaveValue('未提交的新草稿');
  expect(api.posts).toHaveLength(2);
  await button(page,'按原编号补交').click();
  await expect.poll(() => api.posts.length).toBe(3);
  expect(api.posts[2]).toEqual(two);
});

test('斜杠会话所有历史读、任务列表及命令用同一查询值', async ({page}) => {
  const api = await scenario(page, [proposal], 'team/tasks');
  await page.goto('/#/projects/p/chat?session=team%2Ftasks');
  await expect(page.getByText('消息 m29')).toBeVisible();
  await button(page,'更早的消息').click();
  await expect(page.getByText('消息 first')).toBeVisible();
  await button(page,'取消任务').click();
  await expect.poll(() => api.commands[0]?.kind).toBe('cancel');
  await page.getByRole('link',{name:'设置',exact:true}).click();
  await expect(page.getByText(/服务器标记可发送/)).toBeVisible();
});

test('切换回合重置游标，分阶段和部分交付不能显示整体完成', async ({page},info) => {
  const api = await scenario(page);
  api.history = [{...saved('first'),task_id:'a',current_turn_id:'first',reason:'continued',
    prompt:'在进度.md 里补上“复习链表”，再整理明天的计划。',text:'已将“复习链表”追加到进度.md。'}];
  await page.goto(chat);
  await expect(button(page,'确认覆盖这一版')).toBeEnabled();
  api.tasks = [{...proposal, revision:7, current_turn_id:'next'}];
  await page.evaluate(() => window.dispatchEvent(new Event('online')));
  await expect.poll(() => api.cursors).toContainEqual(['next',0]);
  api.tasks = [{...proposal, current_turn_id:'next', active:false, revision:8, state:'partial', allowed:['explain'],
    plan:[{text:'更新本周进度',status:'completed'},{text:'按讲义安排明天的复习',status:'running'}],
    progress:[{turn_id:'first',step:'write.1',state:'completed'},{turn_id:'next',step:'search.1',state:'failed'}],
    pending:null, missing:['整理明天的计划'], results:[{area:'file', file_id:'notes', operation:'append', version:2,
      effect_id:'saved', target:'进度.md', can_open:true, applied:true, needs_revision:true}]}];
  api.history.push({...saved('next'),task_id:'a',current_turn_id:'next',reason:'partial',
    prompt:'整理明天的计划',text:'第三份讲义暂时打不开，明天的复习计划还缺这一部分。'});
  await page.evaluate(() => window.dispatchEvent(new Event('online')));
  await expect(page.getByText('部分完成',{exact:true})).toBeVisible();
  await expect(page.getByRole('listitem').filter({hasText:'整理明天的计划'})).toBeVisible();
  await expect(page.getByText(/第三份讲义暂时打不开/)).toBeVisible();
  await expect(page.getByText('进行中',{exact:true})).toHaveCount(0);
  await expect(page.locator('.tool-plan [aria-current="step"]')).toHaveCount(0);
  await expect(page.getByText('已完成',{exact:true})).toHaveCount(1); // one verified step only
  await expect(page.locator('.chat-message').getByText('已完成',{exact:true})).toHaveCount(0);
  await expect(page.getByText(/需要修订/)).toBeVisible();
  await expect(page.getByRole('link',{name:'打开',exact:true})).toHaveAttribute('href','/api/projects/p/workspace-files/notes/versions/2');
  await page.getByText('实际操作',{exact:false}).first().click();
  await page.getByText('用量与费用',{exact:false}).first().click();
  await expect(page.getByText(/模型调用.*2.*8/)).toBeVisible();
  await expect(page.getByText(/实际费用.*未知/)).toBeVisible();
  await expect(page.getByText(/预留上界.*9/)).toBeVisible();
  await expect(page.getByText(/100 万微单位/)).toBeVisible();
  await page.screenshot({path:info.outputPath('task-desktop.png'),fullPage:true});
});

test('纯文本模型照常显示普通答复，无额外任务面板', async ({page}) => {
  const api = await scenario(page,[{...proposal, state:'completed', active:false, allowed:['explain'], plan:[], pending:null,
    results:[{kind:'answer',turn_id:'first',can_open:true}], progress:[{turn_id:'first',step:'answer.0',state:'completed'}]}]);
  api.native = false;
  api.history = [{...saved('first'),task_id:'a'}];
  await page.goto(chat);
  await expect(page.getByText('答复 first')).toBeVisible();
  await expect(page.getByText(/仅支持普通聊天/)).toBeVisible();
  await expect(page.getByRole('region',{name:'会话任务'})).toHaveCount(0);
  await expect(button(page,'解释这一步')).toHaveCount(0);
});

test('任务中的继续待答题、设置返回和手动入口共用原记录，提示不提交答案', async ({page}) => {
  const receipt = 'a'.repeat(64);
  const handoff = {mode:'resume', path_id:'course', path_name:'课程', goal:'复习线性表', receipt};
  const api = await scenario(page,[{...proposal, active:false, state:'completed', allowed:['explain'], pending:null,
    results:[{kind:'learning',turn_id:'first',can_open:true,learning_handoff:handoff}]}]);
  api.history = [];
  const card = {question_type:'choice', question_id:'original', objective_id:'goal',prompt:'链表如何查找？',options:{a:'逐个访问',b:'数组索引'}};
  const home = {paths:[{id:'course',name:'课程'}], path_id:'course', last:null,
    next:{goal:'复习线性表', objective_id:'goal', card, parent_id:null, paper_id:'paper', session_id:'issued', reason:'answer_pending'}};
  const opened: string[] = [];
  const hints: unknown[] = [];
  const answers: unknown[] = [];
  await page.route('**/learning-handoffs/first?*',route => {
    opened.push(new URL(route.request().url()).searchParams.get('receipt')!);
    return route.fulfill({json:home});
  });
  await page.route('**/learning-home*',route => route.fulfill({json:home}));
  await page.route('**/quizzes/paper',route => route.fulfill({json:{id:'paper',questions:[card],material_ids:[]}}));
  await page.route('**/runs/study?*',route => route.fulfill({contentType:'application/json',body:'null'}));
  await page.route('**/question-hints',route => {
    hints.push(route.request().postDataJSON());
    return route.fulfill({json:{id:'hint', text:'从表头开始', sources:[]}});
  });
  await page.route('**/lessons/hint/display',route => route.fulfill({status:204}));
  await page.route('**/turns',route => {
    answers.push(route.request().postDataJSON());
    return route.fulfill({json:{state:'completed',text:'已核对本题'}});
  });
  await page.goto(chat);
  await page.getByRole('link',{name:'继续待答题'}).click();
  await expect(button(page,'继续原待答题')).toBeVisible();
  const original = page.url();
  await page.getByRole('link',{name:'设置',exact:true}).click();
  await page.getByRole('link',{name:'返回原项目'}).click();
  await expect(page).toHaveURL(original);
  await button(page,'继续原待答题').click();
  await page.getByLabel('逐个访问').check();
  await button(page,'查看原题提示').click();
  await expect(page.getByText(/从表头开始/)).toBeVisible();
  expect(hints).toMatchObject([{question_id:'original',session_id:'issued',path_id:'course'}]);
  expect(answers).toEqual([]);
  expect(new Set(opened)).toEqual(new Set([receipt]));
  await page.goto('/#/projects/p/learn?path_id=course');
  await button(page,'继续上次').click();
  await expect(page.getByLabel('逐个访问')).toBeChecked();
  await button(page,'提交作答').click();
  await expect(page.getByText('已核对本题')).toBeVisible();
  expect(answers).toMatchObject([{question_id:'original',session_id:'issued',path_id:'course',answer:'a'}]);
  await page.route('**/learning-handoffs/first?*',route =>
    route.fulfill({status:409,json:{detail:'学习目标已变化'}}));
  await page.goto(original);
  await expect(page.getByRole('alert')).toContainText('学习目标已变化');
  await expect(button(page,'继续原待答题')).toHaveCount(0);
});

test('正在修改目标时，另一处修订不能替草稿换上新版本号', async ({page}) => {
  const api = await scenario(page);
  api.history = [];
  await page.goto(chat);
  await button(page,'修改目标').click();
  const input = page.getByRole('textbox',{name:'完整目标'});
  await input.fill('只整理讲义');
  api.tasks = [{...proposal,...paused,revision:7,goal_revision:2,goal:'改为检查目录'}];
  await page.evaluate(() => window.dispatchEvent(new Event('online')));
  await expect(page.getByText('改为检查目录',{exact:true})).toBeVisible();
  await expect(input).toHaveValue('只整理讲义');
  await expect(button(page,'提交新目标')).toBeDisabled();
  await button(page,'已核对最新目标').click();
  await button(page,'提交新目标').click();
  await expect.poll(() => api.commands).toEqual([
    {command_id:expect.any(String),task_id:'a',kind:'amend',expected_revision:7,text:'只整理讲义'},
  ]);
});

test('接收方授权在核对过程中变更，早先返回的资料范围不能再次生效', async ({page}) => {
  const api = await scenario(page, [{...proposal,...paused,scope_diff:['selection']}]);
  api.history = [];
  await page.route('**/library-access',route => route.fulfill({json:{libraries:[
    {id:'one',name:'复习讲义'},{id:'two',name:'其他课程'}],default_library_ids:['one']}}));
  await page.route('**/chat-library-selection/s',route => route.fulfill({json:{mode:'inherit',library_ids:[]}}));
  await page.goto(chat);
  await button(page,'核对本任务授权').click();
  const mode = page.getByLabel('本任务资料库');
  await mode.selectOption('selected');
  await page.getByLabel('复习讲义',{exact:true}).check();
  await expect(page.getByLabel('其他课程',{exact:true})).toHaveCount(0);
  await expect(button(page,'确认授权并继续')).toBeEnabled();
  api.recipient = {...api.recipient,enabled:false,revision:'r2',recipient:'变更后的接收方'};
  api.tasks = [{...api.tasks[0],recipient_revision:'r2',scope_digest:'e'.repeat(64),scope_diff:['recipient']}];
  await page.evaluate(() => window.dispatchEvent(new Event('online')));
  await expect(page.getByText(/请先到设置/)).toBeVisible();
  await expect(mode).toHaveValue('');
  await mode.selectOption('none');
  await expect(button(page,'确认授权并继续')).toBeDisabled();
  expect(api.commands).toEqual([]);
  expect(api.posts).toEqual([]);
});

test('迟到的队列读不能复活已取消的确认', async ({page}) => {
  const api = await scenario(page);
  api.history = [];
  await page.goto(chat);
  await expect(button(page,'确认覆盖这一版')).toBeEnabled();
  let release!:()=>void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  let started = false;
  await page.route('**/chats/s/tasks',async route => {
    started = true;
    await gate;
    return route.fulfill({json:{tasks:[proposal]}});
  },{times:1});
  await page.evaluate(() => window.dispatchEvent(new Event('online')));
  await expect.poll(() => started).toBe(true);
  api.tasks = [{...proposal,active:false,state:'canceled',revision:7,allowed:['explain'],pending:null}];
  await page.evaluate(() => window.dispatchEvent(new Event('online')));
  await expect(page.getByText('已取消',{exact:true})).toBeVisible();
  const sent = page.waitForResponse('**/chats/s/tasks');
  release();
  await sent;
  await expect(page.getByText('已取消',{exact:true})).toBeVisible();
  await expect(button(page,'确认覆盖这一版')).toHaveCount(0);
  expect(api.writes).toEqual([]);
});

test('历史仍是运行中而队列首读已完成时补读本轮答复', async ({page}) => {
  const api = await scenario(page,[{...proposal,state:'completed',active:false,allowed:['explain'],plan:[],pending:null,
    results:[{kind:'answer',turn_id:'first',can_open:true}],progress:[{turn_id:'first',step:'answer.0',state:'completed'}]}]);
  api.history = [{...saved('first'),task_id:'a'}];
  await page.route('**/chats/s',route => route.fulfill({json:{messages:[{...api.history[0],state:'running',text:''}],
    before:null,modern:true,can_send:true}}));
  await page.goto(chat);
  await expect(page.getByText('答复 first')).toBeVisible();
  await expect(page.getByRole('region',{name:'会话任务'})).toHaveCount(0);
});

test('错配的临时回执不锁定错误回合，后续查询按请求编号恢复', async ({page}) => {
  const api = await scenario(page);
  await page.goto(chat);
  await page.getByRole('textbox',{name:'消息',exact:true}).fill('再查一处');
  await button(page,'发送新任务').click();
  await expect(button(page,'按原编号查询')).toBeEnabled();
  const id = api.posts[0].request_id;
  api.receipts.set(id,'m3');
  await button(page,'按原编号查询').click();
  await expect(page.getByText(/回执和聊天记录尚未匹配/)).toBeVisible();
  api.history[0] = {...saved('first'),request_id:id};
  api.receipts.set(id,'first');
  await button(page,'按原编号查询').click();
  await expect(button(page,'按原编号查询')).toHaveCount(0);
  expect(api.posts).toHaveLength(1);
});

test('待确认消息保留各自记忆选择，下一份草稿独立设定', async ({page}) => {
  const api = await scenario(page);
  await page.goto(chat);
  const input = page.getByRole('textbox',{name:'消息',exact:true});
  const memory = page.getByRole('checkbox',{name:'本轮允许使用记忆'});
  await memory.uncheck();
  await input.fill('不需要记忆');
  await button(page,'发送新任务').click();
  await expect(button(page,'按原编号补交')).toBeVisible();
  await expect(memory).not.toBeChecked();
  await memory.check();
  await input.fill('这条允许');
  await button(page,'发送新任务').click();
  await expect(button(page,'按原编号补交')).toHaveCount(2);
  await expect(page.getByText('这条消息不使用记忆。')).toHaveCount(1);
  expect(api.posts[0].memory).toBe(false);
  expect(api.posts[1].memory).toBeUndefined();
  await page.locator('.task-pending').filter({hasText:'不需要记忆'}).getByRole('button',{name:'按原编号补交'}).click();
  await expect.poll(() => api.posts[2]).toEqual(api.posts[0]);
});
