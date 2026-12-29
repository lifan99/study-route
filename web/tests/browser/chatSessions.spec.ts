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
