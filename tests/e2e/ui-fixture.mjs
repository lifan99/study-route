// Shared real-UI entry points for the isolated browser fixtures.
import assert from "node:assert/strict";

export async function openNewProject(page, expect) {
  const switcher = page.locator(".workspace-switch");
  const item = page.getByRole("menuitem", { name: "新建工作区", exact: true });
  await expect(switcher).toBeVisible();
  let chosen = false;
  for (let attempt = 0; attempt < 4 && !chosen; attempt++) {
    await switcher.click();
    chosen = await item.click({ timeout: 1200 }).then(() => true).catch(() => false);
  }
  if (!chosen) {
    await expect(item).toBeVisible();
    await item.click();
  }
  await expect(page.getByLabel("工作区名称")).toBeVisible();
}

export async function openRail(page) {
  const settings = page.locator(".rail-settings");
  const toggle = page.getByRole("button", { name: "打开导航", exact: true });
  // A hashchange closes the dialog asynchronously. After returning from settings
  // a visibility check can race that close, leaving a click that opens nothing.
  for (let attempt = 0; attempt < 4; attempt++) {
    if (await settings.isVisible().catch(() => false)) {
      await page.waitForTimeout(120);
      if (await settings.isVisible().catch(() => false)) return;
    }
    if (await toggle.isVisible().catch(() => false)) {
      await toggle.click().catch(() => undefined);
      await page.waitForTimeout(120);
    }
    if (await settings.isVisible().catch(() => false)) return;
  }
  await settings.waitFor({ state: "visible" });
}

export async function confirmChatRecipient(page, expect) {
  await openRail(page);
  await page.locator(".rail-settings").click();
  const panel = page.locator(".chat-recipient");
  await expect(panel).toBeVisible();
  const allow = panel.getByRole("button", { name: "确认接收方并允许发送", exact: true });
  const stop = panel.getByRole("button", { name: "停止发送私有内容", exact: true });
  await expect(allow.or(stop)).toBeVisible();
  if (await allow.isVisible()) {
    const saved = page.waitForResponse(r => r.url().endsWith("/chat-recipient") && r.request().method() === "PUT");
    await allow.click();
    assert.equal((await saved).status(), 200);
    await expect(stop).toBeVisible();
  }
  await page.getByRole("link", { name: "返回原项目", exact: true }).click();
}
