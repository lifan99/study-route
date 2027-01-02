import { expect, test, type Page, type Route } from '@playwright/test';
import type { components } from '../../src/api/generated';
import { progressPage } from './runPage';

type Task = components['schemas']['TaskView'];
type Command = components['schemas']['TaskCommand'];
const button = (page: Page, name: string) => page.getByRole('button', {name, exact:true});
async function openTasks(page: Page) {
  const toggle = page.locator('.topbar-task');
  await expect(toggle).toBeVisible();
  if (await toggle.getAttribute('aria-expanded') !== 'true') await toggle.click();
  await expect(page).toHaveURL(/tab=jobs/);
}
const chat = '/#/projects/p/chat?session=s';
async function openComposerOptions(page: Page) {
  const options = page.getByRole('button', {name:'本轮选项', exact:true});
  if (await options.getAttribute('aria-expanded') !== 'true') await options.click();
}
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
    if (path === '/api/source-libraries') return json([]);
    if (path.endsWith('/library-access')) return json({home:false, library_ids:[], libraries:[], default_library_ids:[]});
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
  const api = await scenario(page);
  await page.goto(chat);
  await expect(page.getByText('消息 m29')).toBeVisible();
  await page.reload();
  await expect(page.getByText('消息 first')).toHaveCount(0);
  await expect(page.getByText('等待确认', {exact:true})).toBeVisible();
  await expect(button(page,'确认覆盖这一版')).toBeEnabled();
  await expect(page.getByRole('textbox', {name:'消息',exact:true})).toBeEnabled();
  const jump = page.getByRole('button', {name:/有文件变更待确认.*查看变更/});
  await expect(jump).toBeInViewport({ratio:1});
  await composer(page).fill('下一条问题');
  await jump.click();
  const heading = page.locator('.task-row .tool-card > legend');
  await expect(heading).toBeFocused();
  await expect(heading).toBeInViewport({ratio:1});
  await expect(page.getByText('复习清单.md', {exact:true})).toBeInViewport({ratio:1});
  await expect(button(page,'确认覆盖这一版')).not.toBeFocused();
  await expect(composer(page)).toHaveValue('下一条问题');
  expect(api.posts).toEqual([]);
  expect(api.writes).toEqual([]);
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
  await expect(page.locator('.task-jump')).toHaveCount(0);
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
  await openTasks(page);
  await expect(page.locator('.task-row[data-active="true"]')).toHaveCount(1);
  await expect(button(page,'确认覆盖这一版')).toHaveCount(1);
  await page.getByRole('button', {name:'收起会话任务', exact:true}).click();
  await expect(page.getByRole('button', {name:'展开会话任务', exact:true})).toHaveAttribute('aria-expanded','false');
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
  await openTasks(page);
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
  await openTasks(page);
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
  await openTasks(page);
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

for (const storage of ['sessionStorage','localStorage']) {
  test(`个人版不能访问 ${storage} 时提示开启存储`, async ({page}) => {
    const api = await scenario(page);
    await page.addInitScript(name => Object.defineProperty(window, name, {
      get() { throw new DOMException('Storage blocked', 'SecurityError'); },
    }), storage);
    await page.goto(chat);
    await expect(page.getByText(/允许本站使用存储/)).toBeVisible();
    expect(api.posts).toHaveLength(0);
  });
}

test('个人版忽略改名前的记录，刷新只恢复当前草稿', async ({page}) => {
  const api = await scenario(page);
  const oldDraft = 'zhibu.chat.draft.["p","s"]';
  const oldReceipt = 'zhibu.chat.submission:p:s';
  const receipt = JSON.stringify({id:'sent',sessionId:'s',body:{activity:'chat',session_id:'s',prompt:'旧消息'}});
  await page.addInitScript(({oldDraft,oldReceipt,receipt}) => {
    if (sessionStorage.getItem('initialized')) return;
    sessionStorage.setItem('initialized','1');
    sessionStorage.setItem(oldDraft,'旧草稿');
    sessionStorage.setItem(oldReceipt,receipt);
    localStorage.setItem('zhibu.draft.p','旧练习');
  },{oldDraft,oldReceipt,receipt});
  await page.goto(chat);
  const input = composer(page);
  await expect(input).toBeEnabled();
  await expect(input).toHaveValue('');
  await expect(button(page,'按原编号补交')).toHaveCount(0);
  await input.fill('当前草稿');
  await page.reload();
  await expect(input).toHaveValue('当前草稿');
  await expect(button(page,'按原编号补交')).toHaveCount(0);
  expect(api.posts).toHaveLength(0);
  expect(await page.evaluate(({oldDraft,oldReceipt}) => [
    sessionStorage.getItem(oldDraft), sessionStorage.getItem(oldReceipt),
    localStorage.getItem('zhibu.draft.p'), localStorage.getItem('studyroute.draft.p'),
  ],{oldDraft,oldReceipt})).toEqual(['旧草稿',receipt,'旧练习',null]);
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
  await openTasks(page);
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
  await openTasks(page);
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
  const issues: string[] = [];
  page.on('request', request => {
    if (request.method() === 'POST' && /\/questions(?:\?|$)/.test(request.url())) issues.push(request.url());
  });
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
  await expect(page.getByRole('navigation',{name:'引导学习分区'})).toBeVisible();
  await expect(page.getByText('链表如何查找？',{exact:true})).toBeVisible();
  expect(issues).toEqual([]);
  expect(hints).toEqual([]);
  expect(answers).toEqual([]);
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
  await openTasks(page);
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
  await openTasks(page);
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
  await openComposerOptions(page);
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

const wake = (page: Page) => page.evaluate(() => window.dispatchEvent(new Event('focus')));
const composer = (page:Page) => page.getByRole('textbox',{name:'消息',exact:true});

test('接收方核对失败和变化时保留费用草稿，确认新接收方才发送', async ({page}) => {
  const api = await scenario(page,[]);
  api.recipient.cost_limit_available = true;
  await page.goto(chat);
  await openComposerOptions(page);
  await page.getByText(/本次接收方与额度/).click();
  const amount = page.getByLabel('费用（微单位）上限');
  await amount.fill('1200');
  await composer(page).fill('只查一篇');
  await expect(button(page,'发送')).toBeEnabled();
  const unavailable = (route:Route) => route.fulfill({status:503});
  await page.route('**/chat-recipient',unavailable);
  await wake(page);
  await expect(button(page,'发送')).toBeDisabled();
  await expect(amount).toHaveValue('1200');
  await page.reload();
  await expect(composer(page)).toHaveValue('只查一篇');
  await expect(button(page,'发送')).toBeDisabled();
  await page.unroute('**/chat-recipient',unavailable);
  api.recipient = {...api.recipient,recipient:'新线路',revision:'r2',cost_limit_available:false};
  await wake(page);
  await openComposerOptions(page);
  await page.getByText(/本次接收方与额度/).click();
  await expect(amount).toHaveValue('1200');
  await expect(button(page,'发送')).toBeDisabled();
  api.recipient.cost_limit_available = true;
  await wake(page);
  await button(page,'已核对新接收方').click();
  await expect(button(page,'发送')).toBeEnabled();
  expect(api.posts).toHaveLength(0);
  await button(page,'发送').click();
  await expect.poll(() => api.posts[0]).toMatchObject({recipient_revision:'r2',limits:{max_microunits:1200},prompt:'只查一篇'});
});

test('初次核对失败的当前协议不能省略接收方，旧接口仍可普通聊天', async ({page}) => {
  const api = await scenario(page,[]);
  await page.route('**/chat-recipient',route => route.fulfill({status:503}));
  await page.goto(chat);
  await composer(page).fill('仅普通聊天');
  await expect(button(page,'发送')).toBeDisabled();
  await expect(page.getByText(/暂时无法核对接收方/)).toBeVisible();
  await page.route('**/capabilities',route => route.fulfill({json:[{name:'chat',enabled:true,tools:[]}]}));
  await page.route('**/chats/s/tasks',route => route.fulfill({status:404}));
  await page.reload();
  await button(page,'发送').click();
  await expect.poll(() => api.posts.length).toBe(1);
  expect(api.posts[0]).not.toHaveProperty('recipient_revision');
});

test('撤权时材料读取失败仍立即遮住旧来源，历史失败后同一范围也会重试', async ({page}) => {
  const api = await scenario(page);
  api.history = [{...saved('first'),task_id:'a',text:'私有的旧答复',
    file_sources:[{file_id:'f',path:'私有文件.md',version:1,offset:0,quote:'旧引文',citation_index:0}]}];
  await page.goto(chat);
  await expect(page.getByText('私有的旧答复')).toBeVisible();
  await expect(page.getByText(/私有文件.md/)).toBeVisible();
  let release!:()=>void;
  const gate = new Promise<void>(resolve => {release = resolve;});
  let started = false;
  api.tasks = [{...proposal,goal:null,pending:null,allowed:['cancel'],scope_diff:['files'],scope_digest:'b'.repeat(64)}];
  api.history = [{...saved('first'),task_id:'a',text:'',notice:'当前无权查看旧来源'}];
  await page.route('**/materials',route => route.fulfill({status:503}));
  await page.route('**/chats/s',async route => {
    started = true; await gate;
    return route.fulfill({status:503});
  },{times:1});
  await wake(page);
  await expect.poll(() => started).toBe(true);
  await expect(page.getByText(/私有的旧答复|私有文件.md|旧引文/)).toHaveCount(0);
  await expect(page.locator('a[href*="/workspace-files/f"]')).toHaveCount(0);
  release();
  await expect(page.getByText('当前无权查看旧来源')).toBeVisible();
  await expect(page.getByText(/私有的旧答复|私有文件.md|旧引文/)).toHaveCount(0);
});

test('延迟 409 时保留前后两份草稿，切换编辑不能自动补交或放宽额度', async ({page}) => {
  const api = await scenario(page,[]);
  let release!:()=>void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  await page.route('**/runs/activity',async route => {
    api.posts.push(route.request().postDataJSON());
    await gate;
    return route.fulfill({status:409,json:{detail:'接收方已改变'}});
  });
  await page.goto(chat);
  await openComposerOptions(page);
  await page.getByText(/本次接收方与额度/).click();
  await page.getByLabel('模型调用上限').fill('2');
  await composer(page).fill('问题甲');
  await button(page,'发送').click();
  await expect.poll(() => api.posts.length).toBe(1);
  await composer(page).fill('问题乙');
  await page.getByLabel('模型调用上限').fill('5');
  release();
  await expect(button(page,'编辑这条草稿')).toBeVisible();
  await expect(composer(page)).toHaveValue('问题乙');
  await page.reload();
  await button(page,'编辑这条草稿').click();
  await expect(composer(page)).toHaveValue('问题甲');
  await openComposerOptions(page);
  await page.getByText(/本次接收方与额度/).click();
  await expect(page.getByLabel('模型调用上限')).toHaveValue('2');
  await button(page,'编辑这条草稿').click();
  await expect(composer(page)).toHaveValue('问题乙');
  await expect(page.getByLabel('模型调用上限')).toHaveValue('5');
  await expect(button(page,'按原编号补交')).toHaveCount(0);
  expect(api.posts).toHaveLength(1);
});

for (const conflict of [false,true]) {
  test('队列中断时收起操作，重连恢复原修订和文字 · ' + (conflict ? '409 后' : '编辑中'), async ({page}) => {
    const api = await scenario(page);
    api.history = [];
    await page.goto(chat);
    await openTasks(page);
    await button(page,conflict ? '补充要求' : '修改目标').click();
    const input = page.getByRole('textbox',{name:conflict ? '补充内容' : '完整目标'});
    await input.fill('尚未送达的文字');
    const unavailable = (route:Route) => route.fulfill({status:503});
    await page.route('**/chats/s/tasks',unavailable);
    if (conflict) {
      api.reply = () => 409;
      await button(page,'提交补充').click();
    } else await wake(page);
    await expect(button(page,'刷新任务')).toBeVisible();
    await expect(input).toHaveCount(0);
    await expect(button(page,'确认覆盖这一版')).toHaveCount(0);
    await expect(page.getByText(/复习清单.md|更新本周进度/)).toHaveCount(0);
    api.tasks = [{...proposal,...paused,revision:7,goal:'新目标'}];
    await page.unroute('**/chats/s/tasks',unavailable);
    await button(page,'刷新任务').click();
    await expect(input).toHaveValue('尚未送达的文字');
    await expect(button(page,conflict ? '提交补充' : '提交新目标')).toBeDisabled();
    await expect(button(page,'已核对最新目标')).toBeVisible();
    expect(api.commands).toHaveLength(conflict ? 1 : 0);
    expect(api.writes).toEqual([]);
  });
}

test('继续任务遇接收方失联也保留费用上限', async ({page}) => {
  const api = await scenario(page,[{...proposal,...paused}]);
  api.recipient.cost_limit_available = true;
  await page.goto(chat);
  await openTasks(page);
  await button(page,'调整额度').click();
  const amount = page.locator('.task-options').getByLabel('费用（微单位）上限');
  await amount.fill('125');
  const unavailable = (route:Route) => route.fulfill({status:503});
  await page.route('**/chat-recipient',unavailable);
  await wake(page);
  await expect(button(page,'按此额度继续')).toBeDisabled();
  await expect(amount).toHaveValue('125');
  await page.unroute('**/chat-recipient',unavailable);
  await wake(page);
  await button(page,'按此额度继续').click();
  await expect.poll(() => api.commands[0]).toMatchObject({kind:'resume',task_id:'a',limits:{max_microunits:125}});
});

test('首屏队列已撤权时重读更早返回的历史', async ({page}) => {
  const api = await scenario(page,[{...proposal,...paused,scope_diff:['files'],goal:null}]);
  api.history = [{...saved('first'),task_id:'a',text:'失效的旧回答'}];
  let release!:()=>void;
  const gate = new Promise<void>(resolve => {release = resolve;});
  await page.route('**/chats/s/tasks',async route => {await gate; return route.fallback();});
  await page.goto(chat);
  await expect(page.getByText('失效的旧回答')).toBeVisible();
  api.history = [{...saved('first'),task_id:'a',text:'',notice:'已撤回授权'}];
  release();
  await expect(page.getByText('失效的旧回答')).toHaveCount(0);
  await expect(page.getByText('已撤回授权')).toBeVisible();
});

test('核对失联期间开始的草稿仍绑定最后显示的接收方修订', async ({page}) => {
  const api = await scenario(page,[]);
  api.recipient.cost_limit_available = true;
  await page.goto(chat);
  await openComposerOptions(page);
  await page.getByText(/本次接收方与额度.*本地测试模型/).click();
  const unavailable = (route:Route) => route.fulfill({status:503});
  await page.route('**/chat-recipient',unavailable);
  await wake(page);
  await expect(page.getByText(/暂时无法核对接收方/)).toBeVisible();
  await composer(page).fill('失联时开始起草');
  await page.getByLabel('费用（微单位）上限').fill('35');
  await page.unroute('**/chat-recipient',unavailable);
  api.recipient = {...api.recipient,revision:'r2',recipient:'新接收方'};
  await wake(page);
  await expect(page.getByText(/本次接收方与额度.*新接收方/)).toBeVisible();
  await expect(button(page,'发送')).toBeDisabled();
  expect(api.posts).toHaveLength(0);
  await button(page,'已核对新接收方').click();
  await button(page,'发送').click();
  await expect.poll(() => api.posts[0]).toMatchObject({
    recipient_revision:'r2',prompt:'失联时开始起草',limits:{max_microunits:35},
  });
});

test('会话断线后活动页不接管回执，回到原会话补交遭拒保留两份草稿', async ({page}) => {
  const api = await scenario(page, []);
  api.recipient.cost_limit_available = true;
  await page.route('**/activities', route => route.fulfill({json:[]}));
  await page.route('**/chats', route => route.fulfill({json:{
    sessions:[{session_id:'s',title:'本周进度',empty:false}],before:null,
  }}));
  await page.goto(chat);
  await openComposerOptions(page);
  await page.getByText(/本次接收方与额度/).click();
  await page.getByLabel('费用（微单位）上限').fill('50');
  await composer(page).fill('第一条消息');
  await button(page,'发送').click();
  const retry = button(page,'按原编号补交');
  await expect(retry).toBeEnabled();
  await composer(page).fill('新的草稿');
  const original = api.recipient;
  api.recipient = {...original,revision:'r2',recipient:'其他接收方',cost_limit_available:false};
  const lookups:string[] = [];
  await page.route('**/runs/activity/receipts/*', route => {
    lookups.push(route.request().url());
    return route.fallback();
  });
  await page.goto('/#/projects/p/activities');
  await expect(page.getByLabel('本轮允许使用记忆')).toBeVisible();
  await page.evaluate(() => window.dispatchEvent(new Event('online')));
  await expect(retry).toHaveCount(0);
  await button(page,'归档对话「本周进度」').click();
  expect(lookups).toEqual([]);
  await page.getByRole('alert').getByRole('link',{name:'原对话'}).click();
  await expect(composer(page)).toHaveValue('新的草稿');
  await expect.poll(() => lookups.length).toBeGreaterThan(0);
  await openComposerOptions(page);
  await expect(page.getByText(/本次接收方与额度.*其他接收方/)).toBeVisible();
  await expect(button(page,'按原编号查询')).toBeEnabled();
  await expect(retry).toBeDisabled();
  api.recipient = original;
  await wake(page);
  await expect(retry).toBeEnabled();
  expect(api.posts).toHaveLength(1);
  await page.route('**/runs/activity', route => {
    api.posts.push(route.request().postDataJSON());
    return route.fulfill({status:403,json:{detail:'原授权已失效'}});
  });
  await retry.click();
  await expect(page.locator('aside.task-pending')).toContainText('第一条消息');
  await page.reload();
  await expect(composer(page)).toHaveValue('新的草稿');
  await expect(button(page,'按原编号查询')).toHaveCount(0);
  await button(page,'编辑这条草稿').click();
  await expect(composer(page)).toHaveValue('第一条消息');
  await expect(page.locator('aside.task-pending')).toContainText('新的草稿');
  expect(api.posts).toHaveLength(2);
  expect(api.posts[1]).toEqual(api.posts[0]);
  expect(api.posts[0]).not.toHaveProperty('origin');
});

test('原编号补交也必须先核对原接收方和费用，单独查询仍可用', async ({page}) => {
  const api = await scenario(page,[]);
  api.recipient.cost_limit_available = true;
  await page.goto(chat);
  await openComposerOptions(page);
  await page.getByText(/本次接收方与额度/).click();
  await composer(page).fill('保留原上限的消息');
  await page.getByLabel('费用（微单位）上限').fill('50');
  await button(page,'发送').click();
  const retry = button(page,'按原编号补交');
  await expect(retry).toBeEnabled();
  const unavailable = (route:Route) => route.fulfill({status:503});
  await page.route('**/chat-recipient',unavailable);
  await wake(page);
  await expect(page.getByText(/暂时无法核对接收方/)).toBeVisible();
  await expect(retry).toBeDisabled();
  await expect(button(page,'按原编号查询')).toBeEnabled();
  await page.unroute('**/chat-recipient',unavailable);
  const original = api.recipient;
  api.recipient = {...original,revision:'r2',recipient:'新线路'};
  await wake(page);
  await expect(page.getByText(/本次接收方与额度.*新线路/)).toBeVisible();
  await expect(retry).toBeDisabled();
  api.recipient = {...original,cost_limit_available:false};
  await wake(page);
  await expect(page.getByText(/本次接收方与额度.*本地测试模型/)).toBeVisible();
  await expect(retry).toBeDisabled();
  expect(api.posts).toHaveLength(1);
  api.recipient = original;
  await wake(page);
  await retry.click();
  await expect.poll(() => api.posts[1]).toEqual(api.posts[0]);
});

test('返回会话后旧页面收到 409，继续写乙不能覆盖已退回的甲', async ({page}) => {
  const api = await scenario(page,[]);
  let release!:()=>void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  await page.route('**/runs/activity',async route => {
    api.posts.push(route.request().postDataJSON());
    await gate;
    return route.fulfill({status:409,json:{detail:'旧提交被拒绝'}});
  });
  await page.goto(chat);
  await openComposerOptions(page);
  await page.getByText(/本次接收方与额度/).click();
  await page.getByLabel('模型调用上限').fill('2');
  await composer(page).fill('先写的甲');
  await button(page,'发送').click();
  await expect.poll(() => api.posts.length).toBe(1);
  await page.getByRole('link',{name:'设置',exact:true}).click();
  await page.getByRole('link',{name:'返回原项目',exact:true}).click();
  await composer(page).fill('回来写的乙');
  await openComposerOptions(page);
  await page.getByText(/本次接收方与额度/).click();
  await page.getByLabel('模型调用上限').fill('4');
  const response = page.waitForResponse('**/runs/activity');
  release();
  expect((await response).status()).toBe(409);
  await expect(button(page,'编辑这条草稿')).toBeVisible();
  await expect(button(page,'按原编号补交')).toHaveCount(0);
  await expect(composer(page)).toHaveValue('回来写的乙');
  await composer(page).fill('回来写的乙，接着写');
  await page.reload();
  await button(page,'编辑这条草稿').click();
  await expect(composer(page)).toHaveValue('先写的甲');
  await openComposerOptions(page);
  await page.getByText(/本次接收方与额度/).click();
  await expect(page.getByLabel('模型调用上限')).toHaveValue('2');
  await button(page,'编辑这条草稿').click();
  await expect(composer(page)).toHaveValue('回来写的乙，接着写');
  await expect(page.getByLabel('模型调用上限')).toHaveValue('4');
  expect(api.posts).toHaveLength(1);
});

test('工具模型不可用时保留原任务，切换后先核对授权', async ({page}) => {
  const waiting:Task = {...proposal,...paused,state:'interrupted',pause_reason:'waiting_model',reason:'waiting_model'};
  const api = await scenario(page,[{...waiting,allowed:['explain','cancel','amend']}]);
  api.native = false;
  await page.goto(chat);
  await expect(page.getByText('等待切换到支持工具的模型',{exact:true})).toBeVisible();
  await expect(button(page,'继续任务')).toHaveCount(0);
  api.native = true;
  api.tasks = [waiting];
  await page.reload();
  await openTasks(page);
  await expect(button(page,'核对本任务授权')).toBeEnabled();
  await expect(button(page,'继续任务')).toHaveCount(0);
  expect(api.commands).toEqual([]);
});

test('网页查空后刷新仍能看到部分完成和原因', async ({page}) => {
  await scenario(page,[{...proposal,...paused,state:'partial',reason:'web_search_empty',pause_reason:null,allowed:['explain']}]);
  await page.goto(chat);
  await expect(page.getByText('网页检索没有找到可核对的结果')).toBeVisible();
  await page.reload();
  await expect(page.getByText('部分完成',{exact:true})).toBeVisible();
  await expect(page.getByText('网页检索没有找到可核对的结果')).toBeVisible();
});


test('T02 空会话不重发', async ({page}) => {
  const api = await scenario(page, []);
  api.history = [];
  await page.goto(chat);
  await expect(page.getByRole('heading',{name:'今天想学点什么？'})).toBeVisible();
  await page.getByLabel('消息',{exact:true}).fill('尚未发送');
  await page.getByRole('link',{name:'资料库',exact:true}).click();
  await page.getByRole('link',{name:'回到对话',exact:true}).click();
  await expect(page.getByLabel('消息',{exact:true})).toHaveValue('尚未发送');
  expect(api.posts).toHaveLength(0);
});


test('T03 选择未保存不发送', async ({page}) => {
  const api = await scenario(page, []);
  await page.route('**/library-access', route => route.fulfill({json:{
    libraries:[{id:'a',name:'高数'}],default_library_ids:['a'],
  }}));
  let mode = 'selected';
  await page.route('**/chat-library-selection/s', route => {
    if (route.request().method() === 'PUT') mode = route.request().postDataJSON().mode;
    return route.fulfill({headers:{etag:'"0"'}, json:{mode,library_ids:mode === 'selected' ? ['a'] : []}});
  });
  await page.goto(chat);
  await page.getByLabel('消息',{exact:true}).fill('解释导数');
  const send = page.getByRole('button',{name:'发送',exact:true});
  await expect(send).toBeEnabled();
  await page.getByRole('button',{name:'会话资料库'}).click();
  await page.getByLabel('高数',{exact:true}).uncheck();
  await expect(send).toBeDisabled();
  await page.getByRole('button',{name:'保存会话选库'}).click();
  await expect(send).toBeEnabled();
  await page.reload();
  await page.getByRole('button',{name:'会话资料库'}).click();
  await expect(page.getByLabel('选库方式')).toHaveValue('none');
  expect(api.posts).toHaveLength(0);
});

test('F01 过期选库保存不能放行未保存的选择或读取旧范围', async ({page}) => {
  const api = await scenario(page, []);
  type Choice = {mode:'inherit'|'selected'|'none'; library_ids:string[]};
  await page.route('**/library-access', route => route.fulfill({json:{
    libraries:[{id:'a',name:'合成受限库'}], default_library_ids:[],
  }}));
  let stored: Choice = {mode:'inherit', library_ids:[]};
  let release!: () => void;
  const held = new Promise<void>(resolve => { release = resolve; });
  let started!: () => void;
  const began = new Promise<void>(resolve => { started = resolve; });
  let responded = false, puts = 0;
  await page.route('**/chat-library-selection/s', async route => {
    if (route.request().method() === 'PUT') {
      puts++;
      stored = route.request().postDataJSON() as Choice;
      started();
      await held;
      await route.fulfill({headers:{etag:'"0"'}, json: stored});
      responded = true;
      return;
    }
    return route.fulfill({headers:{etag:'"0"'}, json: stored});
  });
  await page.goto(chat);
  const input = page.getByLabel('消息', {exact:true});
  await input.fill('请直接核对第一段的纸轮记录');
  const send = page.getByRole('button', {name:'发送', exact:true});
  await expect(send).toBeEnabled();
  await page.getByRole('button', {name:'会话资料库', exact:true}).click();
  await page.getByLabel('选库方式').selectOption('selected');
  await page.getByLabel('合成受限库', {exact:true}).check();
  await expect(send).toBeDisabled();
  await page.getByRole('button', {name:'保存会话选库'}).click();
  await began;
  await page.keyboard.press('Escape');
  await page.locator('.workspace-files summary').click();
  await page.getByRole('button', {name:'展开文件管理', exact:true}).click();
  await expect(page.locator('.workspace-files-page')).toBeVisible();
  await page.getByRole('button', {name:'返回对话', exact:true}).click();
  const trigger = page.getByRole('button', {name:'会话资料库', exact:true});
  await trigger.click();
  await expect(page.getByLabel('选库方式')).toHaveValue('selected');
  await page.getByLabel('选库方式').selectOption('none');
  await expect(send).toBeDisabled();
  release();
  await expect.poll(() => responded).toBe(true);
  await page.waitForTimeout(300);
  await expect(page.getByLabel('选库方式')).toHaveValue('none');
  await expect(trigger).toContainText('未保存');
  await expect(send).toBeDisabled();
  await page.keyboard.press('Escape');
  await input.press('Enter');
  await page.waitForTimeout(250);
  expect(api.posts).toEqual([]);
  expect(puts).toBe(1);
  expect(stored).toEqual({mode:'selected',library_ids:['a']});
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test('长问题保留末句，按实际发送的 Unicode 字符数限制提交', async ({page}) => {
  const api = await scenario(page, []);
  api.history = [];
  await page.goto(chat);
  const input = page.getByLabel('消息', {exact:true});
  const send = button(page, '发送');
  const question = '🌏'.repeat(1996) + '\n为什么';
  await input.focus();
  await page.keyboard.insertText('开头' + question);
  await expect(input).toHaveValue('开头' + question);
  await expect(input).toHaveAccessibleDescription(/超出 2 字/);
  await expect(send).toBeDisabled();
  await input.press('Enter');
  await input.evaluate(el => (el as HTMLTextAreaElement).form!.requestSubmit());
  await expect(input).toHaveValue('开头' + question);
  await input.fill('  ' + question + '\n');
  await expect(send).toBeEnabled();
  await expect(input).not.toHaveAttribute('aria-invalid', 'true');
  await send.click();
  await expect.poll(() => api.posts.map(post => post.prompt)).toEqual([question]);
});

test('T03 中文输入法组词期间不误发送', async ({page}) => {
  const api = await scenario(page, []);
  api.history = [];
  await page.goto(chat);
  const input = page.getByLabel('消息',{exact:true});
  await input.fill('导数');
  await expect(page.getByRole('button',{name:'发送',exact:true})).toBeEnabled();
  await input.evaluate(el => el.dispatchEvent(new CompositionEvent('compositionstart',{bubbles:true,data:'导数'})));
  await input.press('Enter');
  expect(api.posts).toHaveLength(0);
  await input.evaluate(el => el.dispatchEvent(new CompositionEvent('compositionend',{bubbles:true,data:'导数'})));
  await input.press('Enter');
  await expect.poll(() => api.posts.length).toBe(1);
});


test('T03 关闭选库不提交未保存选择，刷新后仍是已保存范围', async ({page}) => {
  const api = await scenario(page, []);
  await page.route('**/library-access', route => route.fulfill({json:{
    libraries:[{id:'a',name:'高数'},{id:'b',name:'线代'}],default_library_ids:['a'],
  }}));
  let puts = 0;
  await page.route('**/chat-library-selection/s', route => {
    if (route.request().method() === 'PUT') puts++;
    return route.fulfill({json:{mode:'selected',library_ids:['a','b']}});
  });
  await page.goto(chat);
  await page.getByLabel('消息',{exact:true}).fill('解释导数');
  const send = page.getByRole('button',{name:'发送',exact:true});
  await expect(send).toBeEnabled();
  await page.getByRole('button',{name:'会话资料库'}).click();
  await page.getByLabel('线代',{exact:true}).uncheck();
  await expect(send).toBeDisabled();
  await page.keyboard.press('Escape');
  await expect(page.getByLabel('选库方式')).toHaveCount(0);
  await expect(page.getByRole('button',{name:'会话资料库'})).toBeFocused();
  await expect(send).toBeDisabled();
  expect(puts).toBe(0);
  await page.reload();
  await expect(send).toBeEnabled();
  await expect(page.getByLabel('选库方式')).toHaveCount(0);
  expect(puts).toBe(0);
  expect(api.posts).toHaveLength(0);
});


test('T03 打开长会话定位到最新消息', async ({page}) => {
  await scenario(page, []);
  await page.setViewportSize({width:375,height:812});
  await page.goto(chat);
  await expect(page.getByText('答复 m29',{exact:true})).toBeVisible();
  const scroll = page.locator('.chat-scroll');
  await expect.poll(() => scroll.evaluate(element =>
    element.scrollHeight - element.scrollTop - element.clientHeight)).toBeLessThanOrEqual(2);
  expect(await page.getByText('答复 m29',{exact:true}).evaluate(element => {
    const box = document.querySelector('.chat-scroll')!.getBoundingClientRect();
    const item = element.getBoundingClientRect();
    return item.top >= box.top && item.bottom <= box.bottom;
  })).toBe(true);
});


// --- T03 return-repair regressions: menu modality, popover geometry, file-entry overlap ---

type LibraryChoice = {mode:'inherit'|'selected'|'none'; library_ids:string[]};
const repairLibraries = Array.from({length:10}, (_,i) => ({
  id:'lib' + String(i+1).padStart(2,'0'), name:'资料库' + String(i+1).padStart(2,'0'),
}));

async function repairLibraryFixture(page: Page, initialCount = 10) {
  const api = await scenario(page, []);
  api.history = [];
  let count = initialCount;
  let selection: LibraryChoice = {mode:'inherit', library_ids:[]};
  const puts: LibraryChoice[] = [];
  await page.route('**/projects/p/library-access', route => route.fulfill({json:{
    libraries:repairLibraries.slice(0,count), default_library_ids:['lib01'],
  }}));
  await page.route('**/chat-library-selection/s', route => {
    if (route.request().method() === 'PUT') {
      selection = route.request().postDataJSON() as LibraryChoice;
      puts.push(selection);
    }
    return route.fulfill({headers:{etag:'"0"'}, json:selection});
  });
  return {api, setCount:(value:number) => {count=value;}, selection:() => selection, puts};
}

async function settleFrames(page: Page) {
  await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(
    () => requestAnimationFrame(() => resolve()),
  )));
}

const repairPopupViews = [[340,760],[390,844],[1380,880],[844,390]] as const;

for (const [width,height] of repairPopupViews) {
  test(`T03 返修：空会话展开额度后选项在 ${width}×${height} 内完整可达`, async ({page}) => {
    const api = await scenario(page, []);
    api.history = [];
    await page.setViewportSize({width,height});
    await page.goto(chat);
    const trigger = page.getByRole('button', {name:'本轮选项', exact:true});
    await expect(trigger).toBeVisible();
    await trigger.click();
    const panel = page.locator('.chat-options-popover');
    await expect(panel).toBeVisible();
    await expect(panel.locator('.new-task-options summary')).toContainText('本地测试模型');
    await panel.locator('.new-task-options summary').click();
    await expect(panel.locator('.task-limits')).toBeVisible();
    await settleFrames(page);
    const layout = await page.evaluate(() => {
      const popover = document.querySelector('.chat-options-popover')!;
      const box = popover.getBoundingClientRect();
      const topbar = document.querySelector('.workspace-top')!.getBoundingClientRect();
      const close = popover.querySelector('.chat-popover-close')!.getBoundingClientRect();
      const topic = popover.querySelector('.chat-field input')!.getBoundingClientRect();
      return {top:box.top, left:box.left, right:box.right, bottom:box.bottom, topbarBottom:topbar.bottom,
        closeTop:close.top, closeBottom:close.bottom, topicTop:topic.top, topicBottom:topic.bottom,
        limitCount:popover.querySelectorAll('.task-limits input').length};
    });
    expect(layout.top).toBeGreaterThanOrEqual(layout.topbarBottom - 0.5);
    expect(layout.left).toBeGreaterThanOrEqual(0);
    expect(layout.right).toBeLessThanOrEqual(width + 0.5);
    expect(layout.bottom).toBeLessThanOrEqual(height + 0.5);
    expect(layout.closeTop).toBeGreaterThanOrEqual(layout.topbarBottom - 0.5);
    expect(layout.closeBottom).toBeLessThanOrEqual(height + 0.5);
    expect(layout.topicTop).toBeGreaterThanOrEqual(layout.topbarBottom - 0.5);
    expect(layout.topicBottom).toBeLessThanOrEqual(height + 0.5);
    expect(layout.limitCount).toBeGreaterThan(0);
    await page.getByLabel('学习主题').fill('弹层内的主题');
    await expect(page.getByLabel('学习主题')).toHaveValue('弹层内的主题');
    const limits = panel.locator('.task-limits input');
    await limits.first().scrollIntoViewIfNeeded();
    await limits.first().fill('3');
    await limits.last().scrollIntoViewIfNeeded();
    await limits.last().fill('120');
    await expect(limits.first()).toHaveValue('3');
    await expect(limits.last()).toHaveValue('120');
    await page.keyboard.press('Escape');
    await expect(panel).toHaveCount(0);
    await expect(trigger).toBeFocused();
  });
}

for (const [width,height] of repairPopupViews) {
  test(`T03 返修：资料库弹层在 ${width}×${height} 容纳 1/10 个库且首尾与操作可达`, async ({page}) => {
    const fixture = await repairLibraryFixture(page);
    await page.setViewportSize({width,height});
    await page.goto(chat);
    for (const count of [1,10] as const) {
      fixture.setCount(count);
      if (count === 10) await page.reload();
      const trigger = page.getByRole('button', {name:'会话资料库', exact:true});
      await expect(trigger).toBeVisible();
      await trigger.click();
      const panel = page.locator('.chat-library-panel');
      await expect(panel).toBeVisible();
      const mode = page.getByLabel('选库方式');
      await expect(mode).toBeVisible();
      await mode.selectOption('selected');
      await expect(page.locator('.chat-library-options input')).toHaveCount(count);
      const topbarBottom = await page.locator('.workspace-top').evaluate(el => el.getBoundingClientRect().bottom);
      await expect.poll(() => panel.evaluate(el => el.getBoundingClientRect().top), {timeout:2000})
        .toBeGreaterThanOrEqual(topbarBottom - 0.5);
      await settleFrames(page);
      const layout = await panel.evaluate(el => {
        const box = el.getBoundingClientRect();
        const close = el.querySelector('.chat-popover-close')!.getBoundingClientRect();
        const select = el.querySelector('.chat-library-mode select')!.getBoundingClientRect();
        return {top:box.top, left:box.left, right:box.right, bottom:box.bottom,
          closeTop:close.top, closeBottom:close.bottom, selectTop:select.top, selectBottom:select.bottom};
      });
      expect(layout.top).toBeGreaterThanOrEqual(topbarBottom - 0.5);
      expect(layout.left).toBeGreaterThanOrEqual(0);
      expect(layout.right).toBeLessThanOrEqual(width + 0.5);
      expect(layout.bottom).toBeLessThanOrEqual(height + 0.5);
      expect(layout.closeTop).toBeGreaterThanOrEqual(topbarBottom - 0.5);
      expect(layout.closeBottom).toBeLessThanOrEqual(height + 0.5);
      expect(layout.selectTop).toBeGreaterThanOrEqual(topbarBottom - 0.5);
      expect(layout.selectBottom).toBeLessThanOrEqual(height + 0.5);
      const first = page.getByLabel(repairLibraries[0].name, {exact:true});
      const firstBox = await first.boundingBox();
      expect(firstBox).not.toBeNull();
      expect(firstBox!.y).toBeGreaterThanOrEqual(topbarBottom - 0.5);
      expect(firstBox!.y + firstBox!.height).toBeLessThanOrEqual(height + 0.5);
      await first.check();
      if (count === 10) {
        const last = page.getByLabel(repairLibraries[9].name, {exact:true});
        await last.scrollIntoViewIfNeeded();
        const lastBox = await last.boundingBox();
        expect(lastBox).not.toBeNull();
        expect(lastBox!.y).toBeGreaterThanOrEqual(topbarBottom - 0.5);
        expect(lastBox!.y + lastBox!.height).toBeLessThanOrEqual(height + 0.5);
        await last.check();
      }
      await expect(page.locator('.chat-library-dirty')).toBeVisible();
      const privacy = page.getByText(/使用资料库会按需向已配置的模型/);
      await privacy.scrollIntoViewIfNeeded();
      await expect(privacy).toBeInViewport({ratio:1});
      const save = page.getByRole('button', {name:'保存会话选库', exact:true});
      const revert = page.getByRole('button', {name:'撤回更改', exact:true});
      await save.scrollIntoViewIfNeeded();
      await expect(save).toBeInViewport({ratio:1});
      await expect(revert).toBeInViewport({ratio:1});
      await page.keyboard.press('Escape');
      await expect(panel).toHaveCount(0);
      await expect(trigger).toBeFocused();
    }
  });
}

test('T03 返修：十个资料库可保存刷新、撤回，未保存时 Enter 不发送', async ({page}) => {
  const fixture = await repairLibraryFixture(page);
  await page.setViewportSize({width:390,height:844});
  await page.goto(chat);
  const input = page.locator('#chat-composer');
  const send = page.getByRole('button', {name:'发送', exact:true});
  await expect(input).toBeVisible();
  await input.fill('十库返修草稿');
  await expect(send).toBeEnabled();
  const trigger = page.getByRole('button', {name:'会话资料库', exact:true});
  await trigger.click();
  await page.getByLabel('选库方式').selectOption('selected');
  await page.getByLabel(repairLibraries[0].name, {exact:true}).check();
  const last = page.getByLabel(repairLibraries[9].name, {exact:true});
  await last.scrollIntoViewIfNeeded();
  await last.check();
  await expect(send).toBeDisabled();
  await input.click();
  await expect(page.locator('.chat-library-panel')).toHaveCount(0);
  await input.press('Enter');
  expect(fixture.api.posts).toHaveLength(0);
  await expect(input).toHaveValue('十库返修草稿');
  await trigger.click();
  await expect(page.getByLabel('选库方式')).toHaveValue('selected');
  await expect(page.getByLabel(repairLibraries[0].name, {exact:true})).toBeChecked();
  await expect(page.getByLabel(repairLibraries[9].name, {exact:true})).toBeChecked();
  const save = page.getByRole('button', {name:'保存会话选库', exact:true});
  await save.scrollIntoViewIfNeeded();
  await save.click();
  await expect.poll(() => fixture.puts.length).toBe(1);
  expect(fixture.puts[0]).toEqual({mode:'selected', library_ids:['lib01','lib10']});
  await expect(page.locator('.chat-library-saved')).toContainText('已保存');
  await page.keyboard.press('Escape');
  await expect(page.locator('.chat-library-panel')).toHaveCount(0);
  await expect(trigger).toBeFocused();
  await page.reload();
  await expect(input).toBeVisible();
  await input.fill('十库返修草稿');
  await expect(send).toBeEnabled();
  await trigger.click();
  await expect(page.getByLabel('选库方式')).toHaveValue('selected');
  await expect(page.getByLabel(repairLibraries[0].name, {exact:true})).toBeChecked();
  await expect(page.getByLabel(repairLibraries[9].name, {exact:true})).toBeChecked();
  await page.keyboard.press('Escape');
  await expect(trigger).toBeFocused();
  await trigger.click();
  await page.getByLabel(repairLibraries[0].name, {exact:true}).uncheck();
  await expect(send).toBeDisabled();
  const revert = page.getByRole('button', {name:'撤回更改', exact:true});
  await revert.scrollIntoViewIfNeeded();
  await revert.click();
  await expect(page.getByLabel(repairLibraries[0].name, {exact:true})).toBeChecked();
  await expect(page.locator('.chat-library-dirty')).toHaveCount(0);
  await expect(send).toBeEnabled();
  await page.keyboard.press('Escape');
  await expect(trigger).toBeFocused();
  expect(fixture.api.posts).toHaveLength(0);
});

for (const [width,height] of [[340,760],[390,844],[850,844]] as const) {
  test(`T03 返修：${width}px 菜单打开时 Tab/Shift+Tab 只在菜单与遮罩内`, async ({page}) => {
    const api = await scenario(page, []);
    api.history = [];
    await page.setViewportSize({width,height});
    await page.goto(chat);
    const input = page.locator('#chat-composer');
    await expect(input).toBeVisible();
    await input.fill('菜单期草稿');
    const menu = page.locator('.workspace-menu-toggle');
    await menu.click();
    await expect(page.locator('#workspace-rail')).toBeVisible();
    const active = () => page.evaluate(() => {
      const el = document.activeElement as HTMLElement | null;
      return {text:(el?.getAttribute('aria-label') || el?.textContent || '').replace(/\s+/g,' ').trim().slice(0,32),
        inMenu:!!el?.closest('#workspace-rail'),
        inMain:!!el?.closest('.workspace-main')};
    });
    const start = await active();
    expect(start.inMenu).toBe(true);
    const outside: {step:string;text:string;inMain:boolean}[] = [];
    for (const direction of ['Tab','Shift+Tab'] as const) {
      for (let i=0;i<40;i++) {
        await page.keyboard.press(direction);
        const now = await active();
        if (!now.inMenu) outside.push({step:`${direction} ${i+1}`, text:now.text, inMain:now.inMain});
        expect(await page.locator('.workspace-menu-toggle').getAttribute('aria-expanded')).toBe('true');
      }
    }
    const inert = await page.locator('.workspace-main').evaluate(el => (el as HTMLElement).inert);
    expect({outside, inert, posts:api.posts.length, draft:await input.inputValue()})
      .toEqual({outside:[], inert:true, posts:0, draft:'菜单期草稿'});
    await page.keyboard.press('Escape');
    await expect(page.locator('#workspace-rail')).toBeHidden();
    await expect(menu).toHaveAttribute('aria-expanded','false');
    await expect(menu).toBeFocused();
    await expect.poll(() => page.locator('.workspace-main').evaluate(el => (el as HTMLElement).inert)).toBe(false);
    await expect(input).toHaveValue('菜单期草稿');
    expect(api.posts).toHaveLength(0);
    await input.focus();
    await input.press('Enter');
    await expect.poll(() => api.posts.length).toBe(1);
    await page.waitForTimeout(250);
    expect(api.posts).toHaveLength(1);
  });
}

test('T03 返修：工作区文件入口不压住滚动正文，跨断点无字符命中', async ({page}) => {
  const api = await scenario(page, []);
  const longQuestion = '请用长段落解释隔离级别：为什么未提交的读取会影响后续核对，以及事务回滚后哪些值必须重新确认？'.repeat(2);
  const longAnswer = '数据，再核对每一步写入和提交的先后，才能判断这个值是否仍然有效。'.repeat(7) +
    '如果写入方还未提交，读者看到的只是暂时的状态；回滚以后，同一行还要重新查询并记录版本。'.repeat(6);
  api.history = Array.from({length:4}, (_,i) => ({...saved('long'+i), prompt:longQuestion, text:longAnswer}));
  const views = [[340,760],[390,844],[560,844],[561,844],[850,844],[851,844],[1380,880]] as const;
  const failures: unknown[] = [];
  let firstView = true;
  for (const [width,height] of views) {
    await page.setViewportSize({width,height});
    if (firstView) { await page.goto(chat); firstView = false; } else await page.reload();
    const scroller = page.locator('.chat-scroll');
    await expect(scroller).toBeVisible();
    await expect(page.locator('.chat-feed .chat-message').last()).toBeVisible();
    const max = await scroller.evaluate(el => el.scrollHeight - el.clientHeight);
    for (const offset of [0, 40, Math.min(max, 240)]) {
      await scroller.evaluate((el, top) => {el.scrollTop = top;}, offset);
      await settleFrames(page);
      const probe = await page.evaluate(() => {
        const scroll = document.querySelector('.chat-scroll') as HTMLElement;
        const feed = document.querySelector('.chat-feed');
        const summary = document.querySelector('.workspace-files > summary');
        if (!scroll || !feed || !summary) return {missing:true};
        const scrollBox = scroll.getBoundingClientRect();
        const entry = summary.getBoundingClientRect();
        let hits = 0;
        const walker = document.createTreeWalker(feed, NodeFilter.SHOW_TEXT);
        while (walker.nextNode()) {
          const node = walker.currentNode as Text;
          for (let i=0; i<node.data.length; i++) {
            if (/\s/.test(node.data[i])) continue;
            const range = document.createRange();
            range.setStart(node, i); range.setEnd(node, i+1);
            const glyph = range.getBoundingClientRect();
            if (!glyph.width || !glyph.height) continue;
            const x = glyph.left + glyph.width / 2;
            const y = glyph.top + glyph.height / 2;
            if (y < scrollBox.top || y > scrollBox.bottom) continue;
            if (x < entry.left || x > entry.right || y < entry.top || y > entry.bottom) continue;
            const hit = document.elementFromPoint(x, y);
            if (hit?.closest('.workspace-files > summary')) hits++;
          }
        }
        return {missing:false, entryTop:entry.top, entryBottom:entry.bottom,
          scrollTop:scrollBox.top, scrollTopOffset:scroll.scrollTop, hits};
      });
      if (probe.missing || probe.hits !== 0 || probe.entryBottom! > probe.scrollTop! + 0.5) {
        failures.push({width, height, offset, ...probe});
      }
    }
  }
  expect(failures).toEqual([]);
});


// --- T03 return-repair 2: wrap the opened workspace-files panel content ---

const filePanelDisclosure = '放入这里的文件可由当前工作区的 Agent 按需读取。必要的文件名和片段会交给当前聊天模型。这里的文件与资料库原件和临时附件分开保存。';
const filePanelAuthorization = '授权后，本区聊天可按需向该模型发送已授权的资料、工作区文件和记忆，以及历史消息、附件或导入内容。各来源的限制仍然有效。搜索服务、目标网站和独立视觉模型不在此授权范围内。';

for (const [width,height] of [[340,760],[390,844],[1380,880],[560,844],[561,844],[850,844],[851,844],[844,390]] as const) {
  test(`T03 返修：工作区文件面板在 ${width}×${height} 自然换行且纵向可达`, async ({page}) => {
    await scenario(page, []);
    await page.route('**/workspace-files', route => route.fulfill({json:{
      enabled:true, available:true, revision:4, notice:'', next_cursor:null,
      files:[{file_id:'one', version:6, path:'课堂/甲区独有.md'}],
    }}));
    await page.setViewportSize({width,height});
    await page.goto(chat);
    const summary = page.locator('.workspace-files > summary');
    await expect(summary).toBeVisible();
    await summary.focus();
    await page.keyboard.press('Enter');
    const details = page.locator('.workspace-files');
    await expect(details).toHaveAttribute('open','');
    await expect(page.locator('.file-manager')).toBeVisible();
    await expect(page.getByText('允许发送私有内容',{exact:true})).toBeVisible();
    await expect(page.getByRole('checkbox', {name:'允许 Agent 使用本区文件'})).toBeEnabled();
    await settleFrames(page);
    const layout = await details.evaluate((el: Element) => {
      const panel = el as HTMLElement;
      const bounds = panel.getBoundingClientRect();
      const measure = (target: Element | null | undefined) => {
        if (!target) return {text:'', missing:0, xMax:0, whiteSpace:''};
        const walker = document.createTreeWalker(target, NodeFilter.SHOW_TEXT);
        const range = document.createRange();
        let text = '', missing = 0, xMax = 0;
        while (walker.nextNode()) {
          const node = walker.currentNode as Text;
          for (let i=0; i<node.data.length; i++) {
            range.setStart(node, i); range.setEnd(node, i+1);
            const rect = range.getBoundingClientRect();
            text += node.data[i];
            if (rect.right > bounds.right + 0.5) missing++;
            xMax = Math.max(xMax, rect.right);
          }
        }
        return {text, missing, xMax, whiteSpace:getComputedStyle(target).whiteSpace};
      };
      const disclosure = [...document.querySelectorAll('.file-manager > p')].find(el => el.textContent?.includes('放入这里的文件'));
      const authorization = [...document.querySelectorAll('.chat-recipient p')].find(el => el.textContent?.includes('授权后'));
      return {clientWidth:panel.clientWidth, scrollWidth:panel.scrollWidth, right:bounds.right,
        clientHeight:panel.clientHeight, scrollHeight:panel.scrollHeight,
        summaryWhiteSpace:getComputedStyle(panel.querySelector('summary')!).whiteSpace,
        disclosure:measure(disclosure), authorization:measure(authorization)};
    });
    expect(layout.clientWidth).toBeGreaterThan(0);
    expect(layout.scrollWidth).toBeLessThanOrEqual(layout.clientWidth + 1);
    expect(layout.summaryWhiteSpace).toBe('nowrap');
    expect(layout.disclosure.text).toBe(filePanelDisclosure);
    expect(layout.authorization.text).toBe(filePanelAuthorization);
    expect(layout.disclosure.missing).toBe(0);
    expect(layout.authorization.missing).toBe(0);
    expect(layout.disclosure.xMax).toBeLessThanOrEqual(layout.right + 0.5);
    expect(layout.authorization.xMax).toBeLessThanOrEqual(layout.right + 0.5);
    expect(layout.disclosure.whiteSpace).toBe('normal');
    expect(layout.authorization.whiteSpace).toBe('normal');
    await page.keyboard.press('Tab');
    expect(await page.evaluate(() => !!document.activeElement?.closest('.file-manager'))).toBe(true);
    if (layout.scrollHeight > layout.clientHeight + 1) {
      const box = await details.boundingBox();
      expect(box).not.toBeNull();
      await page.mouse.move(box!.x + box!.width / 2, box!.y + Math.min(box!.height - 20, 180));
      await page.mouse.wheel(0, 900);
      await expect.poll(() => details.evaluate(el => el.scrollTop)).toBeGreaterThan(0);
    }
    const targets = [
      page.locator('.chat-recipient p').filter({hasText:'授权后'}),
      page.locator('.file-controls'),
      page.locator('.file-upload'),
      page.locator('.file-location'),
      page.locator('.workspace-list'),
    ];
    for (const target of targets) {
      await target.scrollIntoViewIfNeeded();
      await expect(target).toBeVisible();
      const insidePanel = await target.evaluate(el => {
        const box = document.querySelector('.workspace-files')!.getBoundingClientRect();
        const rect = el.getBoundingClientRect();
        return rect.top >= box.top - 0.5 && rect.bottom <= box.bottom + 0.5 &&
          rect.left >= box.left - 0.5 && rect.right <= box.right + 0.5;
      });
      expect(insidePanel).toBe(true);
    }
    await summary.click();
    await expect(details).not.toHaveAttribute('open','');
    await expect(page.locator('.file-manager')).toHaveCount(0);
    const closed = await page.evaluate(() => {
      const entry = document.querySelector('.workspace-top .workspace-files > summary')!.getBoundingClientRect();
      const topbar = document.querySelector('.workspace-top')!.getBoundingClientRect();
      const scroll = document.querySelector('.chat-scroll')!.getBoundingClientRect();
      return {entryBottom:entry.bottom, topbarBottom:topbar.bottom, scrollTop:scroll.top,
        horizontalOverflow:document.documentElement.scrollWidth > innerWidth};
    });
    expect(closed.entryBottom).toBeLessThanOrEqual(closed.topbarBottom + 0.5);
    expect(closed.scrollTop).toBeGreaterThanOrEqual(closed.entryBottom - 0.5);
    expect(closed.horizontalOverflow).toBe(false);
    await expect(page.locator('.chat-scroll .chat-message').first()).toBeVisible();
  });
}


test('T04 只展开同一任务', async ({page}) => {
  const api = await scenario(page);
  await page.goto(chat);
  await expect(page.locator('.task-row[data-active="true"]')).toHaveCount(1);
  await expect(button(page,'确认覆盖这一版')).toBeVisible();
  await expect(button(page,'取消任务')).toHaveCount(0);
  await expect(page.locator('.task-panel .tool-plan')).toHaveCount(0);
  const expand = page.getByRole('button', {name:'展开会话任务', exact:true});
  await expand.click();
  await expect(page).toHaveURL(/tab=jobs/);
  await expect(page.locator('.task-row[data-active="true"]')).toHaveCount(1);
  await expect(button(page,'确认覆盖这一版')).toHaveCount(1);
  await expect(button(page,'取消任务')).toBeVisible();
  const collapse = page.getByRole('button', {name:'收起会话任务', exact:true});
  await expect(collapse).toHaveAttribute('aria-expanded','true');
  await collapse.click();
  await expect(page).not.toHaveURL(/tab=jobs/);
  await expect(page.locator('.task-row[data-active="true"]')).toHaveCount(1);
  await expect(button(page,'确认覆盖这一版')).toBeVisible();
  await expect(button(page,'取消任务')).toHaveCount(0);
  expect(api.commands).toHaveLength(0);
  await expand.click();
  await expect(page).toHaveURL(/tab=jobs/);
  await expect(page.locator('.task-row[data-active="true"]')).toHaveCount(1);
  await expect(button(page,'确认覆盖这一版')).toHaveCount(1);
  await expect(button(page,'取消任务')).toHaveCount(1);
  expect(api.commands).toHaveLength(0);
});


test('T06 文件页只在存在文件决定时引导回等待卡', async ({page}) => {
  const api = await scenario(page);
  await page.goto(chat);
  await page.locator('.workspace-files summary').click();
  await page.getByRole('button', {name:'展开文件管理', exact:true}).click();
  await expect(page).toHaveURL(/tab=workfiles/);
  await expect(page.getByRole('region', {name:'管理工作区文件'})).toHaveCount(1);
  const back = page.getByRole('button', {name:'查看任务等待卡', exact:true});
  await expect(back).toBeVisible();
  await expect(button(page,'确认覆盖这一版')).toHaveCount(0);
  await back.click();
  await expect(page).toHaveURL(/tab=jobs/);
  await expect(page.locator('.task-row[data-active="true"]')).toHaveCount(1);
  await expect(button(page,'确认覆盖这一版')).toBeVisible();
  expect(api.commands).toHaveLength(0);
});

test('T16 窄屏导航与焦点', async ({page}) => {
  const api = await scenario(page, []);
  api.history = [];
  await page.setViewportSize({width:340, height:760});
  await page.goto(chat);
  await expect(page.locator('#chat-composer')).toHaveCount(1);
  const menu = page.getByRole('button', {name:'打开导航', exact:true});
  await menu.click();
  await expect(page.getByRole('dialog', {name:'工作区导航'})).toHaveCount(1);
  await expect(page.getByRole('dialog', {name:'工作区导航'})).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(page.getByRole('dialog', {name:'工作区导航'})).toHaveCount(0);
  await expect(menu).toBeFocused();
  await expect(page.locator('#chat-composer')).toHaveCount(1);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});


test('F03 桌面首次加载与 850→851 切换不抢焦点', async ({page}) => {
  const api = await scenario(page, []);
  api.history = [];
  await page.setViewportSize({width:1380, height:880});
  await page.goto(chat);
  await expect(page.locator('#chat-composer')).toBeVisible();
  await expect.poll(() => page.evaluate(() => !document.activeElement?.closest('#workspace-rail'))).toBe(true);
  const start = page.url();
  await page.keyboard.press('Enter');
  await page.waitForTimeout(200);
  expect(page.url()).toBe(start);
  expect(api.posts).toEqual([]);
  await page.locator('#chat-composer').focus();
  await page.setViewportSize({width:850, height:844});
  await expect(page.locator('#chat-composer')).toBeFocused();
  await page.setViewportSize({width:851, height:844});
  await expect.poll(() => page.evaluate(() => document.activeElement?.id)).toBe('chat-composer');
  await expect(page.locator('#chat-composer')).toBeFocused();
  expect(page.url()).toBe(start);
  expect(api.posts).toEqual([]);
});

test('F04 触摸遮罩与关闭入口都能关闭导航并回到草稿', async ({browser}) => {
  const context = await browser.newContext({viewport:{width:390, height:844}, hasTouch:true, isMobile:true, locale:'zh-CN'});
  const page = await context.newPage();
  try {
    const api = await scenario(page, []);
    api.history = [];
    const draft = '菜单期草稿';
    for (const width of [340, 375, 390, 850] as const) {
      await page.setViewportSize({width, height:844});
      await page.goto(chat);
      const input = page.locator('#chat-composer');
      await expect(input).toBeVisible();
      await input.fill(draft);
      const start = page.url();
      const menu = page.getByRole('button', {name:'打开导航', exact:true});
      await menu.click();
      await expect(page.locator('dialog:modal')).toBeVisible();
      await page.touchscreen.tap(width - 10, 300);
      await expect(page.locator('dialog:modal')).toHaveCount(0);
      await expect(menu).toBeFocused();
      await expect(input).toHaveValue(draft);
      expect(page.url()).toBe(start);
      expect(api.posts).toEqual([]);
    }
    await page.setViewportSize({width:390, height:844});
    await page.goto(chat);
    const input = page.locator('#chat-composer');
    await input.fill(draft);
    const menu = page.getByRole('button', {name:'打开导航', exact:true});
    await menu.click();
    await expect(page.locator('dialog:modal')).toBeVisible();
    await page.getByRole('button', {name:'关闭导航', exact:true}).click();
    await expect(page.locator('dialog:modal')).toHaveCount(0);
    await expect(menu).toBeFocused();
    await expect(input).toHaveValue(draft);
    await page.setViewportSize({width:851, height:844});
    await expect(page.locator('dialog:modal')).toHaveCount(0);
    await expect(input).toHaveValue(draft);
    await page.setViewportSize({width:1120, height:844});
    await page.goto('/#/projects/p/study');
    const pageMenu = page.getByRole('button', {name:'打开导航', exact:true});
    await expect(pageMenu).toBeVisible();
    await pageMenu.click();
    await expect(page.locator('dialog:modal')).toBeVisible();
    await page.touchscreen.tap(1110, 300);
    await expect(page.locator('dialog:modal')).toHaveCount(0);
    await expect(pageMenu).toBeFocused();
    expect(page.url()).toContain('/study');
    expect(api.posts).toEqual([]);
  } finally {
    await context.close();
  }
});

test('F05 340px 顶栏入口与 390px 引导学习长版本都不越界', async ({page}) => {
  const api = await scenario(page, []);
  await page.setViewportSize({width:340, height:760});
  await page.goto(chat);
  const summary = page.locator('.workspace-files > summary');
  const task = page.locator('.topbar-task');
  await expect(summary).toContainText('工作区文件');
  await expect(task).toContainText('任务');
  for (const locator of [summary, task]) {
    const right = await locator.evaluate(el => el.getBoundingClientRect().right);
    expect(right).toBeLessThanOrEqual(340);
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.getByRole('button', {name:'展开会话任务', exact:true}).click();
  await expect(page).toHaveURL(/tab=jobs/);
  for (const locator of [summary, task]) {
    const right = await locator.evaluate(el => el.getBoundingClientRect().right);
    expect(right).toBeLessThanOrEqual(340);
  }
  const longVersion = 'f'.repeat(96);
  const material = {id:'m', version:longVersion, name:'规程.txt', format:'txt', pages:1};
  const home = {paths:[{id:'course',name:'演练路径'}], path_id:'course', last:null,
    next:{goal:'纸轮的部件号', objective_id:'goal', card:{question_type:'choice', question_id:'q', prompt:'围绕纸轮，说说你的理解。'},
      parent_id:null, paper_id:'paper', session_id:'issued', reason:'answer_pending'}};
  await page.route('**/materials', route => route.fulfill({json:[material]}));
  await page.route('**/learning-home*', route => route.fulfill({json:home}));
  await page.setViewportSize({width:390, height:844});
  await page.goto('/#/projects/p/learn');
  const label = page.locator('.learning-home-card fieldset label').filter({hasText:'规程.txt'});
  await expect(label).toBeVisible();
  const row = page.locator('.learning-material').filter({hasText:'规程.txt'});
  const check = label.getByRole('checkbox');
  const initiallyChecked = await check.isChecked();
  const edition = row.locator('code');
  const toggle = row.locator('summary');
  await expect(toggle).toHaveText('版本 ffffffff…');
  await expect(edition).toBeHidden();
  await toggle.press('Enter');
  await expect(edition).toBeVisible();
  await expect(edition).toHaveText(longVersion);
  for (const item of [label, edition]) {
    const box = await item.evaluate(el => {
      const main = document.querySelector('.workspace-main > .main') as HTMLElement;
      const rect = el.getBoundingClientRect(), parent = main.getBoundingClientRect();
      return {right:rect.right, parentRight:parent.right, sw:main.scrollWidth, cw:main.clientWidth,
        docSw:document.documentElement.scrollWidth, inner:innerWidth};
    });
    expect(box.right).toBeLessThanOrEqual(box.parentRight + 0.5);
    expect(box.sw).toBeLessThanOrEqual(box.cw + 1);
    expect(box.docSw).toBeLessThanOrEqual(box.inner);
  }
  expect(await edition.evaluate(el => {
    const bounds = el.getBoundingClientRect();
    const text = document.createRange();
    text.selectNodeContents(el);
    return Array.from(text.getClientRects()).every(line =>
      line.left >= bounds.left - 1 && line.right <= bounds.right + 1 && line.bottom <= bounds.bottom + 1);
  })).toBe(true);
  await toggle.press('Enter');
  await expect(edition).toBeHidden();
  expect(await check.isChecked()).toBe(initiallyChecked);
  expect(api.posts).toEqual([]);
});


test('F06 设置中的新对话复用会话创建并防止重复提交', async ({page}) => {
  const api = await scenario(page, []);
  api.history = [];
  let creates = 0, release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  await page.route('**/api/projects/p/chats', async route => {
    if (route.request().method() === 'POST') {
      creates++;
      await gate;
      return route.fulfill({status:201, json:{session_id:'fresh'}});
    }
    return route.fallback();
  });
  await page.goto(chat);
  await page.locator('.rail-settings').click();
  await expect(page.getByRole('heading', {name:'设置', exact:true})).toBeFocused();
  const newChat = page.getByRole('button', {name:'新对话', exact:true});
  await expect(newChat).toBeEnabled();
  await newChat.click();
  await expect.poll(() => creates).toBe(1);
  await expect(newChat).toBeDisabled();
  release();
  await expect(page).toHaveURL(/\/chat\?session=fresh$/);
  expect(creates).toBe(1);
});

test('F06 资料库经设置进入本区文件保留分区，并处理空会话与旧版活动', async ({page}) => {
  const api = await scenario(page, []);
  let mode: 'existing' | 'empty' | 'legacy' = 'existing';
  let creates = 0;
  await page.route('**/api/projects/p/chats', async route => {
    if (route.request().method() === 'POST') {
      creates++;
      return route.fulfill({status:201, json:{session_id:'fresh' + creates}});
    }
    if (mode === 'empty') return route.fulfill({json:{sessions:[], before:null}});
    if (mode === 'legacy') return route.fulfill({json:{sessions:[{session_id:null, legacy_id:'old-activity', title:'旧活动'}], before:null}});
    return route.fallback();
  });
  await page.route('**/api/projects/p/chats/fresh*', route => route.fulfill({json:{messages:[], before:null, modern:true, can_send:false}}));
  await page.goto('/#/projects/p/libraries');
  await expect(page.locator('.library-heading')).toBeVisible();
  await page.locator('.rail-settings').click();
  const files = page.getByRole('link', {name:'本区文件', exact:true});
  await expect(files).toHaveAttribute('href', '#/projects/p/chat?tab=workfiles');
  await files.click();
  await expect(page).toHaveURL(/chat\?session=s&tab=workfiles/);
  await expect(page.locator('.workspace-files-page')).toBeVisible();
  await expect(page.locator('#chat-composer')).toHaveCount(0);
  // Reload the bare link against the new fixture. A hash-only navigation
  // lets the previous session list select its first chat before reload.
  const reloadFiles = async () => {
    await page.evaluate(() => history.replaceState(null, '', '#/projects/p/chat?tab=workfiles'));
    await page.reload();
  };
  mode = 'empty';
  await reloadFiles();
  await expect(page).toHaveURL(/chat\?session=fresh1&tab=workfiles/);
  await expect(page.locator('.workspace-files-page')).toBeVisible();
  expect(creates).toBe(1);
  mode = 'legacy';
  await reloadFiles();
  await expect(page).toHaveURL(/activities\?run=old-activity/);
  expect(creates).toBe(1);
  expect(api.posts).toEqual([]);
});


test('F10 普通聊天完成后的回答在一个活跃轮询周期内展示，且只提交一次', async ({page}) => {
  const api = await scenario(page, []);
  api.history = [];
  let posts = 0;
  let phase: 'idle' | 'queued' | 'completed' = 'idle';
  await page.route('**/runs/activity', async route => {
    if (route.request().method() !== 'POST') return route.fallback();
    posts++;
    api.posts.push(route.request().postDataJSON());
    phase = 'queued';
    api.tasks = [{...proposal, state:'queued', active:false, position:1, pending:null, allowed:[]}];
    setTimeout(() => {
      phase = 'completed';
      api.tasks = [];
      api.history = [{...saved('r1'), prompt:'只用普通聊天回答', text:'离线固定回答。'}];
    }, 500);
    return route.fulfill({status:202, json:{run_id:'r1'}});
  });
  await page.goto(chat);
  await expect(page.locator('#chat-composer')).toBeVisible();
  await page.locator('#chat-composer').fill('只用普通聊天回答');
  const send = button(page, '发送');
  await expect(send).toBeEnabled();
  const started = Date.now();
  await send.click();
  await expect.poll(() => posts).toBe(1);
  await expect(page.getByText('离线固定回答。', {exact:true})).toBeVisible({timeout:4500});
  const elapsed = Date.now() - started;
  expect(elapsed).toBeLessThan(4500);
  expect(phase).toBe('completed');
  expect(posts).toBe(1);
});


// Model the API's conditional write at commit time, independent of reply order.
function selectionRevision() {
  let version = 0;
  const tag = () => JSON.stringify(String(version));
  return {
    reply: (route: Route, value: unknown) => route.fulfill({headers:{etag:tag()}, json:value}),
    accept(route: Route) {
      if (route.request().headers()['if-match'] !== tag()) return false;
      version++;
      return true;
    },
  };
}

test('R4 保存的成功回包晚于另一页关闭，发送前采用服务器最新选择', async ({page}) => {
  await scenario(page, []);
  await page.route('**/library-access', route => route.fulfill({json:{
    libraries:[{id:'a', name:'合成受限库'}], default_library_ids:[],
  }}));
  const off = {mode:'none', library_ids:[]};
  let writes = 0;
  await page.route('**/chat-library-selection/s', route => {
    const req = route.request();
    if (req.method() === 'GET') {
      return route.fulfill({headers:{etag:writes ? '"2"' : '"0"'}, json:off});
    }
    writes++;
    expect(req.headers()['if-match']).toBe('"0"');
    // Another tab has closed the library at revision 2 before revision 1's reply.
    return route.fulfill({headers:{etag:'"1"'}, json:req.postDataJSON()});
  });
  await page.goto(chat);
  await page.getByLabel('消息', {exact:true}).fill('普通聊天');
  await page.getByRole('button', {name:'会话资料库'}).click();
  const mode = page.getByLabel('选库方式');
  await mode.selectOption('selected');
  await page.getByLabel('合成受限库', {exact:true}).check();
  await page.getByRole('button', {name:'保存会话选库'}).click();
  await expect(page.locator('.chat-library-saved')).toHaveText('已核对最新选库');
  await expect(mode).toHaveValue('none');
  await expect(page.getByRole('button', {name:'发送', exact:true})).toBeEnabled();
  expect(writes).toBe(1);
});

test('R4 关闭选库遇到冲突时不放行发送，用户可按新版本确认关闭', async ({page}) => {
  const api = await scenario(page, []);
  await page.route('**/library-access', route => route.fulfill({json:{
    libraries:[{id:'a', name:'合成受限库'}], default_library_ids:[],
  }}));
  const tags: string[] = [];
  await page.route('**/chat-library-selection/s', route => {
    const req = route.request();
    if (req.method() === 'PUT') {
      tags.push(req.headers()['if-match']);
      expect(req.postDataJSON()).toEqual({mode:'none', library_ids:[]});
      if (tags.length === 1) return route.fulfill({status:412});
    }
    const json = [
      {mode:'inherit', library_ids:[]}, {mode:'selected', library_ids:['a']}, {mode:'none', library_ids:[]},
    ][tags.length];
    return route.fulfill({headers:{etag:JSON.stringify(String(tags.length))}, json});
  });
  await page.goto(chat);
  const input = page.getByLabel('消息', {exact:true});
  await input.fill('不要使用资料库');
  const send = page.getByRole('button', {name:'发送', exact:true});
  const save = page.getByRole('button', {name:'保存会话选库'});
  await page.getByRole('button', {name:'会话资料库'}).click();
  const mode = page.getByLabel('选库方式');
  await mode.selectOption('none');
  await save.click();
  await expect(page.locator('.chat-library-panel [role=alert]')).toContainText('确认是否仍要关闭');
  await expect(button(page,'会话资料库')).toContainText('待核对');
  await expect(mode).toHaveValue('none');
  await expect(send).toBeDisabled();
  await page.keyboard.press('Escape');
  await input.press('Enter');
  expect(api.posts).toEqual([]);
  expect(tags).toEqual(['"0"']);
  await page.getByRole('button', {name:'会话资料库'}).click();
  await save.click();
  await expect(send).toBeEnabled();
  await expect(mode).toHaveValue('none');
  expect(tags).toEqual(['"0"','"1"']);
});

test('R4 撤回本页未保存的草稿只重读，不覆盖另一页已提交但尚未收到回包的关闭', async ({page}) => {
  const other = await page.context().newPage();
  const revision = selectionRevision();
  let stored = {mode:'selected', library_ids:['a']};
  let release!: () => void, committed!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  const closed = new Promise<void>(resolve => { committed = resolve; });
  const writes: string[] = [];
  for (const tab of [page, other]) {
    await scenario(tab, []);
    await tab.route('**/library-access', route => route.fulfill({json:{
      libraries:[{id:'a',name:'合成受限库'}], default_library_ids:[],
    }}));
    await tab.route('**/chat-library-selection/s', async route => {
      if (route.request().method() === 'GET') return revision.reply(route, stored);
      const body = route.request().postDataJSON();
      writes.push(body.mode);
      if (!revision.accept(route)) return route.fulfill({status:412});
      stored = body;
      if (tab === other) { committed(); await gate; }
      return revision.reply(route, stored);
    });
    await tab.goto(chat);
    await tab.getByLabel('消息', {exact:true}).fill('核对使用范围');
    await tab.getByRole('button', {name:'会话资料库'}).click();
    await expect(tab.getByLabel('选库方式')).toHaveValue('selected');
  }
  await page.getByLabel('选库方式').selectOption('inherit');
  await other.getByLabel('选库方式').selectOption('none');
  try {
    await other.getByRole('button', {name:'保存会话选库'}).click();
    await closed;
    await page.getByRole('button', {name:'撤回更改'}).click();
    await expect(page.getByLabel('选库方式')).toHaveValue('none');
    await expect(page.getByRole('button', {name:'发送', exact:true})).toBeEnabled();
    expect(writes).toEqual(['none']);
  } finally { release(); }
  await expect(other.locator('.chat-library-saved')).toContainText('已保存');
  expect(stored).toEqual({mode:'none', library_ids:[]});
  expect(writes).toEqual(['none']);
});
test('F01 迟到的旧选库提交不能覆盖后来保存的不用资料库，发送固定本轮范围', async ({page}) => {
  const api = await scenario(page, []);
  type Choice = {mode:'inherit'|'selected'|'none'; library_ids:string[]};
  await page.route('**/library-access', route => route.fulfill({json:{
    libraries:[{id:'a',name:'合成受限库'}], default_library_ids:[],
  }}));
  let stored: Choice = {mode:'inherit', library_ids:[]};
  const puts: Choice[] = [];
  let release!: () => void;
  const held = new Promise<void>(resolve => { release = resolve; });
  let started!: () => void;
  const began = new Promise<void>(resolve => { started = resolve; });
  const revision = selectionRevision();
  await page.route('**/chat-library-selection/s', async route => {
    if (route.request().method() !== 'PUT') return revision.reply(route, stored);
    const payload = route.request().postDataJSON() as Choice;
    puts.push(payload);
    // Compare only after the request arrives. A stale grant must never commit.
    if (puts.length === 1) { started(); await held; }
    if (!revision.accept(route)) return route.fulfill({status:412});
    stored = payload;
    return revision.reply(route, stored);
  });
  await page.goto(chat);
  const input = page.getByLabel('消息', {exact:true});
  await input.fill('普通聊天核对');
  const send = page.getByRole('button', {name:'发送', exact:true});
  const trigger = page.getByRole('button', {name:'会话资料库', exact:true});
  const mode = page.getByLabel('选库方式');
  await expect(send).toBeEnabled();
  await trigger.click();
  await mode.selectOption('selected');
  await page.getByLabel('合成受限库', {exact:true}).check();
  await page.getByRole('button', {name:'保存会话选库', exact:true}).click();
  await began;
  await page.keyboard.press('Escape');
  await page.locator('.workspace-files summary').click();
  await page.getByRole('button', {name:'展开文件管理', exact:true}).click();
  await expect(page.locator('.workspace-files-page')).toBeVisible();
  await page.getByRole('button', {name:'返回对话', exact:true}).click();
  await trigger.click();
  await expect(mode).toHaveValue('inherit');
  await mode.selectOption('none');
  await expect(send).toBeDisabled();
  await page.getByRole('button', {name:'保存会话选库', exact:true}).click();
  await expect(send).toBeEnabled();
  expect(stored).toEqual({mode:'none', library_ids:[]});
  const superseded = page.waitForResponse(r => r.url().endsWith('/chat-library-selection/s') && r.request().method() === 'PUT');
  release();
  expect((await superseded).status()).toBe(412);
  expect(puts).toHaveLength(2);
  await expect.poll(() => stored.mode).toBe('none');
  await page.waitForTimeout(250);
  await expect(trigger).toContainText('不用');
  await expect(mode).toHaveValue('none');
  await expect(send).toBeEnabled();
  await page.keyboard.press('Escape');
  await input.press('Enter');
  await expect.poll(() => api.posts.length).toBe(1);
  expect(api.posts[0].recipient_revision).toBe('r1');
  expect(api.posts[0].selection).toEqual({mode:'none', library_ids:[], memory:true, web_requested:false});
  expect(api.posts[0].material_ids).toEqual([]);
});

test('F01 另一标签页更新选库后当前页先核对再发送所选范围', async ({page}) => {
  const api = await scenario(page, []);
  await page.route('**/library-access', route => route.fulfill({json:{
    libraries:[{id:'a',name:'合成受限库'}], default_library_ids:[],
  }}));
  let stored: {mode:'none'|'selected'|'inherit'; library_ids:string[]} = {mode:'none', library_ids:[]};
  await page.route('**/chat-library-selection/s', route => route.fulfill({json:stored}));
  await page.goto(chat);
  const input = page.getByLabel('消息', {exact:true});
  await input.fill('请按新选库回答');
  const send = page.getByRole('button', {name:'发送', exact:true});
  const trigger = page.getByRole('button', {name:'会话资料库', exact:true});
  await expect(send).toBeEnabled();
  stored = {mode:'selected', library_ids:['a']};
  await page.evaluate(({key, value}) => {
    window.dispatchEvent(new StorageEvent('storage', {key, newValue:value}));
  }, {key:'studyroute.chat-library.changed', value:JSON.stringify({
    endpoint:'/api/projects/p/chat-library-selection/s', at:Date.now(), nonce:1,
  })});
  await expect(trigger).toContainText('合成受限库');
  await expect(trigger).toContainText('指定');
  await expect(send).toBeEnabled();
  await trigger.click();
  await expect(page.getByLabel('选库方式')).toHaveValue('selected');
  await expect(page.getByLabel('合成受限库', {exact:true})).toBeChecked();
  await page.keyboard.press('Escape');
  await input.press('Enter');
  await expect.poll(() => api.posts.length).toBe(1);
  expect(api.posts[0].recipient_revision).toBe('r1');
  expect(api.posts[0].selection).toEqual({mode:'selected', library_ids:['a'], memory:true, web_requested:false});
});


test('R3-01 两标签页乱序保存后较晚确认的关闭仍生效，发送固定 none 且无旧库输入', async ({page}) => {
  const context = page.context();
  const project = {id:'p', title:'数据结构', goal:'复习本周进度'};
  const libraries = [{id:'a', name:'合成受限库'}];
  let stored: {mode:'inherit'|'selected'|'none'; library_ids:string[]} = {mode:'inherit', library_ids:[]};
  const revision = selectionRevision();
  const putBodies: typeof stored[] = [];
  const posts: Record<string, unknown>[] = [];
  let holdSelected = true, selectedStarted!: () => void, releaseSelected!: () => void;
  const sawSelected = new Promise<void>(resolve => { selectedStarted = resolve; });
  const selectedGate = new Promise<void>(resolve => { releaseSelected = resolve; });
  await context.route(/^http:\/\/127\.0\.0\.1:4183\/api\//, async route => {
    const req = route.request(), url = new URL(req.url()), path = url.pathname, method = req.method();
    const json = (value: unknown) => route.fulfill({json:value});
    if (path === '/api/status') return json({model_configured:true, chat_model_configured:true});
    if (path === '/api/projects') return json([project]);
    if (path === '/api/projects/p') return json({project, objective:{id:'goal'}, turns:[]});
    if (path === '/api/projects/p/materials' || path === '/api/source-libraries') return json([]);
    if (path.endsWith('/capabilities')) return json([{name:'chat', enabled:true, tools:['materials'], native_tools:true}]);
    if (path.endsWith('/library-access')) return json({home:false, library_ids:[], libraries, default_library_ids:[]});
    if (path === '/api/chat-settings') return json({web_mode:'off', web_search_enabled:false, web_search_configured:false,
      web_search_available:false, web_fetch_available:false, revision:1});
    if (path.endsWith('/chat-recipient')) return json({enabled:true, recipient:'本地测试模型', revision:'r1', task_limits:limits, cost_limit_available:false});
    if (path.endsWith('/chats')) return json({sessions:[{session_id:'s', title:'本周进度'}], before:null});
    if (path === '/api/projects/p/chats/s/tasks') return json({tasks:[]});
    if (path === '/api/projects/p/chats/s') return json({messages:[], before:null, modern:true, can_send:true});
    if (path === '/api/projects/p/chat-library-selection/s') {
      if (method === 'GET') return revision.reply(route, stored);
      const body = req.postDataJSON() as typeof stored;
      putBodies.push(body);
      if (body.mode === 'selected' && holdSelected) {
        holdSelected = false;
        selectedStarted();
        await selectedGate;
      }
      if (!revision.accept(route)) return route.fulfill({status:412});
      stored = body;
      return revision.reply(route, stored);
    }
    if (path === '/api/projects/p/runs/activity' && method === 'POST') {
      posts.push(req.postDataJSON());
      return route.fulfill({status:202, json:{run_id:'run-1'}});
    }
    return route.fulfill({status:404});
  });
  await page.goto(chat);
  const inputP = page.getByLabel('消息', {exact:true});
  await inputP.fill('请直接核对第一段的纸轮记录');
  const sendP = page.getByRole('button', {name:'发送', exact:true});
  await expect(sendP).toBeEnabled();
  const triggerP = page.getByRole('button', {name:'会话资料库', exact:true});
  const modeP = page.getByLabel('选库方式');
  await triggerP.click();
  await modeP.selectOption('selected');
  await page.getByLabel('合成受限库', {exact:true}).check();

  const q = await context.newPage();
  q.setDefaultTimeout(7500);
  await q.goto(chat);
  const inputQ = q.getByLabel('消息', {exact:true});
  await inputQ.fill('请直接核对第一段的纸轮记录');
  const sendQ = q.getByRole('button', {name:'发送', exact:true});
  const triggerQ = q.getByRole('button', {name:'会话资料库', exact:true});
  const modeQ = q.getByLabel('选库方式');
  await expect(sendQ).toBeEnabled();
  await triggerQ.click();
  await expect(modeQ).toHaveValue('inherit');

  const first = page.waitForResponse(r => r.url().endsWith('/chat-library-selection/s') && r.request().method() === 'PUT');
  await page.getByRole('button', {name:'保存会话选库', exact:true}).click();
  await sawSelected;

  await q.bringToFront();
  await modeQ.selectOption('none');
  const second = q.waitForResponse(r => r.url().endsWith('/chat-library-selection/s') && r.request().method() === 'PUT');
  await q.getByRole('button', {name:'保存会话选库', exact:true}).click();
  expect((await second).status()).toBe(200);
  await expect(modeQ).toHaveValue('none');
  await expect(sendQ).toBeEnabled();
  expect(stored).toEqual({mode:'none', library_ids:[]});

  await page.bringToFront();
  releaseSelected();
  expect((await first).status()).toBe(412);
  await expect(modeP).toHaveValue('none');
  expect(putBodies.map(choice => choice.mode)).toEqual(['selected','none']);
  expect(stored).toEqual({mode:'none', library_ids:[]});
  await expect(modeQ).toHaveValue('none');
  await expect(sendQ).toBeEnabled();

  await q.keyboard.press('Escape');
  const posted = q.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith('/runs/activity'));
  await sendQ.click();
  const sent = await posted;
  expect(sent.status()).toBe(202);
  expect(posts).toHaveLength(1);
  expect(posts[0].prompt).toBe('请直接核对第一段的纸轮记录');
  expect(posts[0].selection).toEqual({mode:'none', library_ids:[], memory:true, web_requested:false});
  expect(stored).toEqual({mode:'none', library_ids:[]});
});

test('R3-02 保存失败后撤回更改，旧请求返回时不得自动补写 selected', async ({page}) => {
  await scenario(page, []);
  type Choice = {mode:'inherit'|'selected'|'none'; library_ids:string[]};
  await page.route('**/library-access', route => route.fulfill({json:{libraries:[{id:'a',name:'合成受限库'}], default_library_ids:[]}}));
  let stored: Choice = {mode:'none', library_ids:[]};
  const attempted: Choice[] = [];
  let abortSelected = true;
  let started!: () => void, release!: () => void;
  const sawInherit = new Promise<void>(resolve => { started = resolve; });
  const inheritGate = new Promise<void>(resolve => { release = resolve; });
  const revision = selectionRevision();
  await page.route('**/chat-library-selection/s', async route => {
    if (route.request().method() === 'GET') return revision.reply(route, stored);
    const body = route.request().postDataJSON() as Choice;
    attempted.push(body);
    if (body.mode === 'inherit') { started(); await inheritGate; }
    if (body.mode === 'selected' && abortSelected) { abortSelected = false; return route.abort('failed'); }
    if (!revision.accept(route)) return route.fulfill({status:412});
    stored = body;
    return revision.reply(route, stored);
  });
  await page.goto(chat);
  const trigger = page.getByRole('button', {name:'会话资料库', exact:true});
  const mode = page.getByLabel('选库方式');
  const send = page.getByRole('button', {name:'发送', exact:true});
  const input = page.getByLabel('消息', {exact:true});
  await input.fill('请直接核对第一段的纸轮记录');
  await expect(send).toBeEnabled();
  await trigger.click();
  await expect(mode).toHaveValue('none');
  await mode.selectOption('inherit');
  await page.getByRole('button', {name:'保存会话选库', exact:true}).click();
  await sawInherit;
  await page.keyboard.press('Escape');
  await page.locator('.workspace-files summary').click();
  await page.getByRole('button', {name:'展开文件管理', exact:true}).click();
  await expect(page.locator('.workspace-files-page')).toBeVisible();
  await page.getByRole('button', {name:'返回对话', exact:true}).click();
  await trigger.click();
  await expect(mode).toHaveValue('none');
  await mode.selectOption('selected');
  await page.getByLabel('合成受限库', {exact:true}).check();
  await page.getByRole('button', {name:'保存会话选库', exact:true}).click();
  await expect(page.getByRole('button', {name:'重新读取选库', exact:true})).toBeVisible();
  await expect(mode).toHaveValue('selected');
  await expect(send).toBeDisabled();
  expect(attempted.map(value => value.mode)).toEqual(['inherit','selected']);
  await page.getByRole('button', {name:'撤回更改', exact:true}).click();
  await expect(mode).toHaveValue('none');
  await expect(send).toBeEnabled();
  expect(stored).toEqual({mode:'none', library_ids:[]});
  const superseded = page.waitForResponse(r => r.url().endsWith('/chat-library-selection/s') && r.request().method() === 'PUT');
  release();
  expect((await superseded).status()).toBe(412);
  expect(attempted.map(value => value.mode)).toEqual(['inherit','selected','none']);
  expect(stored).toEqual({mode:'none', library_ids:[]});
  await expect(mode).toHaveValue('none');
  await expect(send).toBeEnabled();
  await page.reload();
  await page.getByRole('button', {name:'会话资料库', exact:true}).click();
  await expect(page.getByLabel('选库方式')).toHaveValue('none');
  expect(stored).toEqual({mode:'none', library_ids:[]});
  expect(attempted.filter(value => value.mode === 'selected')).toHaveLength(1);

  // A fresh explicit save after the failed attempt is still a normal retry.
  await page.getByLabel('选库方式').selectOption('selected');
  await page.getByLabel('合成受限库', {exact:true}).check();
  const retry = page.waitForResponse(r => r.url().endsWith('/chat-library-selection/s') && r.request().method() === 'PUT');
  await page.getByRole('button', {name:'保存会话选库', exact:true}).click();
  expect((await retry).status()).toBe(200);
  await expect(page.getByLabel('选库方式')).toHaveValue('selected');
  await expect(page.getByRole('button', {name:'发送', exact:true})).toBeEnabled();
  expect(stored).toEqual({mode:'selected', library_ids:['a']});
  expect(attempted.filter(value => value.mode === 'selected')).toHaveLength(2);
});

test('R3-03 发送等待设置期间的新草稿不被首条提交清空，刷新后仍保留', async ({page}) => {
  const api = await scenario(page, []);
  api.history = [];
  let releaseSettings!: () => void, settingsSeen!: () => void;
  const settingsGate = new Promise<void>(resolve => { releaseSettings = resolve; });
  const sawSettings = new Promise<void>(resolve => { settingsSeen = resolve; });
  let holdNextSettings = false, settingsRequests = 0;
  await page.route('**/api/chat-settings', async route => {
    if (!holdNextSettings) return route.fulfill({status:404, json:{detail:'未配置'}});
    settingsRequests += 1;
    settingsSeen();
    await settingsGate;
    return route.fulfill({json:{web_mode:'off', web_search_enabled:false, web_search_configured:false,
      web_search_available:false, web_fetch_available:false, revision:1}});
  });
  await page.route('**/runs/activity', async route => {
    if (route.request().method() !== 'POST') return route.fallback();
    api.posts.push(route.request().postDataJSON());
    return route.fulfill({status:202, json:{run_id:'r1'}});
  });
  await page.goto(chat);
  const input = page.getByLabel('消息', {exact:true});
  const send = page.getByRole('button', {name:'发送', exact:true});
  await input.fill('第一条消息');
  await expect(send).toBeEnabled();
  holdNextSettings = true;
  await send.click();
  await sawSettings;
  await expect(send).toBeDisabled();
  await expect(input).toBeEditable();
  await expect(input).toHaveValue('第一条消息');
  await input.fill('下一条草稿先不发送');
  await expect(input).toHaveValue('下一条草稿先不发送');
  await input.press('Enter');
  await expect.poll(() => api.posts.length).toBe(0);
  await expect(send).toBeDisabled();
  releaseSettings();
  await expect.poll(() => api.posts.length).toBe(1);
  expect(api.posts[0].prompt).toBe('第一条消息');
  expect(settingsRequests).toBe(1);
  await expect(input).toHaveValue('下一条草稿先不发送');
  await expect(send).toBeEnabled();
  await page.waitForTimeout(200);
  expect(api.posts).toHaveLength(1);
  await page.reload();
  await expect(page.getByLabel('消息', {exact:true})).toHaveValue('下一条草稿先不发送');
  expect(api.posts).toHaveLength(1);
});

test('R3-03 首条提交失败不会覆盖等待期间输入的新草稿，首条保留为待核对草稿', async ({page}) => {
  const api = await scenario(page, []);
  api.history = [];
  let releaseSettings!: () => void, settingsSeen!: () => void;
  const settingsGate = new Promise<void>(resolve => { releaseSettings = resolve; });
  const sawSettings = new Promise<void>(resolve => { settingsSeen = resolve; });
  let holdNextSettings = false;
  await page.route('**/api/chat-settings', async route => {
    if (!holdNextSettings) return route.fulfill({status:404, json:{detail:'未配置'}});
    settingsSeen();
    await settingsGate;
    return route.fulfill({json:{web_mode:'off', web_search_enabled:false, web_search_configured:false,
      web_search_available:false, web_fetch_available:false, revision:1}});
  });
  await page.route('**/runs/activity', async route => {
    if (route.request().method() !== 'POST') return route.fallback();
    api.posts.push(route.request().postDataJSON());
    return route.fulfill({status:409, json:{detail:'任务状态已改变'}});
  });
  await page.goto(chat);
  const input = page.getByLabel('消息', {exact:true});
  const send = page.getByRole('button', {name:'发送', exact:true});
  await input.fill('第一条消息');
  await expect(send).toBeEnabled();
  holdNextSettings = true;
  await send.click();
  await sawSettings;
  await input.fill('失败后的新草稿');
  await expect(input).toHaveValue('失败后的新草稿');
  releaseSettings();
  await expect.poll(() => api.posts.length).toBe(1);
  expect(api.posts[0].prompt).toBe('第一条消息');
  await expect(input).toHaveValue('失败后的新草稿');
  const savedDraft = page.locator('.task-pending').filter({hasText:'待核对的草稿'});
  await expect(savedDraft).toBeVisible();
  await expect(savedDraft.locator('.verbatim')).toHaveText('第一条消息');
  await page.reload();
  await expect(page.getByLabel('消息', {exact:true})).toHaveValue('失败后的新草稿');
  await expect(page.locator('.task-pending').filter({hasText:'待核对的草稿'})).toBeVisible();
});

test('完成的查证问答只在对应答复可见时收起，完整任务仍可打开', async ({page}) => {
  const api = await scenario(page,[{...proposal, state:'completed', active:false, allowed:['explain'], pending:null,
    plan:[{text:'核对材料', status:'completed'}], results:[{kind:'answer',turn_id:'first',can_open:true}]}]);
  api.history = [{...saved('first'),task_id:'a'}];
  await page.goto(chat);
  await expect(page.getByText('答复 first')).toBeVisible();
  await expect(page.getByText('问答已完成')).toBeVisible();
  await expect(page.getByRole('heading',{name:proposal.goal || ''})).toHaveCount(0);
  await button(page,'查看完整任务').click();
  await expect(page.getByRole('heading',{name:proposal.goal || ''})).toBeVisible();
  await expect(page.getByText('已有成果')).toBeVisible();
  await button(page,'收起任务详情').click();
  await expect(page.getByText('问答已完成')).toBeVisible();
  expect(api.commands).toEqual([]);
});

test('早期答复仍在上一页时保留查看任务的入口，缺口不能被完成摘要遮住', async ({page}) => {
  const api = await scenario(page,[{...proposal, state:'completed', active:false, allowed:['explain'], pending:null,
    results:[{kind:'answer',turn_id:'first',can_open:true}]}]);
  await page.goto(chat);
  await expect(page.getByText('消息 m29')).toBeVisible();
  await expect(page.getByText('已有成果')).toBeVisible();
  await expect(page.getByText('问答已完成')).toHaveCount(0);
  api.history = [{...saved('first'),task_id:'a'}];
  api.tasks[0] = {...api.tasks[0], plan:[], progress:[], missing:['缺少第二份证据']};
  await page.reload();
  await expect(page.getByText('答复 first')).toBeVisible();
  await expect(page.getByText('缺少第二份证据')).toBeVisible();
  await expect(page.getByText('问答已完成')).toHaveCount(0);
  expect(api.commands).toEqual([]);
});

async function holdChatSubmission(page: Page) {
  const api = await scenario(page, []);
  api.history = [];
  let release!: () => void, notify!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  const held = new Promise<void>(resolve => { notify = resolve; });
  let delay = false;
  await page.route('**/api/chat-settings', async route => {
    if (delay) {
      delay = false;
      notify();
      await gate;
    }
    return route.fulfill({status:404, json:{detail:'未配置'}});
  });
  await page.route('**/runs/activity', route => {
    api.posts.push(route.request().postDataJSON());
    return route.fulfill({status:202, json:{run_id:'only'}});
  });
  await page.goto(chat);
  await composer(page).fill('仅提交一次');
  const send = button(page,'发送');
  await expect(send).toBeEnabled();
  delay = true;
  await send.click();
  await held;
  return {api, release, send};
}

test('发布回归：切走再返回时，迟到的发送准备不能再次提交同一草稿', async ({page}) => {
  const {api, release, send} = await holdChatSubmission(page);
  const settings = page.getByRole('link',{name:'设置',exact:true});
  try {
    await settings.click();
    await expect(page.locator('#chat-composer')).toHaveCount(0);
    await page.goBack();
    await expect(composer(page)).toHaveValue('仅提交一次');
    await send.click();
    await expect.poll(() => api.posts.length).toBe(1);
    await composer(page).fill('继续写新草稿');
  } finally {
    release();
  }
  await page.waitForLoadState('networkidle');
  expect(api.posts.map(p => p.prompt)).toEqual(['仅提交一次']);
  await expect(composer(page)).toHaveValue('继续写新草稿');
});

test('发布回归：重复进入当前工作区会恢复已有会话，根地址不会留在加载页', async ({page}) => {
  await scenario(page, []);
  const created:string[] = [];
  await page.route('**/api/workspace-default', route => route.fulfill({json:{project_id:'p'}}));
  await page.route('**/projects/p/chats', route => {
    if (route.request().method() === 'POST') created.push('unexpected');
    return route.fallback();
  });
  await page.goto('/');
  await expect(composer(page)).toBeVisible();
  await page.locator('.workspace-switch').click();
  await page.locator('.workspace-menu [aria-current=page]').click();
  await expect(composer(page)).toBeVisible();
  await expect(page).toHaveURL(/chat\?session=s$/);
  await page.evaluate(() => { window.location.hash = ''; });
  await expect(page).toHaveURL(/chat\?session=s$/);
  await expect(composer(page)).toBeVisible();
  expect(created).toEqual([]);
});

test('发布回归：空工作区自动建聊后，后退和前进不重复创建', async ({page}) => {
  await scenario(page, []);
  let creates = 0;
  await page.route('**/projects/p/chats', route => {
    if (route.request().method() === 'POST') {
      creates++;
      return route.fulfill({status:201, json:{session_id:'s'}});
    }
    return route.fulfill({json:{sessions:creates ? [{session_id:'s',title:'本周进度'}] : [],before:null}});
  });
  await page.goto('/#/');
  await page.locator('.side-nav a[href="#/projects/p/chat"]').click();
  await expect(composer(page)).toBeVisible();
  await page.goBack();
  await expect(page).toHaveURL(/\/#\/$/);
  await page.goForward();
  await expect(composer(page)).toBeVisible();
  expect(creates).toBe(1);
});

test('发布回归：提交准备期间继续写再切走，两份草稿都能找回且不自动发送', async ({page}) => {
  const {api, release} = await holdChatSubmission(page);
  try {
    await composer(page).fill('另一份新草稿');
    await page.getByRole('link',{name:'设置',exact:true}).click();
    await expect(page.locator('#chat-composer')).toHaveCount(0);
    await page.goBack();
  } finally { release(); }
  await expect(composer(page)).toHaveValue('另一份新草稿');
  const pending = page.locator('aside.task-pending');
  await expect(pending).toContainText('仅提交一次');
  await page.reload();
  await expect(composer(page)).toHaveValue('另一份新草稿');
  await pending.getByRole('button',{name:'编辑这条草稿'}).click();
  await expect(composer(page)).toHaveValue('仅提交一次');
  await expect(pending).toContainText('另一份新草稿');
  expect(api.posts).toHaveLength(0);
});

for (const intent of ['remove','swap','inherit'] as const) {
  test('合并回归：选库冲突不能带回已排除的库 · '+intent, async ({page}) => {
    const api = await scenario(page, []);
    let saved = {mode:'selected', library_ids:intent === 'remove' ? ['a','b'] : ['b']};
    let writes = 0;
    await page.route('**/library-access', route => route.fulfill({json:{
      libraries:[{id:'a',name:'甲库'},{id:'b',name:'乙库'}], default_library_ids:writes ? ['b'] : ['a'],
    }}));
    await page.route('**/chat-library-selection/s', route => {
      if (route.request().method() === 'PUT') {
        if (++writes === 1) {
          if (intent === 'inherit') saved = {mode:'inherit',library_ids:[]};
          return route.fulfill({status:412});
        }
        saved = route.request().postDataJSON();
      }
      return route.fulfill({json:saved,headers:{etag:JSON.stringify(String(writes))}});
    });
    await page.goto(chat);
    const input = page.getByLabel('消息',{exact:true});
    await input.fill('只用甲库');
    await button(page,'会话资料库').click();
    if (intent === 'inherit') await page.getByLabel('选库方式').selectOption('inherit');
    else {
      if (intent === 'swap') await page.getByLabel('甲库',{exact:true}).check();
      await page.getByLabel('乙库',{exact:true}).uncheck();
    }
    await button(page,'保存会话选库').click();
    await expect(page.locator('.chat-library-panel [role=alert]')).toContainText('其他页面');
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    await expect(button(page,'发送')).toBeDisabled();
    await expect(page.getByLabel('甲库',{exact:true})).toBeChecked();
    await expect(page.getByLabel('乙库',{exact:true})).not.toBeChecked();
    expect(api.posts).toHaveLength(0);
    await button(page,'保存会话选库').click();
    await expect(button(page,'发送')).toBeEnabled();
    await page.keyboard.press('Escape');
    await input.press('Enter');
    await expect.poll(() => api.posts.length).toBe(1);
    expect(api.posts[0].selection).toMatchObject({mode:'selected',library_ids:['a']});
  });
}

test('合并回归：已有输入时隐藏快捷建议，刷新仍保留草稿', async ({page}) => {
  const api=await scenario(page, []);
  api.history=[];
  await page.goto(chat);
  const input = page.getByLabel('消息',{exact:true});
  await expect(page.locator('.chat-quick')).toBeVisible();
  await input.fill('这份有内容的草稿要保留');
  await expect(page.locator('.chat-quick')).toHaveCount(0);
  await page.reload();
  await expect(input).toHaveValue('这份有内容的草稿要保留');
  await input.clear();
  await expect(page.locator('.chat-quick')).toBeVisible();
});

for (const refreshed of [false, true]) {
  const reason = refreshed ? '切回标签页刷新设置' : '范围扩大';
  test(`合并回归：等待联网核对时改写草稿，${reason}后两份均保留且不提交`, async ({page}) => {
    const api = await scenario(page, []);
    api.history = [];
    const settings = {web_search_enabled:false, web_search_available:true, web_fetch_available:true,
      web_search_configured:true, revision:1, web_mode:'off'};
    await page.route('**/api/chat-settings', route => route.fulfill({json:settings}));
    await page.goto(chat);
    await expect(page.locator('.chat-web-access')).toHaveAttribute('title',/联网已关闭/);
    const input = composer(page);
    await input.fill('待核对的原消息');
    let hold!: (route: Route) => void;
    const check = new Promise<Route>(resolve => { hold = resolve; });
    await page.route('**/api/chat-settings', hold, {times:1});
    await button(page,'发送').click();
    const held = await check;
    await input.fill('还在编辑的下一条');
    if (refreshed) {
      const latest = page.waitForResponse('**/api/chat-settings');
      await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
      await latest;
      await held.fulfill({json:settings});
    } else {
      await held.fulfill({json:{...settings,web_search_enabled:true,web_mode:'public',revision:2}});
      await expect(page.getByText(/联网范围已扩大/)).toBeVisible();
    }
    await expect(input).toHaveValue('还在编辑的下一条');
    expect(api.posts).toHaveLength(0);
    const pending = page.locator('aside.task-pending');
    await expect(pending.locator('.verbatim')).toHaveText('待核对的原消息');
    await page.reload();
    await expect(input).toHaveValue('还在编辑的下一条');
    await pending.getByRole('button',{name:'编辑这条草稿'}).click();
    await expect(input).toHaveValue('待核对的原消息');
    await expect(pending.locator('.verbatim')).toHaveText('还在编辑的下一条');
    expect(api.posts).toHaveLength(0);
  });
}

test('合并回归：联网范围扩大先更新提示，用户再次发送才使用新设置', async ({page}) => {
  const api = await scenario(page, []);
  let enabled = false;
  await page.route('**/chat-settings', route => route.fulfill({json:{
    web_search_enabled:enabled, web_search_available:true, web_fetch_available:true,
    web_search_configured:true, revision:Number(enabled), web_mode:enabled?'public':'off',
  }}));
  await page.goto(chat);
  const badge = page.locator('.chat-web-access');
  await expect(badge).toHaveAttribute('title',/联网已关闭/);
  const input=page.getByLabel('消息',{exact:true});
  await input.fill('原来的问题');
  enabled = true;
  await button(page,'发送').click();
  await expect(badge).toHaveAttribute('title',/允许搜索/);
  await expect(input).toHaveValue('原来的问题');
  await expect(page.locator('aside.task-pending')).toHaveCount(0);
  expect(api.posts).toHaveLength(0);
  await button(page,'发送').click();
  await expect.poll(() => api.posts.length).toBe(1);
  expect(api.posts[0].selection).toMatchObject({web_requested:true});
  enabled = false;
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
  await expect(badge).toHaveAttribute('title',/联网已关闭/);
});

test('合并回归：从顶栏展开保留待上传的本地文件和自定义路径', async ({page}) => {
  await scenario(page, []);
  await page.route('**/workspace-files*', route => route.fulfill({json:{
    available:true,enabled:true,revision:1,files:[],next_cursor:null,
  }}));
  await page.goto(chat);
  await page.locator('.workspace-files > summary').click();
  const form = page.locator('.file-upload');
  const input = form.locator('input[type=file]');
  await expect(input).toBeEnabled();
  await input.setInputFiles({name:'课前.txt', mimeType:'text/plain', buffer:Buffer.from('旧草稿')});
  const path=form.getByLabel('保存路径');
  await path.fill('笔记/新名称.txt');
  await button(page,'展开文件管理').click();
  await page.locator('.file-add summary').click();
  await expect(path).toHaveValue('笔记/新名称.txt');
  await expect(form).toContainText('课前.txt');
  expect(await input.evaluate(el => (el as HTMLInputElement).files?.[0]?.name)).toBe('课前.txt');
  await expect(button(page,'上传')).toBeEnabled();
  const posted=page.waitForRequest(r=>r.method()==='POST' && r.url().endsWith('/workspace-files'));
  await button(page,'上传').click();
  const body = (await posted).postDataBuffer()!.toString();
  expect(body).toContain('旧草稿');
  expect(body).toContain('笔记/新名称.txt');
});

test('合并回归：沿用空默认库保存成功仍能发送', async ({page}) => {
  await scenario(page, []);
  let mode='none';
  await page.route('**/chat-library-selection/s', route=>{
    if (route.request().method()==='PUT') mode=route.request().postDataJSON().mode;
    return route.fulfill({json:{mode,library_ids:[]},headers:{etag:JSON.stringify(mode)}});
  });
  await page.goto(chat);
  await page.getByLabel('消息',{exact:true}).fill('普通问答');
  await button(page,'会话资料库').click();
  await page.getByLabel('选库方式').selectOption('inherit');
  await button(page,'保存会话选库').click();
  await expect(page.locator('.chat-library-saved')).toHaveText('已保存');
  await expect(page.getByLabel('选库方式')).toHaveValue('inherit');
  await expect(button(page,'发送')).toBeEnabled();
});

test('合并回归：选库冲突后重读失败再重试，仍保留排除范围', async ({page})=>{
  await scenario(page, []);
  await page.route('**/library-access', route=>route.fulfill({json:{
    libraries:[{id:'a',name:'甲库'},{id:'b',name:'乙库'}], default_library_ids:[],
  }}));
  let fail=false;
  await page.route('**/chat-library-selection/s', route=>{
    if (route.request().method()==='PUT') {
      fail=true;
      return route.fulfill({status:412});
    }
    if (fail) { fail=false; return route.fulfill({status:503,json:{detail:'连接暂时中断'}}); }
    return route.fulfill({json:{mode:'selected',library_ids:['a','b']},headers:{etag:'"3"'}});
  });
  await page.goto(chat);
  await page.getByLabel('消息',{exact:true}).fill('只用甲库');
  await button(page,'会话资料库').click();
  await page.getByLabel('乙库',{exact:true}).uncheck();
  await button(page,'保存会话选库').click();
  await button(page,'重新读取选库').click();
  await expect(page.getByLabel('甲库',{exact:true})).toBeChecked();
  await expect(page.getByLabel('乙库',{exact:true})).not.toBeChecked();
  await expect(button(page,'发送')).toBeDisabled();
  await button(page,'撤回更改').click();
  await expect(page.getByLabel('乙库',{exact:true})).toBeChecked();
  await expect(button(page,'发送')).toBeEnabled();
});

test('合并回归：不可用的摘要不点亮联网，已选材料的消息显式关闭搜索',async({page})=>{
  const api=await scenario(page, []);
  await page.route('**/materials',r=>r.fulfill({json:[{id:'doc',version:'v1',name:'课程材料'}]}));
  await page.route('**/chat-settings',r=>r.fulfill({json:{web_mode:'summary',web_search_enabled:true,
    web_search_available:false,web_fetch_available:true,web_search_configured:true,revision:3}}));
  await page.goto(chat);
  const badge=page.locator('.chat-web-access');
  await expect(badge).toHaveAttribute('title',/尚未为普通聊天开放网页搜索/);
  await expect(badge).toContainText('未开放');
  await expect(badge).not.toHaveClass(/is-active/);
  await openComposerOptions(page);
  await page.getByRole('checkbox',{name:'课程材料',exact:true}).check();
  await button(page,'关闭本轮选项').click();
  await page.getByLabel('消息',{exact:true}).fill('只解释材料');
  await button(page,'发送').click();
  await expect.poll(()=>api.posts.length).toBe(1);
  expect(api.posts[0]).toMatchObject({material_ids:['doc'],web_requested:false});
});

test('合并回归：未固定选库的普通聊天也限定为自动摘要', async ({page}) => {
  const api = await scenario(page, []);
  api.recipient.enabled = false;
  await page.route('**/chat-settings', r => r.fulfill({json:{
    web_mode:'summary', web_search_enabled:true, web_search_available:true,
    web_fetch_available:true, web_search_configured:true, revision:1,
  }}));
  await page.goto(chat);
  await expect(page.locator('.chat-web-access')).toHaveAttribute('title',/仅搜索摘要/);
  await composer(page).fill('请帮我查一个公开话题');
  await button(page,'发送').click();
  await expect.poll(() => api.posts.length).toBe(1);
  expect(api.posts[0]).not.toHaveProperty('selection');
  expect(api.posts[0]).toMatchObject({auto_summary:true, material_ids:[]});
});

test('会话切换：消息回执刷新列表时仍完成正在新建的对话', async ({page}) => {
  const api = await scenario(page, []);
  let send!: Route, create!: Route, creates = 0;
  await page.route('**/projects/p/runs/activity', route => { send = route; });
  await page.route('**/projects/p/chats', route => {
    if (route.request().method() !== 'POST') return route.fallback();
    creates++;
    create = route;
  });
  await page.goto(chat);
  await expect(page.getByText('本周进度', {exact:true})).toBeVisible();
  await composer(page).fill('先发送，再新建');
  await button(page,'发送').click();
  await expect.poll(() => !!send).toBe(true);
  await button(page,'新对话').click();
  await expect.poll(() => !!create).toBe(true);
  const refreshed = page.waitForResponse(r =>
    r.url().endsWith('/projects/p/chats') && r.request().method() === 'GET');
  api.history.push({...saved('sent'), request_id:send.request().postDataJSON().request_id});
  await send.fulfill({json:{run_id:'sent'}});
  await refreshed;
  await create.fulfill({json:{session_id:'fresh'}});
  await expect(page).toHaveURL(/chat\?session=fresh$/);
  expect(creates).toBe(1);
});

test('会话切换：从文件管理返回长对话仍在原先阅读位置', async ({page}) => {
  await scenario(page, []);
  await page.route('**/workspace-files*', route => route.fulfill({json:{
    available:true, enabled:true, revision:1, files:[], next_cursor:null,
  }}));
  await page.goto(chat);
  await expect(page.getByText('答复 m29', {exact:true})).toBeVisible();
  const scroll = page.locator('.chat-scroll');
  const position = await scroll.evaluate(box => {
    box.scrollTop = Math.floor((box.scrollHeight - box.clientHeight) / 2);
    return box.scrollTop;
  });
  expect(position).toBeGreaterThan(100);
  await page.locator('.workspace-files > summary').click();
  await button(page,'展开文件管理').click();
  await button(page,'返回对话').click();
  await expect.poll(() => scroll.evaluate(box => box.scrollTop)).toBe(position);
});

test('完成的文件直接附在本轮回答下，查看详情才展开重复的目标与额度变化', async ({page},info) => {
  const api = await scenario(page,[{...proposal, state:'completed', active:false, pending:null, allowed:['explain'],
    scope_diff:['budget'], results:[{kind:'answer',turn_id:'first',can_open:true},
      {area:'file',operation:'create',file_id:'notes',version:2,effect_id:'receipt',target:'复习清单.md',applied:true,visible:true,can_open:true}]}]);
  api.history = [{...saved('first'),task_id:'a',prompt:'把链表的三个复习重点整理成一份清单。',
    text:'复习清单已保存。建议先画出插入节点前后的指针方向，再练习删除头节点和反转链表。'},
    {...saved('next'),task_id:'other',prompt:'为什么删除头节点要单独处理？',
      text:'头节点没有前驱。删除它时，要更新链表的入口，而不是修改前一个节点的 next。'}];
  await page.route('**/workspace-files/notes/versions/2', route => route.fulfill({
    contentType:'text/plain; charset=utf-8',body:'# 链表复习清单\n\n插入、删除、反转。'}));
  await page.goto(chat);
  const answer = page.locator('#chat-message-first');
  const open = answer.getByRole('link',{name:'打开',exact:true});
  await expect(open).toHaveAttribute('href','/api/projects/p/workspace-files/notes/versions/2');
  await expect(answer.getByRole('link',{name:'下载',exact:true})).toHaveAttribute('href','/api/projects/p/workspace-files/notes/versions/2?download=true');
  await expect(page.locator('#chat-message-next .tool-receipt')).toHaveCount(0);
  await expect(page.locator('.task-row')).toHaveCount(0);
  await expect(page.getByText(/已变化.*剩余额度/)).not.toBeVisible();
  await expect(page.locator('.tool-receipt')).toHaveCount(1);
  await open.scrollIntoViewIfNeeded();
  await page.screenshot({path:info.outputPath('answer-file.png')});
  await open.click();
  const preview = page.getByRole('dialog',{name:'原文预览'});
  await expect(preview.getByRole('heading',{name:'复习清单.md'})).toBeVisible();
  await expect(preview.getByRole('heading',{name:'链表复习清单'})).toBeVisible();
  await expect(preview.getByRole('article')).toContainText('插入、删除、反转');
  await preview.getByRole('button',{name:'关闭原文预览'}).click();
  await expect(open).toBeFocused();
  await button(page,'查看完整任务').click();
  await expect(page.getByRole('heading',{name:proposal.goal!})).toBeVisible();
  await expect(page.getByText(/已变化.*剩余额度/)).toBeVisible();
  await expect(page.getByRole('link',{name:'打开',exact:true})).toHaveCount(1);
  expect(api.commands).toEqual([]);
});

test('失去打开权限的文件不作为本轮可用交付，也不遮住警示', async ({page}) => {
  const api = await scenario(page,[{...proposal, state:'completed', active:false, pending:null, allowed:['explain'],
    results:[{kind:'answer',turn_id:'first',can_open:true},{area:'file',operation:'create',
      version:2,effect_id:'receipt',applied:true,visible:false,can_open:false}]}]);
  api.history = [{...saved('first'),task_id:'a'}];
  await page.goto(chat);
  await expect(page.locator('.task-row')).toContainText('当前不可打开');
  await expect(page.getByRole('link',{name:'打开',exact:true})).toHaveCount(0);
});

test('需要重新授权时不必先展开任务详情，但显示选项不等于同意', async ({page}) => {
  const api = await scenario(page,[{...proposal,...paused,scope_diff:['selection']}]);
  await page.goto(chat);
  const row = page.locator('.task-row');
  const review = row.getByRole('button',{name:'核对本任务授权',exact:true});
  await expect(review).toBeVisible();
  await expect(row.getByRole('button',{name:'继续任务',exact:true})).toHaveCount(0);
  await review.click();
  await expect(row.getByRole('button',{name:'继续任务',exact:true})).toHaveCount(0);
  expect(api.commands).toEqual([]);
});

// The trusted entry point sets a page tag. Only the server knows the current login.
async function privateChat(page: Page) {
  const api = await scenario(page);
  const login = {tag:'session-a'};
  await page.route(url => url.pathname === '/', async route => {
    const response = await route.fetch();
    const meta = '<meta name="study-route-session" content="' + login.tag + '">';
    await route.fulfill({response, body:(await response.text()).replace('<head>', '<head>' + meta)});
  });
  await page.route('/_space/session', route =>
    route.request().headers()['x-study-session'] === login.tag
      ? route.fulfill({status:204})
      : route.fulfill({status:401, headers:{'X-Study-Session':'stale'}}));
  return {api, login};
}

test('私人空间不导入或改写个人版记录，同名会话切换后不复用草稿及待补交请求', async ({page}) => {
  const {api, login} = await privateChat(page);
  await page.addInitScript(() => {
    if (!sessionStorage.length) {
      sessionStorage.setItem('studyroute.chat.draft.["p","s"]', '个人版的草稿');
      localStorage.setItem('zhibu.draft.p', '旧版练习');
    }
  });
  await page.goto(chat);
  await expect(composer(page)).toBeEnabled();
  expect.soft(await composer(page).inputValue()).toBe('');
  await composer(page).fill('甲的待补交请求');
  await button(page,'发送新任务').click();
  await expect(button(page,'按原编号补交')).toBeVisible();
  await composer(page).fill('甲的下一条草稿');
  await openComposerOptions(page);
  await page.getByLabel('学习主题').fill('甲的学习主题');
  await button(page,'关闭本轮选项').click();
  await page.getByRole('link',{name:'引导学习',exact:true}).click();
  await expect(page.getByText(/甲的学习主题/)).toBeVisible();
  expect.soft(page.url()).not.toContain('topic=');
  await page.goBack();
  await expect(composer(page)).toHaveValue('甲的下一条草稿');
  await expect(button(page,'按原编号补交')).toBeVisible();
  expect.soft(await page.evaluate(() => [{...sessionStorage}, {...localStorage}])).toEqual([
    {'studyroute.chat.draft.["p","s"]':'个人版的草稿'}, {'zhibu.draft.p':'旧版练习'},
  ]);

  login.tag = 'session-b';
  api.tasks = [];
  await page.reload();
  await expect(composer(page)).toBeEnabled();
  expect.soft(await composer(page).inputValue()).toBe('');
  await expect.soft(button(page,'按原编号补交')).toHaveCount(0);
  await expect(button(page,'确认覆盖这一版')).toHaveCount(0);
  expect(api.posts).toHaveLength(1);
});

test('旧页审批使用打开时的会话标签，服务端判定登录失效后销毁旧内容', async ({page}) => {
  await privateChat(page);
  await page.goto(chat);
  await composer(page).fill('甲的私人输入');
  await page.route('**/tool-response', route =>
    route.fulfill({status:409, headers:{'X-Study-Session':'stale'}}));
  const sent = page.waitForRequest('**/tool-response');
  await page.locator('meta[name="study-route-session"]').evaluate(el => el.setAttribute('content', 'session-b'));
  await button(page,'确认覆盖这一版').click();
  const request = await sent;
  expect.soft(request.headers()['x-study-session']).toBe('session-a');
  expect(request.postDataJSON()).toMatchObject({choice:'approve', wait_id:'old-card', expected_revision:37});
  await expect(page.locator('#chat-composer')).toHaveCount(0);
  await expect(page.getByText('消息 m29')).toHaveCount(0);
  await expect(button(page,'确认覆盖这一版')).toHaveCount(0);
  await expect(page.getByRole('link',{name:'重新进入'})).toBeVisible();
});

test('旧页进入历史缓存前隐藏，恢复时先重新校验，退出后不显示旧内容', async ({page}) => {
  const {login} = await privateChat(page);
  await page.goto(chat);
  await expect(composer(page)).toBeEnabled();
  await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent('pagehide',{persisted:true})));
  expect.soft(await composer(page).isVisible()).toBe(false);
  login.tag = '';
  await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true})));
  await expect(page.locator('#chat-composer')).toHaveCount(0);
  await expect(page.getByRole('link',{name:'重新进入'})).toBeVisible();
});
