import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { build } from "esbuild";
import { chromium } from "playwright-core";

test("the card and configuration review the same update before a single owner request", async t => {
  const bundle = await build({entryPoints:["web/main.js"], outdir:"out", bundle:true, write:false,
    format:"esm", external:["./terminal-runtime.js"], loader:{".css":"css"}});
  const html = readFileSync("portal/static/index.html", "utf8").replaceAll("__PORTAL_BASE_PATH__", "");
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({colorScheme:"light"});
  page.setDefaultTimeout(5000);
  const allocation = {cpu_limit_millicores:1000, cpu_request_millicores:500, memory_limit_mib:2048, memory_request_mib:1024, workspace_gib:5};
  const policy = {defaults:allocation, cpu_millicores:{min:100,max:4000}, memory_mib:{min:256,max:8192}, workspace_gib:{min:5,max:100}};
  const sandbox = {id:"native",portal_id:"canary",uid:"vm-uid",title:"Research workspace",owner:"alice",
    namespace:"demo",state:"Running",allocation,can_manage:true,profile_update:true,helpers:[],integrations:[]};
  const image = digit => "registry.example.org/engineering@sha256:" + digit.repeat(64);
  const profile = digit => ({title:"Engineering",integrations:{openShell:{spec:{template:{image:image(digit)}}}},description:"Environment " + digit});
  const changes = {updated:true,latest_revision:"reviewed",current:profile("1"),latest:profile("2"),
    defaults_changed:true,image_update:{source:image("1"),target:image("2")},workspace_home:"/sandbox/home"};
  const data = {desired:{},revision:7,uid:"vm-uid",requested_mode:"running",profile:{title:"Previous name"},
    can_edit_profile:true,profile_changes:changes};
  const requests = [];
  await page.route("https://portal.test/**", route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/") return route.fulfill({contentType:"text/html", body:html});
    for (const [suffix, contentType] of [["js","application/javascript"],["css","text/css"]]) {
      if (path === "/assets/portal." + suffix) return route.fulfill({contentType,
        body:bundle.outputFiles.find(file => file.path.endsWith("." + suffix)).text});
    }
    if (path === "/auth/config") return route.fulfill({json:{mode:"hosted"}});
    if (path === "/api/sandboxes") return route.fulfill({json:{sandboxes:[sandbox],user_id:"alice",role:"user",can_manage:true,resource_policy:policy}});
    if (path.endsWith("/configuration")) return route.fulfill({json:data});
    if (route.request().method() === "POST") {
      requests.push([path,route.request().postDataJSON()]);
      Object.assign(sandbox,{profile_update:false,state:"Updating",message:"Applying the new base image",
        operation:{kind:"configure",state:"pending",update_id:"abc"}});
      return route.fulfill({status:202,json:sandbox});
    }
    return route.fulfill({status:204});
  });
  const card = page.getByRole("article").filter({hasText:sandbox.title});
  const dialog = page.locator("#update-dialog");
  await page.goto("https://portal.test/");
  await card.getByRole("button",{name:"Sandbox Update",exact:true}).click();
  await dialog.getByText("Container image update").waitFor();
  assert.equal(await dialog.locator("details").getAttribute("open"),null);
  assert.match(await dialog.innerText(),/1 other field changed/);
  const summary = await dialog.innerText();
  await dialog.getByRole("button",{name:"Cancel"}).click();
  assert.equal(requests.length,0);
  assert.equal(await page.locator("dialog[open]").count(),0);
  await card.locator("summary[aria-label='Sandbox actions']").click();
  await card.getByRole("button",{name:"View/Edit configuration"}).click();
  await page.getByRole("button",{name:"Sandbox update available"}).click();
  assert.equal(await dialog.innerText(),summary);
  await dialog.getByText("View compact diff").click();
  await dialog.locator(".json-diff-added").first().waitFor();
  assert.match(await dialog.innerText(), /Latest Engineering profile/);
  if (process.env.UPDATE_SCREENSHOTS) {
    await dialog.screenshot({path:process.env.UPDATE_SCREENSHOTS + "/update-review-light.png"});
    await page.emulateMedia({colorScheme:"dark"});
    await dialog.getByText("View compact diff").click();
    await dialog.screenshot({path:process.env.UPDATE_SCREENSHOTS + "/update-review-dark.png"});
  }
  await page.setViewportSize({width:375,height:720});
  assert.ok(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth));
  await dialog.getByRole("button",{name:"Update now"}).click();
  await card.getByText("Applying the new base image").waitFor();
  assert.equal(await page.locator("dialog[open]").count(),0);
  assert.deepEqual(requests,[["/api/sandboxes/canary/update",{uid:"vm-uid",revision:7,
    target_image:image("2"),profile_revision:"reviewed",confirm:true}]]);
  assert.ok(await card.getByRole("button",{name:"Updating — Please wait"}).isDisabled());
  assert.equal(await card.getByText("Retry operation").count(),0);
});
