import { expect, test, type Page } from '@playwright/test';

async function mockWorkspace(page: Page, options: { demo?: boolean; notes?: boolean; materials?: boolean; session?: boolean }) {
  const writes: string[] = [];
  const {demo = false, notes = false, materials = false, session = false} = options;
  const project = {id:'demo', title:'数据库学习', goal:'分析连接管理'};
  await page.route('/api/**', route => {
    const req = route.request(), path = new URL(req.url()).pathname;
    const json = (value: unknown) => route.fulfill({json:value});
    if (req.method() !== 'GET') {
      writes.push(path);
      return route.fulfill({status:403, json:{detail:'写入被禁止'}});
    }
    if (path === '/api/status') return json({model_configured:true,chat_model_configured:true,shared_demo:demo});
    if (path === '/api/projects') return json([project]);
    if (path === '/api/projects/demo') return json({project,objective:{id:'g',goal:project.goal},turns:[],prompt:project.goal});
    if (path.endsWith('/chats')) return json({sessions:session?[{session_id:'s',title:'连接管理'}]:[],before:null});
    if (path.endsWith('/chats/s')) return json({messages:[{id:'one',request_id:'req-one',editions:{},engine:2,can_link:true,state:'completed',prompt:'为什么要用连接池？',text:'连接池让多个请求复用连接。',sources:[],web_sources:[],clarifications:[],notice:''}],before:null,modern:true,can_send:true});
    if (path.endsWith('/materials')) return json(materials?[{id:'m',version:'v1',name:'课堂讲义.pdf'}]:[]);
    if (path.endsWith('/notes')) return json(notes?[{id:'n',title:'连接管理',revision:1,blocks:[{text:'连接池'}]}]:[]);
    if (path.endsWith('/capabilities')) return json([{name:'chat',enabled:true,tools:['materials'],native_tools:true}]);
    if (path === '/api/source-libraries') return json([]);
    if (path.endsWith('/chat-recipient')) return json({enabled:true,recipient:'本地样例',revision:'r1',cost_limit_available:false});
    if (path.endsWith('/library-access')) return json({libraries:[], default_library_ids:[]});
    if (path.includes('/chat-library-selection/')) return json({mode:'none',library_ids:[]});
    if (path.endsWith('/tasks')) return json({items:[],tasks:[]});
    if (path.endsWith('/reading')) return route.fulfill({body:'null',contentType:'application/json'});
    if (/\/(capabilities|annotations|extensions|activities)$/.test(path)) return json([]);
    return route.fulfill({status:404,json:{detail:'测试未配置'}});
  });
  return writes;
}

test('共享样例没有历史时，入口只对应已有资料或笔记，不创建会话', async ({page}, info) => {
  await page.setViewportSize({width:390,height:844});
  const writes = await mockWorkspace(page,{demo:true, notes:true});
  await page.goto('/#/projects/demo/chat');
  const note = page.getByRole('link',{name:'查看示例笔记',exact:true});
  await expect(note).toHaveAttribute('href', '#/projects/demo/library?tab=notebook');
  await expect(page.getByRole('link',{name:'阅读示例资料',exact:true})).toHaveCount(0);
  await page.screenshot({path:info.outputPath('mobile-shared-empty.png')});
  await note.click();
  await expect(page).toHaveURL(/library\?tab=notebook$/);
  await expect(page.getByRole('link',{name:'笔记本',exact:true})).toHaveAttribute('aria-current','page');
  expect(writes).toEqual([]);
});

test('桌面只读样例可以从空聊天进入已有讲义', async ({page}, info) => {
  await page.setViewportSize({width:1280,height:800});
  const writes = await mockWorkspace(page,{demo:true, materials:true});
  await page.goto('/#/projects/demo/chat');
  const source = page.getByRole('link',{name:'阅读示例资料',exact:true});
  await expect(source).toHaveAttribute('href', '#/projects/demo/library');
  await expect(page.getByRole('link',{name:'查看示例笔记',exact:true})).toHaveCount(0);
  await page.screenshot({path:info.outputPath('desktop-shared-empty.png')});
  await source.click();
  await expect(page).toHaveURL(/\/library$/);
  await expect(page.locator('select option').filter({hasText:'课堂讲义.pdf'}).first()).toBeAttached();
  expect(writes).toEqual([]);
});

for (const width of [390,320]) {
  test('窄屏正文与主要操作可读可点，不横向滚动 · '+width, async ({page},info) => {
    await page.setViewportSize({width,height:844});
    await mockWorkspace(page,{session:true});
    await page.goto('/#/projects/demo/chat?session=s');
    const answer=page.getByText('连接池让多个请求复用连接。',{exact:true});
    await expect(answer).toBeVisible();
    await expect(answer).toHaveCSS('font-size','16px');
    for (const target of [page.getByRole('button',{name:'打开导航'}), page.locator('.chat-send')]) {
      const box=await target.boundingBox();
      expect(box?.height).toBeGreaterThanOrEqual(44);
      expect(box?.width).toBeGreaterThanOrEqual(44);
    }
    expect(await page.evaluate(()=>document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    for (const tool of await page.locator('.chat-composer-tools .chat-tool').all()) {
      const box = await tool.boundingBox();
      expect(box?.height).toBeGreaterThanOrEqual(44);
      expect(box!.x).toBeGreaterThanOrEqual(0);
      expect(box!.x+box!.width).toBeLessThanOrEqual(width);
    }
    const send=await page.locator('.chat-send').boundingBox();
    expect(send!.x+send!.width).toBeLessThanOrEqual(width);
    await page.screenshot({path:info.outputPath('mobile-chat-'+width+'.png')});
  });
}

test('放大后仍可展开和关闭导航、访问聊天工具，无需横向滚动', async ({page}) => {
  await mockWorkspace(page,{session:true});
  // A 1280×800 desktop at 200% page zoom has a 640×400 CSS layout viewport.
  await page.setViewportSize({width:640,height:400});
  await page.goto('/#/projects/demo/chat?session=s');
  const toggle = page.getByRole('button',{name:'打开导航'});
  await toggle.click();
  const navigation = page.getByRole('dialog',{name:'工作区导航'});
  await expect(navigation.getByRole('link',{name:'阅读与笔记'})).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(toggle).toBeFocused();
  await expect(page.locator('.chat-send')).toBeInViewport();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth)).toBeLessThanOrEqual(640);
});

test('没有资料或笔记时不虚构示例入口', async ({page}) => {
  await mockWorkspace(page,{demo:true});
  const notes = page.waitForResponse(res=>new URL(res.url()).pathname.endsWith('/notes'));
  const materials = page.waitForResponse(res=>new URL(res.url()).pathname.endsWith('/materials'));
  await page.goto('/#/projects/demo/chat');
  await Promise.all([notes,materials]);
  await expect(page.getByRole('heading',{name:'浏览学习样例'})).toBeVisible();
  await expect(page.getByRole('navigation',{name:'浏览示例内容'})).toHaveCount(0);
});
