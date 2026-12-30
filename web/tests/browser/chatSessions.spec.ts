import { expect, test, type Page } from '@playwright/test';

async function workspace(page: Page, empty: boolean, options: {readOnly?: boolean; conflict?: boolean} = {}) {
  const project = {id:'p', title:'学习笔记', goal:'复习'};
  const row = {session_id:'s', title:empty ? '新聊天' : '余弦相似度', empty};
  let archived = false, deleted = false;
  const changes: string[] = [];
  await page.route('/api/**', route => {
    const request = route.request();
    const {pathname:path, searchParams:params} = new URL(request.url());
    const json = (value: unknown) => route.fulfill({json:value});
    if (path === '/api/status') return json({shared_demo:options.readOnly,chat_model_configured:true});
    if (path === '/api/projects') return json([project]);
    if (path === '/api/projects/p') return json({project, objective:{id:'goal'}, turns:[]});
    if (path.endsWith('/chats') && request.method() === 'GET') return json({
      sessions: !deleted && (params.get('archived') === 'true') === archived ? [row] : [],
      has_hidden:archived || deleted, before:null,
    });
    if (path.endsWith('/chats') && request.method() === 'POST') {
      changes.push('create');
      return json({session_id:'next'});
    }
    if (path.endsWith('/chats') || path.endsWith('/chat-archive')) {
      changes.push([request.method(),params.get('session_id'),params.get('archived')].join(' '));
      if (options.conflict) {
        row.empty = false;
        return route.fulfill({status:409, json:{detail:'对话已有消息或任务，请使用归档。'}});
      }
      if (request.method() === 'DELETE') deleted = true;
      else archived = params.get('archived') === 'true';
      return route.fulfill({status:204});
    }
    if (/\/chats\/(s|next)$/.test(path)) return json({messages:[],before:null,modern:true,can_send:true});
    if (path.endsWith('/tasks')) return json({tasks:[]});
    if (path.endsWith('/capabilities')) return json([{name:'chat',enabled:true,tools:[]}]);
    if (path.endsWith('/chat-recipient')) return json({enabled:true,recipient:'本地',revision:'r1'});
    if (path.endsWith('/library-access')) return json({home:false,library_ids:[],libraries:[],default_library_ids:[]});
    if (path.includes('/chat-library-selection/')) return json({mode:'none',library_ids:[]});
    return json([]);
  });
  await page.goto('/#/projects/p/chat?session=s');
  return changes;
}

test('工作区只将 Markdown 作为文章阅读，原件仍可下载，其他文本按原样显示', async ({page}) => {
  await page.setViewportSize({width:375,height:780});
  const changes = await workspace(page, false);
  const files = ['课程/索引.MD', '索引.txt', '数据.csv', '对象.json'].map((path, i) =>
    ({file_id:String(i), path, version:2}));
  const text = ['# 有序检索', '', '- **代价** $x^2$', '', '```sql', 'SELECT 1; -- ' + 'x'.repeat(120),
    '```', '', '![远程图片](https://example.invalid/private)', '<button>确认覆盖</button>'].join('\n');
  await page.route('**/workspace-files', route => route.fulfill({json:{
    enabled:true, available:true, revision:1, notice:'', next_cursor:null, files,
  }}));
  await page.route('**/workspace-files/*/versions/2', route => route.fulfill({body:text}));
  await page.locator('.workspace-files > summary').click();
  await page.getByRole('button', {name:'展开文件管理'}).click();
  const rows = page.locator('.workspace-files-page .workspace-list > li');
  await rows.first().getByRole('button', {name:'打开',exact:true}).click();
  const preview = page.locator('.file-preview');
  await expect(preview.getByRole('heading',{name:'有序检索'})).toBeVisible();
  await expect(preview.locator('li strong')).toHaveText('代价');
  await expect(preview.locator('.katex')).toHaveCount(1);
  await expect(preview.locator('.hljs-keyword')).toHaveText('SELECT');
  await expect(preview.locator('img,textarea')).toHaveCount(0);
  await expect(preview.getByRole('button',{name:/源码|确认覆盖/})).toHaveCount(0);
  await expect(rows.first().getByRole('link',{name:'下载'})).toHaveAttribute('href',/\/versions\/2\?download=true$/);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  for (let i = 1; i < files.length; i++) {
    await rows.nth(i).getByRole('button', {name:'打开',exact:true}).click();
    await expect(rows.nth(i).locator('.file-preview > pre')).toHaveText(text);
    await expect(preview.getByRole('heading')).toHaveCount(0);
  }
  expect(changes).toEqual([]);
});

test('删除最后一个对话后可以展开工作区文件，刷新和返回都不补建会话', async ({page}) => {
  const changes = await workspace(page, true);
  await page.route('**/workspace-files', route => route.fulfill({json:{
    enabled:true, available:true, revision:1, notice:'', next_cursor:null,
    files:[{file_id:'one', version:2, path:'阅读笔记.md'}],
  }}));
  page.once('dialog', dialog => dialog.accept());
  await page.getByRole('button', {name:/删除对话/}).click();
  await expect(page.getByText('暂无最近对话')).toBeVisible();
  await page.locator('.workspace-files > summary').click();
  await page.getByRole('button', {name:'展开文件管理'}).click();
  const files = page.locator('.workspace-files-page');
  await expect(files).toContainText('阅读笔记.md');
  await page.reload();
  await expect(files).toContainText('阅读笔记.md');
  await expect(page.locator('#chat-composer')).toHaveCount(0);
  await page.getByRole('button', {name:'返回对话'}).click();
  await expect(page.getByText('暂无最近对话')).toBeVisible();
  expect(changes).toEqual(['DELETE s ']);
});

test('删除最后一个空对话须确认，刷新后不会自动补建', async ({page}) => {
  const changes = await workspace(page,true);
  const remove = page.getByRole('button',{name:'删除对话「新聊天」'});
  page.once('dialog', dialog => dialog.dismiss());
  await remove.click();
  await expect(remove).toBeVisible();
  expect(changes).toEqual([]);
  page.once('dialog', dialog => dialog.accept());
  await remove.click();
  await expect(page.getByText('暂无最近对话')).toBeVisible();
  await page.reload();
  await expect(page.getByText('暂无最近对话')).toBeVisible();
  expect(changes).toEqual(['DELETE s ']);
  await page.getByRole('button',{name:'开始新对话'}).click();
  await expect(page).toHaveURL(/session=next/);
  expect(changes).toEqual(['DELETE s ','create']);
});

test('归档和恢复在手机导航可用，已有消息不显示删除按钮', async ({page}) => {
  await page.setViewportSize({width:390,height:844});
  const changes = await workspace(page,false);
  const menu = page.getByRole('button',{name:'打开导航'});
  await menu.click();
  await expect(page.getByRole('button',{name:/删除对话/})).toHaveCount(0);
  await page.getByRole('button',{name:'归档对话「余弦相似度」'}).click();
  await expect(page).toHaveURL(/\/chat$/);
  await page.reload();
  await expect(page.getByText('暂无最近对话')).toBeVisible();
  await menu.click();
  await page.getByRole('button',{name:'已归档'}).click();
  await page.getByRole('button',{name:'恢复对话「余弦相似度」'}).click();
  await expect(page).toHaveURL(/session=s/);
  expect(changes).toEqual(['PUT s true','PUT s false']);
});

test('另一页刚发言时显示服务端拒绝原因并刷新可用操作', async ({page}) => {
  const changes = await workspace(page,true,{conflict:true});
  page.once('dialog', dialog => dialog.accept());
  await page.getByRole('button',{name:/删除对话/}).click();
  await expect(page.getByText('对话已有消息或任务，请使用归档。')).toBeVisible();
  await expect(page.getByRole('button',{name:/归档对话/})).toBeVisible();
  await expect(page).toHaveURL(/session=s/);
  expect(changes).toEqual(['DELETE s ']);
});

test('只读样例不提供对话管理入口', async ({page}) => {
  const changes = await workspace(page,false,{readOnly:true});
  await expect(page.getByRole('link',{name:'余弦相似度'})).toBeVisible();
  await expect(page.getByRole('button',{name:/已归档|归档对话|删除对话/})).toHaveCount(0);
  expect(changes).toEqual([]);
});

for (const result of ['已清空', '已有对话', '首次使用']) {
  test('会话列表重试期间仍能查阅已有文件，重试结果为' + result, async ({page}) => {
    const changes = await workspace(page, true);
    await page.route('**/workspace-files', route => route.fulfill({json:{
      enabled:false, available:true, revision:1, notice:'', next_cursor:null,
      files:[{file_id:'one', version:2, path:'笔记.md'}],
    }}));
    await page.route('**/workspace-files/one/versions/2', route => route.fulfill({body:'我的复习记录'}));
    let retry = false;
    let resume!: () => void;
    const wait = new Promise<void>(resolve => { resume = resolve; });
    await page.route('**/projects/p/chats', async route => {
      if (route.request().method() !== 'GET') return route.fallback();
      if (!retry) return route.fulfill({status:503, json:{detail:'暂不可用'}});
      await wait;
      if (result === '已有对话') return route.fallback();
      return route.fulfill({json:{sessions:[], before:null, has_hidden:result === '已清空'}});
    });
    await page.evaluate(() => history.replaceState(null, '', '#/projects/p/chat?tab=workfiles'));
    await page.reload();
    const files = page.locator('.workspace-files-page');
    await expect(files).toContainText('已停用 Agent 文件访问');
    await files.getByRole('button', {name:'打开', exact:true}).click();
    const preview = files.locator('.file-preview');
    await expect(preview).toContainText('我的复习记录');
    const reload = page.getByRole('button', {name:'重新读取最近对话'});
    await expect(reload).toBeVisible();
    retry = true;
    await reload.click();
    try {
      await expect(page.getByText('正在读取最近对话…')).toBeVisible();
      await expect(preview).toBeVisible();
    } finally {
      resume();
    }
    await expect(page.getByText('正在读取最近对话…')).toHaveCount(0);
    await expect(preview).toBeVisible();
    await expect(page).toHaveURL(/chat\?tab=workfiles$/);
    expect(changes).toEqual([]);
    await files.getByRole('button', {name:'返回对话'}).click();
    if (result === '已清空') await expect(page.getByText('暂无最近对话')).toBeVisible();
    else await expect(page).toHaveURL(result === '已有对话' ? /chat\?session=s$/ : /chat\?session=next$/);
    expect(changes).toEqual(result === '首次使用' ? ['create'] : []);
  });
}

test('只读样例不会因文件管理直链打开工作区文件', async ({page}) => {
  const changes = await workspace(page, true, {readOnly:true});
  let fileRequests = 0;
  await page.route('**/workspace-files', route => { fileRequests++; return route.abort(); });
  await page.evaluate(() => history.replaceState(null, '', '#/projects/p/chat?tab=workfiles'));
  await page.reload();
  await expect(page).toHaveURL(/session=s/);
  await expect(page.locator('.workspace-files-page')).toHaveCount(0);
  expect(fileRequests).toBe(0);
  expect(changes).toEqual([]);
});
