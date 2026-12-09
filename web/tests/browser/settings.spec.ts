import { expect, test, type Page } from '@playwright/test';

const chat = '#/projects/p/chat?session=kept-session&message=reply-1';
const settings = (returnTo: string) => '#/settings?' + new URLSearchParams({ return: returnTo });

async function fixture(page: Page, {
  baseAvailable = true,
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
      ? json({ model_configured: true, model: 'base-demo', message: '不显示服务端状态原文' })
      : route.fulfill({ status: 503 });
    if (path === '/api/projects') return json([{ id: 'p', title: '我的项目', goal: '验证设置' }]);
    if (path === '/api/projects/p/capabilities') return projectReadFails
      ? route.fulfill({ status: 403 })
      : json([{ name: 'chat', enabled: true, tools: oldWeb ? ['materials', 'web'] : ['materials'] }]);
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

test('设置在侧栏模型状态旁，从聊天打开、刷新、返回均不更换会话或发起写请求', async ({ page }) => {
  const calls = await fixture(page);
  await page.goto('/' + chat);
  await expect(page.getByText('保留这段聊天')).toBeVisible();
  const footer = page.locator('.rail-footer');
  await expect(footer.getByText('模型已配置')).toBeVisible();
  const storage = () => page.evaluate(() => [JSON.stringify(localStorage), JSON.stringify(sessionStorage)]);
  const before = await storage();
  calls.length = 0;
  await footer.getByRole('link', { name: '设置' }).click();
  await expect(page).toHaveURL(url => url.hash === settings(chat));
  await expect(page.getByRole('heading', { name: '设置', exact: true })).toBeFocused();
  await expect(footer.getByRole('link', { name: '设置' })).toHaveAttribute('aria-current', 'page');
  const connection = page.getByRole('region', { name: '连接状态' });
  await expect(connection.getByText('基础模型', { exact: true })).toBeVisible();
  await expect(connection.getByText('base-demo')).toBeVisible();
  await expect(connection.getByText(/不代表当前项目聊天已连通/)).toBeVisible();
  await expect(connection.getByText('新聊天 · 服务器标记可发送')).toBeVisible();
  const tools = page.getByRole('region', { name: '聊天工具' });
  await expect(tools.getByText('新聊天尚未接入网页搜索')).toBeVisible();
  await expect(tools.getByText('旧学习活动的网页检索已启用')).toBeVisible();
  await expect(page.getByText('不显示服务端状态原文')).toHaveCount(0);
  await expect(page.locator('main').getByRole('button')).toHaveCount(0);
  await expect(page.locator('main').locator('input, select, [role="switch"]')).toHaveCount(0);
  expect(calls).toEqual(expect.arrayContaining([
    { method: 'GET', path: '/api/projects/p/capabilities', search: '' },
    { method: 'GET', path: '/api/projects/p/chats/kept-session', search: '?before=1' },
  ]));
  expect(calls.every(call => call.method === 'GET')).toBe(true);
  expect(calls.filter(call => call.path.includes('/chats')).map(call => call.search)).toEqual(['?before=1']);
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
  const tools = page.getByRole('region', { name: '聊天工具' });
  await expect(connection.getByText('模型已配置')).toBeVisible();
  await expect(connection.getByText('未选择项目')).toBeVisible();
  await expect(tools.getByText('新聊天尚未接入网页搜索')).toBeVisible();
  await expect(page.getByRole('link', { name: '返回原项目' })).toHaveCount(0);
  await expect(page.getByRole('link', { name: '返回全部学习' })).toHaveAttribute('href', '#/');
  await page.goto('/' + settings('#/projects/missing/chat?session=unknown'));
  await expect(connection.getByText('未选择项目')).toBeVisible();
  await expect(page.getByRole('link', { name: '返回原项目' })).toHaveCount(0);
  expect(calls.every(call => ['/api/status', '/api/projects', '/api/chat-settings'].includes(call.path))).toBe(true);
});

test('真实可读字段区分未确认、旧聊天和不可发送；移动端可访问且无横向溢出', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  const calls = await fixture(page, { modern: false, canSend: false, oldWeb: false });
  await page.goto('/#/');
  const menu = page.getByRole('button', { name: '项目菜单' });
  await menu.click();
  await page.getByRole('link', { name: '设置' }).click();
  await expect(menu).toHaveAttribute('aria-expanded', 'false');
  await expect(page.getByRole('heading', { name: '设置', exact: true })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.goto('/' + settings('#/projects/p/activities?run=preserved-run'));
  const connection = page.getByRole('region', { name: '连接状态' });
  await expect(connection.getByText('未确认该项目的聊天状态')).toBeVisible();
  await expect(page.getByRole('link', { name: '返回原项目' })).toHaveAttribute('href', '#/projects/p/activities?run=preserved-run');
  await expect(page.getByText('旧学习活动的网页检索未启用')).toBeVisible();
  expect(calls.some(call => call.path.includes('/chats'))).toBe(false);
  await page.goto('/' + settings(chat));
  await expect(connection.getByText('旧聊天 · 服务器标记暂不可发送')).toBeVisible();
  await expect(page.getByText('新聊天尚未接入网页搜索')).toBeVisible();
  expect(calls.every(call => call.method === 'GET')).toBe(true);
});

test('读取失败不冒充已连接或未配置，设置页仍可返回', async ({ page }) => {
  const calls = await fixture(page, { baseAvailable: false, projectReadFails: true });
  await page.goto('/' + settings(chat));
  const connection = page.getByRole('region', { name: '连接状态' });
  await expect(connection.getByText('无法读取基础模型状态')).toBeVisible();
  await expect(connection.getByText('无法读取该项目的聊天状态')).toBeVisible();
  await expect(page.getByRole('region', { name: '聊天工具' }).getByText('无法读取旧学习活动的网页检索状态')).toBeVisible();
  await expect(page.getByText('新聊天尚未接入网页搜索')).toBeVisible();
  await expect(page.getByRole('link', { name: '返回原项目' })).toHaveAttribute('href', chat);
  expect(calls.every(call => call.method === 'GET')).toBe(true);
});
