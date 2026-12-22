import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import {fileURLToPath} from 'node:url';
import {confirmChatRecipient} from './ui-fixture.mjs';

const {chromium, expect} = createRequire(fileURLToPath(new URL('../../web/package.json',import.meta.url)))('@playwright/test');
const base = new URL(process.argv[2]);
if (base.protocol !== 'https:' || base.hostname !== 'localhost') throw Error('Use only the synthetic loopback TLS fixture');
const browser = await chromium.launch({headless:true});
const errors = [];
try {
  for (const width of [1280,390]) {
    const ctx = await browser.newContext({viewport:{width,height:860},ignoreHTTPSErrors:true});
    const other = await browser.newContext({viewport:{width,height:860},ignoreHTTPSErrors:true});
    const page = await ctx.newPage(), second = await other.newPage();
    page.on('pageerror',error=>errors.push(error.name));
    try {
      await page.goto(base.origin);
      await page.getByRole('link',{name:'使用自己的 API Key 试用'}).click();
      await page.getByLabel('DeepSeek API Key').fill('synthetic-test-A');
      await page.getByRole('button',{name:'验证并进入临时工作区'}).click();
      await expect(page.getByRole('link',{name:'管理或退出试用'})).toBeVisible({timeout:20000});
      await second.goto(base.origin);
      await expect(second.getByRole('link',{name:'使用自己的 API Key 试用'})).toBeVisible();
      const composer=page.locator('#chat-composer');
      await expect(composer).toBeVisible({timeout:10000});
      await confirmChatRecipient(page,expect);
      await composer.fill('为什么会有影子？');
      await page.getByRole('button',{name:'发送',exact:true}).click();
      await expect(page.getByText('这是供应商模拟答复。',{exact:true}).first()).toBeVisible({timeout:16000});
      await page.getByRole('link',{name:'管理或退出试用'}).click();
      await page.getByRole('button',{name:'退出并清除本次试用'}).click();
      await expect(page.getByRole('link',{name:'使用自己的 API Key 试用'})).toBeVisible();
      console.log(JSON.stringify({width,realUI:true,guestTurn:'mock-provider',logout:'sample',other:'sample'}));
    } catch(error) {
      console.error('Offline fixture page:',page.url(),(await page.locator('body').innerText()).slice(0,1500));
      throw error;
    } finally { await ctx.close(); await other.close(); }
  }
  assert.deepEqual(errors,[]);
} finally { await browser.close(); }
