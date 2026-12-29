import { expect, test, type Page } from '@playwright/test';

type ChatSettings = {
  web_search_enabled: boolean;
  revision: number;
  web_search_configured: boolean;
  web_search_available: boolean;
};
type Preference = Pick<ChatSettings, 'web_search_enabled' | 'revision'>;

async function preferences(page: Page, initial: ChatSettings, conflict = false) {
  let state = initial;
  const writes: Preference[] = [];
  let reads = 0;
  await page.route('/api/**', route => {
    const { pathname } = new URL(route.request().url());
    const method = route.request().method();
    if (pathname === '/api/projects') return route.fulfill({ json: [] });
    if (pathname === '/api/status') {
      return route.fulfill({ json: { model_configured: true, model: 'base-demo', message: '' } });
    }
    if (pathname !== '/api/chat-settings') return route.fulfill({ status: 404 });
    if (method === 'GET') {
      reads++;
      return route.fulfill({ json: state });
    }
    if (method !== 'PUT') return route.fulfill({ status: 405 });
    const preference: Preference = route.request().postDataJSON();
    writes.push(preference);
    if (conflict && writes.length === 1) {
      state = { ...state, revision: state.revision + 1 };
      return route.fulfill({ status: 409, json: { detail: '设置已变更' } });
    }
    if (preference.revision !== state.revision) return route.fulfill({ status: 409 });
    state = { ...state, web_search_enabled: preference.web_search_enabled, revision: state.revision + 1 };
    return route.fulfill({ json: state });
  });
  return { writes, reads: () => reads };
}

const available = {
  web_search_enabled: false, revision: 3, web_search_configured: true, web_search_available: true,
};
const allow = '允许网页搜索';
const save = '保存';

test('网页搜索只在设置中保存，重新打开读取服务器保存的开关', async ({ page }) => {
  const server = await preferences(page, available);
  await page.goto('/#/settings');
  await page.getByRole('link', {name:'联网与看图', exact:true}).click();
  const setting = page.getByRole('checkbox', { name: allow });
  const button = page.getByRole('button', { name: save, exact: true });
  await expect(setting).not.toBeChecked();
  await expect(button).toBeDisabled();
  await expect(page.getByText(/从本条消息选出的简短搜索词/)).toBeVisible();
  await expect(page.getByText(/不会收到所选资料或聊天记录/)).toBeVisible();
  await expect(page.getByText(/仅搜索摘要/)).toBeVisible();
  await expect(page.getByText(/请不要在要联网的消息里写入密码、密钥/)).toBeVisible();
  await expect(page.getByText(/关闭后，尚未发出的搜索不会开始/)).toBeVisible();
  await expect(page.getByText(/已保存的引用不变/)).toBeVisible();
  expect(await page.evaluate(() => [localStorage.length, sessionStorage.length])).toEqual([0, 0]);
  await setting.check();
  expect(server.writes).toEqual([]);
  await button.click();
  await expect(page.getByText('已保存', { exact: true })).toBeVisible();
  await expect(button).toBeDisabled();
  expect(server.writes).toEqual([{ web_search_enabled: true, revision: 3 }]);
  await page.reload();
  await expect(setting).toBeChecked();
  await expect(button).toBeDisabled();
  expect(server.writes).toHaveLength(1);
  expect(await page.evaluate(() => [localStorage.length, sessionStorage.length])).toEqual([0, 0]);
});

test('服务器未配置时显示状态，不展示不能使用的开关或保存按钮', async ({ page }) => {
  const server = await preferences(page, { ...available, web_search_available: false, web_search_configured: false });
  await page.goto('/#/settings');
  await page.getByRole('link', {name:'联网与看图', exact:true}).click();
  await expect(page.getByText('服务器尚未配置网页搜索。')).toBeVisible();
  await expect(page.getByRole('checkbox', { name: allow })).toHaveCount(0);
  await expect(page.getByRole('button', { name: save, exact: true })).toHaveCount(0);
  expect(server.writes).toEqual([]);
});

test('已经打开的网页搜索失去能力时仍能关闭，关闭后不提供重新开启', async ({ page }) => {
  const server = await preferences(page, {
    ...available, web_search_enabled: true, web_search_available: false,
  });
  await page.goto('/#/settings');
  await page.getByRole('link', {name:'联网与看图', exact:true}).click();
  await expect(page.getByText(/仍可关闭已保存的开关/)).toBeVisible();
  await page.getByRole('checkbox', { name: allow }).uncheck();
  await page.getByRole('button', { name: save, exact: true }).click();
  await expect(page.getByText('已保存', { exact: true })).toBeVisible();
  await expect(page.getByRole('checkbox', { name: allow })).toHaveCount(0);
  expect(server.writes).toEqual([{ web_search_enabled: false, revision: 3 }]);
});

test('409 冲突重新读取已保存状态，不静默覆盖，也不保留旧选择待保存', async ({ page }) => {
  const server = await preferences(page, available, true);
  await page.goto('/#/settings');
  await page.getByRole('link', {name:'联网与看图', exact:true}).click();
  const setting = page.getByRole('checkbox', { name: allow });
  const button = page.getByRole('button', { name: save, exact: true });
  await setting.check();
  await button.click();
  await expect(page.getByText(/已读取最新设置/)).toBeVisible();
  await expect(setting).not.toBeChecked();
  await expect(button).toBeDisabled();
  expect(server.reads()).toBeGreaterThan(1);
  expect(server.writes).toEqual([{ web_search_enabled: true, revision: 3 }]);
  await setting.check();
  await button.click();
  await expect(page.getByText('已保存', { exact: true })).toBeVisible();
  expect(server.writes).toEqual([
    { web_search_enabled: true, revision: 3 },
    { web_search_enabled: true, revision: 4 },
  ]);
});

test('受邀空间按服务端能力说明搜索是否开放，不引导访客配置密钥', async ({ page }) => {
  await page.route(url => url.pathname === '/', async route => {
    const response = await route.fetch();
    const meta = '<meta name="study-route-session" content="test">' +
      '<meta name="study-route-pilot" content="deepseek-flash" data-account="演练">';
    await route.fulfill({response,body:(await response.text()).replace('<head>', '<head>' + meta)});
  });
  await page.route('/_space/session', route => route.fulfill({status:204}));
  const server = await preferences(page, {...available, web_search_available:false, web_search_configured:false});
  await page.goto('/#/settings?tab=net');
  await expect(page.getByText('此受邀空间暂未开放网页搜索。')).toBeVisible();
  await expect(page.getByRole('checkbox',{name:/搜索/})).toHaveCount(0);
  await page.route('/api/chat-settings', route => route.fulfill({
    json:{...available,web_mode:'off',web_fetch_available:false},
  }));
  await page.reload();
  await expect(page.getByRole('checkbox',{name:'仅搜索摘要'})).not.toBeChecked();
  await expect(page.getByRole('checkbox',{name:'允许搜索并阅读公开网页'})).toHaveCount(0);
  expect(server.writes).toEqual([]);
});
