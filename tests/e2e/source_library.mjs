// Drive the built application against the real, temporary StudyRoute server.
import assert from "node:assert/strict";
import { mkdir, writeFile } from "node:fs/promises";
import { join } from "node:path";

export async function verifySourceLibrary(page, url, data, expect) {
  const response = await page.request.get(url + "/api/workspace-default");
  const {project_id: home} = await response.json();
  await expect(page).toHaveURL(new RegExp("/projects/" + home + "/chat"));
  const rail = page.getByRole("navigation", {name: "学习导航"});
  const open = () => rail.getByRole("link", {name: "资料库"}).click();
  await open();
  await page.getByLabel("新建个人资料库").fill("共享教材");
  await page.getByRole("button", {name: "创建资料库"}).click();
  await page.getByRole("link", {name:"工作区选库", exact:true}).click();
  await expect(page).toHaveURL(/tab=allow/);
  await expect(page.getByLabel("共享教材 可用")).toBeChecked();
  await expect(page.getByLabel("共享教材 默认")).not.toBeChecked();
  await page.getByLabel("共享教材 默认").check();
  await page.getByRole("button", {name: "保存工作区选库"}).click();
  await expect(page.getByText("已保存工作区选库")).toBeVisible();
  await page.getByRole("link", {name:"个人资料库", exact:true}).click();
  await expect(page.getByRole("heading", {name:"资料库", exact:true})).toBeVisible();
  const folder = join(data,"合成教材");
  for (const branch of ["第一册","第二册"]) {
    await mkdir(join(folder,branch),{recursive:true});
    await writeFile(join(folder,branch,"a.txt"), branch + " local signal");
  }
  await page.getByLabel("上传文件夹", {exact:true}).setInputFiles(folder);
  for (const branch of ["第一册","第二册"]) {
    await expect(page.getByRole("link",{name:"合成教材/"+branch+"/a.txt"})).toBeVisible();
  }
  await expect(page.getByText("关联本机文件夹")).toHaveCount(0);
  await page.getByRole("link",{name:"合成教材/第二册/a.txt"}).click();
  await expect(page.frameLocator("dialog iframe").locator("main")).toContainText("第二册 local signal");
  await page.getByRole("button",{name:"关闭原文预览"}).click();
  await page.getByRole("link",{name:"回到对话", exact:true}).click();
  await page.getByRole("button",{name:"会话资料库"}).click();
  await expect(page.getByText("当前默认：共享教材")).toBeVisible();
  await page.getByLabel("选库方式").selectOption("none");
  const saved = page.waitForResponse(r => r.url().includes("/chat-library-selection/") && r.request().method()==="PUT");
  await page.getByRole("button",{name:"保存会话选库"}).click();
  assert.ok((await saved).ok());
  await page.reload();
  await page.getByRole("button",{name:"会话资料库"}).click();
  await expect(page.getByLabel("选库方式")).toHaveValue("none");
  await open();
  await page.getByRole("button",{name:"删除资料库"}).click();
  await expect(page.getByRole("alertdialog")).toContainText("涉及 2 份文件");
  await page.getByRole("button",{name:"确认永久删除"}).click();
  await expect(page.getByText(/还没有资料库/)).toBeVisible();
  assert.deepEqual(await (await page.request.get(url+"/api/source-libraries")).json(),[]);
  console.log("真实界面通过了默认工作区、目录上传、原文预览、关闭并刷新和确认删除。");
}
