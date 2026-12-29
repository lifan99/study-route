import { expect, test, type Page } from '@playwright/test';
import { progressPage } from './runPage';

async function chat(page: Page, options: {library?: boolean; failFirst?: boolean; loseReceipt?: boolean; previous?: boolean; previousEditions?:Record<string,string>; unavailable?:boolean; older?:boolean} = {}) {
  const project = {id:'p', title:'课堂练习', goal:'解释发酵'};
  const limits = {max_model_calls:8, max_searches:2, max_external:4,
    max_actions:12, stage_output_tokens:8000, turn_output_tokens:48000};
  const sent: Record<string, unknown>[] = [];
  const root = '/api/projects/p';
  const selected = options.library !== false;
  const prior = {id:'prior',request_id:'previous',activity:'chat',session_id:'s',prompt:'解释上一段',
    editions:{m:'v2'},engine:2,can_link:true,state:'completed',materials_only:true,
    tools:['materials'],material_ids:['m'],attachment_ids:[],source:null,
    output:{kind:'answer',text:'上一条的回答。',sources:[]}};
  await page.route('/api/**', async route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    const json = (value:unknown) => route.fulfill({json:value});
    if (path === '/api/status') return json({model_configured:true, chat_model_configured:true});
    if (path === '/api/projects') return json([project]);
    if (path === root) return json({project, objective:{id:'goal'}, turns:[]});
    if (path.endsWith('/chats')) return json({sessions:[{session_id:'s', title:'笔记'}],before:null});
    if (path.endsWith('/chats/s')) return json({messages:options.previous ? [
      ...options.older ? [{
        ...prior,id:'older',request_id:'oldest',text:'第一条的回答。',sources:[],web_sources:[],clarifications:[],notice:'',
      }] : [], {
      ...prior,editions:options.previousEditions ?? prior.editions,text:options.unavailable ? null : prior.output.text,
      sources:[],web_sources:[],clarifications:[],notice:options.unavailable ? '原答复暂不可展示。' : '',
    }] : [], before:null, modern:true, can_send:true});
    if (path.endsWith('/activities')) return json([prior]);
    if (path.endsWith('/activities/prior')) return json(prior);
    if (path.endsWith('/runs/activity/prior')) return json(progressPage('activity','prior',['completed'],1));
    if (path.endsWith('/tasks')) return json({tasks:[]});
    if (path.endsWith('/capabilities')) return json([{name:'chat',enabled:true,tools:['materials','web'],native_tools:true}]);
    if (path.endsWith('/chat-recipient')) return json({
      enabled:true, recipient:'本地样例', revision:'r1', task_limits:limits, cost_limit_available:false,
    });
    if (path === '/api/chat-settings') return json({
      web_search_enabled:true, web_mode:'public', web_search_configured:true,
      web_fetch_available:true, web_search_available:true, revision:1,
    });
    if (path === '/api/source-libraries') return json([]);
    if (path.endsWith('/materials')) return json([{id:'m',version:'v2',name:'实践手册.pdf'}]);
    if (path.endsWith('/library-access')) return json({
      libraries:[{id:'bio',name:'生物实验'}], default_library_ids:selected ? ['bio'] : [],
    });
    if (path.includes('/chat-library-selection/')) return json({mode:'inherit', library_ids:[]});
    if (path === root + '/runs/activity' && req.method() === 'POST') {
      sent.push(req.postDataJSON());
      if (options.loseReceipt && sent.length === 1) return route.abort();
      if (options.failFirst && sent.length === 1) return route.fulfill({status:422,json:{detail:'草稿被退回'}});
      return json(progressPage('activity','answer'+sent.length,['completed']));
    }
    return route.fulfill({status:404, json:{detail:'未使用的接口'}});
  });
  await page.goto('/#/projects/p/chat?session=s');
  const library = page.getByRole('button', {name:'会话资料库', exact:true});
  const strict = page.getByRole('checkbox', {name:'本轮仅依据资料'});
  const composer = page.getByRole('textbox', {name:'消息',exact:true});
  const send = page.getByRole('button', {name:'发送',exact:true});
  await expect(page.getByRole('link', {name:'联网'})).toHaveAccessibleDescription(/允许搜索/);
  return {sent, library, strict, composer, send};
}

test('仅资料按本轮生效，联网和记忆不越界，下个独立问题恢复自动', async ({page}, info) => {
  const {sent,library,strict,composer,send} = await chat(page);
  await library.click();
  await strict.focus();
  await page.keyboard.press('Space');
  await expect(strict).toBeChecked();
  await page.keyboard.press('Escape');
  await expect(library).toBeFocused();
  await expect(page.getByRole('link', {name:'联网'})).toHaveAccessibleDescription(/本轮.*不联网/);
  await page.getByRole('button',{name:'本轮选项'}).click();
  const memory = page.getByRole('checkbox',{name:'本轮允许使用记忆'});
  await expect(memory).toBeDisabled();
  await expect(memory).not.toBeChecked();
  await page.keyboard.press('Escape');
  await composer.fill('酵母为什么能使面团膨胀？');
  await page.screenshot({path:info.outputPath('strict-composer.png')});
  await send.click();
  await expect.poll(() => sent.length).toBe(1);
  expect(sent[0]).toMatchObject({materials_only:true, web_requested:false, memory:false, tools:['materials'],
    selection:{mode:'selected', library_ids:['bio'], memory:false, web_requested:false}});
  expect(sent[0]).not.toHaveProperty('auto_summary');
  await library.click();
  await expect(strict).not.toBeChecked();
  await page.keyboard.press('Escape');
  await composer.fill('换个话题，解释一下公转。');
  await send.click();
  await expect.poll(() => sent.length).toBe(2);
  expect(sent[1]).not.toHaveProperty('materials_only');
  expect(sent[1]).toMatchObject({selection:{web_requested:true, memory:true}});
});

test('断线补交沿用原编号及资料限定，隔离新草稿', async ({page}) => {
  const {sent,library,strict,composer,send} = await chat(page, {loseReceipt:true});
  await library.click();
  await strict.check();
  await page.keyboard.press('Escape');
  await composer.fill('帮我核实实验条件');
  await send.click();
  await expect(page.getByText('这条消息仅依据资料。')).toBeVisible();
  await page.reload();
  await composer.fill('接下来解释一个别的概念');
  await page.getByRole('button', {name:'按原编号补交'}).click();
  await expect.poll(() => sent.length).toBe(2);
  expect(sent[0].materials_only).toBe(true);
  expect(sent[1]).toEqual(sent[0]);
  await expect(composer).toHaveValue('接下来解释一个别的概念');
  await library.click();
  await expect(strict).not.toBeChecked();
});

test('活动追问断线后同一会话不接管回执，回到活动页才能按原编号补交', async ({page}) => {
  const {sent,composer,send} = await chat(page, {loseReceipt:true,previous:true});
  await page.goto('/#/projects/p/activities?run=prior');
  await page.getByLabel('继续追问').fill('再解释一下实验条件');
  await page.getByRole('button',{name:'提交追问'}).click();
  const retry = page.getByRole('button',{name:'按原编号补交'});
  await expect(retry).toBeEnabled();
  expect(sent[0]).toMatchObject({session_id:'s',parent_run_id:'prior',materials_only:true});
  await page.route('**/chats', route => route.fulfill({json:{
    sessions:[{session_id:'s',title:'笔记',empty:false}],before:null,
  }}));
  await page.goto('/#/projects/p/chat?session=s');
  await page.reload();
  await expect(composer).toBeVisible();
  await expect(retry).toHaveCount(0);
  await composer.fill('再解释一下实验条件');
  await expect(send).toBeDisabled();
  await expect(page.getByRole('status').getByRole('link',{name:'学习活动'})).toBeVisible();
  await composer.fill('想了解其他条件');
  await expect(send).toBeEnabled();
  await page.getByRole('button',{name:'归档对话「笔记」'}).click();
  const resume = page.getByRole('alert').getByRole('link',{name:'学习活动'});
  await resume.click();
  await expect(retry).toBeEnabled();
  await expect(resume).toHaveCount(0);
  expect(sent).toHaveLength(1);
  await retry.click();
  await expect.poll(() => sent.length).toBe(2);
  expect(sent[1]).toEqual(sent[0]);
  expect(sent[0]).not.toHaveProperty('origin');
});

test('窄屏上退回和刷新保留限定与已选资料，选库为空时引导选材', async ({page}, info) => {
  await page.setViewportSize({width:360, height:740});
  const {sent,library,strict,composer,send} = await chat(page, {library:false, failFirst:true});
  await library.click();
  await strict.check();
  await expect(strict).toBeInViewport();
  await page.screenshot({path:info.outputPath('strict-mobile.png')});
  await page.keyboard.press('Escape');
  await composer.fill('解释实验条件');
  await expect(send).toBeDisabled();
  await expect(page.getByText(/请选择资料库或在.*选材/)).toBeVisible();
  await page.getByRole('button',{name:'本轮选项'}).click();
  await page.getByRole('checkbox',{name:/实践手册/}).check();
  await page.keyboard.press('Escape');
  await send.click();
  await expect.poll(() => sent.length).toBe(1);
  await expect(composer).toHaveValue('解释实验条件');
  await page.reload();
  await expect(composer).toHaveValue('解释实验条件');
  await library.click();
  await expect(strict).toBeChecked();
  await page.keyboard.press('Escape');
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(360);
  await send.click();
  await expect.poll(() => sent.length).toBe(2);
  for (const body of sent) {
    expect(body).toMatchObject({materials_only:true, web_requested:false, memory:false, editions:{m:'v2'}});
    expect(body).not.toHaveProperty('selection');
  }
});

test('再次选同一版教材不会把独立问题变成强制追问', async ({page}) => {
  const {sent,composer,send} = await chat(page, {previous:true});
  await expect(page.getByText('上一条的回答。')).toBeVisible();
  await page.getByRole('button',{name:'本轮选项'}).click();
  await page.getByRole('checkbox',{name:/实践手册/}).check();
  await page.keyboard.press('Escape');
  await composer.fill('我想换个话题，怎么记住阅读顺序？');
  await send.click();
  await expect.poll(() => sent.length).toBe(1);
  expect(sent[0]).toMatchObject({session_id:'s', material_ids:['m'], editions:{m:'v2'}});
  expect(sent[0]).not.toHaveProperty('materials_only');
  expect(sent[0]).not.toHaveProperty('parent_run_id');
});

for (const follow of [false, true]) {
  test('活动页保留本轮依据范围 ' + (follow ? '明确追问' : '重新生成'), async ({page}) => {
    const {sent} = await chat(page);
    await page.goto('/#/projects/p/activities?run=prior');
    await expect(page.getByRole('button',{name:'重新生成一份'})).toBeVisible();
    if (follow) {
      const previous = page.getByRole('checkbox', {name:'本次附上原问题作为背景'});
      await expect(previous).not.toBeChecked();
      await expect(page.getByText(/请在追问中写明主题/)).toBeVisible();
      await previous.check();
      await expect(page.getByText('将附上「解释上一段」')).toBeVisible();
      await page.getByLabel('继续追问').fill('请讲得再简单一点');
      await page.getByRole('button',{name:'提交追问'}).click();
    } else {
      await page.getByRole('button',{name:'重新生成一份'}).click();
    }
    await expect.poll(() => sent.length).toBe(1);
    expect(sent[0]).toMatchObject({materials_only:true, web_requested:false, memory:false,
      editions:{m:'v2'}, tools:['materials']});
    if (follow) {
      expect(sent[0]).toMatchObject({parent_run_id:'prior', include_parent_question:true, prompt:'请讲得再简单一点'});
      expect(JSON.stringify(sent[0])).not.toContain('上一条的回答');
    } else {
      expect(sent[0]).not.toHaveProperty('include_parent_question');
    }
    await expect(page.getByRole('checkbox',{name:/(?:重新生成时|本次追问)允许/})).toHaveCount(0);
  });
}

const prepareQuestion = '填入原问题，按当前资料核对';

test('无引文回答提示当前范围，只有用户确认后才发送新的资料问题', async ({page},info) => {
  const {composer,send,sent} = await chat(page,{previous:true});
  const message = page.getByRole('article').filter({hasText:'上一条的回答。'});
  await expect(message.getByText('这条回答未附资料引文。')).toBeVisible();
  const prepare = message.getByRole('button',{name:prepareQuestion});
  await expect(prepare).toBeVisible();
  await page.screenshot({path:info.outputPath('recover-uncited.png')});
  await prepare.click();
  await expect(composer).toHaveValue('解释上一段');
  await expect(composer).toBeFocused();
  await expect(page.getByRole('link',{name:'联网'})).toHaveAccessibleDescription(/本轮.*不联网/);
  expect(sent).toEqual([]);
  await composer.fill('只复核定义，先别做其他事情。');
  await send.click();
  await expect.poll(() => sent.length).toBe(1);
  expect(sent[0]).toMatchObject({prompt:'只复核定义，先别做其他事情。',materials_only:true,
    memory:false,web_requested:false,material_ids:[],editions:{},
    selection:{mode:'selected', library_ids:['bio'], memory:false,web_requested:false}});
  expect(sent[0]).not.toHaveProperty('parent_run_id');
  expect(sent[0].request_id).not.toBe('previous');
});

test('无引文提醒不能覆盖正在编辑的内容，也不会重选上次的教材',async({page}) => {
  await page.setViewportSize({width:375,height:744});
  const {composer,sent} = await chat(page,{previous:true, library:false});
  const prepare = page.getByRole('button',{name:prepareQuestion});
  await expect(page.getByText('这条回答未附资料引文。')).toBeVisible();
  await expect(prepare).toHaveCount(0);
  await composer.fill('我还有别的问题。');
  await page.getByRole('button',{name:'本轮选项'}).click();
  await page.getByRole('checkbox',{name:/实践手册/}).check();
  await page.keyboard.press('Escape');
  await expect(prepare).toHaveCount(0);
  await expect(composer).toHaveValue('我还有别的问题。');
  await composer.clear();
  await expect(prepare).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await prepare.click();
  await expect(composer).toHaveValue('解释上一段');
  expect(sent).toHaveLength(0);
});

test('原问题没有资料范围时不提示按资料重问', async({page}) => {
  await chat(page,{previous:true,previousEditions:{}});
  await expect(page.getByText('上一条的回答。')).toBeVisible();
  await expect(page.getByText('这条回答未附资料引文。')).toHaveCount(0);
  await expect(page.getByRole('button',{name:prepareQuestion})).toHaveCount(0);
});

test('回答已不可见时不提示按资料重问', async({page}) => {
  await chat(page,{previous:true,unavailable:true});
  await expect(page.getByText('原答复暂不可展示。')).toBeVisible();
  await expect(page.getByText('这条回答未附资料引文。')).toHaveCount(0);
  await expect(page.getByRole('button',{name:prepareQuestion})).toHaveCount(0);
});


test('旧回答保留出处状态，只有最新回答提供输入入口',async({page}) => {
  await chat(page,{previous:true,older:true});
  await expect(page.getByText('第一条的回答。')).toBeVisible();
  await expect(page.getByText('这条回答未附资料引文。')).toHaveCount(2);
  await expect(page.getByRole('button',{name:prepareQuestion})).toHaveCount(1);
  await expect(page.locator('#chat-message-prior').getByRole('button',{name:prepareQuestion})).toBeVisible();
});

test('默认不附上原问题，追问仍限定资料', async ({page}) => {
  const {sent} = await chat(page);
  await page.goto('/#/projects/p/activities?run=prior');
  await page.getByLabel('继续追问').fill('用简单的话解释发酵');
  await page.getByRole('button',{name:'提交追问'}).click();
  await expect.poll(() => sent.length).toBe(1);
  expect(sent[0]).toMatchObject({parent_run_id:'prior',materials_only:true,memory:false,web_requested:false});
  expect(sent[0]).not.toHaveProperty('include_parent_question');
});
