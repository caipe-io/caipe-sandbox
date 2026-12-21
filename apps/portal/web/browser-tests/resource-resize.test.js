import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { build } from "esbuild";
import { chromium } from "playwright-core";

test("accepted resize returns to the card from either editor; rejection keeps the inputs", async t => {
  const bundle = await build({entryPoints:["web/main.js"], outdir:"out", bundle:true, write:false,
    format:"esm", external:["./terminal-runtime.js"], loader:{".css":"empty"}});
  const html = readFileSync("portal/static/index.html", "utf8").replaceAll("__PORTAL_BASE_PATH__", "");
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  const allocation = {cpu_limit_millicores:1000, cpu_request_millicores:500, memory_limit_mib:2048, memory_request_mib:1024, workspace_gib:5};
  const policy = {defaults:allocation, cpu_millicores:{min:100,max:4000}, memory_mib:{min:256,max:8192}, workspace_gib:{min:5,max:100}};
  const sandbox = {id:"native",portal_id:"canary",uid:"vm-uid",title:"Resize example", owner:"alice",namespace:"test",state:"Suspended",allocation,
    resize_workspace_home:"/sandbox/home",capabilities:{resize:true},can_manage:true,profile_update:true,helpers:[],integrations:[]};
  let reject = false;
  await page.route("https://portal.test/**", route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/") return route.fulfill({contentType:"text/html", body:html});
    if (path === "/assets/portal.js") return route.fulfill({contentType:"application/javascript",body:bundle.outputFiles[0].text});
    if (path === "/auth/config") return route.fulfill({json:{mode:"hosted"}});
    if (path === "/api/sandboxes") return route.fulfill({json:{sandboxes:[sandbox],user_id:"alice",role:"user",can_manage:true,resource_policy:policy}});
    if (path.endsWith("/configuration")) return route.fulfill({json:{desired:{},revision:1,uid:"vm-uid"}});
    if (path.endsWith("/resources")) {
      if (reject) return route.fulfill({status:409,json:{detail:"Workspace is mounted"}});
      Object.assign(sandbox,{state:"Resizing",message:"Resize requested",operation:{kind:"configure",state:"pending"}});
      return route.fulfill({json:sandbox});
    }
    return route.fulfill({status:204});
  });
  page.on("dialog", dialog => dialog.accept());
  const card = page.getByRole("article").filter({hasText:"Resize example"});
  for (const grouped of [false,true]) {
    Object.assign(sandbox,{state:"Suspended",message:"Disk retained",operation:null});
    await page.goto("https://portal.test/");
    if (grouped) {
      await card.getByRole("button",{name:"Update available",exact:true}).click();
      await page.getByLabel("Edit configuration",{exact:true}).filter({visible:true}).selectOption({label:"Edit Resources"});
    } else {
      await card.locator("button[aria-label='Sandbox actions']").click();
      assert.equal(await page.locator("#admin-row-actions").getByText("Update available").count(),0);
      assert.ok(await page.locator("#admin-row-actions").getByRole("button",{name:"View/Edit configuration"}).isVisible());
      await page.locator("#admin-row-actions").getByRole("button",{name:"Edit CPU / memory"}).click();
    }
    const editor = page.locator("#integration-dialog");
    const save = editor.getByRole("button",{name:"Save resources"});
    const cpu = editor.getByRole("spinbutton",{name:"CPU limit (cores)"});
    await cpu.fill("2");
    reject = true;
    await save.click();
    await editor.getByText("Workspace is mounted").waitFor();
    assert.equal(await cpu.inputValue(),"2");
    reject = false;
    await save.click();
    await card.getByRole("status").getByText("Resize requested").waitFor();
    assert.equal(await page.locator("dialog[open]").count(),0);
    assert.ok(await card.getByRole("button",{name:"Resizing — Please wait"}).isDisabled());
  }
});
