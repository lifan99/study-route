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
    if (path.endsWith('/library-access')) return json({libraries: [{id:'a', name:'讲义'}, {id:'b', name:'笔记'}], default_library_ids:['a']});
    if (path.endsWith('/chats')) return json({sessions: ['old','new'].map(id => ({session_id:id, title:id})), before:null});
    if (path.includes('/chats/')) return json({messages:[], before:null, modern:true, can_send:false, send_blocker:'项目未获准使用模型。'});
    if (path.includes('/chat-library-selection/')) {
      const id = path.split('/').at(-1)!;
      if (route.request().method() === 'PUT') choices.set(id, route.request().postDataJSON());
      if (id === 'old' && delayOld) await new Promise<void>(resolve => releases.push(resolve));
      return route.fulfill({headers:{etag:'"0"'}, json:choices.get(id) || {mode:'inherit', library_ids:[]}});
    }
    return route.fulfill({status:404});
  });
  await page.goto('/#/projects/p/chat?session=old');
  const library = page.getByRole('button', {name:'会话资料库'});
  await library.click();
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
  await library.click();
  await expect(page.getByLabel('笔记', {exact:true})).toBeChecked();
  await mode.selectOption('none');
  await page.getByRole('button', {name:'保存会话选库'}).click();
  await expect.poll(() => choices.get('old')).toEqual({mode:'none', library_ids:[]});
  await page.reload();
  await library.click();
  await expect(mode).toHaveValue('none');
  delayOld = true;
  await page.reload();
  await expect.poll(() => releases.length).toBe(1);
  const recent = page.getByRole('navigation', {name:'最近对话'});
  await recent.getByRole('link', {name:'new', exact:true}).click();
  await expect(page).toHaveURL(/session=new/);
  releases[0]();
  await expect(recent.getByRole('link', {name:'new', exact:true})).toHaveAttribute('aria-current','page');
  await library.click();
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

test('上传保留相对路径，删除前确认影响，展示环境关闭本机入口', async ({page}) => {
  const uploads: string[] = [];
  let deletes = 0;
  await page.route('/api/**', route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    const json = (data: unknown) => route.fulfill({json:data});
    if(path === '/api/projects') return json([{id:'p',title:'自习',goal:'学习'}]);
    if(path === '/api/status') return json({local_folders_enabled:false});
    if(path.endsWith('/library-access')) return json({home:true,library_ids:['a'],default_library_ids:[],libraries:[{id:'a',name:'教材'}]});
    if(path === '/api/source-libraries') return json([{id:'a',name:'教材',file_count:1}]);
    if(path.endsWith('/impact')) return json({file_count:1,workspaces:[{title:'自习'},{title:'复习'}],revision:'r'});
    if(path.endsWith('/files') && req.method()==='POST'){
      uploads.push(req.postDataBuffer()?.toString() ?? '');
      return json([{path:'a.txt',status:'created'}]);
    }
    if(path.endsWith('/files')) return json([{id:'m',name:'a.txt',relative_directory:'单元',version:'v',pages:1,format:'txt',full_text_available:1}]);
    if(req.method()==='DELETE') {
      expect(req.postDataJSON()).toEqual({confirmed:'r'});
      deletes++;
      return json({status:'deleted'});
    }
    return json([]);
  });
  await page.goto('/#/projects/p/libraries');
  await page.getByRole('link',{name:'工作区选库',exact:true}).click();
  await expect(page).toHaveURL(/libraries\?.*tab=allow/);
  await expect(page.getByLabel('教材 可用')).toBeChecked();
  await expect(page.getByLabel('教材 可用')).toBeDisabled();
  await page.getByRole('link',{name:'个人资料库',exact:true}).click();
  await expect(page.getByRole('heading',{name:'资料库',exact:true})).toBeVisible();
  expect(deletes).toBe(0);
  await expect(page.getByText('关联本机文件夹')).toHaveCount(0);
  await expect(page.getByText('单元/a.txt',{exact:true})).toBeVisible();
  await page.getByLabel('上传文件',{exact:true}).setInputFiles({name:'a.txt',mimeType:'text/plain',buffer:Buffer.from('spec')});
  await expect.poll(()=>uploads.length).toBe(1);
  expect(uploads[0]).toContain('name="paths"');
  await page.getByRole('button',{name:'删除文件'}).click();
  const confirm=page.getByRole('alertdialog');
  await expect(confirm).toContainText('复习');
  await expect(confirm).toContainText('单元/a.txt');
  expect(deletes).toBe(0);
  await confirm.getByRole('button',{name:'取消'}).click();
  expect(deletes).toBe(0);
  await page.getByRole('button',{name:'删除文件'}).click();
  await confirm.getByRole('button',{name:'确认永久删除'}).click();
  await expect.poll(()=>deletes).toBe(1);
});


test('T07 只读资料库只展示范围，不请求目录也不写库', async ({page}) => {
  const paths: string[] = [];
  let writes = 0;
  await page.route('/api/**', route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    paths.push(path);
    if (req.method() !== 'GET' && req.method() !== 'HEAD') writes++;
    const json = (value: unknown) => route.fulfill({json:value});
    if (path === '/api/status') return json({shared_demo:true, model_configured:false, chat_model_configured:false});
    if (path === '/api/projects') return json([{id:'p', title:'只读样例', goal:'阅读'}]);
    if (path === '/api/source-libraries') return json([{id:'a', name:'只读资料库', file_count:2}]);
    if (path.endsWith('/library-access')) return json({home:false, library_ids:['a'], default_library_ids:['a'],
      libraries:[{id:'a', name:'只读资料库'}]});
    return route.fulfill({status:404});
  });
  await page.goto('/#/projects/p/libraries');
  await expect(page.getByRole('heading', {name:'资料库', exact:true})).toBeVisible();
  await expect(page.getByText(/共享样例.*只读/).first()).toBeVisible();
  await expect(page.getByLabel('新建个人资料库')).toHaveCount(0);
  await expect(page.getByText('只读资料库', {exact:true})).toBeVisible();
  await expect(page.getByText('2 份资料', {exact:true})).toBeVisible();
  await page.getByRole('link', {name:'工作区选库', exact:true}).click();
  await expect(page).toHaveURL(/tab=allow/);
  await expect(page.getByLabel('只读资料库 可用')).toBeDisabled();
  await expect(page.getByRole('button', {name:'保存工作区选库', exact:true})).toHaveCount(0);
  await page.getByRole('link', {name:'个人资料库', exact:true}).click();
  expect(paths.filter(path => /\/(files|impact|folders)(\/|$)/.test(path))).toEqual([]);
  expect(writes).toBe(0);
});

test('首次进入默认工作区，取消最后一个库后记为不用', async ({page}) => {
  let mode = 'selected';
  await page.route('/api/**', route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    const json = (data: unknown) => route.fulfill({json:data});
    if (path === '/api/workspace-default') return json({project_id:'home'});
    if (path === '/api/projects') return json([{id:'other',title:'别的工作区',goal:'学习'},{id:'home',title:'默认工作区',goal:'自习'}]);
    if (path === '/api/status') return json({model_configured:false});
    if (path.endsWith('/library-access')) return json({home:false,library_ids:[],libraries:[{id:'a',name:'高数'}],default_library_ids:['a']});
    if (path.endsWith('/chats')) return json({sessions:[{session_id:'s',title:'自习'}],before:null});
    if (path.includes('/chats/')) return json({messages:[],before:null,modern:true,can_send:true});
    if (path.includes('/chat-library-selection/')) {
      if (req.method()==='PUT') mode = req.postDataJSON().mode;
      return route.fulfill({headers:{etag:'"0"'}, json:{mode,library_ids:mode==='selected'?['a']:[]}});
    }
    return json([]);
  });
  await page.goto('/');
  await expect(page).toHaveURL(/\/projects\/home\/chat/);
  await page.getByRole('button', {name:'会话资料库'}).click();
  await page.getByLabel('高数',{exact:true}).click();
  await page.getByRole('button',{name:'保存会话选库'}).click();
  await expect.poll(()=>mode).toBe('none');
  await page.reload();
  await page.getByRole('button', {name:'会话资料库'}).click();
  await expect(page.getByLabel('选库方式')).toHaveValue('none');
});

test('明确开关独立视觉服务，展示接收方和可能费用', async ({page}) => {
  let enabled = false;
  await page.route('/api/**', route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    const json = (data: unknown) => route.fulfill({json:data});
    if (path === '/api/status') return json({model_configured:false});
    if (path === '/api/settings/vision') {
      if (req.method()==='PUT') {
        expect(req.postDataJSON().revision).toBe('visual-revision');
        enabled=req.postDataJSON().enabled;
      }
      return json({configured:true, main_can_see:false, enabled, revision:'visual-revision', recipient:'localhost / test-eye'});
    }
    if (path === '/api/projects') return json([]);
    return route.fulfill({status:404});
  });
  await page.goto('/#/settings');
  await page.getByRole('link', {name:'联网与看图', exact:true}).click();
  await expect(page.getByText(/localhost .*test-eye.*额外费用/)).toBeVisible();
  const control=page.getByLabel('允许使用独立视觉模型');
  await control.click();
  await expect(control).toBeChecked();
  await page.reload();
  await expect(control).toBeChecked();
  await control.click();
  await expect.poll(()=>enabled).toBe(false);
});


test('T02 空列表只自动新建一次且访问工作区不建会话', async ({page}) => {
  let chatPosts = 0;
  let sessions: {session_id:string; legacy_id:string|null; title:string}[] = [];
  await page.route('/api/**', async route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    const json = (value:unknown) => route.fulfill({json:value});
    if (path === '/api/status') return json({model_configured:false});
    if (path === '/api/projects') return json([{id:'home',title:'默认工作区',goal:'自习'}]);
    if (path === '/api/source-libraries') return json([]);
    if (path.endsWith('/library-access')) return json({home:false,library_ids:[],libraries:[],default_library_ids:[]});
    if (path.endsWith('/capabilities')) return json([{name:'chat',enabled:true,tools:['materials']}]);
    if (path.endsWith('/materials')) return json([]);
    if (path.endsWith('/chats')) {
      if (req.method() === 'POST') {
        chatPosts++;
        sessions = [{session_id:'s1',legacy_id:null,title:'新对话'}];
        return json({session_id:'s1'});
      }
      return json({sessions,before:null});
    }
    if (path.endsWith('/chats/s1')) return json({messages:[],before:null,modern:true,can_send:true});
    if (path.includes('/chat-library-selection/')) return json({mode:'none',library_ids:[]});
    if (path.endsWith('/chat-recipient')) return route.fulfill({status:404});
    if (path.endsWith('/tasks')) return json({tasks:[]});
    return route.fulfill({status:404});
  });
  await page.goto('/#/projects/home/libraries');
  await expect(page.getByRole('heading', {name:'资料库', exact:true})).toBeVisible();
  await expect(page.getByLabel('新建个人资料库')).toBeVisible();
  expect(chatPosts).toBe(0);
  await page.goto('/#/projects/home/chat');
  await expect(page).toHaveURL(/\/projects\/home\/chat\?session=s1/);
  await expect(page.getByRole('heading',{name:'今天想学点什么？'})).toBeVisible();
  expect(chatPosts).toBe(1);
  await page.reload();
  await expect(page.getByRole('heading',{name:'今天想学点什么？'})).toBeVisible();
  expect(chatPosts).toBe(1);
  await page.goto('/#/projects/home/libraries');
  await expect(page.getByRole('heading', {name:'资料库', exact:true})).toBeVisible();
  expect(chatPosts).toBe(1);
});

test('T02 同名会话跨区隔离，返回后仍读自己的草稿', async ({page}) => {
  const projects = [{id:'p',title:'甲区',goal:'复习'},{id:'q',title:'乙区',goal:'复习'}];
  const session = 'team/old';
  let releaseA!:()=>void;
  const gateA = new Promise<void>(resolve => { releaseA = resolve; });
  let startedA = false;
  await page.addInitScript(() => {
    sessionStorage.setItem('studyroute.chat.composer.' + JSON.stringify(['p','team/old']),
      JSON.stringify({current:{prompt:'甲区草稿'},saved:[]}));
  });
  await page.route('/api/**', async route => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    const json = (value:unknown) => route.fulfill({json:value});
    if (path === '/api/status') return json({model_configured:true,chat_model_configured:true});
    if (path === '/api/projects') return json(projects);
    if (path === '/api/source-libraries') return json([]);
    const match = /^\/api\/projects\/(p|q)(?:\/(.*))?$/.exec(path);
    if (!match) return route.fulfill({status:404});
    const pid = match[1];
    const rest = match[2] || '';
    if (rest === 'chats') return json({sessions:[{session_id:session,legacy_id:null,
      title:pid === 'p' ? '甲区同名' : '乙区同名'}],before:null});
    if (rest === 'chat-history') {
      if (url.searchParams.get('session_id') !== session) return route.fulfill({status:404});
      if (pid === 'p') { startedA = true; await gateA; }
      const message = {
        id:pid + '-message', request_id:'request-' + pid, state:'completed', prompt:'问题' + pid,
        engine:2, text:pid === 'p' ? '甲区消息' : '乙区消息', sources:[], web_sources:[], editions:{},
        clarifications:[], notice:'', can_link:false,
      };
      return route.fulfill({json:{messages:[message],before:null,modern:true,can_send:true}}).catch(() => undefined);
    }
    if (rest === 'chat-tasks' || rest.endsWith('/tasks')) return json({tasks:[]});
    if (rest === 'capabilities') return json([{name:'chat',enabled:true,tools:['materials']}]);
    if (rest === 'materials') return json([]);
    if (rest === 'library-access') return json({home:false,library_ids:[],libraries:[],default_library_ids:[]});
    if (rest.startsWith('chat-library-selection/')) return json({mode:'none',library_ids:[]});
    return route.fulfill({status:404});
  });
  await page.goto('/#/projects/p/chat?session=team%2Fold');
  await expect(page.getByText('甲区同名')).toBeVisible();
  await expect.poll(() => startedA).toBe(true);
  await page.getByRole('button',{name:'甲区', exact:true}).click();
  await page.getByRole('menuitem',{name:'乙区', exact:true}).click();
  await page.waitForURL(/\/projects\/q\/chat/);
  await expect(page.getByText('乙区同名')).toBeVisible();
  await expect(page.getByText('乙区消息')).toBeVisible();
  await expect(page.getByText('甲区同名')).toHaveCount(0);
  await expect(page.getByText('甲区消息')).toHaveCount(0);
  await expect(page.getByRole('textbox',{name:'消息',exact:true})).toHaveValue('');
  releaseA();
  await expect(page.getByText('乙区消息')).toBeVisible();
  await expect(page.getByRole('textbox',{name:'消息',exact:true})).toHaveValue('');
  await page.getByRole('button',{name:'乙区', exact:true}).click();
  await page.getByRole('menuitem',{name:'甲区', exact:true}).click();
  await page.waitForURL(/\/projects\/p\/chat/);
  await expect(page.getByText('甲区消息')).toBeVisible();
  await expect(page.getByRole('textbox',{name:'消息',exact:true})).toHaveValue('甲区草稿');
});


test('T02 新对话双击只提交一次，失败保留当前会话和草稿', async ({page}) => {
  let createPosts = 0;
  let release!:()=>void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  await page.route('/api/**', async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    const json = (value:unknown) => route.fulfill({json:value});
    if (path === '/api/status') return json({model_configured:true,chat_model_configured:true});
    if (path === '/api/projects') return json([{id:'p',title:'甲区',goal:'复习'}]);
    if (path === '/api/source-libraries') return json([]);
    if (path.endsWith('/chats') && request.method() === 'POST') {
      createPosts++;
      await gate;
      return route.fulfill({status:500, json:{detail:'创建失败'}});
    }
    if (path.endsWith('/chats')) return json({sessions:[{session_id:'s',legacy_id:null,title:'原标题'}],before:null});
    if (path.endsWith('/chats/s')) return json({messages:[{
      id:'old',request_id:'req-old',state:'completed',prompt:'旧问题',engine:2,text:'原有消息',
      sources:[],web_sources:[],editions:{},clarifications:[],notice:'',can_link:false,
    }],before:null,modern:true,can_send:true});
    if (path.endsWith('/capabilities')) return json([{name:'chat',enabled:true,tools:['materials']}]);
    if (path.endsWith('/materials')) return json([]);
    if (path.endsWith('/library-access')) return json({home:false,library_ids:[],libraries:[],default_library_ids:[]});
    if (path.includes('/chat-library-selection/')) return json({mode:'none',library_ids:[]});
    if (path.endsWith('/tasks')) return json({tasks:[]});
    if (path.endsWith('/chat-recipient')) return route.fulfill({status:404});
    return route.fulfill({status:404});
  });
  await page.goto('/#/projects/p/chat?session=s');
  await expect(page.getByText('原有消息')).toBeVisible();
  const input = page.getByLabel('消息',{exact:true});
  await input.fill('编辑中的草稿');
  const newChat = page.getByRole('button',{name:'新对话',exact:true});
  await newChat.evaluate(button => {
    (button as HTMLButtonElement).click();
    (button as HTMLButtonElement).click();
  });
  await expect.poll(() => createPosts).toBe(1);
  await expect(newChat).toBeDisabled();
  release();
  await expect(page.getByText('创建失败')).toBeVisible();
  await expect(newChat).toBeEnabled();
  await expect(page).toHaveURL(/#\/projects\/p\/chat\?session=s$/);
  await expect(input).toHaveValue('编辑中的草稿');
  expect(createPosts).toBe(1);
});

for (const existing of [false, true]) {
  test(`已打开资料库时，晚到的会话列表不能${existing ? '恢复旧对话' : '创建新对话'}`, async ({page}) => {
    let release!: () => void;
    const ready = new Promise<void>(resolve => { release = resolve; });
    let creates = 0;
    await page.route('/api/**', async route => {
      const path = new URL(route.request().url()).pathname;
      const json = (value:unknown) => route.fulfill({json:value});
      if (path === '/api/status') return json({model_configured:false});
      if (path === '/api/projects') return json([{id:'p', title:'测试课', goal:'学习'}]);
      if (path.endsWith('/chats')) {
        if (route.request().method() === 'POST') {
          creates++;
          return json({session_id:'auto'});
        }
        await ready;
        return json({sessions:existing ? [{session_id:'old', title:'旧对话'}] : [], before:null});
      }
      if (path.endsWith('/library-access')) return json({libraries:[], default_library_ids:[], library_ids:[]});
      if (path === '/api/source-libraries') return json([]);
      return route.fulfill({status:404});
    });
    await page.goto('/#/projects/p/chat');
    const reading = page.getByText('正在读取最近对话…');
    await expect(reading).toBeVisible();
    const link = page.getByRole('navigation', {name:'学习导航'}).getByRole('link', {name:'资料库'});
    // Deliver the list in the gap between the URL changing and hashchange.
    await link.evaluate(a => history.pushState(null, '', (a as HTMLAnchorElement).href));
    release();
    await expect(reading).toHaveCount(0);
    await page.evaluate(() => window.dispatchEvent(new HashChangeEvent('hashchange')));
    expect(creates).toBe(0);
    expect(new URL(page.url()).hash).toBe('#/projects/p/libraries');
    const name = page.getByLabel('新建个人资料库');
    await name.fill('共享教材');
    await expect(page.getByRole('button', {name:'创建资料库'})).toBeEnabled();
  });
}

test('工作区旧选择冲突后先回读，缺版本或连接中断不能重交', async ({page}) => {
  const books = [{id:'a',name:'讲义'}, {id:'b',name:'实验'}];
  let version = '';
  let visible = books;
  const writes: {tag: string; ids: string[]}[] = [];
  await page.route('/api/**', route => {
    const req = route.request(), path = new URL(req.url()).pathname;
    const json = (value: unknown) => route.fulfill({json:value});
    if (path === '/api/status') return json({model_configured:false});
    if (path === '/api/projects') return json([{id:'p',title:'课程',goal:'学习'}]);
    if (path === '/api/source-libraries') return json(visible);
    if (!path.endsWith('/library-access')) return route.fulfill({status:404});
    if (req.method() === 'PUT') {
      writes.push({tag:req.headers()['if-match'], ids:req.postDataJSON().library_ids});
      if (writes.length === 1) return route.fulfill({status:412,json:{detail:'选择已改变'}});
      return route.abort();
    }
    const old = writes.length === 0;
    return route.fulfill({headers:version ? {etag:version} : {}, json:{
      home:false, libraries:old ? [books[0]] : [],
      library_ids:old ? ['a'] : [], default_library_ids:old ? ['a'] : [],
    }});
  });
  await page.goto('/#/projects/p/libraries?tab=allow');
  const save = page.getByRole('button',{name:'保存工作区选库'});
  const reload = page.getByRole('alert').getByRole('button');
  await expect(page.getByLabel('讲义 默认')).toBeChecked();
  await expect(save).toBeDisabled();
  version = '"first"';
  visible = [books[1]];
  await reload.click();
  await expect(page.getByLabel('讲义 可用')).toHaveCount(0);
  await expect(save).toBeDisabled();
  visible = books;
  await reload.click();
  await page.getByLabel('实验 可用').check();
  await save.click();
  await expect(page.getByRole('alert')).toContainText('未保存');
  expect(writes).toEqual([{tag:'"first"',ids:['a','b']}]);
  version = '"next"';
  await reload.click();
  await expect(page.getByLabel('讲义 可用')).not.toBeChecked();
  await expect(page.getByLabel('实验 可用')).not.toBeChecked();
  await page.getByLabel('实验 可用').check();
  await save.click();
  await expect(reload).toBeVisible();
  await reload.click();
  await expect(save).toBeEnabled();
  await expect(page.getByText('已保存工作区选库')).toHaveCount(0);
  expect(writes).toEqual([{tag:'"first"',ids:['a','b']},{tag:'"next"',ids:['b']}]);
});
